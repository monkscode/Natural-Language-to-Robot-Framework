"""Tests for read_loop_texts in src.backend.crew_ai.robot_code_normalizer.

A real run of 30 Dec 2026: the calendar wrote "December&nbsp;2027", the loop of the prompt's recipe looked for it with a
plain space, clicked 50 times and failed. Both checks of that text now read any kind of space.
"""

from types import SimpleNamespace

import pytest

from src.backend.core.pass_quality import check_pass_quality
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.robot_code_normalizer import read_loop_texts
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${next}    css=a.next\n${title}    css=div.title\n\n"
         "*** Test Cases ***\nT\n    New Page    https://x.test\n")
_LOOP = ("FOR    ${attempt}    IN RANGE    50",
         "    Click    ${next}",
         "    ${month}=    Get Text    ${title}",
         "    ${reached}=    Run Keyword And Return Status    Should Contain    ${month}    December 2027    ignore_case=True",
         "    IF    ${reached}    BREAK",
         "END",
         "Should Contain    ${month}    December 2027    ignore_case=True")
_CELL = "    collapse_spaces=True"


def _file(*steps: str) -> str:
    return _HEAD + "".join(f"    {step}\n" for step in steps)


def _changed(*steps: str) -> list[int]:
    """The indices of the steps that got the cell; every other line must stay as it is, and a second pass changes nothing."""
    before = _file(*steps)
    after = read_loop_texts(before)
    assert read_loop_texts(after) == after
    pairs = list(zip(before.splitlines(), after.splitlines(), strict=True))
    assert all(new in (old, old + _CELL) for old, new in pairs)
    return [i - _HEAD.count("\n") for i, (old, new) in enumerate(pairs) if new != old]


def _with(at: int, line: str) -> tuple[str, ...]:
    return (*_LOOP[:at], line, *_LOOP[at + 1:])


def test_the_loop_and_the_check_below_it_read_any_space():
    assert _changed(*_LOOP) == [3, 6]


@pytest.mark.parametrize("steps, changed", [
    (tuple(line.replace("    ignore_case=True", "") for line in _LOOP), [3, 6]),
    (tuple(line.replace("December 2027", "${wanted}") for line in _LOOP), [3, 6]),       # its value may hold a space
    (_with(6, "Should Contain    ${month}    December    ignore_case=True"), [3]),        # another text
    (_with(6, "Should Contain    ${other}    December 2027"), [3]),
    ((*_LOOP, "${day}=    Get Text    css=td", "Should Contain    ${day}    25 December"), [3, 6]),
])
def test_only_the_awaited_text_of_that_variable(steps, changed):
    assert _changed(*steps) == changed


@pytest.mark.parametrize("steps", [
    tuple(line.replace("December 2027", "December") for line in _LOOP),                   # nothing to read in another way
    _with(0, "FOR    ${row}    IN    @{rows}"),                                            # rows: a line break may stand between
    ("FOR    ${i}    IN RANGE    3", "    Click    ${next}", "END", "FOR    ${row}    IN    @{rows}", *_LOOP[1:]),
    _with(2, "    ${month}=    Get Attribute    ${title}    title"),                      # no text of the page
    _with(2, "    ${month}=    Get Text    ${title} >> nth=${attempt}"),                   # rows by their number
    _with(2, "    ${month}=    Get Text    ${title} >> nth=${attempt + 1}"),
    (*_LOOP, "${month}=    Set Variable    x"),
    _LOOP[6:],                                                                            # no loop: the whole-word rule's
    _with(3, "    ${reached}=    Run Keyword And Return Status    Should Contain    ${month}    December 2027    msg=no"),
    _with(3, "    ${reached}=    Run Keyword And Return Status    Should Not Contain    ${month}    December 2027"),
    _with(3, "    ${reached}=    Run Keyword And Return Status    Should Be Equal    ${month}    December 2027"),
    _with(3, "    ${reached}=    Run Keyword And Return Status    Should Contain    ${month}    item=December 2027"),
    ("[Template]    Should Contain", *_LOOP),
    (_LOOP[0], *_LOOP[1:5], _LOOP[6]),                                                    # no END
])
def test_left_alone(steps):
    assert _changed(*steps) == []


@pytest.mark.parametrize("tail", [
    "\n*** Keywords ***\nShould Contain\n    [Arguments]    @{all}\n    Log    x\n",
    "T2\n    TRY\n        Click    id=a\n    EXCEPT\n        Log    x\n    END\n"])
def test_a_file_that_changes_what_the_line_means_is_left_alone(tail):
    assert read_loop_texts(_file(*_LOOP) + tail) == _file(*_LOOP) + tail


def test_empty_input():
    assert read_loop_texts("") == "" and read_loop_texts(None) is None


def test_in_the_chain_twice_and_the_checkers_see_the_same_test():
    def chain(code):
        return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)))

    done = chain(_file(*_LOOP))
    assert done.count(_CELL) == 2 and chain(done) == done
    query = "Pick December 2027 and check that the calendar shows it"
    plan = [{"keyword": "Click", "step_description": "next", "locator": "css=a.next", "found": True, "loop_type": "REPEAT"},
            {"keyword": "Get Text", "step_description": "Check that it shows December 2027", "value": "December 2027",
             "locator": "css=div.title", "found": True, "loop_type": "UNTIL"}]
    assert plan_misses(done, plan, query) == []
    assert check_pass_quality(done, query) == check_pass_quality(done.replace(_CELL, ""), query)
