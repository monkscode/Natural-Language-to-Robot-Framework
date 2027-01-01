"""Tests for src.backend.crew_ai.plan_check: does the written test hold what the plan asked for?

Every rule in both directions. A finding costs a model call and can break a right test, so the right tests below matter
as much as the broken ones. Measured 2026-12-23 on 2,428 stored bench runs: no right test is flagged.
"""

import logging
import time
from unittest.mock import patch

import pytest

from src.backend.core.pass_quality import UNREAD_TEXT_MESSAGE
from src.backend.crew_ai import plan_check
from src.backend.crew_ai.element_identification import identify_elements
from src.backend.crew_ai.plan_check import (
    PlanMiss,
    checks_nothing,
    dropped_steps,
    missing_checks,
    only_adds,
    plan_misses,
    summary,
    unset_names,
    what_it_changed,
)
from src.backend.crew_ai.robot_code_normalizer import refuse_unfound_checks, rewrite_text_checks_whole_word


def _file(*steps: str, variables: str = "", extra: str = "", settings: str = "") -> str:
    return (f"*** Settings ***\nLibrary    Browser\n{settings}\n*** Variables ***\n${{url}}    https://x.test\n{variables}\n"
            "*** Test Cases ***\nT\n    New Page    ${url}\n" + "".join(f"    {step}\n" for step in steps) + extra)


def _step(keyword, value=None, locator=None, **more) -> dict:
    """A plan step as identify_elements hands it on: `found` only on a step that named an element."""
    return {"keyword": keyword, "step_description": f"Check: {keyword} it", "value": value, "locator": locator,
            "condition_expression": None, **({"found": True} if locator else {}), **more}


# ---------------------------------------------------------------------------
# checks_nothing (a real test on 29 Dec 2026: 16 prices read, none compared, green)
# ---------------------------------------------------------------------------

_ASKS = "Open https://x.test/check, sort by price low to high and check that the prices really go up"
_PRICES = ("Select Options By    id=sort    label    Low", "@{all}=    Get Elements    css=.price", "FOR    ${one}    IN    @{all}",
           "    ${text}=    Get Text    ${one}", "    Continue For Loop If    len($text.strip()) == 0", "END")
_PRICE_PLAN = [_step("Select Options By", "Low", "id=sort"), _step("Get Text", None, "css=.price", step_description="Get all prices")]


def test_a_test_that_compares_nothing_lacks_a_check():
    (miss,) = plan_misses(_file(*_PRICES), _PRICE_PLAN, _ASKS)
    assert miss.kind == "test without a check" and "check that the prices really go up" in miss.text
    assert plan_misses(_file(*_PRICES), _PRICE_PLAN) == []  # nobody said what was asked
    assert plan_misses(_file(*_PRICES), [], _ASKS) == []


@pytest.mark.parametrize("query", [
    "1. Open https://x.test/list\n2. Sort by price low to high\nExpected result: the prices go up",
    "Given I am on https://x.test/list\nWhen I sort by price low to high\nThen the prices go up",
])
def test_a_written_test_case_asks_for_its_check_too(query):
    (miss,) = plan_misses(_file(*_PRICES), _PRICE_PLAN, query)
    assert miss.kind == "test without a check" and "the prices go up" in miss.text
    assert plan_misses(_file(*_PRICES, "Should Be True    $all == sorted($all)"), _PRICE_PLAN, query) == []


@pytest.mark.parametrize("steps, plan, query", [
    ([*_PRICES, "Should Be True    $all == sorted($all)"], _PRICE_PLAN, _ASKS),
    (_PRICES, _PRICE_PLAN, "Open https://x.test/check and get all prices"),
    # it cannot pass: an element was not found
    (_PRICES, [*_PRICE_PLAN, _step("Get Text", None, None, found=False)], _ASKS),
    # it fails when nothing comes
    (["${p}=    Promise To Wait For Download", "Click    id=get", "${file}=    Wait For    ${p}"], [_step("Download", None, "id=get")],
     "Press Download and check that a file is downloaded"),
    (["${m}=    Get Text    id=m", f"Should Not Be Empty    ${{m}}    {UNREAD_TEXT_MESSAGE}"], [_step("Get Text", None, "id=m")],
     "Send the form and check the success message"),
    # nothing is read: the request's verb may be a click, and a check would need an address nobody proved
    *((["Click    id=buy", "Click    id=confirm"], [_step("Click", None, "id=buy"), _step("Click", None, "id=confirm")], query) for query in (
        "Open https://x.test, buy the first item and confirm the order", "Open https://x.test, add one item and validate the voucher SAVE10",
        "Open https://x.test and make sure to accept the cookies, then click Buy")),
])
def test_a_test_that_can_fail_or_need_not_is_no_finding(steps, plan, query):
    assert plan_misses(_file(*steps), plan, query) == [] and not checks_nothing(_file(*steps), plan, query)


def test_a_check_of_the_plan_that_is_missing_is_asked_for_alone():
    plan = [*_PRICE_PLAN, _step("Get Text", "Order placed", "id=m")]
    assert [miss.kind for miss in plan_misses(_file(*_PRICES, "${m}=    Get Text    id=m"), plan, _ASKS)] == ["missing check"]


_TOTAL = [_step("Get Text", None, "id=m")]


@pytest.mark.parametrize("line", [
    "IF    $m != 'Ready'    Fail    Wrong status", "IF    $m == 'Ready'    Log    ok    ELSE    Fail    Wrong status",
    "IF    $m == 'a'    Log    a    ELSE IF    $m == 'b'    BuiltIn.Fail    b    ELSE    Log    c",
    "IF    $m    Should Be Equal    ${m}    Ready", "IF    $m    Get Text    id=m    ==    Ready"])
def test_a_check_in_a_one_line_if_is_one(line):
    assert not checks_nothing(_file("${m}=    Get Text    id=m", line), _TOTAL, "check the status")


@pytest.mark.parametrize("line", [
    "IF    $m    Log    Fail", "IF    $m    Click    id=fail    ELSE    Log    Should be ready", "IF    $m    BREAK",
    "IF    $m != 'Ready'    Log    a    ELSE", "IF    $m == 'ELSE'    Log    Fail",
    # the sign stands in the next branch
    "IF    $m    Get Text    id=m    ELSE    Log    ==", "IF    $m    Get Text    id=m    ELSE IF    $n    Log    =="])
def test_any_other_one_line_if_is_none(line):
    assert checks_nothing(_file("${m}=    Get Text    id=m", line), _TOTAL, "check the status")


@pytest.mark.parametrize("line", [
    "Run Keywords    Should Be Equal    ${m}    Ready    AND    Log    checked", "Run Keywords    Log    a    AND    Get Text    id=m    ==    Ready",
    "Run Keywords    Log    a    AND    Fail    b", "BuiltIn.Run Keywords    Log    a    AND    BuiltIn.Should Be Equal    ${m}    Ready",
    "Run Keywords    Log    a\n    ...    AND    Should Be Equal    ${m}    Ready",
    "Run Keywords    Status Should Be Ready    Close Page",  # without an AND each cell is a keyword
    "IF    $n    Run Keywords    Log    a    AND    Should Be Equal    ${m}    Ready    ELSE    Log    b"])
