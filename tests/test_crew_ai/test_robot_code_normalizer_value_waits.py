"""Tests for add_value_waits (robot_code_normalizer) and awaited_values (element_identification).

`Click    ${cart}`, `Get Element Count    .item`, `Should Be True    $n == 2` read the count before the cart was drawn:
the same right test was green once and red twice (28 Dec 2026). "Wait until it reaches 100%" became one read at once.
The rewrite puts a line above the read that waits for the test's own comparison and can never fail.
Every case is written in the assembler's file shape on example.com.
"""

import pytest

from src.backend.core.pass_quality import check_pass_quality, is_value_wait
from src.backend.crew_ai.element_identification import awaited_values, identify_elements
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.robot_code_normalizer import (
    _holds_for,
    _whole_word_pattern,
    add_value_waits,
    insert_change_waits,
    remove_row_click_guard,
)

_HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${items}    css=.item\n${wanted}    2\n"
         "${bar}    id=bar\n${word}    Rice\n${nothing}\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n    Click    id=go\n")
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
    (_step("Verify the bar shows 100%", "100%", "Get Text", wait_for_value=True), (("id=bar", "100%", "30s", "refused"),)),  # nobody asked to wait
    (_step("Verify the bar shows 100%", "", "Get Text", wait_for_value=True), ()),
    (_step("Verify the name", "{{NAME}}", "Get Text", wait_for_value=True), ()),
    (_step("Wait 2 minutes until it says Done", "Done", "Get Text", wait_for_value=True), (("id=bar", "Done", "120s"),)),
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
# Open windows: `Get Page Ids` right after the click reads the window that is still opening (a real run of 30 Dec 2026)
# ---------------------------------------------------------------------------

_IDS = "    ${ids}=    Get Page Ids"


@pytest.mark.parametrize("check, asked", [
    (["    Should Be True    len($ids) == 2"], "len(value) == 2"),
    (["    Should Be True    len($ids) >= 2    msg=no second window"], "len(value) >= 2"),
    (["    Length Should Be    ${ids}    2"], "len(value) == 2"),
    (["    ${n}=    Get Length    ${ids}", "    Should Be Equal As Integers    ${n}    2"], "len(value) == 2"),
])
def test_a_window_that_opens_is_waited_for(check, asked):
    code = ["    Click    id=open", _IDS, *check]
    assert _added(*code) == [f"{_WAIT}Get Page Ids    ALL    ALL    ALL    validate    {asked}"]


def test_one_window_more_than_before():
    code = ["    ${before}=    Get Page Ids", "    Click    id=open", _IDS, "    Should Be True    len($ids) == len($before) + 1"]
    assert _added(*code) == [f"{_WAIT}Get Page Ids    ALL    ALL    ALL    validate    len(value) == len($before) + 1"]
    code = ["    ${before}=    Get Page Ids", "    ${n}=    Get Length    ${before}", "    Click    id=open", _IDS,
            "    ${m}=    Get Length    ${ids}", "    Should Be True    $m == $n + 1"]
    assert _added(*code) == [f"{_WAIT}Get Page Ids    ALL    ALL    ALL    validate    len(value) == $n + 1"]


@pytest.mark.parametrize("name", ["${value}", "$value", "${ value }", "${my value}"])
def test_a_variable_named_value_is_not_the_windows(name):
    code = ["    ${value}=    Set Variable    ${2}", "    Click    id=open", _IDS, f"    Should Be True    len($ids) == {name}"]
    assert _added(*code) == [f"{_WAIT}Get Page Ids    ALL    ALL    ALL    validate    len(value) == {name}"]
    code = ["    Click    id=open", "    ${value}=    Get Page Ids", "    Should Be True    len($value) == 2"]
    assert _added(*code) == [f"{_WAIT}Get Page Ids    ALL    ALL    ALL    validate    len(value) == 2"]


@pytest.mark.parametrize("body", [
    [_IDS, "    Switch Page    ${ids}[1]"],                                   # nothing is compared
    [_IDS, "    Log    ${ids}"],
    ["    ${ids}=    Get Page Ids    ACTIVE", "    Should Be True    len($ids) == 1"],
    ["    Get Page Ids", "    Should Be True    len($ids) == 2"],
    [_IDS, "    IF    len($ids) == 2", "        Log    a", "    END"],
    ["    IF    $x", f"    {_IDS}", "    END", "    Should Be True    len($ids) == 2"],
])
def test_other_page_ids_are_left_alone(body):
    assert _added(*body) == []


