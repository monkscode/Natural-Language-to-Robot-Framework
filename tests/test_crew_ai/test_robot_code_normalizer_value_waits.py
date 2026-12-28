"""Tests for add_value_waits (robot_code_normalizer) and awaited_values (element_identification).

`Click    ${cart}`, `Get Element Count    .item`, `Should Be True    $n == 2` read the count before the cart was drawn:
the same right test was green once and red twice (28 Dec 2026). "Wait until it reaches 100%" became one read at once.
The rewrite puts a line above the read that waits for the test's own comparison and can never fail.
Every case is written in the assembler's file shape on example.com.
"""

import pytest

from src.backend.core.pass_quality import check_pass_quality, is_value_wait
from src.backend.crew_ai.element_identification import awaited_values
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.robot_code_normalizer import (
    _holds_for,
    _whole_word_pattern,
    add_value_waits,
    insert_change_waits,
    remove_row_click_guard,
)

_HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${items}    css=.item\n${wanted}    2\n"
         "${bar}    id=bar\n${word}    Rice\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n    Click    id=go\n")
_WAIT = "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    "
_COUNT = "    ${n}=    Get Element Count    ${items}"
_ROWS = "    @{rows}=    Get Elements    ${items}"
_LOOP = ["    FOR    ${row}    IN    @{rows}", "        ${text}=    Get Text    ${row}",
         "        Continue For Loop If    len($text.strip()) == 0",
         "        Should Contain    ${text}    Rice    ignore_case=True", "    END"]
_GUARD = "    Should Not Be Empty    ${rows}    msg=No matching element was found, so nothing was checked"


def _test(*body: str) -> str:
    return _HEAD + "\n".join(body)


def _added(*body: str, awaited=()) -> list[str]:
    """The lines the rewrite adds to this body; every other line must stay, in order."""
    before = _test(*body)
    after = add_value_waits(before, awaited)
    new = [line for line in after.split("\n") if is_value_wait(tuple(line.strip().split("    ")))]
    kept = after.split("\n")
    for line in new:
        kept.remove(line)
    assert "\n".join(kept) == before
    assert add_value_waits(after, awaited) == after
    assert remove_row_click_guard(after) == before
    for query in (None, "Open example.com and check that there are 2 items", "Get all titles and verify there are 2 items"):
        assert check_pass_quality(after, query) == check_pass_quality(before, query)
    return [line.strip() for line in new]


def _held(check: str, timeout: str = "30s") -> str:
    return (_WAIT.replace("30s", timeout)
            + f"Run Keywords    {check}    AND    Sleep    1s    AND    Wait For Function    document.readyState == 'complete' || performance.now() > 5000    AND    {check}")


def test_the_wait_stands_right_above_the_count():
    code = add_value_waits(_test(_COUNT, "    Should Be True    $n == 2    msg='$n == 2' should be true. n: ${n}"))
    assert code.endswith("    Click    id=go\n    " + _held("Get Element Count    ${items}    ==    2") + "\n" + _COUNT
                         + "\n    Should Be True    $n == 2    msg='$n == 2' should be true. n: ${n}")


@pytest.mark.parametrize("check, waits_for", [
    ("Should Be True    $n > 0", ">    0"),
    ("Should Be True    $n >= 3", ">=    3"),
    ("Should Not Be Equal As Integers    ${n}    0", "!=    0"),
    ("Should Be True    $n == 1", "==    1"),  # a message that goes away again would be missed
    ("Should Be Equal As Integers    ${n}    1", "==    1"),
])
def test_what_more_elements_cannot_undo_is_waited_for_once(check, waits_for):
    assert _added(_COUNT, f"    {check}") == [f"{_WAIT}Get Element Count    ${{items}}    {waits_for}"]


