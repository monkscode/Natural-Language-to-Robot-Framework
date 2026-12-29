"""
Tests for run_agentic_workflow() and supporting utilities in workflow_service.py.

Scope:
  - _SlotReleaser countdown-latch (releases slot only when all participants finish)
  - _safe_delete_temp_metrics / _safe_evict_hint_metadata (exception-swallowing helpers)
  - run_workflow_in_thread (queue relay, exception handling, releaser.done())
  - Robot Framework code extraction from task[2] output (via the shared
    dryrun_service.extract_and_normalize_robot_code helper):
      Strategy 1 — pydantic.code
      Strategy 2 — json_dict['code']
      Strategy 3a — raw JSON {"code": "..."}
      Strategy 3b — raw non-JSON (legacy)
      Escaped-newline normalisation (\\n → actual newlines)
      Multiple *** Settings *** blocks → last one wins
      Single *** Settings *** → prefix stripped
      No *** Settings *** → *** Test Cases *** fallback
      Trailing JSON artifact ("}) stripped
  - Dryrun gate wiring (validate_and_repair is patched here; its internals are
    covered in test_dryrun_service.py):
      passed/skipped → clean complete event
      failed/unverified → complete event carries dryrun_status + dryrun_errors
      repair cost folded into crewai_*/total_* WorkflowMetrics
  - Workflow completion: success → complete event
  - run_agentic_workflow gemini key missing → early error event
  - _browser_use_cost: browser-service's $0 browser-use cost priced from LiteLLM's table (bs #32)

Task 16: run_crew returns the single-task ASSEMBLER crew (the pipeline is two
single-task kickoffs around the deterministic element stage); delivered code
comes from tasks[-1]. The LLM validator was replaced earlier by the
deterministic robot --dryrun gate.
"""

import os
import json
import logging
import asyncio
import threading
import uuid
import litellm
import pytest
from queue import Queue
from unittest.mock import patch, MagicMock

from src.backend.crew_ai.crew import RunCrewResult


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

VALID_ROBOT_CODE = (
    "*** Settings ***\n"
    "Library    Browser\n\n"
    "*** Test Cases ***\n"
    "Search Test\n"
    "    New Page    https://example.com\n"
)

# Default dryrun gate stub — passthrough that delivers the code unchanged.
# The gate's real behaviour (Docker, repair loop, cost) is covered in
# test_dryrun_service.py; here we only verify run_agentic_workflow's wiring.
def _passthrough_gate(workflow_id, code, *args, **kwargs):
    return {"code": code, "dryrun_status": "passed", "repair_usage": {}}


def _make_run_crew_result(
    *,
    pydantic_code=None,
    json_dict_code=None,
    raw_code=None,
    not_found=(),
    page_counts=(),
    page_error=None,
    idle_enters=(),
    dialogs=(),
    plan_steps=(),
):
    """Build the RunCrewResult returned by run_crew() — the single-task
    ASSEMBLER crew (Task 16). Delivered code comes from tasks[-1] (the
    assembler)."""
    # ---- tasks[-1]: robot code output ----
    task2 = MagicMock()
    if pydantic_code is not None:
        task2.output.pydantic = MagicMock(code=pydantic_code)
        task2.output.json_dict = None
        task2.output.raw = None
    elif json_dict_code is not None:
        task2.output.pydantic = None
        task2.output.json_dict = json_dict_code      # e.g. {'code': '*** Settings ***...'}
        task2.output.raw = None
    else:
        task2.output.pydantic = None
        task2.output.json_dict = None
        task2.output.raw = raw_code if raw_code is not None else VALID_ROBOT_CODE

    # ---- assembler crew (one task) ----
    crew = MagicMock()
    crew.tasks = [task2]
    usage = MagicMock(
        total_tokens=200, prompt_tokens=160,
        completion_tokens=40, successful_requests=8
    )
    crew.calculate_usage_metrics.return_value = usage

    llm_monitor = MagicMock()
    llm_monitor.get_numeric_stats.return_value = {}

    shared_llm = MagicMock()
    shared_llm.get_workflow_usage.return_value = {
        "llm_calls": 8, "prompt_tokens": 160, "completion_tokens": 40,
        "tokens": 200, "cost": 0.0008,
    }
    stage_metrics = {
        "planner": {"duration_s": 1.0, "llm_calls": 3, "prompt_tokens": 60,
                    "completion_tokens": 15, "tokens": 75, "cost": 0.0003},
        "assembler": {"duration_s": 2.0, "llm_calls": 5, "prompt_tokens": 100,
                      "completion_tokens": 25, "tokens": 125, "cost": 0.0005},
    }

    return RunCrewResult(MagicMock(), crew, None, {}, llm_monitor,
                         stage_metrics, shared_llm, {"assembly_output": 1},
                         not_found=not_found, page_counts=page_counts, page_error=page_error,
                         idle_enters=idle_enters, dialogs=dialogs, plan_steps=plan_steps)


def _run_workflow(query="login to github.com", provider="gemini", model="gemini-2.5-flash",
                  crew_result=None, gemini_key="test-key", gate=None):
    """
    Run run_agentic_workflow with standard mocks and collect all events as a list.
    The dryrun gate (validate_and_repair) is patched to a passthrough by default so
    no real Docker call happens; pass `gate` to override its return/side_effect.
    Returns: list[dict]
    """
    if crew_result is None:
        crew_result = _make_run_crew_result()
    gate = gate if gate is not None else _passthrough_gate

    with patch("src.backend.services.workflow_service.run_crew",
               return_value=crew_result), \
         patch("src.backend.services.workflow_service.validate_and_repair",
               side_effect=gate), \
         patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_storage, \
         patch("src.backend.services.workflow_service.get_workflow_metrics_collector"), \
         patch.dict(os.environ, {"GEMINI_API_KEY": gemini_key}):

        mock_storage.return_value.read_browser_metrics.return_value = {}

        from src.backend.services.workflow_service import run_agentic_workflow
        return list(run_agentic_workflow(query, provider, model))


def _event_statuses(events):
    return [e.get("status") for e in events]


# ---------------------------------------------------------------------------
# _SlotReleaser
# ---------------------------------------------------------------------------

class TestSlotReleaser:
    """Countdown latch that releases the workflow slot only when all participants finish."""

    def setup_method(self):
        import src.backend.services.workflow_service as ws
        with ws._active_workflow_lock:
            ws._active_workflow_count = 0

    def teardown_method(self):
        import src.backend.services.workflow_service as ws
        with ws._active_workflow_lock:
            ws._active_workflow_count = 0

    def test_slot_not_released_until_last_done(self):
        """With 2 participants, slot is held after first done() and freed after second."""
        from src.backend.services.workflow_service import _SlotReleaser, _acquire_workflow_slot, get_active_workflow_count
        with patch("src.backend.services.workflow_service.settings") as mock_s:
            mock_s.MAX_CONCURRENT_WORKFLOWS = 10
            _acquire_workflow_slot()
            assert get_active_workflow_count() == 1

            releaser = _SlotReleaser(participant_count=2)
            releaser.done()  # first participant — count 2→1, slot still held
            assert get_active_workflow_count() == 1

            releaser.done()  # second participant — count 1→0, slot released
            assert get_active_workflow_count() == 0

    def test_single_participant_releases_on_first_done(self):
        """participant_count=1 releases slot on the single done() call."""
        from src.backend.services.workflow_service import _SlotReleaser, _acquire_workflow_slot, get_active_workflow_count
        with patch("src.backend.services.workflow_service.settings") as mock_s:
            mock_s.MAX_CONCURRENT_WORKFLOWS = 10
            _acquire_workflow_slot()
            assert get_active_workflow_count() == 1

            releaser = _SlotReleaser(participant_count=1)
            releaser.done()
            assert get_active_workflow_count() == 0

    def test_concurrent_done_releases_exactly_once(self):
        """20 threads each call done() once on a 20-participant latch — slot released once."""
        from src.backend.services.workflow_service import _SlotReleaser, _acquire_workflow_slot, get_active_workflow_count
        with patch("src.backend.services.workflow_service.settings") as mock_s:
            mock_s.MAX_CONCURRENT_WORKFLOWS = 100
            _acquire_workflow_slot()
            assert get_active_workflow_count() == 1

            n = 20
            releaser = _SlotReleaser(participant_count=n)
            errors = []

            def worker():
                try:
                    releaser.done()
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=worker) for _ in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert not errors
            assert get_active_workflow_count() == 0

    def test_done_idempotent_when_over_called(self):
        """done() releases the slot exactly once even when called more times
        than participant_count — the early-release + finally-fallback pattern
        used by _stream_docker_execution. Extra calls must not release another
        workflow's slot, and the count must not underflow."""
        from src.backend.services.workflow_service import _SlotReleaser, _acquire_workflow_slot, get_active_workflow_count
        with patch("src.backend.services.workflow_service.settings") as mock_s:
            mock_s.MAX_CONCURRENT_WORKFLOWS = 10
            _acquire_workflow_slot()  # workflow A
            _acquire_workflow_slot()  # workflow B — a different, concurrent workflow
            assert get_active_workflow_count() == 2

            releaser = _SlotReleaser(participant_count=1)
            releaser.done()  # A's early release (from _stream_docker_execution) — 2→1
            assert get_active_workflow_count() == 1

            releaser.done()  # A's finally-block fallback — must be a no-op
            releaser.done()  # extra over-call — still a no-op
            assert get_active_workflow_count() == 1  # B's slot untouched
            assert releaser._count == 0  # guard floored the count; no underflow