def test_a_check_inside_run_keywords_is_one(line):
    assert not checks_nothing(_file("${m}=    Get Text    id=m", line), _TOTAL, "check the status")


@pytest.mark.parametrize("line", [
    "Run Keywords    Log    a    AND    Log    Should Be Equal", "Run Keywords    Get Text    id=m    AND    Log    ==",
    # caught, or run only when a condition says so
    "Run Keywords    Run Keyword And Ignore Error    Should Be Equal    ${m}    Ready    AND    Log    a",
    "Run Keywords    Run Keyword And Return Status    Fail    AND    Run Keyword And Warn On Failure    Fail",
    "Run Keyword And Ignore Error    Run Keywords    Should Be Equal    ${m}    Ready    AND    Log    a",
    "${ok}=    Run Keyword And Return Status    Run Keywords    Should Be Equal    ${m}    Ready    AND    Log    a",
    "Run Keywords    Run Keyword If    $n    Log    a    AND    Log    b",
    "Run Keywords", "Run Keywords    Log    a    AND"])  # no Robot test, and no error here
def test_any_other_run_keywords_is_none(line):
    assert checks_nothing(_file("${m}=    Get Text    id=m", line), _TOTAL, "check the status")


def test_a_planned_check_inside_run_keywords_counts_with_its_own_words_only():
    plan = [_step("Get Text", "Order placed", "id=m"), _step("Wait For Elements State", "visible", "id=box")]
    read = "${m}=    Get Text    id=m"
    assert missing_checks(_file(read, "Run Keywords    Should Be Equal    ${m}    Order placed    AND    Wait For Elements State    id=box    visible"), plan) == []
    assert missing_checks(_file(read, "Run Keywords    Log    Order placed    AND    Should Be True    1 == 1"), plan) == plan
    caught = "Run Keywords    Run Keyword And Ignore Error    Should Be Equal    ${m}    Order placed    AND    Wait For Elements State    id=box    visible"
    assert missing_checks(_file(read, caught), plan) == plan[:1]
    # both checks fail the test, the second one runs all the same
    soft = "Run Keywords    Run Keyword And Continue On Failure    Should Be Equal    ${m}    Order placed    AND    Wait For Elements State    id=box    visible"
    assert missing_checks(_file(read, soft), plan) == []
    fails = ("IF    $m != 'Order placed'", "    Run Keywords    Log    wrong    AND    Fail    wrong", "END")
    assert missing_checks(_file(read, *fails), plan) == plan[1:]


def test_to_wait_for_all_promises_without_one_is_no_check():
    read = "${m}=    Get Text    id=m"
    assert checks_nothing(_file(read, "Wait For All Promises"), _TOTAL, "check the total")
    for promise in ("Promise To    Wait For Response    **/total", "${p}=    Promise To Wait For Download"):
        assert not checks_nothing(_file(promise, read, "Wait For All Promises"), _TOTAL, "check the total")
    assert not checks_nothing(_file(read, "Wait For Response    **/total"), _TOTAL, "check the total")


def test_a_waiting_step_alone_is_no_check():
    code = _file("Wait For Load State    networkidle", "${m}=    Get Text    id=m")
    assert checks_nothing(code, [_step("Get Text", None, "id=m")], "check the total")


def test_the_line_that_stops_at_an_element_never_found_is_no_check():
    plan = [_step("Should Contain", "Order placed")]
    lines = ("${t}=    Get Text    id=m", "Wait For Elements State    xpath=//PLACEHOLDER_FOR_mum    hidden")
    stopped = refuse_unfound_checks(_file(*lines))
    assert stopped != _file(*lines) and missing_checks(stopped, plan) == missing_checks(_file(*lines), plan) == plan
    # a line of the test's own that only looks like it is one
    assert missing_checks(_file(*lines, "Should Not Contain    ${t}    PLACEHOLDER_FOR"), plan) == []


@pytest.mark.parametrize("steps, dropped", [
    (["${p}=    Promise To Wait For Download", "Click    id=get", "Wait For    ${p}"], False), (["Download    id=get"], False),
    (["Take Screenshot"], True)])
def test_a_download_step_is_taken_by_a_click(steps, dropped):
    assert bool(dropped_steps(_file(*steps), [_step("Download", None, "id=get")])) is dropped


# ---------------------------------------------------------------------------
# unset_names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("steps", [
    ["${x}=    Get Text    id=a", "Log    ${x}"],
    ["${x} =    Get Text    id=a", "Should Be True    len($x) > 0 and $X != ''"],
    ["@{rows}=    Get Elements    tr", "FOR    ${i}    ${row}    IN ENUMERATE    @{rows}", "    Log    ${i} ${row}", "END",
     "Log    ${rows}[0] ${rows[1]}"],
    ["${el}=    Get Element    id=a", "Log    ${el.name} ${el.name.upper()} ${el['k']}"],
    ["&{d}=    Create Dictionary    a=1", "Log    ${d.a} &{d} ${d}[a]"],
    ["Set Test Variable    ${x}    1", "Set Suite Variable    $y    2", "Set Global Variable    \\${z}    3", "Log    ${x}${y}${z}"],
    ["Run Keyword If    1 == 1    Set Test Variable    ${x}    1", "Log    ${x}"],
    ["VAR    ${x}    1", "Log    ${x}"],
    ["TRY", "    Click    id=a", "EXCEPT    AS    ${err}", "    Log    ${err}", "END"],
    ["IF    1 == 1    ${x}=    Set Variable    1    ELSE    ${x}=    Set Variable    2", "Log    ${x}"],
    ["IF    1 == 1    ${x}    Set Variable    1", "Log    ${x}"],
    ["${a}    ${b}=    Run Keyword And Ignore Error    Click    id=a", "Log    ${a} ${b}[1]"],
    ["${My Long_Name}=    Get Text    id=a", "Log    ${my_longname}"],
    ["Log    ${EMPTY}${SPACE}${SPACE * 3}${5}${1.5}${-1}${/}${:}${\\n}${None}${True}${CURDIR}${TEST NAME}${OUTPUT_DIR}"],
    ["Log    %{HOME} %{NLRF_SECRET_PW}", "Log    \\${not_a_name} costs $5", "Log    ${{ 1 + 1 }}"],
    ["Should Be True    '$x' != 'a'"],                                 # a `$x` inside a Python string is text
    ["FOR    ${n}    IN RANGE    3", "    ${last}=    Set Variable    ${n}", "END", "Log    ${last}"],
    ["[Setup]    Set Test Variable    ${user}    a", "Log    ${user}"],
    ["[Teardown]    Log    ${url}"],
])
def test_a_name_with_a_value_is_no_finding(steps):
    assert unset_names(_file(*steps)) == []