@pytest.mark.parametrize("check, waits_for", [
    ("Should Be True    $n == 0", "==    0"),
    ("Should Be True    $n < 5", "<    5"),
    ("Should Be True    $n <= 5", "<=    5"),
    ("Should Be True    $n != 5", "!=    5"),
    ("Should Be True    $n >= 0", ">=    0"),
    ("Should Not Be Equal As Integers    ${n}    5", "!=    5"),
    ("Should Be True    0 < $n < 5", "validate    0 < value < 5"),
    ("Should Be Equal As Integers    ${n}    ${wanted}", "validate    value == ${wanted}"),
    # A page that adds its rows one by one shows 2 on its way to 3.
    ("Should Be True    $n == 2", "==    2"),
    ("Should Be True    ${n} == 2", "==    2"),
    ("Should Be Equal As Integers    ${n}    20", "==    20"),
    ("Should Be Equal As Integers    20    ${n}", "==    20"),
    ("Should Be Equal As Numbers    ${n}    10", "==    10"),
    ("Should Be Equal    ${n}    ${20}", "==    20"),
])
def test_what_an_empty_or_a_filling_page_meets_too_must_hold_for_a_second_on_a_loaded_page(check, waits_for):
    assert _added(_COUNT, f"    {check}") == [_held(f"Get Element Count    ${{items}}    {waits_for}")]


def test_two_checks_of_one_count_are_waited_for_together():
    assert _added(_COUNT, "    Should Be True    $n > 0", "    Should Be True    $n <= 9") == [
        _held("Get Element Count    ${items}    validate    (value > 0) and (value <= 9)")]
    assert _added(_COUNT, "    Should Be True    $n > 0", "    Should Be True    $n == 1") == [
        f"{_WAIT}Get Element Count    ${{items}}    validate    (value > 0) and (value == 1)"]


@pytest.mark.parametrize("line, wait", [
    ("Get Element Count    ${items}    ==    20", _held("Get Element Count    ${items}    ==    20")),
    ("Get Element Count    ${items}    greater than    1", f"{_WAIT}Get Element Count    ${{items}}    >    1"),
    ("${n}=    Get Element Count    ${items}    validate    value == 0", _held("Get Element Count    ${items}    ==    0")),
])
def test_the_keywords_own_comparison_retries_only_a_second_so_it_waits_too(line, wait):
    assert _added(f"    {line}") == [wait]


@pytest.mark.parametrize("checks", [
    ["    ${n}=    Get Length    ${rows}", "    Should Be True    $n == 5"],
    ["    ${n}=    Get Length    ${rows}", "    Should Be Equal As Integers    ${n}    5"],
    ["    Length Should Be    ${rows}    5"],
    ["    Should Be True    len($rows) == 5"],
])
def test_the_length_of_a_list_is_a_count(checks):
    assert _added(_ROWS, *checks) == [_held("Get Element Count    ${items}    ==    5")]


def test_a_count_before_and_after():
    """The one kept for later may truly be 0, so it waits 5 seconds at most; the second waits for the comparison."""
    body = ["    ${before}=    Get Element Count    ${items}", "    Click    id=add",
            "    ${after}=    Get Element Count    ${items}", "    Should Be True    $after == $before + 1"]
    assert _added(*body) == [
        _WAIT.replace("30s", "5s") + "Get Element Count    ${items}    >    0",
        _held("Get Element Count    ${items}    validate    value == $before + 1")]


@pytest.mark.parametrize("condition", ["$n == $wanted.pop()", "$n == next($wanted)", "$n == $wanted.setdefault('a', 1)", "$n == random.randint(1, 9)"])
def test_a_condition_that_may_change_something_is_not_asked_again_and_again(condition):
    """Robot does run `$wanted.pop()` in the wait: the test's own check then read an empty list."""
    assert _added("    ${wanted}=    Create List    ${2}", _COUNT, f"    Should Be True    {condition}") == []


@pytest.mark.parametrize("condition", ["$n == int($wanted.strip())", "$n == len($wanted)", "$n == int(re.search('[0-9]+', $wanted).group())"])
def test_a_condition_that_only_reads_is_waited_for(condition):
    got = _added(_COUNT, f"    Should Be True    {condition}")
    assert len(got) == 1 and condition.replace("$n", "value") in got[0]