# ---------------------------------------------------------------------------
# _safe_delete_temp_metrics / _safe_evict_hint_metadata
# ---------------------------------------------------------------------------

class TestSafeCleanupHelpers:
    """Both helpers swallow all exceptions and never raise."""

    def test_safe_delete_swallows_storage_exception(self):
        """get_temp_metrics_storage().delete_temp_file() error is silently swallowed."""
        with patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s:
            mock_s.return_value.delete_temp_file.side_effect = OSError("disk full")

            from src.backend.services.workflow_service import _safe_delete_temp_metrics
            # Must not raise
            _safe_delete_temp_metrics("any-workflow-id")

    def test_safe_delete_calls_delete_with_correct_id(self):
        """_safe_delete_temp_metrics passes the workflow_id to delete_temp_file."""
        with patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s:
            from src.backend.services.workflow_service import _safe_delete_temp_metrics
            _safe_delete_temp_metrics("wf-123")

        mock_s.return_value.delete_temp_file.assert_called_once_with("wf-123")

    def test_safe_evict_removes_existing_key(self):
        """_safe_evict_hint_metadata pops the workflow_id entry from the cache."""
        import src.backend.services.workflow_service as ws

        with ws._hint_metadata_lock:
            ws._hint_metadata_cache["wf-evict"] = {"count": 3}

        from src.backend.services.workflow_service import _safe_evict_hint_metadata
        _safe_evict_hint_metadata("wf-evict")

        with ws._hint_metadata_lock:
            assert "wf-evict" not in ws._hint_metadata_cache

    def test_safe_evict_missing_key_does_not_raise(self):
        """_safe_evict_hint_metadata on an absent key is a no-op."""
        from src.backend.services.workflow_service import _safe_evict_hint_metadata
        _safe_evict_hint_metadata("nonexistent-workflow-id")  # must not raise


# ---------------------------------------------------------------------------
# run_workflow_in_thread
# ---------------------------------------------------------------------------

class TestRunWorkflowInThread:
    """Thread function relays events to queue and signals the latch."""

    def test_puts_all_events_in_queue(self):
        """Events yielded by run_agentic_workflow are put onto the queue."""
        events = [
            {"status": "running", "message": "start"},
            {"status": "complete", "robot_code": "*** Test Cases ***"},
        ]

        with patch("src.backend.services.workflow_service.run_agentic_workflow",
                   return_value=iter(events)):
            from src.backend.services.workflow_service import run_workflow_in_thread
            q = Queue()
            run_workflow_in_thread(q, "query", "gemini", "model")

        collected = []
        while not q.empty():
            collected.append(q.get_nowait())

        assert collected == events

    def test_exception_puts_error_event_in_queue(self):
        """If the workflow raises, an error event is put and the thread does not crash."""
        with patch("src.backend.services.workflow_service.run_agentic_workflow",
                   side_effect=RuntimeError("boom")):
            from src.backend.services.workflow_service import run_workflow_in_thread
            q = Queue()
            run_workflow_in_thread(q, "query", "gemini", "model")

        event = q.get_nowait()
        assert event["status"] == "error"
        assert "boom" in event["message"]

    def test_secret_redacted_in_queued_error_message(self):
        """A secret in the raised exception's text never reaches the SSE queue.

        The queued message goes straight to the user's browser, unlike the
        logging.error call on the line above it (which has its own redacting
        log filter, out of scope here).
        """
        releaser = MagicMock()
        leaked_key = "AIza" + "x" * 35
        with patch("src.backend.services.workflow_service.run_agentic_workflow",
                   side_effect=RuntimeError(f"call failed: key={leaked_key}")):
            from src.backend.services.workflow_service import run_workflow_in_thread
            q = Queue()
            run_workflow_in_thread(q, "query", "gemini", "model", releaser=releaser)

        event = q.get_nowait()
        assert event["status"] == "error"
        assert event["message"].startswith("Workflow thread failed: ")
        assert leaked_key not in event["message"]
        assert "[REDACTED]" in event["message"]
        releaser.done.assert_called_once()

    def test_releaser_done_called_in_finally(self):
        """releaser.done() is called regardless of success or failure."""
        releaser = MagicMock()

        with patch("src.backend.services.workflow_service.run_agentic_workflow",
                   return_value=iter([])):
            from src.backend.services.workflow_service import run_workflow_in_thread
            run_workflow_in_thread(Queue(), "query", "gemini", "model", releaser=releaser)

        releaser.done.assert_called_once()

    def test_releaser_done_called_on_exception(self):
        """releaser.done() fires even when the workflow raises."""
        releaser = MagicMock()

        with patch("src.backend.services.workflow_service.run_agentic_workflow",
                   side_effect=Exception("crash")):
            from src.backend.services.workflow_service import run_workflow_in_thread
            run_workflow_in_thread(Queue(), "query", "gemini", "model", releaser=releaser)

        releaser.done.assert_called_once()

    def test_no_releaser_does_not_raise(self):
        """Omitting releaser (None) must not raise."""
        with patch("src.backend.services.workflow_service.run_agentic_workflow",
                   return_value=iter([])):
            from src.backend.services.workflow_service import run_workflow_in_thread
            run_workflow_in_thread(Queue(), "query", "gemini", "model", releaser=None)


# ---------------------------------------------------------------------------
# Robot code extraction strategies
# ---------------------------------------------------------------------------

