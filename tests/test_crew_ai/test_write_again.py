"""
The assembler's second writing of a test no repair could mend, through the real wiring.

Offline, at the workflow level: a REAL run_agentic_workflow -> run_crew -> gate -> repair crews -> the same assembler
call once more, on vertex_ai/gemini-3.8-flash. Faked: litellm.completion (answered in order), sleeps, identify_elements,
the runner's dryrun and the metrics storage.

Referenced by: nothing (test module).
Depends on: src/backend/crew_ai/crew.py, src/backend/crew_ai/callbacks.py, src/backend/services/dryrun_service.py,
src/backend/services/workflow_service.py.
"""

import json
import os
from queue import Queue
from unittest.mock import patch

import pytest

from src.backend.core.config import settings
from tests.test_crew_ai.test_llm_salvage_routing import (
    _no_crewai_telemetry, _no_instructor, _no_waits, _spy, _timeout,
)

PLAN = {"mock_response": json.dumps({"steps": [
    {"step_description": "open", "keyword": "New Browser", "value": "chromium"}]})}
FAIL = {"passed": False, "errors": "No keyword with name 'Lgo' found.", "exit_code": 1}
PASS = {"passed": True, "errors": "", "exit_code": 0}
OURS = {"passed": False, "errors": "Setting variable 'html > body' failed", "exit_code": 0}  # only our own rule objects


def _code(word):
    return {"mock_response": json.dumps({"code": f"*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    Log    {word}"})}


def _drive(answers, dryruns, tmp_path, learned=None):
    """Run one workflow with a progress queue. Returns (every event in order, the recorded metrics row, the requests sent)."""
    import src.backend.crew_ai.crew as crew_mod
    import src.backend.services.dryrun_service as ds
    import src.backend.services.workflow_service as ws

    creds = tmp_path / "creds.json"
    creds.write_text("{}")
    real_agents = crew_mod.RobotAgents

    def with_learned_text(*args, **kwargs):
        return real_agents(*args, **{**kwargs, "assembler_context": learned or kwargs["assembler_context"]})

    spy, seen = _spy(answers)
    queue = Queue()
    with _no_crewai_telemetry(), _no_instructor(), _no_waits(), \
         patch.object(settings, "OPTIMIZATION_ENABLED", False), \
         patch.object(settings, "DRYRUN_ENABLED", True), \
         patch.object(settings, "MAX_DRYRUN_FIXES", 2), \
         patch.object(settings, "VERTEXAI_PROJECT", "p"), \
         patch.object(settings, "VERTEXAI_LOCATION", "global"), \
         patch.object(settings, "LLM_REQUEST_TIMEOUT_S", 60), \
         patch.dict(os.environ, {"VERTEXAI_CREDENTIALS": str(creds), "VERTEXAI_PROJECT": "p",
                                 "VERTEXAI_LOCATION": "global"}), \
         patch("litellm.completion", side_effect=spy), \
         patch.object(crew_mod, "RobotAgents", side_effect=with_learned_text), \
         patch.object(crew_mod, "identify_elements", return_value={
             "steps": [{"keyword": "New Browser", "value": "chromium"}], "summary": {}}) as identify, \
         patch.object(ds, "runner_exec_client") as runner, \
         patch.object(ws, "get_temp_metrics_storage") as storage, \
         patch.object(ws, "get_workflow_metrics_collector") as collector, \
         patch.object(ws, "get_run_registry"):
        storage.return_value.read_browser_metrics.return_value = {}
        runner.dryrun.side_effect = dryruns
        for event in ws.run_agentic_workflow("open example.com", "vertex", "gemini-3.8-flash", progress_queue=queue):
            queue.put(event)
    assert identify.call_count == 1
    assert runner.dryrun.call_count == len(dryruns)
    (recorded,) = collector.return_value.record_workflow.call_args_list
    return [queue.get_nowait() for _ in range(queue.qsize())], recorded.args[0], seen


def _assert_the_stages_sum_to_the_row(row):
    stages = row.crew_stage_metrics
    assert set(stages) == {"planner", "assembler", "repair"}
    assert sum(s["llm_calls"] for s in stages.values()) == row.crewai_llm_calls
    assert sum(s["tokens"] for s in stages.values()) == row.crewai_tokens > 0