@pytest.mark.parametrize("body", [
    [_COUNT, "    Log    ${n}"],
    [_COUNT, "    IF    $n == 0", "        Click    id=a", "    END"],
    [_COUNT, "    Run Keyword If    $n == 0    Click    id=a"],
    [_COUNT, "    ${ok}=    Run Keyword And Return Status    Should Be True    $n == 2"],
    [_COUNT, "    IF    ${flag}", "        Should Be True    $n == 2", "    END"],
    ["    FOR    ${i}    IN RANGE    9", "    " + _COUNT, "        Exit For Loop If    $n == 5", "        Sleep    1s", "    END",
     "    Should Be True    $n == 5"],
    ["    FOR    ${i}    IN RANGE    9", "    " + _COUNT, "        Continue For Loop If    $n == 0", "        Log    x",
     "        Should Be True    $n == 5", "    END"],
    [_COUNT, "    ${n}=    Get Text    id=a", "    Should Be True    $n == 5"],
    [_COUNT, "    ${m}=    Get Text    id=a", "    Should Be True    $n == int($m)"],
    [_COUNT, "    Should Be Equal    ${n}    2"],
    [_COUNT, "    Should Be True    '$n' == '2'"],
    [_COUNT, "    Should Be True", "    ...    $n == 2"],
    [_COUNT, "    Should Contain    ${text}    ${n}"],
    ["    [Timeout]    1 minute", _COUNT, "    Should Be True    $n == 2"],
    [_COUNT, "    Should Be True    $n == 2", "Second", "    [Timeout]    500ms", "    Log    x"],
    ["    Log    x", "Second", "    [Timeout]    500ms", _COUNT, "    Should Be True    $n == 2"],
    ["    [Template]    Log", _COUNT, "    Should Be True    $n == 2"],
    [_COUNT, "    TRY", "        Should Be True    $n == 2", "    EXCEPT", "        Log    x", "    END"],
    [_ROWS, "    Should Not Be Empty    ${rows}"],
])
def test_left_alone(body):
    assert _added(*body) == []


def test_a_file_with_its_own_keyword_of_that_name_is_left_alone():
    code = _test(_COUNT, "    Should Be True    $n == 2") + "\n\n*** Keywords ***\nGet Element Count\n    [Arguments]    ${x}\n    RETURN    2"
    assert add_value_waits(code) == code


def test_in_a_loop_the_check_right_below_the_count_always_runs():
    assert _added("    FOR    ${tab}    IN    a    b", "        ${n}=    Get Element Count    id=${tab} >> li",
                  "        Should Be True    $n == 3", "    END") == [_held("Get Element Count    id=${tab} >> li    ==    3")]


@pytest.mark.parametrize("guard", [[], [_GUARD]])
def test_a_checked_list_is_read_when_no_row_lacks_the_text(guard):
    """The loop read the rows from before the search. Blank rows are skipped by the loop, so they do not count here."""
    assert _added(_ROWS, *guard, *_LOOP) == [
        _WAIT + "Get Element Count    ${items} >> xpath=self::*[normalize-space()] >> "
        'css=:scope:not(:has-text("Rice"))    ==    0']


def test_a_checked_list_with_the_text_in_a_variable():
    loop = [line.replace("    Rice", "    ${word}") for line in _LOOP]
    assert ':has-text("Rice")' in _added(_ROWS, *loop)[0]


@pytest.mark.parametrize("line", [
    "        Should Contain    ${text}    ${unknown}    ignore_case=True",
    '        Should Contain    ${text}    12" screen    ignore_case=True',
    "        Should Contain    ${text}    {{SHOP_NAME}}    ignore_case=True",
    "        Should Not Contain    ${text}    Rice    ignore_case=True",
])
def test_a_checked_list_whose_text_cannot_stand_in_a_locator_is_left_alone(line):
    assert _added(_ROWS, *_LOOP[:3], line, _LOOP[4]) == []


def test_crlf_and_a_count_on_the_last_line():
    code = _test("    Get Element Count    ${items}    ==    2").replace("\n", "\r\n")
    after = add_value_waits(code)
    assert after.count("\r\n") == after.count("\n") == code.count("\n") + 1
    assert remove_row_click_guard(after) == code


# ---------------------------------------------------------------------------
# "wait until it shows ..."
# ---------------------------------------------------------------------------

def _step(sentence: str, value: str = "100%", keyword: str = "Wait For Elements State", **more) -> dict:
    return {"step_description": sentence, "value": value, "keyword": keyword, "locator": "id=bar", "found": True,
            "element_description": "progress bar", **more}


