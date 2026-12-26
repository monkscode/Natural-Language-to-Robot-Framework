"""
Blank-answer request budget (owner decision, crewai 1.15.44 upgrade).

crewai 1.15.44's agent loop retries a blank answer once itself and the task is run
up to 3 times, so with our wrapper's own retry an all-blank Crew.kickoff() sent
3 x crewai 2 x ours. Default 2 extra asks gave 18 requests; default 1 gives 12.
The salvage path calls the wrapper directly (no crew) and gets 1 + 1 = 2.

Counts litellm.completion calls through the real get_llm wrapper and a real
Crew.kickoff(); the mock returns a real ModelResponse with content "" (a falsy
mock object would not be a mock, see memory "Falsy mock = real Vertex call").
"""

import os
from unittest.mock import MagicMock, patch

import litellm
import pytest
from crewai import Agent, Crew, Task

from src.backend.core.config import Settings
from src.backend.core.provider_errors import friendly_setup_error
from src.backend.crew_ai.tasks import RobotTasks


def _default() -> int:
    return Settings.model_fields["LLM_EMPTY_RESPONSE_MAX_RETRIES"].default


def _settings():
    s = MagicMock()
    s.LLM_REQUEST_TIMEOUT_S = 60
    s.LLM_EMPTY_RESPONSE_MAX_RETRIES = _default()
    return patch("src.backend.core.config.settings", s)


def _blank(*args, **kwargs):
    return litellm.ModelResponse(
        choices=[litellm.Choices(message=litellm.Message(role="assistant", content=""),
                                 finish_reason="stop")],
        usage=litellm.Usage(prompt_tokens=1, completion_tokens=0, total_tokens=1),
    )


def _llm():
    from src.backend.crew_ai.cleaned_llm_wrapper import get_llm
    with patch.dict(os.environ, {"VERTEXAI_PROJECT": "p", "VERTEXAI_LOCATION": "global"}):
        return get_llm("vertex", "gemini-3.5-flash")


def test_default_is_one_extra_ask():
    assert _default() == 1


def test_direct_call_with_always_blank_sends_two_requests():
    """The salvage path: no crewai executor around it, so only our retry applies."""
    llm = _llm()
    with _settings(), patch("time.sleep"), \
         patch("litellm.completion", side_effect=_blank) as completion:
        assert llm.call([{"role": "user", "content": "hi"}]) == ""
    assert completion.call_count == 2


def test_all_blank_crew_kickoff_sends_twelve_requests_and_fails_loudly():
    llm = _llm()
    agent = Agent(role="Planner", goal="Plan steps.", backstory="You plan steps.",
                  llm=llm, verbose=False, allow_delegation=False)
    task = Task(description="Plan the steps.", expected_output="A step list.", agent=agent)
    crew = Crew(agents=[agent], tasks=[task], verbose=False)
    with _settings(), patch("time.sleep"), \
         patch("litellm.completion", side_effect=_blank) as completion:
        with pytest.raises(Exception) as raised:
            crew.kickoff()
    assert type(raised.value).__name__ == "EmptyLLMResponseError"
    assert completion.call_count == 12


# ── an answer the provider cut at its length limit ───────────────────────────────────────────────────────────────