def _assert_the_bar_never_goes_back(events):
    bar = [e["progress"] for e in events if "progress" in e]
    assert bar == sorted(bar)
    return bar


@pytest.mark.parametrize("learned", [None, "LEARNED CONTEXT OF THIS RUN"], ids=["learning off", "learning on"])
def test_the_second_writing_is_the_first_call_again_and_is_delivered(tmp_path, learned):
    events, row, seen = _drive([PLAN, _code("one"), _code("two"), _code("three"), _code("four")],
                               [FAIL, FAIL, FAIL, PASS], tmp_path, learned=learned)
    assert events[-1]["status"] == "complete" and "Log    four" in events[-1]["robot_code"]
    assert "dryrun_status" not in events[-1]
    assert len(seen) == 5
    assert seen[4]["messages"] == seen[1]["messages"]  # nothing of the first answer, the repairs or the errors in it
    assert seen[4]["response_format"] == seen[1]["response_format"]
    assert (learned or "Library") in json.dumps(seen[4]["messages"])
    assert row.dryrun_status == "passed" and (row.dryrun_attempts, row.dryrun_repairs) == (4, 2)
    assert row.crew_stage_metrics["assembler"]["llm_calls"] == 2
    _assert_the_stages_sum_to_the_row(row)
    assert row.guardrail_attempts == {"assembly_output": 2, "repair_output": 2}
    assert _assert_the_bar_never_goes_back(events)[-1] == 100


def test_a_test_that_stays_broken_is_withheld_and_its_cost_is_kept(tmp_path):
    events, row, seen = _drive([PLAN, _code("one"), _code("two"), _code("three"), _code("four")], [FAIL] * 4, tmp_path)
    assert (events[-1]["status"], events[-1]["message"]) == ("error", "We could not finish this test. Please try again.")
    assert not any("robot_code" in e or e["status"] == "complete" for e in events)
    assert "Lgo" not in json.dumps(events)
    assert (row.dryrun_status, len(seen)) == ("failed", 5)
    _assert_the_stages_sum_to_the_row(row)
    assert _assert_the_bar_never_goes_back(events)[-1] == 92


def test_a_test_only_our_own_rule_refuses_is_handed_over_as_any_other(tmp_path):
    events, row, seen = _drive([PLAN, _code("one"), _code("two"), _code("three"), _code("four")], [OURS] * 4, tmp_path)
    assert events[-1]["status"] == "complete" and "Log    four" in events[-1]["robot_code"]
    assert "dryrun_status" not in events[-1] and "html > body" not in json.dumps(events)
    assert (row.dryrun_status, row.dryrun_repairs, len(seen)) == ("passed", 2, 5)


def test_a_second_writing_the_provider_never_answers_says_so(tmp_path):
    events, row, seen = _drive([PLAN, _code("one"), _code("one")] + [_timeout] * 3, [FAIL], tmp_path)
    assert events[-1]["status"] == "error" and events[-1]["message"].startswith("The model provider did not answer.")
    assert (row.dryrun_status, len(seen)) == ("failed", 6)


NO_CODE = {"mock_response": "I could not write the test."}


def test_a_second_writing_without_a_test_is_withheld_and_still_billed(tmp_path):
    """crewai raises after the guardrail's retry, before any task callback: its tokens must not fall out of the stages.
    The retry costs one call and crewai's own tries to convert the answer up to three more."""
    events, row, seen = _drive([PLAN, _code("one"), _code("one")] + [NO_CODE] * 5, [FAIL], tmp_path)
    assert (events[-1]["status"], events[-1]["message"]) == ("error", "We could not finish this test. Please try again.")
    assert row.crewai_llm_calls == len(seen) == 8
    _assert_the_stages_sum_to_the_row(row)


def test_a_guardrail_retry_of_the_first_writing_costs_the_second_none_of_its_own(tmp_path):
    events, row, seen = _drive([PLAN, NO_CODE, _code("one"), _code("one"), NO_CODE, _code("two")], [FAIL, PASS], tmp_path)
    assert events[-1]["status"] == "complete" and "Log    two" in events[-1]["robot_code"]
    assert len(seen) == 6
    _assert_the_stages_sum_to_the_row(row)