class TestCodeExtractionStrategies:
    """run_agentic_workflow extracts robot code from task[2] via three strategies."""

    def test_strategy1_pydantic_code(self):
        """Strategy 1: code read from output.pydantic.code."""
        result = _make_run_crew_result(pydantic_code=VALID_ROBOT_CODE)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert "*** Settings ***" in complete["robot_code"]

    def test_strategy2_json_dict_code(self):
        """Strategy 2: code read from output.json_dict['code']."""
        result = _make_run_crew_result(json_dict_code={"code": VALID_ROBOT_CODE})
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert "*** Settings ***" in complete["robot_code"]

    def test_strategy3a_raw_json_with_code_key(self):
        """Strategy 3a: raw is JSON string {"code": "...robot..."}."""
        raw = json.dumps({"code": VALID_ROBOT_CODE})
        result = _make_run_crew_result(raw_code=raw)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert "*** Settings ***" in complete["robot_code"]

    def test_strategy3b_raw_legacy_non_json(self):
        """Strategy 3b: raw is plain Robot Framework text (not JSON)."""
        result = _make_run_crew_result(raw_code=VALID_ROBOT_CODE)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert "*** Settings ***" in complete["robot_code"]

    def test_escaped_newlines_are_normalised(self):
        """Literal \\n in LLM output is converted to actual newlines."""
        escaped = "*** Settings ***\\nLibrary    Browser\\n\\n*** Test Cases ***\\nTest\\n    Log  hi"
        result = _make_run_crew_result(raw_code=escaped)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert "\n" in complete["robot_code"]
        assert "\\n" not in complete["robot_code"]

    def test_escaped_tabs_are_normalised(self):
        """Literal \\t in LLM output is converted to actual tab characters."""
        escaped = "*** Settings ***\\nLibrary    Browser\\n\\n*** Test Cases ***\\nTest\\n\\tLog\\thi"
        result = _make_run_crew_result(raw_code=escaped)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert "\t" in complete["robot_code"]

    def test_multiple_settings_blocks_uses_last(self):
        """When multiple *** Settings *** sections appear, the last one is used."""
        code_with_dups = (
            "*** Settings ***\nLibrary    OldLib\n\n"
            "*** Settings ***\nLibrary    Browser\n\n"
            "*** Test Cases ***\nTest\n    Log    hi\n"
        )
        result = _make_run_crew_result(raw_code=code_with_dups)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        # Only the second Settings block should remain
        assert complete["robot_code"].count("*** Settings ***") == 1
        assert "Browser" in complete["robot_code"]
        assert "OldLib" not in complete["robot_code"]

    def test_prefix_text_before_settings_is_stripped(self):
        """Any text before *** Settings *** is removed."""
        code_with_prefix = "Here is the code:\n\n" + VALID_ROBOT_CODE
        result = _make_run_crew_result(raw_code=code_with_prefix)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert not complete["robot_code"].startswith("Here")
        assert complete["robot_code"].startswith("***")

    def test_no_settings_falls_back_to_test_cases(self):
        """No *** Settings *** found → code starts from *** Test Cases ***."""
        code_no_settings = (
            "Preamble text\n\n"
            "*** Test Cases ***\n"
            "Test\n    Log    hi\n"
        )
        result = _make_run_crew_result(raw_code=code_no_settings)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert complete["robot_code"].startswith("*** Test Cases ***")

    def test_trailing_json_artifact_stripped(self):
        """Trailing '\"} artifact (JSON closing) is stripped from robot code."""
        code_with_artifact = VALID_ROBOT_CODE + '\"}'
        result = _make_run_crew_result(raw_code=code_with_artifact)
        events = _run_workflow(crew_result=result)
        complete = next(e for e in events if e.get("status") == "complete")
        assert not complete["robot_code"].endswith('"}"')
        assert not complete["robot_code"].endswith('"}')


# ---------------------------------------------------------------------------
# Workflow completion paths
# ---------------------------------------------------------------------------