def test_names_a_user_keyword_gets_are_set():
    own = ("\n*** Keywords ***\nBuy ${amount} of ${what:\\w+}\n    [Arguments]    ${loc}    ${wait}=${url}    @{rest}\n"
           "    Log    ${amount} ${what} ${loc} ${wait} ${rest}\n    [Return]    ${loc}\n")
    assert unset_names(_file("Buy 2 of shoes    id=a", extra=own)) == []
    assert unset_names(_file("Buy 2 of shoes    id=a", extra=own.replace("Log    ${amount}", "Log    ${amonut}"))) == ["${amonut}"]


@pytest.mark.parametrize("steps, names", [
    (["${price}=    Get Text    id=a", "Should Contain    ${prcie}    5"], ["${prcie}"]),
    (["${price}=    Get Text    id=a", "Should Be True    'a' in $prcie and $prcie != ''"], ["$prcie"]),
    (["Click    ${login_btn}", "Click    ${login_btn}", "Log    a ${other} b"], ["${login_btn}", "${other}"]),
    (["IF    ${fonud}", "    Click    id=a", "END"], ["${fonud}"]),
    (["${x}=    Get Text    id=a", "[Teardown]    Log    ${y}"], ["${y}"]),
])
def test_a_name_nothing_sets_is_found(steps, names):
    assert unset_names(_file(*steps)) == names


def test_a_name_set_in_another_test_is_not_set_here():
    code = _file("${x}=    Get Text    id=a", extra="U\n    Log    ${x}\n")
    assert unset_names(code) == ["${x}"]


@pytest.mark.parametrize("setting", ["Resource    common.resource", "Variables    data.py"])
def test_a_file_that_imports_names_is_not_judged(setting):
    assert unset_names(_file("Log    ${from_there}", settings=setting + "\n")) == []


# ---------------------------------------------------------------------------
# dropped_steps
# ---------------------------------------------------------------------------

_CLICK = _step("Click", locator='css=button[data-id="go"]')


@pytest.mark.parametrize("steps, variables", [
    (['Click    css=button[data-id="go"]'], ""),
    (["Click    button[data-id='go']"], ""),                          # other quotes, no prefix
    (["Click    ${b}"], '${b}    css=button[data-id="go"]\n'),
    (["Click    ${b}"], '${tag}    button\n${b}    css=${tag}[data-id="go"]\n'),
    (['Click    id=form >> css=button[data-id="go"]'], ""),           # in a chain
    (['Click    iframe#shop >>> button[data-id="go"]'], ""),          # behind a frame
    (['Click With Options    button[data-id="go"]    clickCount=2'], ""),
    (['Run Keyword If    1 == 1    Click    button[data-id="go"]'], ""),
    (['IF    1 == 1    Click    button[data-id="go"]'], ""),
    (['Wait Until Keyword Succeeds    3x    1s    Click    button[data-id="go"]'], ""),
    (["Click    text=Go"], ""),                                       # another locator for the same click: the click is there
])
def test_a_step_the_test_takes_is_no_finding(steps, variables):
    assert dropped_steps(_file(*steps, variables=variables), [_CLICK]) == []


@pytest.mark.parametrize("steps, variables", [
    ([], ""),
    ([], '${b}    css=button[data-id="go"]\n'),                       # declared, never used
    (['Wait For Elements State    button[data-id="go"]    visible'], ""),  # looked at, not clicked
    (['${t}=    Get Text    button[data-id="go"]'], ""),
])
def test_a_dropped_step_is_found(steps, variables):
    assert dropped_steps(_file(*steps, variables=variables), [_CLICK]) == [_CLICK]


def test_two_steps_on_one_element_need_that_element_once():
    """Shortest right tests differ from the plan's step count (a click that also focuses); the element is what counts."""
    plan = [_step("Click", locator="id=q"), _step("Fill Text", "Red", "id=q")]
    assert dropped_steps(_file("Fill Text    id=q    Red"), plan) == []
    assert dropped_steps(_file("Click    id=q"), plan) == []          # stated limit: the typed value is not judged


def test_reading_an_element_the_test_types_into():
    plan = [_step("Fill Text", "Red", "id=q"), _step("Get Text", None, "id=q")]
    assert dropped_steps(_file("${t}=    Get Text    id=q"), plan) == [plan[0]]
    assert dropped_steps(_file("Fill Text    id=q    Red"), plan) == [plan[1]]


@pytest.mark.parametrize("written", ["id=q", "\\#q", "css=#q", "[id='q']", "xpath=//input[@id='q']", "input#q"])
def test_the_spellings_of_an_id_are_one_element(written):
    assert dropped_steps(_file(f"Click    {written}"), [_step("Click", locator="id=q")]) == []


def test_an_id_is_not_found_inside_a_longer_one():
    plan = [_step("Click", locator="id=q"), _step("Click", locator="id=q-2")]
    assert dropped_steps(_file("Click    id=q-2"), plan) == [plan[0]]


@pytest.mark.parametrize("plan, step", [
    (_step("Fill Text", "{{PW}}", "id=pw"), "Fill Secret    id=pw    %NLRF_SECRET_PW"),
    (_step("Press Keys", "Enter", "id=q"), "Press Keys    id=q    Enter"),
    (_step("Press Key", "Enter", "id=q"), "Keyboard Key    press    Enter"),
    (_step("Select Options By", "Red", "id=color-ts", select_id="color"), "Select Options By    id=color    label    Red"),
    (_step("Get Element Count", "20", "li"), "@{rows}=    Get Elements    li"),
    (_step("Click", locator="css=.agree"), "Check Checkbox    id=agree    force=True"),   # a box is ticked or clicked
    (_step("Uncheck Checkbox", locator="css=.agree"), "Click    text=I agree"),
    (_step("Upload File By Selector", "/a/cv.pdf", "id=cv"), "${p}=    Promise To Upload File    /a/cv.pdf"),
    (_step("Hover", locator="id=menu"), "Mouse Move Relative To    text=Menu    5    5"),
    (_step("Click", locator="id=gone", found=False), "Log    a"),     # not found: the locator is no locator
    (_step("Should Contain", "a", "id=a"), "Log    a"),               # the third rule's business
])
def test_other_ways_to_take_the_step(plan, step):
    assert dropped_steps(_file(step), [plan]) == []


