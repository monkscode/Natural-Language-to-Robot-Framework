"""
Unit tests for the dryrun repair mini-crew (dryrun_service.repair_robot_code).

The repair step builds a FRESH single-agent Assembler crew (NOT the main crew, NOT
in-crew delegation) and reads the corrected code directly from crew.tasks[0].output.

Covered (§5 / §8.5):
  - single assembler agent with allow_delegation=False (no delegation tools — a lone
    sequential-crew agent never gets them; this is defensive hygiene)
  - reads crew.tasks[0].output directly (no delegation round-trip)
  - repair-crew hygiene: output_log_file=None, NO step/task callbacks, not registered
  - the fix_task description carries the dryrun error text (conservative repair input)
  - returns (task_output, usage_dict) where usage_dict has the calculate_crewai_cost shape
"""

import types
from unittest.mock import patch, MagicMock

from crewai import LLM as _CrewAILLM

import src.backend.services.dryrun_service as ds


def _fake_library_context():
    """Minimal stand-in for a LibraryContext — only the attributes RobotTasks
    and RobotAgents read during construction."""
    return types.SimpleNamespace(
        library_name="Browser",
        planning_context="PLANNING CONTEXT",
        code_assembly_context="CODE ASSEMBLY CONTEXT",
        planning_rules="PLANNING RULES",
        browser_init_params={"browser": "chromium", "headless": "True"},
        requires_viewport_config=False,
    )


def _mock_crew_cls():
    """A patched crewai.Crew whose instance exposes tasks[0].output + usage."""
    mock_cls = MagicMock()
    crew = mock_cls.return_value
    task = MagicMock()
    task.output = MagicMock(name="repaired_task_output")
    crew.tasks = [task]
    usage = MagicMock(total_tokens=120, prompt_tokens=90,
                      completion_tokens=30, successful_requests=2,
                      total_cost=0.003)
    crew.calculate_usage_metrics.return_value = usage
    return mock_cls, crew, task


def _run_repair(errors="No keyword with name 'Cilck' found. Did you mean: Browser.Click",
                library_context=None, **kwargs):
    mock_cls, crew, task = _mock_crew_cls()
    # _monitor and _token_usage are CleanedLLMWrapper/BaseLLM instance
    # attributes (invisible to spec=); RobotAgents shares both between the
    # planner and assembler LLMs (Task 22), so the mocked llm must carry them.
    mock_llm = MagicMock(name="llm", spec=_CrewAILLM)
    mock_llm._monitor = MagicMock(name="monitor")
    mock_llm._token_usage = {}
    # set_workflow_id is CleanedLLMWrapper's, not crewai LLM's, so spec= hides
    # it. The repair crew labels its calls with run_id for trace attribution.
    mock_llm.set_workflow_id = MagicMock(name="set_workflow_id")
    with patch("crewai.Crew", mock_cls), \
         patch("src.backend.crew_ai.agents.get_llm", return_value=mock_llm), \
         patch("src.backend.crew_ai.library_context.get_library_context",
               return_value=library_context or _fake_library_context()):
        out, usage, guardrails = ds.repair_robot_code(
            "rid", "*** Settings ***\nLibrary    Browser\n", errors,
            "gemini", "gemini-2.5-flash", **kwargs,
        )
    return out, usage, mock_cls, crew, task, guardrails