class TestWorkflowCompletionPaths:
    """Success, dryrun-gate soft delivery, repair-cost fold, and exception paths."""

    def test_success_yields_complete_event_with_robot_code(self):
        """Passed gate → final event has status=complete with robot_code key."""
        events = _run_workflow()
        complete_events = [e for e in events if e.get("status") == "complete"]
        assert len(complete_events) == 1
        assert "robot_code" in complete_events[0]
        assert complete_events[0]["robot_code"]

    def test_success_yields_workflow_id(self):
        """complete event includes a workflow_id."""
        events = _run_workflow()
        complete = next(e for e in events if e.get("status") == "complete")
        assert "workflow_id" in complete
        assert complete["workflow_id"]

    def test_passed_gate_complete_event_has_no_dryrun_fields(self):
        """On a passed gate, the complete event carries NO dryrun_status/errors
        (clean happy path — the fields appear only when the gate did not pass)."""
        events = _run_workflow()
        complete = next(e for e in events if e.get("status") == "complete")
        assert "dryrun_status" not in complete
        assert "dryrun_errors" not in complete

    def test_all_found_event_and_lines_unchanged(self):
        """Warn at generation: an all-found run adds no not_found_* key and
        keeps today's celebratory line."""
        events = _run_workflow()
        complete = next(e for e in events if e.get("status") == "complete")
        assert "not_found_lines" not in complete
        assert "not_found_notice" not in complete
        assert any("🎉 Success! Generated" in e.get("message", "") for e in events)

    def test_not_found_reaches_the_event(self):
        from src.backend.crew_ai.element_identification import not_found_lines
        entries = ({"cause": "not_found", "description": "main heading on the page"},)
        events = _run_workflow(crew_result=_make_run_crew_result(not_found=entries))
        complete = next(e for e in events if e.get("status") == "complete")
        assert complete["not_found_lines"] == not_found_lines(list(entries))
        assert complete["not_found_notice"] == (
            "1 element was not found while generating — details in Generation Logs below")
        lines = len(complete["robot_code"].split("\n"))
        assert any(f"Generated {lines} lines of test code." in e.get("message", "")
                   for e in events)
        assert not any("Success!" in e.get("message", "") for e in events)

    def test_a_first_page_that_answered_404_reaches_the_event_not_the_test(self):
        def delivered(**result):
            events = _run_workflow(crew_result=_make_run_crew_result(**result))
            return events, next(e for e in events if e.get("status") == "complete")
        events, complete = delivered(page_error=404)
        assert "answered 404 (page not found)" in complete["not_found_lines"][1]
        assert complete["not_found_notice"].startswith("The first page of this test answered 404")
        assert not any("Success!" in e.get("message", "") for e in events)
        assert complete["robot_code"] == delivered()[1]["robot_code"]

    def test_an_enter_that_changed_nothing_reaches_the_event_not_the_test(self):
        events = _run_workflow(crew_result=_make_run_crew_result(idle_enters=("search field",)))
        complete, plain = (next(e for e in run if e.get("status") == "complete") for run in (events, _run_workflow()))
        assert complete["not_found_lines"][1].startswith("Pressing Enter in “search field” changed nothing on the page.")
        assert complete["not_found_notice"].startswith("Pressing Enter changed nothing on the page")
        assert not any("Success!" in e.get("message", "") for e in events)
        assert complete["robot_code"] == plain["robot_code"] and "not_found_lines" not in plain

    def test_a_question_nobody_answered_reaches_the_event_not_the_test(self):
        def delivered(**result):
            events = _run_workflow(crew_result=_make_run_crew_result(**result))
            return events, next(e for e in events if e.get("status") == "complete")
        events, complete = delivered(dialogs=({"kind": "confirm", "description": "Delete button"},))
        assert complete["not_found_lines"][1].startswith("“Delete button” — the page asked for a confirmation there")
        assert complete["not_found_notice"].startswith("The page asked a question your request does not answer")
        assert not any("Success!" in e.get("message", "") for e in events)
        assert complete["robot_code"] == delivered()[1]["robot_code"]

    def test_the_pages_words_reach_the_test_and_the_user(self):
        """Through the whole wiring: the chain writes them, the line tells what the FINISHED test checks."""
        raw = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n"
               "    Click    id=go\n    ${m}=    Get Text    id=flash\n    Close Browser\n")
        plan = ({"keyword": "Get Text", "step_description": "Check the success message", "element_description": "success message",
                 "found": True, "locator": "id=flash", "page_words": "You are logged in"},)

        def delivered(**more):
            events = _run_workflow(crew_result=_make_run_crew_result(raw_code=raw, plan_steps=plan), **more)
            return events, next(e for e in events if e.get("status") == "complete")
        events, complete = delivered()
        assert "    Should Match Regexp    ${m}    (?i)" in complete["robot_code"]
        assert complete["not_found_lines"][1].startswith(
            "Your request asks to check “success message” but does not say its words. The page showed “You are logged in”")
        assert complete["not_found_notice"].startswith("The test checks words the page showed")
        assert not any("Success!" in e.get("message", "") for e in events)

        def lost(workflow_id, code, *a, **k):
            return {"code": "\n".join(x for x in code.split("\n") if "Should Match" not in x), "dryrun_status": "passed", "repair_usage": {}}
        events, complete = delivered(gate=lost)
        assert "not_found_lines" not in complete and any("Success!" in e.get("message", "") for e in events)

    COUNTED = ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n"
               "    Get Element Count    css=.book    ==    55\n    Close Browser\n")
    PAGE_COUNT = {"said": 20, "shows": 55, "sure": True, "description": "book items", "locator": "css=.book"}

    def test_the_pages_number_reaches_the_test_and_the_event(self):
        events = _run_workflow(crew_result=_make_run_crew_result(raw_code=self.COUNTED, page_counts=(self.PAGE_COUNT,)))
        complete = next(e for e in events if e.get("status") == "complete")
        assert ("    # Your request says 20, the page showed 55\n    Get Element Count    .book    ==    55\n"
                in complete["robot_code"].replace("css=", ""))
        assert complete["not_found_lines"] == [
            "Delivered — we counted another number of elements than your request says",
            "Your request says 20, the page shows 55 (“book items”). The test checks 55: please check which one is right.",
            "You can still edit the code or run the test."]
        assert complete["not_found_notice"].startswith("We counted another number of elements than your request says")
        assert not any("Success!" in e.get("message", "") for e in events)

    def test_the_comment_is_written_after_the_gates_repair(self):
        """The repair LLM never sees it, and a repair that put the old number back is told as it is."""
        seen = []

        def repairing(workflow_id, code, *a, **k):
            seen.append(code)
            return {"code": code.replace("55", "20"), "dryrun_status": "passed", "repair_usage": {}}
        events = _run_workflow(gate=repairing, crew_result=_make_run_crew_result(
            raw_code=self.COUNTED, page_counts=(self.PAGE_COUNT,)))
        complete = next(e for e in events if e.get("status") == "complete")
        assert "Your request says" not in seen[0] + complete["robot_code"]
        assert complete["not_found_lines"][1].endswith("The test still checks 20.")

    def test_a_key_in_the_description_is_redacted(self):
        key = "AIza" + "B" * 35
        count = {**self.PAGE_COUNT, "description": f"rows of key={key}"}
        events = _run_workflow(crew_result=_make_run_crew_result(raw_code=self.COUNTED, page_counts=(count,)))
        complete = next(e for e in events if e.get("status") == "complete")
        assert key not in " ".join(complete["not_found_lines"])
        assert "The test checks 55" in complete["not_found_lines"][1]

    def test_failed_gate_and_not_found_both_reach_the_event(self):
        entries = ({"cause": "not_checked", "description": "search box"},)

        def failed_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "failed",
                    "dryrun_errors": "No keyword with name 'Cilck' found", "repair_usage": {}}
        events = _run_workflow(crew_result=_make_run_crew_result(not_found=entries),
                               gate=failed_gate)
        complete = next(e for e in events if e.get("status") == "complete")
        assert complete["dryrun_status"] == "failed"
        assert complete["not_found_lines"]
        assert complete["not_found_notice"]

    def test_dryrun_failed_still_delivers_with_dryrun_fields(self):
        """SOFT gate: a failed dryrun STILL yields status:'complete' with robot_code
        plus dryrun_status:'failed' + dryrun_errors (no new top-level status)."""
        def failed_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "failed",
                    "dryrun_errors": "No keyword with name 'Cilck' found. Did you mean: Browser.Click",
                    "repair_usage": {}}
        events = _run_workflow(gate=failed_gate)
        complete = next((e for e in events if e.get("status") == "complete"), None)
        assert complete is not None, "soft gate must still deliver a complete event"
        assert complete["robot_code"]
        assert complete["dryrun_status"] == "failed"
        assert "Did you mean: Browser.Click" in complete["dryrun_errors"]
        # It is NOT an error event — delivery succeeds.
        assert "error" not in _event_statuses(events)

    def test_docker_down_degrades_to_unverified_and_delivers(self):
        """Graceful degrade: Docker-unavailable gate → complete with
        dryrun_status:'unverified', code still delivered."""
        def unverified_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "unverified",
                    "message": "Docker unavailable", "repair_usage": {}}
        events = _run_workflow(gate=unverified_gate)
        complete = next((e for e in events if e.get("status") == "complete"), None)
        assert complete is not None
        assert complete["dryrun_status"] == "unverified"
        assert complete["robot_code"]
        assert "error" not in _event_statuses(events)

    def test_unverified_gate_forwards_the_real_reason(self):
        """The gate's own reason must reach the client.

        'unverified' covers several causes — the executor hop being down, the
        runner image missing, the container producing no output.xml — and the
        gate records which one in `message`. It was dropped here, so the UI had
        nothing to show and asserted a single hard-coded cause ("Docker
        unavailable"). That actively misdirects: the permission bug fixed in
        2dff0c4 made the gate fail with Docker perfectly healthy.

        dryrun_errors cannot carry it — only the 'failed' exit sets that key.
        """
        def unverified_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "unverified",
                    "message": "dryrun produced no output.xml — treating as "
                               "infrastructure failure",
                    "repair_usage": {}}
        events = _run_workflow(gate=unverified_gate)
        complete = next((e for e in events if e.get("status") == "complete"), None)
        assert complete is not None
        assert complete["dryrun_status"] == "unverified"
        assert "no output.xml" in complete["dryrun_message"]

    def test_gate_reason_is_redacted_before_it_reaches_the_client(self):
        """The reason is runner/executor text; the execute path redacts the same
        text, so the generation stream must too."""
        fake_key = "AIzaSy" + "B" * 33  # shaped like a Google API key, not a real one

        def unverified_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "unverified",
                    "message": f"GEMINI_API_KEY={fake_key} rejected by the runner",
                    "repair_usage": {}}
        events = _run_workflow(gate=unverified_gate)
        complete = next(e for e in events if e.get("status") == "complete")
        assert fake_key not in complete["dryrun_message"]
        assert "[REDACTED]" in complete["dryrun_message"]
        assert "rejected by the runner" in complete["dryrun_message"]

    def test_dryrun_errors_are_redacted_before_they_reach_the_client(self):
        """Robot echoes a keyword's arguments, a typed password included (TODO row 87)."""
        def failed_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "failed",
                    "dryrun_errors": "No keyword with name 'Fill Text id=pw password=hunter2' found. "
                                     "Did you mean: Browser.Fill Text", "repair_usage": {}}
        complete = next(e for e in _run_workflow(gate=failed_gate) if e.get("status") == "complete")
        assert "hunter2" not in complete["dryrun_errors"]
        assert "Did you mean: Browser.Fill Text" in complete["dryrun_errors"]

    def test_plain_gate_reason_arrives_unchanged(self):
        message = "dryrun produced no output.xml — treating as infrastructure failure"

        def unverified_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "unverified",
                    "message": message, "repair_usage": {}}
        events = _run_workflow(gate=unverified_gate)
        complete = next(e for e in events if e.get("status") == "complete")
        assert complete["dryrun_message"] == message

    def test_passed_gate_carries_no_dryrun_message(self):
        """A clean run must not grow a warning field the UI would render."""
        events = _run_workflow()
        complete = next((e for e in events if e.get("status") == "complete"), None)
        assert "dryrun_message" not in complete

    def test_repair_cost_folded_into_crewai_and_total_metrics(self):
        """The gate's repair_usage is added into crewai_*/total_* WorkflowMetrics
        and the main-crew calls are NOT double-counted (decision 5 / §5)."""
        # Baseline crewai metrics now come from the shared wrapper's
        # get_workflow_usage(), not the assembler crew's calculate_usage_metrics()
        # — same numbers in production, but the mock defines them here.
        base = _make_run_crew_result().shared_llm.get_workflow_usage()
        repair_usage = {'llm_calls': 2, 'cost': 0.004, 'tokens': 50,
                        'prompt_tokens': 40, 'completion_tokens': 10}

        def repaired_gate(workflow_id, code, *a, **k):
            return {"code": code, "dryrun_status": "passed", "repair_usage": repair_usage}

        captured = {}

        def _capture(metrics, **kwargs):
            captured["m"] = metrics

        crew_result = _make_run_crew_result()
        with patch("src.backend.services.workflow_service.run_crew",
                   return_value=crew_result), \
             patch("src.backend.services.workflow_service.validate_and_repair",
                   side_effect=repaired_gate), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s, \
             patch("src.backend.services.workflow_service.get_workflow_metrics_collector") as mock_coll, \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
            mock_s.return_value.read_browser_metrics.return_value = {}
            mock_coll.return_value.record_workflow.side_effect = _capture

            from src.backend.services.workflow_service import run_agentic_workflow
            list(run_agentic_workflow("q", "gemini", "gemini-2.5-flash"))

        m = captured["m"]
        # Repair calls/cost/tokens folded into the CrewAI bucket (no double count of
        # the main crew — its usage is counted exactly once via the mocked metrics).
        assert m.crewai_llm_calls == base['llm_calls'] + 2
        assert abs(m.crewai_cost - round(base['cost'] + 0.004, 6)) < 1e-9
        assert m.crewai_tokens == base['tokens'] + 50
        # Totals derive from the CrewAI bucket, so they include the repair cost too.
        assert m.total_llm_calls == base['llm_calls'] + 2
        assert abs(m.total_cost - round(base['cost'] + 0.004, 6)) < 1e-9

    def test_observability_fields_land_on_the_metrics_row(self):
        """The T3/T5 payloads reach WorkflowMetrics, not just the log."""
        gate_out = {
            "code": VALID_ROBOT_CODE, "dryrun_status": "failed",
            "dryrun_errors": "No keyword with name 'Cilck' found",
            "dryrun_attempts": 3, "dryrun_repairs": 2,
            "repair_duration_s": 4.25,
            "repair_usage": {"llm_calls": 2, "cost": 0.004, "tokens": 50,
                             "prompt_tokens": 40, "completion_tokens": 10},
            "guardrail_attempts": {"repair_output": 3},
        }
        captured = {}

        with patch("src.backend.services.workflow_service.run_crew",
                   return_value=_make_run_crew_result()), \
             patch("src.backend.services.workflow_service.validate_and_repair",
                   side_effect=lambda wid, code, *a, **k: gate_out), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s, \
             patch("src.backend.services.workflow_service.get_workflow_metrics_collector") as mock_coll, \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
            mock_s.return_value.read_browser_metrics.return_value = {}
            mock_coll.return_value.record_workflow.side_effect = (
                lambda metrics, **kw: captured.__setitem__("m", metrics))

            from src.backend.services.workflow_service import run_agentic_workflow
            list(run_agentic_workflow("q", "gemini", "gemini-2.5-flash"))

        m = captured["m"]
        assert m.dryrun_status == "failed"
        assert m.dryrun_attempts == 3
        assert m.dryrun_repairs == 2
        # Wall time of the whole run — distinct from execution_time, which is
        # the browser-use figure and is 0 here (no browser metrics).
        assert m.workflow_duration_s is not None and m.workflow_duration_s >= 0.0

        # Angle D: repair is a third stage alongside planner and assembler.
        assert set(m.crew_stage_metrics) == {"planner", "assembler", "repair"}
        assert m.crew_stage_metrics["repair"]["duration_s"] == 4.25
        assert m.crew_stage_metrics["repair"]["llm_calls"] == 2

        # Both RobotTasks counters merged: main crew + repair mini-crew.
        assert m.guardrail_attempts == {"assembly_output": 1, "repair_output": 3}

    def test_stage_metrics_omit_repair_when_none_ran(self):
        captured = {}
        with patch("src.backend.services.workflow_service.run_crew",
                   return_value=_make_run_crew_result()), \
             patch("src.backend.services.workflow_service.validate_and_repair",
                   side_effect=_passthrough_gate), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s, \
             patch("src.backend.services.workflow_service.get_workflow_metrics_collector") as mock_coll, \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
            mock_s.return_value.read_browser_metrics.return_value = {}
            mock_coll.return_value.record_workflow.side_effect = (
                lambda metrics, **kw: captured.__setitem__("m", metrics))

            from src.backend.services.workflow_service import run_agentic_workflow
            list(run_agentic_workflow("q", "gemini", "gemini-2.5-flash"))

        assert set(captured["m"].crew_stage_metrics) == {"planner", "assembler"}

    def test_repair_stage_survives_a_usage_collection_failure(self):
        """A repair that spent wall time must appear even with no usage figures.

        dryrun_service increments dryrun_repairs BEFORE invoking the repair
        crew and bills repair_duration_s in a `finally`, so a repair that
        raised, or one whose usage extraction failed, still consumed real
        time. _repair_usage_dict() swallows its own errors and returns {} —
        cost tracking must never break the gate — so keying the stage off
        repair_usage drops the entire stage on that path. The seconds then
        vanish from the per-stage panel while remaining inside
        workflow_duration_s, which is exactly the kind of quiet mismatch the
        stage breakdown exists to prevent.

        Zero-filling keeps the key set identical to planner and assembler, so
        `GROUP BY stage` on the Grafana panel still needs no special case.
        """
        gate_out = {
            "code": VALID_ROBOT_CODE, "dryrun_status": "passed",
            "dryrun_attempts": 2, "dryrun_repairs": 1,
            "repair_duration_s": 12.5,
            "repair_usage": {},  # usage collection failed; the repair still ran
        }
        captured = {}
        with patch("src.backend.services.workflow_service.run_crew",
                   return_value=_make_run_crew_result()), \
             patch("src.backend.services.workflow_service.validate_and_repair",
                   side_effect=lambda wid, code, *a, **k: gate_out), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s, \
             patch("src.backend.services.workflow_service.get_workflow_metrics_collector") as mock_coll, \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
            mock_s.return_value.read_browser_metrics.return_value = {}
            mock_coll.return_value.record_workflow.side_effect = (
                lambda metrics, **kw: captured.__setitem__("m", metrics))

            from src.backend.services.workflow_service import run_agentic_workflow
            list(run_agentic_workflow("q", "gemini", "gemini-2.5-flash"))

        stages = captured["m"].crew_stage_metrics
        assert set(stages) == {"planner", "assembler", "repair"}
        assert stages["repair"]["duration_s"] == 12.5
        # Same keys as the other two stages, zeroed rather than absent.
        assert set(stages["repair"]) == set(stages["planner"])
        assert stages["repair"]["llm_calls"] == 0
        assert stages["repair"]["cost"] == 0.0
        assert stages["repair"]["tokens"] == 0

    def test_run_crew_exception_yields_error_event(self):
        """If run_crew() raises, the generator yields an error event."""
        with patch("src.backend.services.workflow_service.run_crew",
                   side_effect=RuntimeError("LLM offline")), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage"), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):

            from src.backend.services.workflow_service import run_agentic_workflow
            events = list(run_agentic_workflow("query", "gemini", "model"))

        assert any(e.get("status") == "error" for e in events)

    @pytest.mark.parametrize("exc", [RuntimeError("LLM offline"), ValueError("bad json")])
    def test_error_event_carries_workflow_id(self, exc):
        """Error events carry workflow_id so the bench can detach failed runs —
        their pre-failure LLM calls are already recorded in llm_traces."""
        with patch("src.backend.services.workflow_service.run_crew",
                   side_effect=exc), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage"), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):

            from src.backend.services.workflow_service import run_agentic_workflow
            events = list(run_agentic_workflow("query", "gemini", "model"))

        error = next(e for e in events if e.get("status") == "error")
        uuid.UUID(error["workflow_id"])  # present and a real UUID

    def test_gemini_missing_api_key_yields_early_error(self):
        """When GEMINI_API_KEY is absent, an error event is yielded before run_crew()."""
        with patch("src.backend.services.workflow_service.run_crew") as mock_run_crew, \
             patch.dict(os.environ, {}, clear=True):
            # Ensure the key is absent
            os.environ.pop("GEMINI_API_KEY", None)

            from src.backend.services.workflow_service import run_agentic_workflow
            events = list(run_agentic_workflow("query", "gemini", "model"))

        mock_run_crew.assert_not_called()
        assert any(e.get("status") == "error" for e in events)

    def test_openrouter_missing_api_key_yields_early_error(self):
        """A gemini key does not stand in for the OpenRouter one."""
        with patch("src.backend.services.workflow_service.run_crew") as mock_run_crew, \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}, clear=True):
            from src.backend.services.workflow_service import run_agentic_workflow
            events = list(run_agentic_workflow("query", "openrouter", "qwen/qwen3.8-flash"))

        mock_run_crew.assert_not_called()
        error = next(e for e in events if e.get("status") == "error")
        assert error["message"] == "OPENROUTER_API_KEY not found."

    def test_hint_metadata_stored_in_cache_during_generation(self):
        """When run_crew returns hint_metadata, it is placed in _hint_metadata_cache.

        run_agentic_workflow (generate-only path) stores hint_metadata but does NOT
        consume it — that happens later in stream_execute_only via _process_learning_record.
        The cache entry must exist under the workflow_id emitted in the complete event,
        and its data (minus the internal _stored_at timestamp) must match hint_data.
        """
        import src.backend.services.workflow_service as ws
        # Full production schema: count (injected), available (candidates before cap), sources.
        # _process_learning_record reads both count and available; omitting available causes it to
        # silently fall back to count, masking a regression in the generation contract.
        hint_data = {"planner": {"count": 3, "available": 7, "sources": ["structural"]}}

        # Build a run_crew mock that returns non-empty hint_metadata
        crew_result = _make_run_crew_result()
        # Override just hint_metadata; _replace keeps the other members intact
        # so this test does not break when run_crew's arity changes.
        crew_result_with_hints = crew_result._replace(hint_metadata=hint_data)

        with patch("src.backend.services.workflow_service.run_crew",
                   return_value=crew_result_with_hints), \
             patch("src.backend.services.workflow_service.validate_and_repair",
                   side_effect=_passthrough_gate), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s, \
             patch("src.backend.services.workflow_service.get_workflow_metrics_collector"), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):

            mock_s.return_value.read_browser_metrics.return_value = {}

            from src.backend.services.workflow_service import run_agentic_workflow
            events = list(run_agentic_workflow("query", "gemini", "model"))

        complete_event = next((e for e in events if e.get("status") == "complete"), None)
        assert complete_event is not None, "Expected a complete event"

        workflow_id = complete_event.get("workflow_id")
        assert workflow_id is not None, "complete event must carry workflow_id"

        # The cache entry must exist and contain the hint_data written during generation.
        # _stored_at is an internal timestamp added by _store_hint_metadata — strip it.
        cached = ws._hint_metadata_cache.get(workflow_id)
        assert cached is not None, (
            f"_hint_metadata_cache has no entry for workflow_id={workflow_id!r}; "
            "hint metadata was not stored"
        )
        cached_data = {k: v for k, v in cached.items() if k != "_stored_at"}
        assert cached_data == hint_data

        # Clean up so the module-level cache does not leak between tests
        ws._hint_metadata_cache.pop(workflow_id, None)

    def test_metrics_collection_failure_does_not_abort_workflow(self):
        """If the usage read fails, the workflow still completes.

        This used to raise from crew.calculate_usage_metrics(), which the
        metrics block stopped calling — it reads shared_llm.get_workflow_usage()
        instead, one wrapper per workflow being exact whatever the crew shape.
        Nothing raised, so the test passed while exercising none of the failure
        path it is named for. Raise from the method actually on the path.
        """
        result = _make_run_crew_result()
        result.shared_llm.get_workflow_usage.side_effect = Exception("metrics error")

        events = _run_workflow(crew_result=result)
        # Should still complete — metrics failures are non-fatal
        assert any(e.get("status") == "complete" for e in events)
        # Pins the test to a live path: if the metrics block stops calling this
        # too, the assertion above would pass again without anything raising.
        assert result.shared_llm.get_workflow_usage.called