@pytest.mark.parametrize("plan, steps", [
    (_step("Select Options By", "label    Blue", "css=#color-ts-control", select_id="color"),
     ["Evaluate JavaScript    id=color    (el) => { const opt = Array.from(el.options).find(o => o.text.trim() === 'Blue'); "
      "if (opt && el.tomselect) el.tomselect.setValue(opt.value); }"]),
    (_step("Select Options By", "label    Blue", "xpath=//label[normalize-space()='Zone']/following::div[1]", select_id=None),
     ["Evaluate JavaScript    ${zone}    (el) => { const sel = el.closest('.ts-wrapper'); }"]),
    (_step("Select Options By", "ConfigAM", "iframe[id=\"main\"] >>> [role='button']"),
     ["Click    iframe[id=\"main\"] >>> [role='button']", "Click    iframe[id=\"main\"] >>> text=ConfigAM"]),
    (_step("Fill Text", "2026-07-01", "id=from"),
     ["Evaluate JavaScript    id=from    (el) => { const fp = el._flatpickr; if (fp) fp.setDate('2026-07-01', true); }"]),
    (_step("Click", None, "input[type=\"file\"]"), ["Upload File By Selector    input[type=\"file\"]    ${CURDIR}${/}a.csv"]),
    (_step("Click", None, "id=agree"), ["Check Checkbox    id=agree    force=True"]),
    (_step("Fill Text", "SAVE10", "id=code", condition_type="IF", condition_value="${total} > 100"),
     ["${total}=    Get Text    id=t", "Run Keyword If    ${total} > 100    Fill Text    id=code    SAVE10"]),
    (_step("Get Text", "September 2026", "id=month", loop_type="UNTIL"),
     ["FOR    ${attempt}    IN RANGE    50", "    ${m}=    Get Text    id=month",
      "    ${reached}=    Run Keyword And Return Status    Should Contain    ${m}    September 2026    ignore_case=True",
      "    IF    ${reached}    BREAK", "END", "Should Contain    ${m}    September 2026    ignore_case=True"]),
    (_step("Get Classes", "invalid", "id=email"), ["Get Classes    id=email    contains    is-invalid"]),
    (_step("Get Text", None, "ol > li", element_type="collection"),
     ["@{rows}=    Get Elements    ol > li", "FOR    ${row}    IN    @{rows}", "    ${t}=    Get Text    ${row}", "END"]),
    (_step("Click", locator="xpath=//a[1]"), ["Click    //a[1]"]),
])
def test_the_templates_of_the_writers_prompt_hold_their_step(plan, steps):
    zone = "${zone}    xpath=//label[normalize-space()='Zone']/following::div[1]\n"
    assert plan_misses(_file(*steps, variables=zone), [plan]) == []


def test_a_selector_prefix_holds_the_frame_part():
    plan = [_step("Click", locator="iframe#pay >>> id=go")]
    assert dropped_steps(_file("Set Selector Prefix    iframe#pay >>>", "Click    id=go"), plan) == []


def test_a_step_in_the_files_own_keyword_is_taken():
    own = "\n*** Keywords ***\nPrice\n    [Arguments]    ${loc}\n    ${t}=    Get Text    ${loc}\n    RETURN    ${t}\n"
    assert dropped_steps(_file("${p}=    Price    id=p", extra=own), [_step("Get Text", None, "id=p")]) == []


# ---------------------------------------------------------------------------
# missing_checks
# ---------------------------------------------------------------------------

_READ = "${t}=    Get Text    id=a"


@pytest.mark.parametrize("value, steps", [
    ("Order placed", [_READ, "Should Contain    ${t}    Order placed"]),
    ("Order placed", [_READ, "Should Match Regexp    ${t}    (?i)(?<![0-9a-z_])Order[^\\\\S\\\\r\\\\n]+placed(?![0-9a-z_])"]),
    ("Order placed", ["Get Text    id=a    *=    Order placed"]),
    ("Order placed", ["Wait For Elements State    id=a >> text=Order placed    visible"]),
    ("Order placed", [_READ, "${want}=    Set Variable    Order placed", "Should Be Equal    ${t}    ${want}"]),
    ("Order placed", [_READ, "Run Keyword If    'Order placed' not in $t    Fail    wrong text"]),
    ("Order placed", [_READ, "IF    'Order placed' not in $t", "    Fail    wrong text", "END"]),
    ("Order placed", [_READ, "Should Contain    ${t}    ${WANT}"]),
    ("Red Blue", [_READ, "FOR    ${w}    IN    Red    Blue", "    Should Contain    ${t}    ${w}", "END"]),
    ("Red Blue", [_READ, "@{all}=    Create List    Red    Blue", "FOR    ${w}    IN    @{all}",
                  "    Should Contain    ${t}    ${w}", "END"]),
    ("₹1,299.00", [_READ, "${n}=    Evaluate    float($t.replace(',', '').strip('₹'))", "Should Be True    $n == 1299"]),
    ("$29.99", [_READ, "Should Match Regexp    ${t}    \\\\$29[.]99"]),
    ("20 items", [_READ, "Should Match Regexp    ${t}    ^\\\\d+ items$"]),   # written another way: a check stands
    ("contains today's date", [_READ, "${ok}=    Evaluate    bool($t)", "Should Be True    ${ok}"]),
    ("{{USER}}", [_READ, "Should Contain    ${t}    %{NLRF_SECRET_USER}"]),
])
def test_a_check_that_stands_is_no_finding(value, steps):
    code = _file(*steps, variables="${WANT}    Order placed\n")
    assert missing_checks(code, [_step("Get Text", value, "id=a")]) == []


@pytest.mark.parametrize("steps", [
    [_READ],
    [_READ, "Log    Order placed"],
    [_READ, "Should Not Be Empty    ${t}"],
    [_READ, "Run Keyword And Ignore Error    Should Contain    ${t}    Order placed"],
    [_READ, "${ok}=    Run Keyword And Return Status    Should Contain    ${t}    Order placed", "Log    ${ok}"],
    [_READ, "${s}=    Get Text    id=b", "Should Contain    ${s}    Something else"],   # a check of another element
    [_READ, "IF    'Order placed' in $t", "    Log    fine", "END"],
])
def test_a_dropped_check_is_found(steps):
    plan = [_step("Get Text", "Order placed", "id=a")]
    assert missing_checks(_file(*steps), plan) == plan


@pytest.mark.parametrize("step", [
    _step("Get Text", "product_price", "id=a"),                       # a name to keep it under
    _step("Get Text", None, "id=a"),
    _step("Get Text", "${paragraph_text}", "id=a"),
    _step("Get Selected Options", "label", "id=a"),
    _step("Get Attribute", "title", "id=a"),
    _step("Fill Text", "Order placed", "id=a"),
    _step("Get Text", "Order placed", "id=a", found=False),           # not found: withheld, the page says so already
    _step("Should Be True", None, condition_expression="len($t) > 0"),
    _step("Should Be True", None, condition_expression="contains an arrival date"),
])
def test_a_step_that_names_no_text_to_check(step):
    assert missing_checks(_file(_READ), [step]) == []


@pytest.mark.parametrize("keyword", ["Get Text", "Get Texts", "Get Title", "Get Url", "Get Element Count", "Get Selected Options"])
@pytest.mark.parametrize("value", ["price", "Product Name", "productName", "precio del primer producto", "₹1,299", "3"])
def test_a_read_checks_its_value_only_when_the_plan_says_so(keyword, value):
    """The plan also puts the name of what it reads in `value`: "Get the product name", `Product Name`. A check of those
    words fails on the right page."""
    step = _step(keyword, value, "id=a", step_description="Get the product name")
    assert missing_checks(_file(_READ), [step]) == []
    asks = {**step, "step_description": "Verify the product name"}
    assert missing_checks(_file(_READ), [asks]) == [asks]


def test_a_should_step_is_a_check_by_its_keyword():
    named, one_word = (_step("Should Contain", value, step_description="The message") for value in ("Order placed", "message"))
    assert missing_checks(_file(_READ), [named, one_word]) == [named]