class TestRepairCrew:
    def test_returns_task_output_and_usage(self):
        out, usage, mock_cls, crew, task, _guardrails = _run_repair()
        # Result read DIRECTLY from crew.tasks[0].output (no delegation).
        assert out is task.output
        # usage dict in calculate_crewai_cost shape (folds into crewai_* in Step 5).
        for k in ("llm_calls", "cost", "tokens", "prompt_tokens", "completion_tokens"):
            assert k in usage
        assert usage["llm_calls"] == 2
        assert usage["cost"] == 0.003  # LiteLLM-computed total_cost passthrough

    def test_single_agent_no_delegation(self):
        out, usage, mock_cls, crew, task, _guardrails = _run_repair()
        kwargs = mock_cls.call_args.kwargs
        agents = kwargs["agents"]
        assert len(agents) == 1
        assert agents[0].allow_delegation is False

    def test_repair_agent_max_iter_bounded(self):
        from src.backend.core.config import settings
        out, usage, mock_cls, crew, task, _guardrails = _run_repair()
        agents = mock_cls.call_args.kwargs["agents"]
        assert agents[0].max_iter == settings.MAX_AGENT_ITERATIONS

    def test_crew_hygiene_no_callbacks_no_logfile(self):
        out, usage, mock_cls, crew, task, _guardrails = _run_repair()
        kwargs = mock_cls.call_args.kwargs
        # §8.5 — no extra crewai.log noise, no callbacks (not registered in progress_events)
        assert kwargs.get("output_log_file") is None
        assert "step_callback" not in kwargs
        assert "task_callback" not in kwargs

    def test_fix_task_carries_dryrun_errors(self):
        errors = "No keyword with name 'Cilck' found. Did you mean: Browser.Click"
        out, usage, mock_cls, crew, task, _guardrails = _run_repair(errors=errors)
        tasks = mock_cls.call_args.kwargs["tasks"]
        assert len(tasks) == 1
        # Conservative repair: the exact RF error (incl. the suggestion) is in the prompt.
        assert errors in tasks[0].description
        # And the conservative-repair guardrails are present.
        assert "verbatim" in tasks[0].description.lower()

    _MISSING = ['The test leaves out the step "Buy it". Its element has the locator id=buy.', "The test reads ${tt}."]

    def _description(self, **kwargs):
        return _run_repair(**kwargs)[2].call_args.kwargs["tasks"][0].description

    def test_what_the_plan_asked_for_comes_with_the_one_changed_rule(self):
        text = self._description(errors="", missing=self._MISSING)
        assert all(f"- {line}\n" in text for line in self._MISSING)
        assert "add exactly the missing check or value" in text
        assert "FAILED" not in text and "DRYRUN ERRORS" not in text  # it passed: nothing to fix there
        assert "3. Do NOT add, remove, or reorder test steps" in text

    def test_a_failed_dryrun_and_the_plan_share_one_repair(self):
        text = self._description(errors="bad kw", missing=self._MISSING)
        assert "FAILED `robot --dryrun`" in text and "bad kw" in text
        assert text.index("bad kw") < text.index("Buy it") < text.index("*** Settings ***")

    def test_without_a_miss_the_repair_text_is_as_before(self):
        text = self._description(errors="bad kw")
        assert text == self._description(errors="bad kw", missing=())
        assert "plan" not in text.lower() and "missing" not in text.lower()

    def test_the_rules_allow_the_two_repairs_an_error_can_need(self):
        """"No settings" and "every locator exactly" blocked a library import and a bare `#` (audit finding F9)."""
        text = self._description(errors="bad kw")
        assert "add only the `Library` line of a Robot Framework standard library the failing keyword belongs to" in text
        assert "a locator that starts with a bare `#` is read as a comment, so write it as `css=#...`" in text

    def test_repair_backstory_ends_with_the_structure_text(self):
        """The repair call keeps code_assembly_context (owner, 2026-10-16);
        the fake context has no core_rules, so the base text cannot be built."""
        out, usage, mock_cls, crew, task, _guardrails = _run_repair()
        backstory = mock_cls.call_args.kwargs["agents"][0].backstory
        assert backstory.endswith("\n\nCODE ASSEMBLY CONTEXT")

    def test_repair_backstory_with_real_context_is_structure_not_base_text(self):
        from src.backend.crew_ai.library_context import BrowserLibraryContext

        ctx = BrowserLibraryContext()
        out, usage, mock_cls, crew, task, _guardrails = _run_repair(library_context=ctx)
        backstory = mock_cls.call_args.kwargs["agents"][0].backstory
        assert backstory.endswith("\n\n" + ctx.code_assembly_context)
        assert "**BROWSER LIBRARY CORE RULES:**" not in backstory

    def test_kickoff_called_once(self):
        out, usage, mock_cls, crew, task, _guardrails = _run_repair()
        crew.kickoff.assert_called_once()