def _capture_workflow_metrics(browser_metrics, model_name="gemini-2.5-flash"):
    captured = {}

    def _capture(metrics, **kwargs):
        captured["m"] = metrics

    with patch("src.backend.services.workflow_service.run_crew",
               return_value=_make_run_crew_result()), \
         patch("src.backend.services.workflow_service.validate_and_repair",
               side_effect=_passthrough_gate), \
         patch("src.backend.services.workflow_service.get_temp_metrics_storage") as mock_s, \
         patch("src.backend.services.workflow_service.get_workflow_metrics_collector") as mock_coll, \
         patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
        mock_s.return_value.read_browser_metrics.return_value = browser_metrics
        mock_coll.return_value.record_workflow.side_effect = _capture

        from src.backend.services.workflow_service import run_agentic_workflow
        list(run_agentic_workflow("q", "gemini", model_name))

    return captured["m"]


class TestTotalLlmCallsUsesActualCalls:
    """total_llm_calls must count real API calls, not history items.

    browser_use_llm_calls is len(agent_result.history) — a step count.
    agent_diagnostics['llm_calls_actual'] is the measured API-call count
    (len(calls) in the bs agent). The two agree on every captured run today,
    so this changes no value; it makes the field mean what its name says, and
    it holds if anything ever adds a history item that costs no call.
    browser_use_llm_calls keeps the step-count meaning its CSV series uses.
    """

    BASE_BROWSER = {
        'llm_calls': 2,
        'actual_cost': 0.01,
        'elements_processed': 2,
        'successful_elements': 2,
    }

    def _capture_metrics(self, browser_metrics):
        return _capture_workflow_metrics(browser_metrics)

    def _crewai_calls(self):
        from src.backend.core.workflow_metrics import calculate_crewai_cost
        return calculate_crewai_cost(
            {'total_tokens': 200, 'prompt_tokens': 160, 'completion_tokens': 40,
             'successful_requests': 8},
            model_name="gemini-2.5-flash",
        )['llm_calls']

    def test_uses_llm_calls_actual_when_positive(self):
        """The red-to-green case: 2 history items, 1 real API call."""
        m = self._capture_metrics(
            {**self.BASE_BROWSER, 'agent_diagnostics': {'llm_calls_actual': 1}})
        assert m.total_llm_calls == self._crewai_calls() + 1

    def test_browser_use_llm_calls_stays_the_step_count(self):
        """The CSV series must not move — only the total is corrected."""
        m = self._capture_metrics(
            {**self.BASE_BROWSER, 'agent_diagnostics': {'llm_calls_actual': 1}})
        assert m.browser_use_llm_calls == 2

    def test_avg_llm_calls_per_element_stays_on_the_step_count(self):
        m = self._capture_metrics(
            {**self.BASE_BROWSER, 'agent_diagnostics': {'llm_calls_actual': 1}})
        assert m.avg_llm_calls_per_element == 2 / 2

    def test_falls_back_to_step_count_when_diagnostics_absent(self):
        m = self._capture_metrics(dict(self.BASE_BROWSER))
        assert m.total_llm_calls == self._crewai_calls() + 2

    def test_falls_back_to_step_count_when_actual_is_zero(self):
        """Zero means the diagnostic never populated, not 'no calls happened'."""
        m = self._capture_metrics(
            {**self.BASE_BROWSER, 'agent_diagnostics': {'llm_calls_actual': 0}})
        assert m.total_llm_calls == self._crewai_calls() + 2

    def test_falls_back_to_step_count_when_actual_is_not_an_int(self):
        """jsonb round-trips are untyped — a string or None must not poison the total."""
        for bad in ("3", None, 1.5, True):
            m = self._capture_metrics(
                {**self.BASE_BROWSER, 'agent_diagnostics': {'llm_calls_actual': bad}})
            assert m.total_llm_calls == self._crewai_calls() + 2, f"bad value {bad!r}"