def test_a_long_run_of_backslashes_takes_no_time():
    """A model that repeats itself writes them, in the plan or in the test: 30,000 took 2 seconds, with the server waiting."""
    run = "\\" * 40_000
    plan = [_step("Get Text", f"Order {run}1 placed", "id=a")]
    start = time.perf_counter()
    assert missing_checks(_file(_READ), plan) == plan
    assert missing_checks(_file(_READ, f"Should Contain    ${{t}}    Order {run}1 placed"), plan) == []
    assert time.perf_counter() - start < 1


def test_a_condition_step_names_what_it_compares():
    plan = [_step("Get Text", None, "id=a"), _step("Should Be True", condition_expression="'undefined' not in ${t} and float(${t}) < 500")]
    assert missing_checks(_file(_READ), plan) == [plan[1]]
    assert missing_checks(_file(_READ, "Should Be True    float($t) < 500 and 'undefined' not in $t"), plan) == []
    assert missing_checks(_file(_READ, "Should Not Contain    ${t}    undefined", "Should Be True    float($t) < 500"), plan) == []


def test_a_selected_option_is_checked_without_its_kind():
    plan = [_step("Get Selected Options", "label=Dark Red", "id=a")]
    assert missing_checks(_file("Get Selected Options    id=a    label    ==    Dark Red"), plan) == []
    assert missing_checks(_file("${o}=    Get Selected Options    id=a    label"), plan) == plan


def test_a_visibility_step_needs_a_check_of_that_element():
    plan = [_step("Wait For Elements State", "visible", "id=a")]
    assert missing_checks(_file("Wait For Elements State    id=a    visible    timeout=10s"), plan) == []
    assert missing_checks(_file(_READ, "Should Contain    ${t}    Hello"), plan) == []   # its text was checked: it is there
    assert missing_checks(_file("Click    id=a"), plan) == plan


def test_the_second_check_of_an_element_may_be_the_missing_one():
    plan = [_step("Get Text", "Red", "id=a"), _step("Get Text", "Blue", "id=a")]
    assert missing_checks(_file(_READ, "Should Contain    ${t}    Red"), plan) == [plan[1]]


# ---------------------------------------------------------------------------
# One description, two elements (two checks with different texts)
# ---------------------------------------------------------------------------

def _upload_plan():
    """The plan as the assembler and the gate get it: built, found and merged by identify_elements."""
    area = "upload result area"
    plan = [{"keyword": "New Page", "value": "https://x.test", "step_description": "Open the page"},
            *({"keyword": "Get Text", "element_description": area, "value": text, "step_description": f"Verify the page shows {text}"}
              for text in ("File Uploaded!", "Apache-2.0"))]
    found = {"elem_1": {"found": True, "best_locator": "id=content >> h3"}, "elem_2": {"found": True, "best_locator": "id=uploaded-files"}}
    steps = identify_elements(plan, "q", run_tool=lambda *_: {"status": "success", "locator_mapping": found})["steps"]
    assert [step.get("locator") for step in steps] == [None, "id=content >> h3", "id=uploaded-files"]
    return steps


_HEAD, _NAME = "${a}=    Get Text    id=content >> h3", "${b}=    Get Text    id=uploaded-files"
_HEAD_OK, _NAME_OK = "Should Contain    ${a}    File Uploaded!", "Should Contain    ${b}    Apache-2.0"


@pytest.mark.parametrize("steps", [
    [_HEAD, _HEAD_OK, _NAME, _NAME_OK],
    ["Get Text    id=content >> h3    *=    File Uploaded!", "Get Text    id=uploaded-files    *=    Apache-2.0"],
    # the two steps read alike, so a writer may make both checks on one of the elements
    ["${a}=    Get Text    id=content >> h3", _HEAD_OK, "Should Contain    ${a}    Apache-2.0"],
    ["${b}=    Get Text    id=uploaded-files", "Should Contain    ${b}    File Uploaded!", _NAME_OK],
    ["${a}=    Get Text    id=content >> h3", _HEAD_OK, "Should Match Regexp    ${a}    \\\\w+-\\\\d"],  # written another way
])
def test_both_checks_of_one_description_stand(steps):
    assert plan_misses(_file(*steps), _upload_plan()) == []


@pytest.mark.parametrize("steps, missing, added", [
    ([_HEAD, _HEAD_OK], 2, [_NAME, _NAME_OK]),
    ([_NAME, _NAME_OK], 1, [_HEAD, _HEAD_OK]),
    ([_HEAD, _HEAD_OK, _NAME], 2, [_NAME_OK]),
])
def test_the_one_check_of_two_that_is_left_out_is_found_and_repaired(steps, missing, added):
    plan = _upload_plan()
    test = _file(*steps)
    assert missing_checks(test, plan) == [plan[missing]]
    assert [miss.kind for miss in plan_misses(test, plan)] == ["missing check"]
    repaired = _file(*steps, *added)
    assert only_adds(test, repaired) and plan_misses(repaired, plan) == []


def test_a_test_without_either_check_misses_both():
    plan = _upload_plan()
    assert dropped_steps(_file("Click    id=a"), plan) == missing_checks(_file("Click    id=a"), plan) == plan[1:]


def test_a_hover_is_not_taken_by_the_read_of_the_same_description():
    menu = {"element_description": "Products menu"}
    plan = [_step("Hover", locator="id=menu", **menu), _step("Get Text", None, "css=.label", **menu)]
    assert dropped_steps(_file("Hover    id=menu", "${t}=    Get Text    css=.label"), plan) == []
    assert dropped_steps(_file("${t}=    Get Text    css=.label"), plan) == [plan[0]]


def test_a_plan_that_branches_is_checked_by_its_branch():
    plan = [_step("Get Text", None, "id=a"),
            _step("Should Contain", "Sold out", condition_type="IF", condition_value="Sold out")]
    assert missing_checks(_file(_READ, "IF    'Sold out' in $t", "    Click    id=b", "END"), plan) == []


def test_a_file_with_its_own_keywords_is_not_judged():
    own = "\n*** Keywords ***\nVerify Order\n    Get Text    id=a    ==    Order placed\n"
    assert missing_checks(_file("Verify Order", extra=own), [_step("Get Text", "Order placed", "id=a")]) == []


# ---------------------------------------------------------------------------
# plan_misses, summary
# ---------------------------------------------------------------------------

def test_a_long_number_in_the_whole_word_form_is_the_plans_number():
    plan = [_step("Get Text", "299792458", "id=c", step_description="Verify the value is 299792458")]
    written = _file("${t}=    Get Text    id=c", "Should Contain    ${t}    299792458")
    test = rewrite_text_checks_whole_word(written)
    assert "792[^" in test and plan_misses(test, plan, "check that c is 299792458") == []