def test_a_file_with_its_own_get_page_ids_is_left_alone():
    code = _test(_IDS, "    Should Be True    len($ids) == 2") + "\n\n*** Keywords ***\nGet Page Ids\n    Log    a\n"
    assert add_value_waits(code) == code


# ---------------------------------------------------------------------------
# The lines, as the pass checker knows them
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    ${a}    !=    ${a_before}[1]",
    "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    1s    Get Element Count    a    ==    2",
    "Wait Until Keyword Succeeds    30s    250ms    Get Element Count    a    ==    2",
    "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Click    a    ==    2",
    _held("Get Element Count    a    ==    0") + "    AND    Click    b",
    _WAIT + "Get Page Ids    ACTIVE    ALL    ALL    validate    len(value) == 2",
    _WAIT + "Get Page Ids    ALL    ALL    ALL    then    len(value)",
])
def test_other_lines_are_no_value_wait(line):
    assert not is_value_wait(tuple(line.split("    ")))


# ---------------------------------------------------------------------------
# A read that got no change-wait waits for its own check instead (a real run of 30 Dec 2026: a calculator that answers after
# 5 seconds, read twice; its test had no wait at all and read "9-4")
# ---------------------------------------------------------------------------

_KEYS = ["9", "-", "4", "="]
_CALC = [{"keyword": "New Page", "value": "https://calc.test", "step_description": "Open the calculator"},
         *[{"keyword": "Click", "element_description": f"button {key}", "step_description": f"Click {key}"} for key in _KEYS],
         {"keyword": "Get Text", "element_description": "calculator screen", "value": "5", "step_description": "Check that the screen shows 5"},
         *[{"keyword": "Click", "element_description": f"button {key}", "step_description": f"Click {key}"} for key in ["C", "6", "+", "3", "="]],
         {"keyword": "Get Text", "element_description": "calculator screen", "value": "9", "step_description": "Check that the screen shows 9"}]
_PATTERN = r"(?i)(?<![0-9a-z_]){}(?![0-9a-z_])"


def _calculator(**marks) -> dict:
    """What identify_elements makes of the plan; `marks`: element id -> what browser-service said about it."""
    def run_tool(elements, url, query):
        return {"status": "success", "locator_mapping": {
            e["id"]: {"found": True, "best_locator": "css=.screen" if "screen" in e["description"] else f'text="{e["description"][-1]}"',
                      **marks.get(e["id"], {})} for e in elements}}
    return identify_elements([dict(step) for step in _CALC], "", run_tool=run_tool)


_SEEN = {"elem_5": {"changed_by_action": "elem_4"}, "elem_10": {"changed_by_action": "elem_9", "came_back": True}}


def test_a_refused_change_wait_becomes_a_wait_for_the_tests_own_check():
    result = _calculator(**_SEEN)
    assert result["change_waits"] == [] and not any("wait_for_value" in step for step in result["steps"])  # the writer never sees it
    waits = awaited_values(result["plan_steps"])
    assert waits == (("css=.screen", "5", "30s", "refused"), ("css=.screen", "9", "30s", "refused"))
    body = ["    Click    text=\"=\"", "    ${a}=    Get Text    css=.screen", f"    Should Match Regexp    ${{a}}    {_PATTERN.format(5)}",
            "    Click    text=\"=\"", "    ${b}=    Get Text    css=.screen", f"    Should Match Regexp    ${{b}}    {_PATTERN.format(9)}"]
    assert _added(*body, awaited=waits) == [f"{_WAIT}Get Text    css=.screen    matches    {_PATTERN.format(n)}" for n in (5, 9)]


@pytest.mark.parametrize("marks, awaited", [
    ({}, ["5", "9"]),                                       # behind a click (test_qa_cures.py)
    ({"elem_10": {"came_back": True}}, ["5", "9"]),
    ({"elem_5": {"changed_by_action": "elem_4"}}, ["9"]),   # the first has its change-wait
])
def test_a_read_whose_change_wait_stands_waits_for_nothing_more(marks, awaited):
    result = _calculator(**marks)
    assert [value for _, value, *_ in awaited_values(result["plan_steps"])] == awaited
    assert len(result["change_waits"]) == ("elem_5" in marks)


_READ = "    ${a}=    Get Text    ${bar}"


def _refused(value: str, sentence: str = "Check the message") -> tuple:
    return awaited_values([_step(sentence, value, "Get Text", wait_for_value=True)])