# bench run fff8e5a3-e8c7-48b7-9923-11094bbe1a3f: real tokens, browser-service cost 0.0
RUN = {'tokens': 23289, 'input_tokens': 22655, 'output_tokens': 634, 'cached_tokens': 0,
       'actual_cost': 0.0, 'llm_calls': 2, 'elements_processed': 2}


def _browser_use_cost(*args):
    from src.backend.services.workflow_service import _browser_use_cost as helper
    return helper(*args)


def helper_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and r.getMessage().startswith("browser-use ")]


@pytest.fixture
def pinned_prices():
    """The repo's pinned 3.8 / 3.5 entries laid over litellm's table, so exact arithmetic never reads the
    loaded table (litellm's shipped list: a litellm upgrade must not turn CI red)."""
    from src.backend.crew_ai.model_map_fallback import PINNED_FILE
    entries = json.loads(PINNED_FILE.read_text(encoding="utf-8"))["entries"]
    litellm.utils._invalidate_model_cost_lowercase_map()
    with patch.dict(litellm.model_cost, entries):
        litellm.utils._invalidate_model_cost_lowercase_map()
        yield
    litellm.utils._invalidate_model_cost_lowercase_map()


class TestBrowserUseCostFallback:
    """bs #32: browser-use reports $0 beside real tokens when it could not load prices.

    Exact numbers use the pinned 3.8 entry (7.5e-07 in, 3.75e-06 out, 7.5e-08 cached) via `pinned_prices`.
    A model the table lacks cannot be built from gemini names any more (litellm answers those itself),
    so the unpriceable case uses a made-up non-gemini name.
    """

    @pytest.mark.parametrize("provider, routed", [("vertex", "vertex_ai/gemini-3.8-flash"),
                                                  ("gemini", "gemini/gemini-3.8-flash")])
    def test_priced_when_tokens_and_zero_cost(self, pinned_prices, caplog, provider, routed):
        with caplog.at_level(logging.WARNING):
            cost = _browser_use_cost(RUN, provider, "gemini-3.8-flash")
        assert cost == pytest.approx(0.01936875, abs=1e-12)
        [w] = helper_warnings(caplog)
        assert routed in w and "22655" in w and "634" in w and "0.01936875" in w

    def test_cached_tokens_at_cache_read_rate(self, pinned_prices):
        run = {**RUN, 'cached_tokens': 10000}
        assert _browser_use_cost(run, "vertex", "gemini-3.8-flash") == pytest.approx(0.01261875, abs=1e-12)

    def test_unpriceable_model_stays_zero_and_warns(self, caplog):
        with caplog.at_level(logging.WARNING):
            assert _browser_use_cost(RUN, "vertex", "bs32-unmapped-test") == 0.0
        [w] = helper_warnings(caplog)
        assert "bs32-unmapped-test" in w and "isn't mapped" in w

    def test_bs_cost_kept_when_positive(self, caplog):
        with caplog.at_level(logging.WARNING):
            assert _browser_use_cost({**RUN, 'actual_cost': 0.0123}, "vertex", "gemini-3.8-flash") == 0.0123
        assert helper_warnings(caplog) == []

    def test_zero_tokens_untouched(self, caplog):
        with caplog.at_level(logging.WARNING):
            assert _browser_use_cost({**RUN, 'tokens': 0}, "vertex", "gemini-3.8-flash") == 0.0
            assert _browser_use_cost({}, "vertex", "gemini-3.8-flash") == 0.0
        assert helper_warnings(caplog) == []

    def test_tiered_model_priced_at_base_rate(self):
        tiered = {"input_cost_per_token": 1.25e-06, "input_cost_per_token_above_200k_tokens": 2.5e-06,
                  "output_cost_per_token": 1e-05, "output_cost_per_token_above_200k_tokens": 1.5e-05,
                  "litellm_provider": "vertex_ai-language-models", "mode": "chat"}
        run = {'tokens': 250000, 'input_tokens': 250000, 'output_tokens': 0, 'cached_tokens': 0,
               'actual_cost': 0.0}
        with patch.dict(litellm.model_cost, {"vertex_ai/bs32-tiered-test": tiered}):
            # control: the tiered call prices the summed tokens at the higher rate
            assert litellm.cost_per_token(model="vertex_ai/bs32-tiered-test", prompt_tokens=250000,
                                          completion_tokens=0)[0] == pytest.approx(0.625)
            assert _browser_use_cost(run, "vertex", "bs32-tiered-test") == pytest.approx(0.3125)

    def test_metrics_row_uses_priced_cost(self, pinned_prices):
        m = _capture_workflow_metrics(RUN, "gemini-3.8-flash")
        assert m.browser_use_cost == pytest.approx(0.01936875)
        assert m.crewai_cost == 0.0008
        assert m.total_cost == pytest.approx(0.0008 + 0.01936875)
        assert m.avg_cost_per_element == pytest.approx(0.01936875 / 2)

    def test_pricing_error_keeps_the_row(self, caplog):
        with caplog.at_level(logging.WARNING), \
             patch("litellm.get_model_info", side_effect=RuntimeError("boom")):
            m = _capture_workflow_metrics(RUN, "gemini-3.8-flash")
        assert m.browser_use_cost == 0.0 and m.total_cost == pytest.approx(0.0008)
        [w] = helper_warnings(caplog)
        assert "boom" in w


