"""Six causes of red and weak tests found in 26 written test cases of a QA team (31 Dec 2026), each through the real chain.

A text its page writes a moment later (q04, r06), a click before the page listens (r05), a box that cannot be chosen (q07), a
quantity in a drop-down (r08), a message that stands hidden in the page (q08), texts that are read and never used (r07).
browser-service is a stand-in.
"""

import pytest

from src.backend.core.pass_quality import REQUEST_WAIT_SCRIPT, check_pass_quality
from src.backend.crew_ai.element_identification import _late_reads, awaited_values, chosen_numbers, identify_elements, messages_to_see
from src.backend.crew_ai.plan_check import plan_misses, unused_texts
from src.backend.crew_ai.robot_code_normalizer import CHOSEN_OPTION, insert_change_waits, remove_row_click_guard
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step
from tests.test_crew_ai.test_lost_checks import _body, _chain, _test

TRY = ("TRY", "    Click    id=x", "EXCEPT", "    Log    no", "END")
CLICK = _step("Click", "Login button")
SEEN = {"found": True}


def _done(*lines, steps=(), variables=()):
    """The finished test's lines; a second pass, with Windows line ends too, changes nothing."""
    code = _test(*lines, variables=variables)
    done = _chain(code, steps)
    assert _chain(done, steps) == done
    windows = _chain(code.replace("\n", "\r\n"), steps)
    assert windows.replace("\r\n", "\n") == done and "\n" not in windows.replace("\r\n", "")
    return _body(done)


def _plan(steps, *entries, query="Test case"):
    """identify_elements' answer; `entries`: what browser-service says of each element, an address or its whole entry."""
    mapping = {f"elem_{n}": _mapping_entry(entry) if isinstance(entry, str) else entry for n, entry in enumerate(entries, 1)}
    return identify_elements([OPEN, *steps], query, run_tool=lambda elements, url, query: {
        "success": True, "status": "success", "locator_mapping": mapping, "summary": {}})


# --- 1. a text its page writes a moment later ----------------------------------------------------------------------------

NAME = _step("Get Text", "member name", "Diana Johansson", step_description="Verify the name Diana Johansson")
READ = ("${name}=    Get Text    id=name", "Should Match Regexp    ${name}    Diana")
WAIT = "Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    id=name    matches    Diana"


def test_a_text_behind_a_click_is_waited_for():
    plan = _plan([CLICK, NAME], "id=login", "id=name")
    assert _done("Click    id=login", *READ, steps=plan["plan_steps"]) == ["Click    id=login", WAIT, *READ]
    assert not any("wait_for_value" in step for step in plan["steps"])  # the writer never sees it


@pytest.mark.parametrize("steps, late", [
    ([OPEN, CLICK, NAME], [2]),
    ([OPEN, NAME], []),                                                          # the page has loaded
    ([OPEN, CLICK, _step("Go To", value="https://example.com/a"), NAME], []),    # so has this one
    ([OPEN, _step("Keyboard Key", value="Enter"), NAME], [2]),
    ([OPEN, CLICK, _step("Switch Page", value="NEW"), NAME], [3]),
    ([OPEN, CLICK, _step("Get Text", "price"), NAME, NAME], [3, 4]),
    ([OPEN, _step("Get Text", "price"), NAME], []),                              # nothing has happened yet
    ([OPEN, CLICK, _step("Get Text", "name")], []),                              # no text to wait for
    ([OPEN, CLICK, _step("Get Text", "name", "{{NAME}}")], []),
    ([OPEN, CLICK, _step("Get Text", "name", "product_name")], []),
    ([OPEN, CLICK, {**NAME, "loop_type": "FOR"}], []),
    ([OPEN, CLICK, {**NAME, "condition_type": "IF", "condition_value": "x"}], []),
    ([OPEN, CLICK, _step("Get Element Count", "name", "3")], []),
    ([], []),
])
def test_which_reads_come_late(steps, late):
    assert _late_reads(steps, [{**step, **SEEN} for step in steps]) == late


def test_not_for_an_element_that_was_not_found_or_shows_something_else():
    steps = [OPEN, CLICK, NAME]
    assert _late_reads(steps, [OPEN, CLICK, {**NAME, "found": False}]) == []
    other = _plan([CLICK, NAME], "id=login", {**_mapping_entry("id=name"), "shown_text": "Bob"})
    assert _done("Click    id=login", *READ, steps=other["plan_steps"]) == ["Click    id=login", *READ]


def test_who_asks_to_wait_gets_the_long_wait_behind_a_click_too():
    asked = _plan([CLICK, {**NAME, "step_description": "Wait until the name shows Diana Johansson"}], "id=login", "id=name")
    assert awaited_values(asked["plan_steps"]) == (("id=name", "Diana Johansson", "60s"),)


