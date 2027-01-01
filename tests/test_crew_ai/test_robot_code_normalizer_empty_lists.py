"""Tests for guard_collected_lists (robot_code_normalizer).

"Check that the prices go up": a loop collects the prices, then `Should Be True    $prices == sorted($prices)`. With no
price on the page the test compared [] with [] and passed (30 Dec 2026).
"""

import pytest

from src.backend.crew_ai.robot_code_normalizer import guard_collected_lists

_HEAD = "*** Settings ***\nLibrary    Browser\nLibrary    Collections\n\n*** Variables ***\n${price}    css=.price\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n"
_GUARD = "    Should Not Be Empty    ${prices}    msg=No matching element was found, so nothing was checked"
_MADE = "    @{prices}=    Create List"
_LOOP = ["    @{rows}=    Get Elements    ${price}", "    FOR    ${row}    IN    @{rows}", "        ${t}=    Get Text    ${row}",
         "        Continue For Loop If    len($t.strip()) == 0", "        ${n}=    Evaluate    float($t)",
         "        Append To List    ${prices}    ${n}", "    END"]


def _body(*lines: str, head: str = _HEAD) -> list[str]:
    code = head + "\n".join(lines) + "\n"
    after = guard_collected_lists(code)
    assert guard_collected_lists(after) == after
    return after[len(head):].rstrip("\n").split("\n")


@pytest.mark.parametrize("check", [
    "$prices == sorted($prices)",
    "sorted($prices) == $prices",
    "${prices} == sorted(${prices})",
    "$prices == sorted($prices, reverse=True)",
    "$prices == sorted($prices)    msg=not sorted: ${prices}",
    "all(a <= b for a, b in zip($prices, $prices[1:]))",
    "all($prices[i] <= $prices[i + 1] for i in range(len($prices) - 1))",
    "all(p > 0 for p in $prices)",
    "all('Oak' in p for p in $prices if p.strip())",
    "len(set($prices)) == len($prices)",
    "$prices[:3] == sorted($prices)[:3] and $t == '3'",
])
def test_a_check_that_holds_for_no_row_at_all_gets_the_guard(check):
    lines = [_MADE, *_LOOP, f"    Should Be True    {check}"]
    assert _body(*lines) == [*lines[:-1], _GUARD, lines[-1]]


@pytest.mark.parametrize("check", [
    "len($prices) == 20",                            # red on an empty list as it is
    "round(sum($prices), 1) == 110.3",
    "'Oak' in $prices",
    "$prices == []",                                 # nothing may be the right answer
    "len($prices) == 0",
    "not $prices or $prices == sorted($prices)",
    "not any('Error' in p for p in $prices)",
    "all('Error' not in p for p in $prices)",
    "all(p != 'Error' for p in $prices)",
    "$prices != sorted($prices)",
    "$others == sorted($others)",
    "$prices == sorted($others)",
    "$prices == sorted(",                            # no Python
])
def test_other_checks_are_left_alone(check):
    lines = [_MADE, *_LOOP, f"    Should Be True    {check}"]
    assert _body(*lines) == lines


_CHECK = "    Should Be True    $prices == sorted($prices)"


@pytest.mark.parametrize("lines", [
    ["    @{prices}=    Create List    1", *_LOOP, _CHECK],                                       # never empty
    [_MADE, "    Append To List    ${prices}    0", *_LOOP, _CHECK],
    [_MADE, *_LOOP, "    @{prices}=    Evaluate    [1]", _CHECK],                                # another list
    [_MADE, _CHECK],                                                                             # nothing collects
    [_MADE, _CHECK, *_LOOP],
    [_MADE, *_LOOP, "    Should Not Be Empty    ${prices}", _CHECK],
    [_MADE, *_LOOP, "    IF    $t", f"    {_CHECK}", "    END"],
    [_MADE, *_LOOP[:5], "        IF    $n < 0", f"    {_LOOP[5]}", "        END", "    END", _CHECK],       # none below 0 is right
    [_MADE, *_LOOP[:5], "        Continue For Loop If    $n >= 0", *_LOOP[5:], _CHECK],
    [_MADE, *_LOOP, "    Should Be True", "    ...    $prices == sorted($prices)"],
    ["    [Template]    Log", _MADE, *_LOOP, _CHECK],
])
def test_other_lists_are_left_alone(lines):
    assert _body(*lines) == lines


def test_own_keyword_and_try_are_left_alone():
    lines = [_MADE, *_LOOP, _CHECK]
    own = _HEAD.replace("*** Test Cases ***", "*** Keywords ***\nAppend To List\n    [Arguments]    @{x}\n    Log    x\n\n*** Test Cases ***")
    assert _body(*lines, head=own) == lines
    assert _body("    TRY", "    Log    x", "    EXCEPT", "    Log    y", "    END", *lines)[5:] == lines


def test_two_checks_of_one_list_get_one_guard_and_windows_line_ends_stay():
    lines = [_MADE, *_LOOP, _CHECK, "    Should Be True    all(p > 0 for p in $prices)"]
    assert _body(*lines) == [*lines[:-2], _GUARD, *lines[-2:]]
    code = (_HEAD + "\n".join(lines[:-1])).replace("\n", "\r\n")
    assert guard_collected_lists(code) == (_HEAD + "\n".join([*lines[:-2], _GUARD, _CHECK])).replace("\n", "\r\n")
    assert guard_collected_lists("") == ""