class TestChangeWaitsReachTheGate:
    """F1: the marks run_crew returns become the two inserted lines, and reach the gate."""

    CODE = (
        "*** Settings ***\n"
        "Library    Browser    timeout=30s\n"
        "Library    BuiltIn\n"
        "\n"
        "*** Variables ***\n"
        "${url}    https://example.com\n"
        "${btn_locator}    id=go\n"
        "${total_locator}    css=#total\n"
        "\n"
        "*** Test Cases ***\n"
        "Generated Test\n"
        "    New Browser    chromium    headless=True\n"
        "    New Page    ${url}\n"
        "    Click    ${btn_locator}\n"
        "    ${total}=    Get Text    ${total_locator}\n"
        "    Log    ${total}\n"
        "    Close Browser\n"
    )
    WAITS = ({"read_locator": "css=#total", "action_locator": "id=go"},)
    BEFORE = ("    ${total_locator_before}=    Run Keyword And Ignore Error    "
              "Get Text    ${total_locator}\n")
    WAIT = ("    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms"
            "    Get Text    ${total_locator}    !=    ${total_locator_before}[1]\n")

    def _run(self, crew_result):
        seen = {}

        def gate(workflow_id, code, *a, **k):
            seen["code"] = code
            seen["kwargs"] = k
            return {"code": code, "dryrun_status": "passed", "repair_usage": {}}

        events = _run_workflow(crew_result=crew_result, gate=gate)
        return seen, events

    def _normalized(self, crew_result):
        from src.backend.services.dryrun_service import extract_and_normalize_robot_code
        return extract_and_normalize_robot_code(crew_result.crew.tasks[-1].output)

    def test_a_result_carrying_a_wait_puts_the_pair_into_the_code_and_forwards_the_wait(self):
        crew_result = _make_run_crew_result(raw_code=self.CODE)._replace(change_waits=self.WAITS)
        bare = self._normalized(crew_result)
        seen, events = self._run(crew_result)

        assert seen["code"] != bare  # control: the pair is placed in this file
        assert seen["code"].count(self.BEFORE) == 1
        assert seen["code"].count(self.WAIT) == 1
        assert seen["code"].replace(self.BEFORE, "").replace(self.WAIT, "") == bare
        assert seen["kwargs"]["change_waits"] == self.WAITS
        complete = next(e for e in events if e.get("status") == "complete")
        assert complete["robot_code"] == seen["code"]

    def test_an_eight_member_result_still_works_and_changes_nothing(self):
        crew_result = tuple(_make_run_crew_result(raw_code=self.CODE))[:8]
        assert len(crew_result) == 8
        seen, events = self._run(crew_result)

        assert seen["code"] == self._normalized(_make_run_crew_result(raw_code=self.CODE))
        assert seen["kwargs"]["change_waits"] == ()
        assert "error" not in _event_statuses(events)

    def test_a_result_built_without_the_field_reads_as_no_waits(self):
        crew_result = _make_run_crew_result(raw_code=self.CODE)
        assert crew_result.change_waits == ()
        seen, _events = self._run(crew_result)

        assert seen["code"] == self._normalized(crew_result)
        assert self.BEFORE not in seen["code"]
        assert seen["kwargs"]["change_waits"] == ()


class TestThePlanReachesTheGate:
    """The plan check runs in the gate of a generation; an eight-member result has no plan to check."""

    STEPS = ({"keyword": "Click", "step_description": "Buy", "locator": "id=buy", "found": True},)

    def test_the_steps_go_to_the_gate(self):
        seen = []

        def gate(workflow_id, code, *a, **k):
            seen.append(k["plan_steps"])
            return {"code": code, "dryrun_status": "passed", "repair_usage": {}}

        result = _make_run_crew_result()
        _run_workflow(crew_result=result._replace(plan_steps=self.STEPS), gate=gate)
        events = _run_workflow(crew_result=tuple(result)[:8], gate=gate)
        assert seen == [self.STEPS, ()]
        assert "error" not in _event_statuses(events)

    def test_the_steps_go_to_the_cleanup_of_the_first_test_too(self):
        seen = []

        def gate(workflow_id, code, *a, **k):
            seen.append(code)
            return {"code": code, "dryrun_status": "passed", "repair_usage": {}}

        code = TestSecretFieldsReachTheGate.CODE.replace("Fill Text", "Fill Secret").replace("${password}\n", "$pw\n")
        plan = ({"keyword": "Fill Text", "step_description": "Type it", "value": "letmein", "locator": "id=password", "found": True},)
        _run_workflow(crew_result=_make_run_crew_result(raw_code=code)._replace(plan_steps=plan), gate=gate)
        assert "    Fill Text    id=password    letmein\n" in seen[0]