def test_a_read_with_a_change_wait_gets_no_second_wait():
    marked = _plan([CLICK, NAME], "id=login", {**_mapping_entry("id=name"), "changed_by_action": "elem_1"})
    assert marked["change_waits"] and not awaited_values(marked["plan_steps"])


LATE = [{**NAME, **SEEN, "locator": "id=name", "wait_for_value": True}]


@pytest.mark.parametrize("lines", [
    ("${name}=    Get Text    id=name", "Should Not Contain    ${name}    Diana Johansson"),
    ("${name}=    Get Text    id=name", "Should Contain    ${name}    Diana {x}    ignore_case=True"),   # the wait would want this very case
    ("${name}=    Get Text    id=name", "Should Match Regexp    ${name}    diana    flags=IGNORECASE"),
    ("${name}=    Get Text    id=name", "Log    ${name}"),
    ("${name}=    Get Text    id=name", "FOR    ${i}    IN RANGE    2", "Should Match Regexp    ${name}    Diana", "END"),
    ("${name}=    Get Text    id=other", "Should Match Regexp    ${name}    Diana"),
])
def test_a_check_the_wait_cannot_copy_gets_none(lines):
    assert _done(*lines, steps=LATE)[0] == lines[0]


def test_the_same_words_read_twice_are_waited_for_twice():
    assert _done(*READ, "Click    id=again", *READ, steps=LATE * 2) == [WAIT, *READ, "Click    id=again", WAIT, *READ]
    assert _done(*READ, "Click    id=again", *READ, steps=LATE) == [WAIT, *READ, "Click    id=again", *READ]


def test_learning_the_repair_and_the_checker_do_not_see_the_wait():
    done = _chain(_test(*READ), LATE)
    assert WAIT in done and WAIT not in remove_row_click_guard(done)
    assert check_pass_quality(done, "check") == check_pass_quality(remove_row_click_guard(done), "check")
    assert _chain(_test(*READ, *TRY), LATE).count("Ignore Error") == 0


# --- 2. a click before the page listens ----------------------------------------------------------------------------------

def test_the_line_above_a_click_waits_until_the_page_has_loaded():
    done = _chain(_test("Click    id=add", "Click    id=cart"))
    assert done.endswith(REQUEST_WAIT_SCRIPT)
    last = REQUEST_WAIT_SCRIPT.split("\n")[-1]  # a page with a picture that never comes holds a click for 5 seconds at most
    assert last.startswith("...    return (document.readyState == 'complete' || performance.now() > 5000) && !")
    assert "nlrfSent = new Map()" in REQUEST_WAIT_SCRIPT.split("return (document")[0]  # it follows the page from the first call on


# --- 3. a box that cannot be chosen --------------------------------------------------------------------------------------

NO = _step("Get Classes", "the radio button INPUT element for 'No'", "disabled", step_description="Verify the option No cannot be chosen")


def _state_step(step=NO, **info):
    return _plan([CLICK, step], "id=yes", {**_mapping_entry("id=no"), "element_info": info})["steps"][-1]


@pytest.mark.parametrize("info", [
    {"className": "form-check-input", "parentClassName": "form-check"}, {}, {"className": "h-4 disabled:opacity-50"}])
def test_disabled_is_asked_of_the_browser(info):
    step = _state_step(**info)
    assert (step["keyword"], step["value"], step["locator"]) == ("Wait For Elements State", "disabled", "id=no")


@pytest.mark.parametrize("info", [
    {"className": "page-link disabled"}, {"className": "btn is-disabled"}, {"className": "Mui-disabled x"}, {"parentClassName": "page-item disabled"},
    {"className": "Button_disabled__x3Fa"}, {"className": "isDisabled"}])
def test_a_class_that_says_it_is_still_asked_for(info):
    assert _state_step(**info)["keyword"] == "Get Classes"


@pytest.mark.parametrize("value", [None, "", "invalid", "enabled", "not disabled", "highlighted"])
def test_any_other_state_keeps_its_step(value):
    assert _state_step({**NO, "value": value})["keyword"] == "Get Classes"


@pytest.mark.parametrize("said, keyword", [
    ("Verify the button is no longer disabled", "Get Classes"), ("Check that Save should not be disabled", "Get Classes"),
    ("Check that Save isn't disabled any more", "Get Classes"), ("Check that Save is enabled", "Get Classes"),
    ("Verify Save does not appear to be disabled", "Get Classes"), ("Verify Save isn't greyed out or disabled", "Get Classes"),
    ("Verify none of the buttons is disabled", "Get Classes"), ("Verify No is not selectable (disabled)", "Wait For Elements State"),
    ("Verify the No option cannot be chosen (is disabled)", "Wait For Elements State"),
    ("Check that No is not selectable and disabled", "Wait For Elements State"), ("Der Knopf ist gesperrt", "Wait For Elements State")])