def test_a_miss_says_what_to_add_in_the_plans_words():
    plan = [_step("New Page", "https://x.test"), _step("Fill Text", "{{PW}}", "id=pw"), _step("Click", locator="id=go"),
            _step("Get Text", "Order placed", "id=a")]
    misses = plan_misses(_file(_READ, "Log    ${tt}"), plan)
    assert [miss.kind for miss in misses] == ["name without a value", "dropped step", "dropped step", "missing check"]
    assert "${tt}" in misses[0].text
    assert all(part in misses[1].text for part in ('"Check: Fill Text it"', "(keyword Fill Text", "id=pw", "{{PW}}",
                                                        'after "Check: New Page it"'))
    assert "id=go" in misses[2].text and 'after "Check: Fill Text it"' in misses[2].text
    assert '"Check: Get Text it"' in misses[3].text and "Order placed" in misses[3].text


def test_a_secret_reaches_the_repair_as_its_name_only():
    miss = plan_misses(_file(_READ), [_step("Get Text", "Hello %{NLRF_SECRET_USER}", "id=a")])[0]
    assert "Hello {{USER}}" in miss.text and "NLRF_SECRET" not in miss.text


@pytest.mark.parametrize("code, steps", [("", [_CLICK]), ("  \n", [_CLICK]), (None, [_CLICK]), (_file(), []), (_file(), None)])
def test_nothing_to_compare_is_no_finding(code, steps):
    assert plan_misses(code, steps) == []


def test_a_reader_that_fails_costs_nothing(caplog):
    with patch.object(plan_check, "_parse", side_effect=RuntimeError("boom")), caplog.at_level(logging.WARNING):
        assert plan_misses(_file(), [_CLICK]) == []
    assert "(signal: plan-check-failed)" in caplog.text


def test_the_summary_for_the_log_holds_kinds_only():
    misses = [PlanMiss("missing check", "says Hunter2"), PlanMiss("missing check", "b"), PlanMiss("dropped step", "c")]
    assert summary(misses) == "2 missing check, 1 dropped step"


# ---------------------------------------------------------------------------
# only_adds
# ---------------------------------------------------------------------------

_STEPS = ["Wait For Elements State    id=z    visible", "Click    id=buy", _READ, "Click    id=buy"]
_PASSED = _file(*_STEPS, variables="${loc}    id=a\n")


@pytest.mark.parametrize("old, new", [
    ("", ""),
    ("    Click    id=buy\n    ${t}", "    Click    id=buy\n    Fill Text    id=q    a\n    ${t}"),
    (_READ + "\n", _READ + "\n    Should Contain    ${t}    Order placed\n"),
    ("${loc}    id=a\n", "${loc}    id=a\n${want}    Order placed\n"),
    ("Library    Browser\n", "Library    String\nLibrary    Browser\nLibrary    Collections\n"),
    ("id=z    visible", "id=z  visible    # it shows"),
    ("${loc}    id=a\n", "\n# the message\n${loc}\tid=a\n"),
    ("\n", "\r\n"),
])
def test_a_repair_that_only_adds(old, new):
    assert only_adds(_PASSED, _PASSED.replace(old, new))


@pytest.mark.parametrize("old, new", [
    ("${loc}    id=a", "${loc}    id=b"),
    ("Get Text    id=a", "Get Text    id=b"),
    ("    Wait For Elements State    id=z    visible\n", ""),
    ("    Wait For Elements State", "    # Wait For Elements State"),
    ("id=z    visible", "id=z    visible    timeout=1s"),
    ("    Click    id=buy\n    ${t}", "    ${t}"),                                         # one of two equal lines
    (_READ + "\n    Click    id=buy", "Click    id=buy\n    " + _READ),                    # the order
    ("    Wait For", "    IF    1 == 2\n        Wait For"),
    ("Library    Browser", "Library    Browser    timeout=1s"),
])
def test_a_repair_that_changes_a_line(old, new):
    changed = _PASSED.replace(old, new) + "    Should Contain    ${t}    Order placed\n"
    assert changed.count(old) < _PASSED.count(old) or old in new
    assert not only_adds(_PASSED, changed)


@pytest.mark.parametrize("line, repaired, taken", [
    ("Should Contain    ${tt}    Order placed", "Should Contain    ${t}    Order placed", True),
    ("Should Contain    ${tt}[0]    Order placed", "Should Contain    ${t}[0]    Order placed", True),
    ("Should Be True    'a' in $tt and $TT != ''", "Should Be True    'a' in $t and $t != ''", True),
    ("Should Contain    ${tt}    Order placed", "Should Contain    ${t}    Order", False),
    ("Should Contain    ${tt}    Order placed", "Log    ${t}", False),
    ("Should Contain    ${tt}    Order placed", "", False),
    ("Should Contain    ${tt}    ${t}", "Should Contain    ${t}    ${loc}", False),                 # the other name of the line
])
def test_a_name_nothing_sets_may_change_and_no_more(line, repaired, taken):
    before = _file(_READ, line, variables="${loc}    id=a\n")
    assert only_adds(before, _file(_READ, repaired, variables="${loc}    id=a\n")) is taken
    assert only_adds(before, before.replace("${loc}    id=a\n", "${loc}    id=a\n${tt}    Order placed\n"))  # it got its value
    assert not only_adds(before, _file(_READ.replace("id=a", "id=b"), repaired, variables="${loc}    id=a\n"))  # `t` is no `tt`


_BUY, _BOX, _MENU = _step("Click", locator="id=buy"), _step("Check Checkbox", locator="id=box"), _step("Click", locator="id=menu")


@pytest.mark.parametrize("plan, written, added, taken", [
    ([_BUY], ["Click    ${b}"], ["Click    ${b}"], False),                      # a second order
    ([_BUY], ["Click    ${b}"], ["Click    css=#buy"], False),                  # written another way
    ([_BUY], ["Click    ${b}"], ["IF    1 == 1", "    Click    id=buy", "END"], False),
    ([_BOX], ["Click    id=box"], ["Click    id=box"], False),                  # it unticks the box
    ([_step("Fill Text", "a", "id=q")], ["Fill Text    id=q    a"], ["Fill Text    id=q    b"], False),
    ([_BUY, _BUY], ["Click    ${b}"], ["Click    ${b}"], True),                 # the plan takes it twice
    ([_BUY], [], ["Click    ${b}"], True),                                      # the step that was left out
    ([_BUY], ["Click    ${b}", "Click    ${b}"], ["Log    a"], True),           # twice before the repair too
    ([_MENU, _step("Click", locator="id=menu >> text=Log out")], ["Click    id=menu"], ["Click    id=menu >> text=Log out"], True),
    # a drop-down without a <select> takes two lines: more of them only for a step that was left out
    ([_BUY, _step("Select Options By", "text=Yes", "id=b")], ["Click    id=buy"], ["Click    id=b", "Click    text=Yes"], True),
    ([_BUY], ["Click    id=a", "Click    text=Yes"], ["Click    id=b", "Click    text=Yes"], False),
    ([_BUY], ["Fill Text    id=a    X", "Keyboard Key    press    Enter"], ["Fill Text    id=b    X", "Keyboard Key    press    Enter"], True),
    ([_step("Get Text", "Saved", "id=m")], ["${m}=    Get Text    id=m"], ["${n}=    Get Text    id=m"], True),  # a read does nothing
    ([_step("Hover", locator="id=m"), _step("Get Text", "Saved", "id=m")], ["Hover    id=m"], ["${m}=    Get Text    id=m"], True),
])
def test_a_repair_takes_no_action_more_often_than_the_plan(plan, written, added, taken):
    check = ["${t}=    Get Text    id=t", "Should Contain    ${t}    Order placed"]
    before, after = (_file(*steps, variables="${b}    id=buy\n") for steps in (written, [*written, *added, *check]))
    assert only_adds(before, after, plan) is taken
    assert only_adds(before, after) and only_adds(before, after, None)  # without a plan no action is one too many