@pytest.mark.parametrize("read", [
    [_READ, "    Should Not Contain    ${a}    Error"],
    ["    Get Text    ${bar}    not contains    Error"],
    ["    Get Text    ${bar}    !=    Error"],
    ["    Get Text    ${bar}    should not be    Error"],
    ["    Get Text    ${bar}    validate    'Error' not in value"],
    [_READ, "    Should Be Equal    ${a}    ${nothing}"],
    [_READ, "    Should Match Regexp    ${a}    ^$"],
    [_READ, "    Should Match Regexp    ${a}    ^(?!.*Error)"],
])
def test_an_error_that_goes_away_by_itself_is_not_waited_out(read):
    """The page showed "Error, card refused" for 4 seconds: with the wait the test was green (tried, 30 Dec 2026)."""
    assert _added(*read, awaited=_refused("Error")) == []
    assert len(_added(*read, awaited=_refused("Error", "Wait until the error is gone"))) == 1  # control: the plan asked to


@pytest.mark.parametrize("read", [
    ["    Get Text    ${bar}    !=    ${nothing}"], ["    Get Text    ${bar}    ==    Saved"], ["    Get Text    ${bar}    *=    Saved"],
    ["    Get Text    ${bar}    should be    Saved"], [_READ, "    Should Contain    ${a}    Saved"], [_READ, "    Should Match Regexp    ${a}    (?i)saved"],
])
def test_a_text_that_must_come_is_still_waited_for(read):
    assert len(_added(*read, awaited=_refused("Saved"))) == 1


def test_the_check_that_the_text_comes_waits_beside_the_one_that_it_is_not_there():
    body = [_READ, "    Should Not Contain    ${a}    Saved", "    Click    id=save", "    ${b}=    Get Text    ${bar}", "    Should Contain    ${b}    Saved"]
    code = add_value_waits(_test(*body), _refused("Saved"))
    assert code.split("\n")[-3:-1] == [f"    {_WAIT}Get Text    ${{bar}}    contains    Saved", "    ${b}=    Get Text    ${bar}"]
    assert code.count(_WAIT) == 1
    # the only check that comes is of another step: it does not wait for this one
    assert _added(*body[:3], "    ${b}=    Get Text    ${bar}", "    Should Contain    ${b}    Done", awaited=_refused("Saved")) == []


@pytest.mark.parametrize("order", [1, -1])
def test_the_limit_the_request_names_stays(order):
    """"Wait up to 2 minutes until it shows Done", then "Check that it shows Done": both mean the first read."""
    waits = (awaited_values([_step("Wait up to 2 minutes until it shows Done", "Done", "Get Text")]) + _refused("Done"))[::order]
    body = [_READ, "    Should Contain    ${a}    Done"]
    assert _added(*body, awaited=waits) == [_WAIT.replace("30s", "120s") + "Get Text    ${bar}    contains    Done"]


def test_two_reads_of_the_same_words_wait_each():
    """"Save, check that it shows Saved, clear, save, check it again": the second text comes as late as the first."""
    second = ["    Click    id=clear", "    ${b}=    Get Text    ${bar}", "    Should Contain    ${b}    Saved"]
    body = [_READ, "    Should Contain    ${a}    Saved", *second]
    wait = _WAIT + "Get Text    ${bar}    contains    Saved"
    read, asked = _refused("Saved"), awaited_values([_step("Wait up to 2 minutes until it shows Saved", "Saved", "Get Text")])
    assert _added(*body, awaited=read) == [wait]
    assert _added(*body, awaited=read * 2) == [wait, wait] == _added(*body, awaited=read * 3)
    long = wait.replace("30s", "120s")
    assert _added(*body, awaited=asked + read) == [long, wait] and _added(*body, awaited=read + asked) == [wait, long]
    # each right above its own read
    for waits, first, last in ((read * 2, wait, wait), (asked + read, long, wait), (read + asked, wait, long)):
        assert add_value_waits(_test(*body), waits) == _test(f"    {first}", _READ, body[1], second[0], f"    {last}", *second[1:])
    # one read only: the limit the request names, whatever the order
    for waits in (asked + read * 2, read * 2 + asked, read + asked + read):
        assert _added(*body[:2], awaited=waits) == [long]
    code = add_value_waits(_test(*body), read * 2)
    assert add_value_waits(code, read * 2) == code


def test_a_read_in_a_loop_does_not_wait_for_a_check_below_it():
    """Each try of the calendar loop waited 30 seconds for the last month: 93 seconds for 2 clicks (tried, 30 Dec 2026)."""
    loop = ["    FOR    ${i}    IN RANGE    10", f"    {_READ}", "        ${ok}=    Run Keyword And Return Status    Should Contain    ${a}    March 2027",
            "        IF    ${ok}    BREAK", "        Click    id=next", "    END"]
    check = "    Should Contain    ${a}    March 2027"
    for waits in (_refused("March 2027"), awaited_values([_step("Wait until the title shows March 2027", "March 2027", "Get Text")])):
        assert _added(*loop, check, awaited=waits) == []
        assert _added("    IF    ${flag}", f"    {_READ}", "    END", check, awaited=waits) == []
        assert _added(_READ, "    IF    ${flag}", f"    {check}", "    END", awaited=waits) == []
        # its own block, in a loop too
        assert len(_added(_READ, check, awaited=waits)) == 1
        assert len(_added("    FOR    ${i}    IN RANGE    2", f"    {_READ}", f"    {check}", "    END", awaited=waits)) == 1