def test_the_sentence_may_turn_the_state_round(said, keyword):
    assert _state_step({**NO, "step_description": said})["keyword"] == keyword


def test_a_box_that_was_not_found_keeps_its_step():
    step = _plan([NO], {"found": False})["steps"][-1]
    assert step["keyword"] == "Get Classes" and step["found"] is False


def test_a_test_that_asks_for_the_state_lacks_nothing():
    steps = _plan([CLICK, NO], "id=yes", "id=no")["plan_steps"]
    kinds = lambda line: [miss.kind for miss in plan_misses(_test("Click    id=yes", line), steps)]  # noqa: E731
    assert kinds("Wait For Elements State    id=no    disabled") == [] == kinds("Get Element States    id=no    contains    disabled")
    assert kinds("Log    x") == ["dropped step", "missing check"]


# --- 4. a quantity in a drop-down ----------------------------------------------------------------------------------------

QUANTITY = {**_step("Get Text", "quantity of the item in the cart", "1", step_description="Verify quantity is 1"), **SEEN,
            "locator": "select[name='quantity']", "element_type": "select"}
CELL = "select[name='quantity']"


@pytest.mark.parametrize("check", ["Should Contain    ${q}    1", "Should Be Equal    ${q}    1", "Should Match Regexp    ${q}    ^1$"])
def test_the_chosen_option_is_read_not_the_whole_list(check):
    done = _done(f"${{q}}=    Get Text    {CELL}", check, steps=[QUANTITY])
    assert done[0] == f"${{q}}=    Get Text    {CELL}{CHOSEN_OPTION}" and len(done) == 2


def test_in_every_form_the_test_may_have():
    assert _done(f"Get Text    {CELL}    contains    1", steps=[QUANTITY]) == [f"Get Text    {CELL}{CHOSEN_OPTION}    contains    1"]
    framed = {**QUANTITY, "locator": "id=f >>> #q"}
    assert _done("${q}=    Get Text    ${quantity}", "Should Match Regexp    ${q}    1", steps=[framed], variables=("${quantity}    id=f >>> #q",))[0] == (
        f"${{q}}=    Get Text    ${{quantity}}{CHOSEN_OPTION}")
    loop = ("FOR    ${i}    IN RANGE    2", f"    ${{q}}=    Get Text    {CELL}", "    Should Match Regexp    ${q}    1", "END")
    assert CHOSEN_OPTION in _done(*loop, steps=[QUANTITY])[1]


def test_behind_a_click_it_is_waited_for_too():
    done = _done(f"${{q}}=    Get Text    {CELL}", "Should Match Regexp    ${q}    1", steps=[{**QUANTITY, "wait_for_value": True}])
    assert done[0] == f"Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    {CELL}{CHOSEN_OPTION}    matches    1"


@pytest.mark.parametrize("change", [
    {"element_type": "div"}, {"element_type": "input"}, {"dropdown_framework": "select2"}, {"value": "Price: low to high"}, {"value": "1 to 15"},
    {"keyword": "Get Element Count"}, {"loop_type": "FOR"}, {"found": False},
    {"step_description": "Verify the drop-down offers 1"}, {"step_description": "Verify the drop-down contains 1"},
    {"step_description": "Check that 1 is an option"}, {"step_description": "Check that 1 is listed"}])
def test_any_other_read_keeps_the_whole_text(change):
    assert chosen_numbers([{**QUANTITY, **change}]) == ()


@pytest.mark.parametrize("lines", [
    ("Should Not Contain    ${q}    1",), ("Should Match Regexp    ${q}    15",), ("Log    ${q}",), ("Should Match Regexp    ${q}    1", *TRY)])
def test_a_check_of_something_else_keeps_the_whole_text(lines):
    assert _done(f"${{q}}=    Get Text    {CELL}", *lines, steps=[QUANTITY])[0] == f"${{q}}=    Get Text    {CELL}"


# --- 5. a message that stands hidden in the page -------------------------------------------------------------------------

ERROR = {**_step("Get Text", "error message container below the form", "Invalid credentials", step_description="Verify the error"), **SEEN,
         "locator": "id=invalid", "element_type": "div"}
SEE = "Wait For Elements State    id=invalid    visible"
SAYS = ("${e}=    Get Text    id=invalid", "Should Match Regexp    ${e}    Invalid")
PRESS = {**CLICK, **SEEN, "locator": "id=go"}


def test_a_message_must_be_seen():
    assert _done("Click    id=go", *SAYS, steps=[PRESS, ERROR]) == ["Click    id=go", SEE, *SAYS]
    waited = _done("Click    id=go", *SAYS, steps=[PRESS, {**ERROR, "wait_for_value": True}])
    assert waited[1] == SEE and "Ignore Error" in waited[2] and waited[3:] == list(SAYS)
    assert _done("Click    id=go", "Get Text    id=invalid    contains    Invalid credentials", steps=[PRESS, ERROR])[1] == SEE