def _answer(content, finish_reason):
    return litellm.ModelResponse(
        choices=[litellm.Choices(message=litellm.Message(role="assistant", content=content), finish_reason=finish_reason)],
        usage=litellm.Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def test_a_cut_answer_is_asked_again():
    llm = _llm()
    with _settings(), patch("time.sleep"), patch(
            "litellm.completion", side_effect=[_answer("*** Test Ca", "length"), _answer("whole", "stop")]) as completion:
        assert llm.call([{"role": "user", "content": "hi"}]) == "whole"
    assert completion.call_count == 2


@pytest.mark.parametrize("content", ["*** Test Ca", "", None], ids=["half a test", "only thinking", "no text"])
def test_an_answer_that_is_cut_every_time_is_an_error_that_says_so(content, caplog):
    llm = _llm()
    with _settings(), patch("time.sleep"), caplog.at_level("WARNING"), patch(
            "litellm.completion", side_effect=lambda **kwargs: _answer(content, "length")) as completion:
        with pytest.raises(litellm.APIResponseValidationError, match="answer stopped before the end"):
            llm.call([{"role": "user", "content": "hi"}])
    assert completion.call_count == 2
    assert "Empty response" not in caplog.text  # a cut answer is not logged as an empty one


@pytest.mark.parametrize("reasons, text", [(("length", "stop"), ""), (("stop", "length"), None)],
                         ids=["the last one is only empty", "the last one is cut"])
def test_the_last_answer_decides_between_empty_and_cut(reasons, text):
    llm = _llm()
    with _settings(), patch("time.sleep"), patch(
            "litellm.completion", side_effect=[_answer("", reason) for reason in reasons]) as completion:
        if text is None:
            with pytest.raises(litellm.APIResponseValidationError):
                llm.call([{"role": "user", "content": "hi"}])
        else:
            assert llm.call([{"role": "user", "content": "hi"}]) == text
    assert completion.call_count == 2


def test_a_cut_answer_does_not_mark_the_next_call():
    llm = _llm()
    answers = [_answer("a", "length"), _answer("b", "length"), _answer("whole", None)]
    with _settings(), patch("time.sleep"), patch("litellm.completion", side_effect=answers):
        with pytest.raises(litellm.APIResponseValidationError):
            llm.call([{"role": "user", "content": "hi"}])
        assert llm.call([{"role": "user", "content": "hi"}]) == "whole"


def test_a_crew_whose_answers_are_all_cut_stops_after_two_requests():
    """crewai asks 5 more times for an empty answer; it never repeats a litellm error."""
    llm = _llm()
    agent = Agent(role="Planner", goal="Plan steps.", backstory="You plan steps.",
                  llm=llm, verbose=False, allow_delegation=False)
    task = Task(description="Plan the steps.", expected_output="A step list.", agent=agent)
    crew = Crew(agents=[agent], tasks=[task], verbose=False)
    with _settings(), patch("time.sleep"), patch(
            "litellm.completion", side_effect=lambda **kwargs: _answer("*** Test Ca", "length")) as completion:
        with pytest.raises(litellm.APIResponseValidationError) as raised:
            crew.kickoff()
    assert completion.call_count == 2
    assert friendly_setup_error(raised.value).startswith("The AI model stopped in the middle of its answer")


_CUT = '{"code": "*** Settings ***\\nLibrary    Browser\\n*** Test Cases ***\\nT\\n    New Page    https://x.te'


@pytest.mark.parametrize("build", [
    lambda tasks, agent: tasks.assemble_code_task(agent, '{"steps": []}'),
    lambda tasks, agent: tasks.repair_code_task(agent, "*** Settings ***\nLibrary    Browser", "No keyword"),
], ids=["the test writer", "the repair"])
@pytest.mark.parametrize("asks, salvages, requests, message", [
    ([_CUT, _CUT], [(_CUT, "stop")] * 3, 5, "The AI model stopped in the middle of its answer"),
    ([_CUT, _CUT], [(_CUT, "length")] * 2, 4, "The AI model stopped in the middle of its answer"),
    (["I could not write it."] * 2, [("No.", "stop")] * 3, 5, None),
], ids=["a JSON that never closes", "and its salvage is cut too", "no code at all"])
def test_the_guardrail_asks_once_more_and_then_the_run_ends(build, asks, salvages, requests, message):
    """crewai's Converter tries to repair the second answer up to 3 times; a salvage that was cut is not sent again."""
    llm = _llm()
    agent = Agent(role="Assembler", goal="Write the test.", backstory="You write tests.",
                  llm=llm, verbose=False, allow_delegation=False)
    crew = Crew(agents=[agent], tasks=[build(RobotTasks(), agent)], verbose=False)
    answers = [_answer(text, "stop") for text in asks] + [_answer(text, reason) for text, reason in salvages]
    with _settings(), patch("time.sleep"), patch("litellm.completion", side_effect=answers) as completion:
        with pytest.raises(Exception, match="validation after 1 retries") as raised:
            crew.kickoff()
    assert completion.call_count == requests
    friendly = friendly_setup_error(raised.value)
    assert friendly is None if message is None else friendly.startswith(message)