@pytest.mark.parametrize("option, waits", [("collapse_spaces=True", 0), ("strip_spaces=True", 0), ("ignore_case=True", 1), ("msg=x", 1)])
def test_a_check_that_forgives_spaces_gives_no_wait(option, waits):
    """The wait compares as written: a right page would cost the whole 30 seconds."""
    body = [_READ, f"    Should Contain    ${{a}}    March 2027    {option}"]
    assert len(_added(*body, awaited=_refused("March 2027"))) == waits
    assert len(_added(*body, awaited=_refused("March 2027", "Wait until it shows March 2027"))) == 1  # control: the plan asked to


_PAGE_TEXTS = ("", "Rice", "RICE", "rice", "RICECOOKER", "fried rice", "Rice\n", " Rice", "$8", "$8.00", "$ 8", "$80", "A.B (C)", "aXb (c)", "STRASSE",
               "stra\u00dfe", "Stra\u00dfe", "\u0131stanbul", "ISTANBUL", "IT'S \"X\"", "[1] RICE", "1 rice", "5\u00a0KG", "5 kg", "12 345", "12345", "50%", "150%")


@pytest.mark.parametrize("text", ["Rice", "a.b (c)", "$8", "Stra\u00dfe", "istanbul", "it's \"x\"", "[1] Rice", "5\u00a0kg", "12345", "50%"])
@pytest.mark.parametrize("check, holds", [
    ("Should Contain", lambda text, page: text in page), ("Should Be Equal", lambda text, page: text == page),
    ("Should Not Contain", lambda text, page: text not in page)])
def test_a_check_that_forgives_the_letter_case_waits_until_it_holds_and_no_longer(check, holds, text):
    """The page may write RICE, or RICECOOKER: a wait for something else than the check costs 30 seconds there, or ends before
    the check can pass ("$8.00" is not "$8")."""
    code = _test(_READ, f"    {check}    ${{a}}    ${{word}}    ignore_case=True").replace("${word}    Rice", "${word}    " + text, 1)
    waits = [line for line in add_value_waits(code, awaited_values([_step("Wait until it shows it", text, "Get Text")])).split("\n") if "250ms" in line]
    assert len(waits) == 1 and "    validate    " in waits[0]
    condition = waits[0].split("    validate    ")[1].replace("\\\\", "\\")
    assert [bool(eval(condition, {"value": page})) for page in _PAGE_TEXTS] == [holds(text.casefold(), page.casefold()) for page in _PAGE_TEXTS]


@pytest.mark.parametrize("off", ["False", "false", "NO", "off", "0", "none", "${False}", "${None}", ""])
def test_a_check_that_does_not_forgive_the_letter_case_waits_as_it_is(off):
    """The page shows "done" before "DONE": a wait in any letter case ended there, and the check failed."""
    for check, operator in (("Should Be Equal", "=="), ("Should Contain", "contains")):
        assert _added(_READ, f"    {check}    ${{a}}    ${{word}}    ignore_case={off}", awaited=_refused("Rice")) == [
            f"{_WAIT}Get Text    ${{bar}}    {operator}    ${{word}}"]


def test_a_letter_case_only_the_run_knows_gives_no_wait_that_ends_too_early():
    asked = awaited_values([_step("Wait until it shows Rice", "Rice", "Get Text")])
    body = [_READ, "    Should Contain    ${a}    ${word}    ignore_case=${flag}"]
    assert _added(*body, awaited=_refused("Rice")) == []
    assert _added(*body, awaited=asked) == [_WAIT.replace("30s", "60s") + "Get Text    ${bar}    contains    ${word}"]
    assert _added(body[0], body[1].replace("Contain", "Not Contain"), awaited=asked) == [
        _WAIT.replace("30s", "60s") + "Get Text    ${bar}    validate    'rice' not in value.casefold()"]


def test_a_wait_for_any_letter_case_is_written_once():
    code = add_value_waits(_test(_READ, "    Should Contain    ${a}    ${word}    ignore_case=True"), _refused("Rice"))
    assert add_value_waits(code, _refused("Rice")) == code