# --- what an added line may be: a repair of a passing test must not switch off, skip or repeat what stood there ----------

_ACTIVE = ["${s}=    Get Text    id=state", "Should Contain    ${s}    Active", "Click    id=buy", "${m}=    Get Text    id=m"]
_SAVED = "Should Contain    ${m}    Saved"
_WANTS = [_step("Get Text", "Active", "id=state"), _BUY, _step("Get Text", "Saved", "id=m")]


def _repaired(*lines, at=None, plan=_WANTS, before=_ACTIVE, **parts):
    """Is `before` with `lines` put in at place `at` (at the end by default) taken?"""
    at = len(before) if at is None else at
    return only_adds(_file(*before), _file(*before[:at], *lines, *before[at:], **parts), plan)


@pytest.mark.parametrize("lines", [
    [_SAVED],
    ["Get Text    id=m    *=    Saved", "Get Element Count    css=.row    ==    3", "Wait For Elements State    id=m    visible"],
    ["${n}=    Evaluate    len($m)", "Should Be True    $n > 0", "Log    ${n}"],
    ["@{rows}=    Get Elements    css=.row", "Length Should Be    ${rows}    3"],
    ["Should Contain", "...    ${m}", "...    Saved"],
    ["IF    'Saved' not in $m", "    Fail    not saved", "END"],
    ["IF    $m == ''", "    Should Contain    ${s}    Active", "ELSE", "    Should Contain    ${m}    Saved", "END"],
    ["[Documentation]    What it checks"],
    # "the range is 7 days long" in Robot's own words
    ["${from}    ${to}=    Split String    ${m}    -", "${a}=    Convert Date    ${from}    datetime    date_format=%m/%d/%Y",
     "${days}=    Subtract Date From Date    ${to}    ${from}    date1_format=%m/%d/%Y    date2_format=%m/%d/%Y",
     "${b}=    Add Time To Date    ${a}    6 days", "${c}=    Subtract Time From Date    ${b}    1 day", "Should Be Equal As Numbers    ${days}    518400"],
    # a check of every row needs its loop
    ["@{rows}=    Get Elements    css=.row", "FOR    ${row}    IN    @{rows}", "    ${t}=    Get Text    ${row}",
     "    IF    $t == ''", "        BREAK", "    END", "    Should Contain    ${t}    Saved", "END"],
    ["FOR    ${row}    IN    a    b", "    Exit For Loop If    $row == ''", "    Log    ${row}", "END"],
    [_SAVED, "Close Browser"],
])
def test_an_added_line_that_only_looks_is_taken(lines):
    assert _repaired(*lines)


@pytest.mark.parametrize("lines, at", [
    # the old check still stands there, and never runs
    (["Pass Execution    done"], 1),
    (["Skip"], 1),
    (["Run Keyword If    True    Pass Execution    done"], 1),
    (["IF    True", "    Pass Execution    done", "END"], 1),
    (["FOR    ${i}    IN    a", "    Pass Execution    done", "END"], 1),
    (["BREAK"], 1),
    (["[Tags]    robot:skip"], 0),
    (["[Template]    Log"], 0),
    (["*** Comments ***"], 1),
    (["*** Keywords ***"], 1),
    (["WHILE    True", "    Log    a", "END"], 1),
    # it reads something else
    (["${s}=    Set Variable    Active"], 1),
    (["${S}=    Get Text    id=other"], 1),
    (["FOR    ${s}    IN    Active", "    Log    ${s}", "END"], 1),
    (["Append To List    ${s}    Active"], 1),
    (["IF    True    ${s}=    Set Variable    Active"], 1),
    (["VAR    ${s}    Active"], 1),
    (["Go To    https://y.test"], 0),
    (["Close Browser"], 1),
    (["...    msg=no"], 2),  # it goes on the old check
    # it runs what the plan has once
    (["Run Keyword    Click    id=buy"], 4),
    (["Run Keyword If    True    Click    id=buy"], 4),
    (["IF    True    Click    id=buy"], 4),
    (["Evaluate JavaScript    id=buy    (el) => el.click()"], 4),
    (["FOR    ${i}    IN    a    b", "    Click    id=buy-${i}", "END"], 4),
    # an action nobody planned
    (["Click    text=Buy now"], 4),
    (["Click    text=Cancel order"], 2),
    (["Keyboard Key    press    Enter"], 4),
    (["Go Back"], 4),
    (["Fail    never"], 4),
    (["Some Keyword    a"], 4),
])
def test_an_added_line_that_can_switch_off_what_stood_there_is_not(lines, at):
    assert not _repaired(*lines, at=at)
    assert not only_adds(_file(*_ACTIVE), _file(*_ACTIVE[:at], *lines, *_ACTIVE[at:], _SAVED), _WANTS)


@pytest.mark.parametrize("after, said", [
    ([*_ACTIVE, _SAVED], ""),
    ([_ACTIVE[0], _ACTIVE[2], _ACTIVE[3], _SAVED], "is gone or changed: should contain"),
    ([*_ACTIVE[:3], _ACTIVE[3].replace("Get Text    id=m", "Get Property    id=m    value"), _SAVED], "is gone or changed: get text"),
    ([*_ACTIVE, _SAVED, "Pass Execution    done"], "may not be added: pass execution"),
    ([*_ACTIVE, _SAVED, "Click    id=x", "Click    id=y"], "may not be added: click"),
    ([*_ACTIVE, "Click    id=buy", _SAVED], "may not be added: click"),
])
def test_what_a_refused_repair_changed(after, said):
    assert what_it_changed(_file(*_ACTIVE), _file(*after), _WANTS) == said
    assert only_adds(_file(*_ACTIVE), _file(*after), _WANTS) is (said == "")


@pytest.mark.parametrize("line", [
    "Fill Text    id=pw    hunter2", "Fill Text    txt=hunter2    selector=id=pw", "${pw}=    Set Variable    hunter2", "VAR    ${pw}    hunter2",
    "Keyboard Input    insertText    hunter2", "Press Keys    id=pw    hunter2", "Should Be Equal    ${s}    hunter2",
    "IF    $s    Fill Text    id=pw    hunter2", "New Page    https://bob:hunter2@x.test",
])
def test_the_named_line_never_holds_a_typed_text(line):
    before = _file(line)
    assert what_it_changed(before, before.replace("hunter2", "x")).startswith("is gone or changed: ")
    assert "hunter2" not in what_it_changed(before, before.replace("hunter2", "x")) + what_it_changed(_file(), before)