def test_one_line_is_enough_until_something_happens():
    for seen in (SEE, "Wait For Elements State    id=invalid", "Get Element States    id=invalid    contains    visible"):
        assert len(_done("Click    id=go", seen, *SAYS, steps=[PRESS, ERROR])) == 4
    twice = ["Click    id=go", SEE, *SAYS, *SAYS, "Fill Text    id=x    a", SEE, *SAYS]
    assert _done("Click    id=go", *SAYS, *SAYS, "Fill Text    id=x    a", *SAYS, steps=[PRESS, ERROR]) == twice


@pytest.mark.parametrize("steps", [
    [ERROR], [OPEN, ERROR], [PRESS, {**ERROR, **NAME, "value": "x"}, ERROR],          # not right behind an action
    [PRESS, {**ERROR, "element_description": "price of the first product"}],
    [PRESS, {**ERROR, "element_description": "cart rows", "value": "Toast"}],
    [PRESS, {**ERROR, "element_type": "option"}], [PRESS, {**ERROR, "element_type": "collection"}], [PRESS, {**ERROR, "found": False}],
    [PRESS, {**ERROR, "value": ""}], [PRESS, {**ERROR, "value": "{{NAME}}"}], [PRESS, {**ERROR, "loop_type": "UNTIL"}], []])
def test_which_messages_must_be_seen(steps):
    assert messages_to_see(steps) == ()


@pytest.mark.parametrize("lines", [
    ("${e}=    Get Text    id=invalid", "Should Not Contain    ${e}    Invalid credentials"), ("${e}=    Get Text    id=invalid", "Log    ${e}"),
    ("${e}=    Get Text    id=other", "Should Match Regexp    ${e}    Invalid"), ("${e}=    Get Text    id=invalid", "Should Match Regexp    ${e}    ^Welcome"),
    ("FOR    ${i}    IN RANGE    2", *SAYS, "END"), ("IF    $x", *SAYS, "END"), (*SAYS, *TRY)])
def test_no_other_read_wants_it_visible(lines):
    assert "Wait For Elements State" not in " ".join(_done(*lines, steps=[PRESS, ERROR]))


def test_the_line_does_not_stop_the_change_wait():
    done = _chain(_test("Click    id=go", *SAYS), [PRESS, ERROR])
    both = insert_change_waits(done, [{"read_locator": "id=invalid", "action_locator": "id=go"}])
    assert "${read_before_1}" in both and SEE in both


# --- 6. a text that is read and never used -------------------------------------------------------------------------------

CASE = "Add the first two to the cart. Expected: exactly these two are listed and the total is their sum"
TOTAL = ("${total}=    Get Text    id=total", "Should Match Regexp    ${total}    5")
BUY = [{**_step("Get Text", "first name"), **SEEN, "locator": "id=n1"}, {**_step("Get Text", "total"), **SEEN, "locator": "id=total"}]


def test_a_name_that_is_never_compared_is_a_finding():
    misses = plan_misses(_test("${first}=    Get Text    id=n1", *TOTAL), BUY, CASE)
    assert [miss.kind for miss in misses] == ["unused text"] and "${first}" in misses[0].text and "exactly these two" in misses[0].text
    assert "Never guess a value" in misses[0].text  # "the right total" names none


@pytest.mark.parametrize("use", [
    "Should Contain    ${total}    ${first}", "Log    ${first}", "Should Be True    len($first) > 0", "Should Be True    '${first}' != ''",
    "${other}=    Set Variable    ${first}", "Should Not Be Empty    ${FIRST}"])
def test_every_use_counts(use):
    assert unused_texts(_test("${first}=    Get Text    id=n1", *TOTAL, use), CASE) == []


def test_only_in_a_written_test_case_with_an_expected_result():
    code = _test("${first}=    Get Text    id=n1", *TOTAL)
    assert unused_texts(code, "Get the name of the first product and check the total") == [] == unused_texts(code, "")
    assert unused_texts(code + "\n\n*** Keywords ***\nMy Check\n    Log    x", CASE) == []
    assert unused_texts(_test("Get Text    id=n1    contains    a", "${b}=    Get Text    id=n2    contains    b"), CASE) == []
    assert unused_texts(_test("${n}=    Get Element Count    id=n1"), CASE) == []


def test_a_missing_check_of_the_plan_comes_first():
    steps = [{**BUY[0], "value": "Toast", "step_description": "Verify the name is Toast"}, BUY[1]]
    assert [miss.kind for miss in plan_misses(_test("${first}=    Get Text    id=n1", *TOTAL), steps, CASE)] == ["missing check"]