@pytest.mark.parametrize("step, waits", [
    (_step("Wait until the progress bar reaches 100%"), (("id=bar", "100%", "60s"),)),
    (_step("Wait up to 2 minutes until the bar reaches 100%"), (("id=bar", "100%", "120s"),)),
    (_step("Wait at most 90 seconds for the text Done", "Done", "Get Text"), (("id=bar", "Done", "90s"),)),
    (_step("Wait until the clock shows 5 seconds", "5 seconds"), (("id=bar", "5 seconds", "60s"),)),
    # the value's digits inside the time are not the value
    (_step("Wait up to 30 seconds until the counter shows 3", "3"), (("id=bar", "3", "30s"),)),
    (_step("Wait up to 10 seconds until the counter shows 1", "1"), (("id=bar", "1", "10s"),)),
    (_step("Wait up to 120 seconds until the counter shows 20", "20"), (("id=bar", "20", "120s"),)),
    (_step("Wait 3.5 minutes until the counter shows 3", "3"), (("id=bar", "3", "210s"),)),
    (_step("Wait until the counter shows 3.", "3"), (("id=bar", "3", "60s"),)),
    (_step("Wait up to two minutes until the bar reaches 100%"), (("id=bar", "100%", "120s"),)),
    (_step("Wait up to 1 minute 30 seconds until the bar reaches 100%"), (("id=bar", "100%", "90s"),)),
    (_step("Wait up to 2 minutes and 5 seconds until the bar reaches 100%"), (("id=bar", "100%", "125s"),)),
    (_step("Wait up to 1 hour until the bar reaches 100%"), (("id=bar", "100%", "1200s"),)),  # the longest wait
    (_step("Wait up to 2 minutes, look every 5 seconds, until the bar reaches 100%"), (("id=bar", "100%", "120s"),)),
    (_step("Wait a second time, twenty-two seconds, until the bar reaches 100%"), (("id=bar", "100%", "60s"),)),  # not 2
    (_step("Wait until the 24h volume shows 5", "5"), (("id=bar", "5", "60s"),)),
    (_step("Wait until the order placed 2 hours ago shows Done", "Done"), (("id=bar", "Done", "60s"),)),
    (_step("Attendre la fin", "Fini", "Wait Until Element Contains"), (("id=bar", "Fini", "60s"),)),
    (_step("Wait until 5 rows are shown", "5", "Get Element Count"), (("id=bar", "", "60s"),)),
    (_step("Wait until the button is enabled", "enabled"), ()),
    (_step("Wait until the spinner is gone", "hidden"), ()),
    (_step("Verify the bar shows 100%", "100%", "Get Text"), ()),
    (_step("Wait until it says the name", "{{NAME}}"), ()),
    (_step("Wait until it says Done", "Done", "Get Text", loop_type="UNTIL"), ()),
    (_step("Wait until it says Done", "Done", found=False), ()),
    (_step("Wait until it says Done", ""), ()),
])
def test_what_the_plan_waits_for(step, waits):
    assert awaited_values([step]) == waits


@pytest.mark.parametrize("read, cells", [
    (["    Get Text    ${bar}    ==    100%"], "==    100%"),
    (["    ${t}=    Get Text    ${bar}", "    Should Be Equal    ${t}    100%"], "==    100%"),
    (["    ${t}=    Get Text    ${bar}", r"    Should Match Regexp    ${t}    (?i)(?<![0-9a-z_])100%    msg=x    values=False"],
     "matches    (?i)(?<![0-9a-z_])100%"),
    (["    ${t}=    Get Text    ${bar}", "    Log    ${t}", "    Should Contain    ${t}    100%"], "contains    100%"),
])
def test_an_awaited_text_is_waited_for_with_the_tests_own_check(read, cells):
    waits = awaited_values([_step("Wait until the progress bar reaches 100%")])
    assert _added(*read, awaited=waits) == [_WAIT.replace("30s", "60s") + f"Get Text    ${{bar}}    {cells}"]
    assert _added(*read) == []  # control: the plan did not ask to wait


def test_of_two_reads_the_awaited_one_waits():
    body = ["    Get Text    ${bar}    ==    0%", "    Click    id=start", "    Get Text    ${bar}    ==    100%"]
    code = add_value_waits(_test(*body), awaited_values([_step("Wait until it reaches 100%")]))
    assert code.split("\n")[-2].endswith("Get Text    ${bar}    ==    100%")
    assert is_value_wait(tuple(code.split("\n")[-2].split("    ")[1:]))