def test_a_variables_row_is_named_without_its_value():
    before = _file(variables="${pw}    hunter2\n")
    assert what_it_changed(before, before.replace("hunter2", "x")) == "is gone or changed: ${pw}"


def test_an_action_taken_twice_has_no_single_line_to_name():
    assert what_it_changed(_file("Click    id=buy"), _file("Click    id=buy", "Click    css=#buy", _READ), [_BUY, _MENU]) == "takes an action of the plan once more"


@pytest.mark.parametrize("opens, closes", [
    (["IF    False"], ["END"]), (["IF    True", "    Log    a", "ELSE"], ["END"]), (["FOR    ${i}    IN    @{EMPTY}"], ["END"]),
    (["WHILE    False"], ["END"]), (["TRY"], ["EXCEPT", "    Log    a", "END"]), (["GROUP    x"], ["END"]),
])
def test_an_old_line_in_a_new_block_is_refused_at_the_same_indent(opens, closes):
    after = _file(_ACTIVE[0], *opens, _ACTIVE[1], *closes, *_ACTIVE[2:], _SAVED)
    assert not only_adds(_file(*_ACTIVE), after, _WANTS)


@pytest.mark.parametrize("old, added, taken", [
    # an old block: a new one beside or in it, whichever END is the old one
    (["IF    $m", "    Log    a", "END"], (3, ["IF    'Saved' not in $m", "    Fail    no", "END"]), True),
    (["IF    $m", "    Log    a", "END"], (0, ["IF    'Saved' not in $m", "    Fail    no", "END"]), True),
    (["IF    $m", "    Log    a", "END"], (2, ["    IF    'Saved' not in $m", "        Fail    no", "    END"]), True),
    (["IF    $m", "    Log    a", "END"], (2, ["ELSE", "    Log    b"]), False),
    (["IF    $m", "    Log    a", "END"], (1, ["    IF    False", "        Log    b", "    ELSE"]), False),
    (["FOR    ${i}    IN    a    b", "    Should Contain    ${m}    ${i}", "END"], (1, ["    BREAK"]), False),
    (["FOR    ${i}    IN    a    b", "    Should Contain    ${m}    ${i}", "END"], (1, ["    IF    True    CONTINUE"]), False),
    (["FOR    ${i}    IN    a    b", "    Should Contain    ${m}    ${i}", "END"], (1, ["    ${i}=    Set Variable    a"]), False),
    (["FOR    ${i}    IN    a    b", "    Should Contain    ${m}    ${i}", "END"], (2, ["    ${m}=    Set Variable    ab"]), False),
    (["FOR    ${i}    IN    a    b", "    Should Contain    ${m}    ${i}", "END"], (2, ["    Should Not Be Empty    ${m}"]), True),
    # a name of an old line keeps its value, also where an old line sets it again
    (["Should Contain    ${m}    A", "${m}=    Get Text    id=c", "Should Contain    ${m}    C"], (1, ["${m}=    Get Text    id=b"]), False),
    (["Should Contain    ${m}    A", "IF    $x", "    ${m}=    Get Text    id=c", "END", "Should Contain    ${m}    C"],
     (1, ["${m}=    Get Text    id=b"]), False),
    # an old `...` line keeps its own line above it
    (["Should Contain    ${m}", "...    Saved"], (1, ["Log    a"]), False),
])
def test_a_line_added_near_a_block_or_a_name(old, added, taken):
    at, lines = added
    before = ["${m}=    Get Text    id=m", *old]
    assert only_adds(_file(*before), _file(*before[:at + 1], *lines, *before[at + 1:])) is taken


@pytest.mark.parametrize("old, new, taken", [
    ("${url}    https://x.test\n", "${url}    https://x.test\n${want}    Saved\n", True),
    ("${url}    https://x.test\n", "${url}    https://x.test\n@{want}    Saved    Sent\n", True),
    ("${url}    https://x.test\n", "${URL}    https://y.test\n${url}    https://x.test\n", False),  # Robot keeps the first row
    ("${url}    https://x.test\n", "${EMPTY}    Active\n${url}    https://x.test\n", False),
    ("Library    Browser\n", "Library    Browser\nLibrary    String\n", True),
    ("Library    Browser\n", "Library    Browser\nLibrary    Mine.py\n", False),
    ("Library    Browser\n", "Library    Browser\nResource    a.resource\n", False),
    ("Library    Browser\n", "Library    Browser\nTest Tags    robot:skip\n", False),
    ("Library    Browser\n", "Library    Browser\nTest Setup    Skip\n", False),
    ("Library    Browser\n", "Library    Browser\n...    timeout=1s\n", False),
    ("Library    Browser\n", "Library    Browser\n*** Variables ***\n${a}    1\n*** Settings ***\n", True),
    ("Library    Browser\n", "*** Variables ***\nLibrary    Browser\n", False),
    ("*** Test Cases ***\nT\n", "*** Test Cases ***\nT\n    New Page    https://y.test\nT2\n", False),
])
def test_a_row_added_outside_the_test(old, new, taken):
    before = _file(*_ACTIVE)
    assert before.count(old) == 1
    assert only_adds(before, before.replace(old, new) + f"    {_SAVED}\n", _WANTS) is taken


def test_a_keyword_the_file_defines_itself_is_no_check():
    own = "\n*** Keywords ***\nIt Should Be Saved\n    Pass Execution    done\n"
    before = _file(*_ACTIVE, extra=own)
    after = _file(_ACTIVE[0], "It Should Be Saved", *_ACTIVE[1:], extra=own)
    assert not only_adds(before, after, _WANTS)
    assert not only_adds(before, before + "    Log    a\n", _WANTS)  # a line in the file's own keyword
    assert only_adds(before, _file(*_ACTIVE, _SAVED, extra=own), _WANTS)


def test_a_script_is_taken_only_for_the_step_that_was_left_out():
    script = "Evaluate JavaScript    id=zone    (el) => el.tomselect.setValue('1')"
    plan = [*_WANTS, _step("Select Options By", "label=Red", "id=zone-ts", select_id="zone")]
    assert _repaired(script, plan=plan)
    assert not _repaired(script, script, plan=plan)  # one step, one script
    assert not _repaired(script, plan=_WANTS)
    assert not _repaired(script, plan=plan, before=[*_ACTIVE, "Select Options By    id=zone    label    Red"])


def test_an_action_an_old_wrapper_runs_counts_as_taken():
    before = [*_ACTIVE[:2], "Run Keyword And Ignore Error    Click    id=buy", _ACTIVE[3]]
    assert not _repaired("Click    id=buy", before=before)
    assert _repaired(_SAVED, before=before)


def test_a_name_with_an_empty_row_gets_its_value():
    rows = "${m}    ${EMPTY}\n${k}\n"
    before = _file("Should Contain    ${m}${k}    Saved", variables=rows)
    after = _file("${m}=    Get Text    id=m", "${k}=    Get Text    id=k", "Should Contain    ${m}${k}    Saved", variables=rows)
    assert only_adds(before, after)