class TestOptionCellsReachTheGateAndAreChecked:
    """Task 6: the recorded option locators are checked in the assembled code (WARNING only) and
    forwarded to the gate; the code is never changed by the check."""

    CELL = 'role=option[name="Germany"]'
    CODE = (
        "*** Settings ***\nLibrary    Browser    timeout=30s\n\n"
        "*** Variables ***\n${url}    https://example.com\n\n"
        "*** Test Cases ***\nGenerated Test\n"
        "    New Browser    chromium    headless=True\n"
        "    New Page    ${url}\n"
        "    Close Browser\n"
    )
    MSG = "recorded dropdown option locator missing from the assembled test: " + CELL

    def _run(self, crew_result):
        seen = {}

        def gate(workflow_id, code, *a, **k):
            seen["code"] = code
            seen["kwargs"] = k
            return {"code": code, "dryrun_status": "passed", "repair_usage": {}}

        events = _run_workflow(crew_result=crew_result, gate=gate)
        return seen, events

    def test_a_lost_cell_logs_one_warning_and_the_code_is_unchanged(self, caplog):
        base = _make_run_crew_result(raw_code=self.CODE)
        with caplog.at_level("WARNING"):
            seen, events = self._run(base._replace(option_cells=(self.CELL,)))
        assert [r.getMessage() for r in caplog.records].count(self.MSG) == 1
        assert seen["kwargs"]["option_cells"] == (self.CELL,)
        # control: the same run without cells logs nothing and delivers the same code
        caplog.clear()
        with caplog.at_level("WARNING"):
            plain, _ = self._run(base)
        assert seen["code"] == plain["code"]
        assert self.MSG not in [r.getMessage() for r in caplog.records]
        assert "error" not in _event_statuses(events)

    def test_a_cell_present_in_the_code_logs_nothing(self, caplog):
        code = self.CODE.replace("${url}    https://example.com",
                                 "${url}    https://example.com\n${opt}    " + self.CELL)
        with caplog.at_level("WARNING"):
            self._run(_make_run_crew_result(raw_code=code)._replace(option_cells=(self.CELL,)))
        assert self.MSG not in [r.getMessage() for r in caplog.records]

    def test_an_eight_member_result_has_no_cells(self):
        seen, events = self._run(tuple(_make_run_crew_result(raw_code=self.CODE))[:8])
        assert seen["kwargs"]["option_cells"] == ()
        assert "error" not in _event_statuses(events)


class TestSecretFieldsReachTheGate:
    """#166: the fields run_crew returns type the secret, reach the gate, and a secret of the request
    that the final test does not type is logged by name."""

    CODE = (
        "*** Settings ***\nLibrary    Browser    timeout=30s\n\n"
        "*** Variables ***\n${password}    guess\n\n"
        "*** Test Cases ***\nLogin\n"
        "    New Page    https://example.com\n"
        "    Fill Text    id=password    ${password}\n"
        "    Close Browser\n"
    )
    FIELDS = (("id=password", "PW"),)
    QUERY = "type {{PW}} in the password field on example.com"
    LINE = "    Fill Secret    id=password    %NLRF_SECRET_PW\n"

    def _run(self, crew_result, query=QUERY):
        seen = {}

        def gate(workflow_id, code, *a, **k):
            seen["code"] = code
            seen["kwargs"] = k
            return {"code": code, "dryrun_status": "passed", "repair_usage": {}}

        events = _run_workflow(query=query, crew_result=crew_result, gate=gate)
        return seen, events

    @staticmethod
    def _signals(caplog):
        return [r.getMessage() for r in caplog.records if "signal: secret-not-typed" in r.getMessage()]

    def test_the_fields_type_the_secret_and_reach_the_gate(self, caplog):
        crew_result = _make_run_crew_result(raw_code=self.CODE)._replace(secret_fields=self.FIELDS)
        with caplog.at_level(logging.WARNING):
            seen, events = self._run(crew_result)
        assert self.LINE in seen["code"]
        assert "guess" not in seen["code"]
        assert seen["kwargs"]["secret_fields"] == self.FIELDS
        assert self._signals(caplog) == []
        complete = next(e for e in events if e.get("status") == "complete")
        assert complete["robot_code"] == seen["code"]

    def test_a_secret_the_final_test_does_not_type_is_logged_by_name_only(self, caplog):
        with caplog.at_level(logging.WARNING):
            seen, events = self._run(_make_run_crew_result(raw_code=self.CODE))
        assert "guess" in seen["code"]  # control: no field, nothing linked
        signals = self._signals(caplog)
        assert len(signals) == 1
        assert "PW" in signals[0]
        assert "guess" not in signals[0]
        assert "error" not in _event_statuses(events)

    def test_a_failing_check_never_costs_the_generation(self, caplog):
        with patch("src.backend.services.workflow_service.typed_secret_names", side_effect=RuntimeError("boom")), \
             caplog.at_level(logging.WARNING):
            seen, events = self._run(_make_run_crew_result(raw_code=self.CODE))
        assert "secret-not-typed check failed (non-blocking)" in caplog.text
        assert self._signals(caplog) == []
        complete = next(e for e in events if e.get("status") == "complete")
        assert complete["robot_code"] == seen["code"]

    def test_a_request_without_a_secret_logs_nothing(self, caplog):
        with caplog.at_level(logging.WARNING):
            self._run(_make_run_crew_result(raw_code=self.CODE), query="log in on example.com")
        assert self._signals(caplog) == []

    def test_an_eight_member_result_reads_as_no_fields(self):
        seen, _events = self._run(tuple(_make_run_crew_result(raw_code=self.CODE))[:8])
        assert seen["kwargs"]["secret_fields"] == ()


class TestProviderDidNotAnswerReachesTheStream:
    def test_final_timeout_becomes_a_plain_sentence(self):
        import litellm

        from src.backend.crew_ai.provider_retry import RetryReport, attach_report

        exc = litellm.Timeout(message="litellm.Timeout: Connection timed out after None seconds.",
                              model="gemini-3.5-flash", llm_provider="vertex_ai")
        attach_report(exc, RetryReport("vertex_ai/gemini-3.5-flash", 3, 3, 0,
                                       (60.0, 120.0, 240.0), 420.4, "Timeout"))
        with patch("src.backend.services.workflow_service.run_crew", side_effect=exc), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage"), \
             patch("src.backend.services.workflow_service.get_workflow_metrics_collector"), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            from src.backend.services.workflow_service import run_agentic_workflow
            events = list(run_agentic_workflow("login to github.com", "gemini", "gemini-2.5-flash"))
        error = next(e for e in events if e.get("status") == "error")
        assert error["message"].startswith("The model provider did not answer.")
        assert "workflow_id" in error


class TestRateLimitSentenceFollowsTheRunsProvider:
    """W5.1 Task 2b: the 429 sentence comes from run_agentic_workflow's model_provider,
    not from exc.llm_provider (LiteLLM labels Google AI Studio errors "vertex_ai" too)
    and not from settings (a caller may pass another provider for one run)."""

    def _error_message(self, provider, tmp_path):
        import litellm

        from src.backend.services import workflow_service

        exc = litellm.RateLimitError(message="VertexAIException - 429 Resource exhausted, quota exceeded",
                                     llm_provider="vertex_ai", model="gemini-3.5-flash")
        credentials = tmp_path / "credentials.json"
        credentials.write_text("{}", encoding="utf-8")
        with patch("src.backend.services.workflow_service.run_crew", side_effect=exc), \
             patch("src.backend.services.workflow_service.get_temp_metrics_storage"), \
             patch("src.backend.services.workflow_service.get_workflow_metrics_collector"), \
             patch.object(workflow_service.settings, "VERTEXAI_PROJECT", "p"), \
             patch.object(workflow_service.settings, "VERTEXAI_LOCATION", "global"), \
             patch.dict(os.environ, {"GEMINI_API_KEY": "test-key",
                                     "VERTEXAI_CREDENTIALS": str(credentials)}):
            events = list(workflow_service.run_agentic_workflow(
                "login to github.com", provider, "gemini-3.5-flash"))
        error = next(e for e in events if e.get("status") == "error")
        assert "workflow_id" in error
        return error["message"]

    def test_vertex_is_not_told_to_switch_to_vertex(self, tmp_path):
        msg = self._error_message("vertex", tmp_path)
        assert msg.startswith("Vertex AI is out of capacity for this model")
        assert "switch MODEL_PROVIDER" not in msg

    def test_gemini_keeps_the_free_tier_advice(self, tmp_path):
        msg = self._error_message("gemini", tmp_path)
        assert "switch MODEL_PROVIDER to vertex" in msg

    def test_local_gets_no_provider_advice(self, tmp_path):
        msg = self._error_message("local", tmp_path)
        assert msg == ("The model provider rate-limited this request (quota exceeded). "
                       "Wait a moment and try again.")