@pytest.mark.parametrize("pattern, value, holds", [
    ("(a+)+$", "a" * 40 + "b", False), ("(a|a)*$", "a" * 40 + "b", False), ("a?" * 40 + "a" * 40, "a" * 40, False),
    ("a*a*a*a*a*a*a*b", "a" * 300, False), (r"[^\\S\\r\\n]+" * 12 + "b", " " * 300, False), ("(100%", "100%", False),
    (r"(\\d+)%", "100%", False),  # safe, and still not judged: a group
    (r"^\\d+%$", "100%", True), ("1.*%", "100%", True), (r"[\\]\\d]+%", "100%", True), (r"^\\d\\d\\d%$", "50%", False),
    (_whole_word_pattern("Your order is done. Total: $5 (paid)"), "your order  is done. Total: $5 (paid)", True),
    (_whole_word_pattern("order done"), "reorder done", False),
])
def test_a_pattern_is_run_here_only_when_its_form_is_safe(pattern, value, holds):
    """The model wrote it: "(a+)+$" on such a text runs for years, and nothing in the server stops it."""
    assert _holds_for("matches", pattern, value) is holds


def test_a_pattern_nobody_ran_picks_no_read_of_several():
    checks = ["    ${t}=    Get Text    ${bar}", "    Should Match Regexp    ${t}    (a+)+$"]
    waits = awaited_values([_step("Wait until the bar shows it", "a" * 40 + "b")])
    assert len(_added(*checks, awaited=waits)) == 1  # the only read: waited for by the test itself
    assert _added(*checks, "    Click    id=start", *checks, awaited=waits) == []


def test_a_named_limit_counts_for_a_number_of_rows_too():
    waits = awaited_values([{**_step("Wait at most 90 seconds until 5 rows are shown", "5", "Get Element Count"), "locator": ".item"}])
    assert _added(_COUNT, "    Should Be True    $n == 5", awaited=waits) == [
        _held("Get Element Count    ${items}    ==    5", "90s")]


def test_the_change_wait_pair_is_still_placed_beside_a_value_wait():
    code = add_value_waits(_test("    Get Text    ${bar}    ==    100%", "    ${t}=    Get Text    id=msg"),
                           awaited_values([_step("Wait until it reaches 100%")]))
    marks = [{"read_locator": "id=msg", "action_locator": "id=go"}]
    after = insert_change_waits(code, marks)
    assert after.count("read_before_1") == 2
    assert remove_row_click_guard(after).count("read_before_1") == 2  # the pair has a remover of its own


def test_the_plan_check_asks_for_an_awaited_text_the_test_left_out():
    plan = [_step("Wait until the progress bar reaches 100%")]
    state = "    Wait For Elements State    ${bar}    visible"
    assert [miss.kind for miss in plan_misses(_test(state), plan)] == ["missing check"]
    assert plan_misses(_test(state, "    Get Text    ${bar}    ==    100%"), plan) == []


@pytest.mark.parametrize("value", ["gone", "ENABLED", "visible=true", "Visible=True", "visible (30s)", "state=visible, timeout=30s",
                                   "10s", "10 seconds", "500ms", "2 min"])
def test_a_state_or_a_time_is_no_text_a_test_can_leave_out(value):
    """Each would cost a paid repair of a right test."""
    assert plan_misses(_test("    Wait For Elements State    ${bar}    visible"), [_step("Wait for the bar", value)]) == []


@pytest.mark.parametrize("value", ["100%", "Done", "5 items", "Invisible Man", "10 sheets", "3 items selected", "Item enabled", "Order is visible to all", "Hidden Gems"])
def test_a_text_that_only_looks_like_one_is_asked_for(value):
    assert plan_misses(_test("    Wait For Elements State    ${bar}    visible"), [_step("Wait for the bar", value)])


# ---------------------------------------------------------------------------
# The lines, as the pass checker knows them
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    ${a}    !=    ${a_before}[1]",
    "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    1s    Get Element Count    a    ==    2",
    "Wait Until Keyword Succeeds    30s    250ms    Get Element Count    a    ==    2",
    "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Click    a    ==    2",
    _held("Get Element Count    a    ==    0") + "    AND    Click    b",
])
def test_other_lines_are_no_value_wait(line):
    assert not is_value_wait(tuple(line.split("    ")))
