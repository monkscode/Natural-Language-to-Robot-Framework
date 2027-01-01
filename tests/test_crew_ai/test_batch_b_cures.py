"""Six causes of red and weak tests found in the 100 tests of batch b (31 Dec 2026), each through the real chain.

A drag to a place below the window (h04), the wait for a new window (j06), the number behind a name (b06), the address of a
jump on the page (p08), the writer's own number in a calculation (m04), a number box that is never left (g06). browser-service is a stand-in.
"""

import pytest

from src.backend.core.pass_quality import ITEM_IN_VIEW, LEAVE_NUMBER_BOX, TARGET_IN_VIEW, check_pass_quality
from src.backend.crew_ai.element_identification import _jump_addresses, jumps
from src.backend.crew_ai.plan_check import lost_numbers, plan_misses
from src.backend.crew_ai.robot_code_normalizer import insert_change_waits, remove_row_click_guard
from tests.test_crew_ai.test_element_identification import OPEN, _step
from tests.test_crew_ai.test_lost_checks import _body, _chain, _plan, _test

TRY = ("TRY", "    Click    id=x", "EXCEPT", "    Log    no", "END")


def _done(*lines, steps=(), variables=()):
    """The finished test's lines; a second pass, with Windows line ends too, changes nothing."""
    code = _test(*lines, variables=variables)
    done = _chain(code, steps)
    assert _chain(done, steps) == done
    windows = _chain(code.replace("\n", "\r\n"), steps)
    assert windows.replace("\r\n", "\n") == done and "\n" not in windows.replace("\r\n", "")
    return _body(done)


# --- 1. a drag to a place that is not in the window -----------------------------------------------------------------------

ENDS = ("${one}    css=#one", "${three}    css=#three")
DRAG = "Drag And Drop    ${one}    ${three}"


def _into_view(target="${three}", item="${one}"):
    return [f"Evaluate JavaScript    {target}    {TARGET_IN_VIEW}", f"Evaluate JavaScript    {item}    {ITEM_IN_VIEW}"]


@pytest.mark.parametrize("line", [DRAG, DRAG + "    steps=10", "Browser." + DRAG, "drag_and_drop    ${one}    ${three}"])
def test_both_ends_of_a_drag_come_into_the_window(line):
    assert _done(line, variables=ENDS) == [*_into_view(), line]


def test_each_drag_gets_its_own_lines_in_a_loop_and_in_a_frame_too():
    frame = "Drag And Drop    id=f >>> .a    id=f >>> .b"
    assert _done(DRAG, frame, "FOR    ${i}    IN RANGE    2", f"    {DRAG}", "END", variables=ENDS) == [
        *_into_view(), DRAG, *_into_view("id=f >>> .b", "id=f >>> .a"), frame, "FOR    ${i}    IN RANGE    2", *_into_view(), DRAG, "END"]


@pytest.mark.parametrize("line", [
    "Drag And Drop By Coordinates    10    20    30    40", "Drag And Drop Relative To    ${one}    0    50", "Run Keyword    " + DRAG, "Other." + DRAG,
    "Drag And Drop    ${one}    xpath=//PLACEHOLDER_FOR_x", "Drag And Drop    selector_to=${three}    selector_from=${one}", "Click    ${one}"])
def test_no_other_line_scrolls(line):
    assert _done(line, variables=ENDS) == [line]


def test_a_test_with_a_try_or_an_own_drag_is_left_alone():
    assert _done(DRAG, *TRY, variables=ENDS)[0] == DRAG
    own = _test(DRAG, variables=ENDS) + "\n\n*** Keywords ***\nDrag And Drop\n    [Arguments]    ${a}    ${b}\n    Hover    ${a}"
    assert _body(_chain(own)) == [DRAG]


def test_learning_and_the_checkers_never_see_the_lines():
    before = _test(DRAG, "${t}=    Get Text    id=list", "Should Contain    ${t}    Item 2 Item 3", variables=ENDS)
    done = _chain(before)
    assert TARGET_IN_VIEW in done and "Evaluate JavaScript" not in remove_row_click_guard(done)
    assert check_pass_quality(done, "check") == check_pass_quality(remove_row_click_guard(done), "check")


# --- 2. the wait for a new window ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("cells", ["", "    ALL", "    all", "    ANY", "    ALL    ALL    ALL", "    page=ALL"])
@pytest.mark.parametrize("check, condition", [
    ("Should Be True    len($ids) >= 2", "len(value) >= 2"), ("Length Should Be    ${ids}    2", "len(value) == 2")])
def test_a_new_window_is_waited_for_in_every_spelling(cells, check, condition):
    lines = _done("Click    text=Open", f"${{ids}}=    Get Page Ids{cells}", check)
    assert lines[1] == ("Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Page Ids    ALL    ALL    ALL"
                        f"    validate    {condition}") and lines[2] == f"${{ids}}=    Get Page Ids{cells}"


@pytest.mark.parametrize("cells", ["    ACTIVE", "    CURRENT", "    ALL    ACTIVE", "    ALL    ALL    ALL    validate    len(value) == 2", "    ${which}"])
def test_a_part_of_the_windows_is_not_waited_for(cells):
    assert not any("Wait Until" in line for line in _done("Click    text=Open", f"${{ids}}=    Get Page Ids{cells}", "Should Be True    len($ids) >= 2"))


def test_the_windows_before_and_after_a_click():
    lines = _done("${before}=    Get Page Ids    ALL", "Click    text=Open", "${after}=    Get Page Ids    ALL",
                  "Should Be True    len($after) == len($before) + 1")
    assert [line.startswith("Run Keyword") for line in lines] == [False, False, True, False, False]
    assert lines[2].endswith("Get Page Ids    ALL    ALL    ALL    validate    len(value) == len($before) + 1")
    counted = _done("${before}=    Get Page Ids    ALL", "${n}=    Get Length    ${before}", "Click    text=Open",
                    "${after}=    Get Page Ids    ALL", "${m}=    Get Length    ${after}", "Should Be True    $m == $n + 1")
    assert [i for i, line in enumerate(counted) if "Wait Until" in line] == [3]


# --- 3. the number behind a name -----------------------------------------------------------------------------------------

ROW = {"step_description": "Check that the first row of the table contains Clark Evans, 18", "element_description": "first row", "value": "Clark Evans",
       "keyword": "Get Text", "locator": "#t tr:nth-child(1)", "found": True, "element_type": "table-row"}
READ, NAME = "${row}=    Get Text    ${first_row}", "Should Contain    ${row}    Clark Evans    ignore_case=True"
FIRST_ROW = ("${first_row}    css=#t tr:nth-child(1)",)


def _numbers(*lines, step=ROW, variables=FIRST_ROW):
    steps = [OPEN, step]
    lines = _done(*lines, steps=steps, variables=variables)
    return [line for line in lines if "18" in line], lines


@pytest.mark.parametrize("check", [NAME, "Should Contain    ${row}    Clark Evans", "Should Contain    ${row}    ${name}"])
def test_the_number_gets_its_own_check_on_the_same_text(check):
    lines = _done(READ, check, "Take Screenshot", steps=[OPEN, ROW], variables=(*FIRST_ROW, "${name}    Clark Evans"))
    assert lines[2] == ("Should Match Regexp    ${row}    (?i)(?<![0-9a-z_])18(?![0-9a-z_])    msg='${row}' does not contain '18' "
                        "(whole words, any letter case)    values=False") and lines[3] == "Take Screenshot"
    assert lost_numbers(_chain(_test(READ, check, variables=(*FIRST_ROW, "${name}    Clark Evans")), [OPEN, ROW]), [OPEN, ROW]) == []


def test_the_repair_is_not_asked_any_more():
    code = _test(READ, NAME, variables=FIRST_ROW)
    assert [miss.kind for miss in plan_misses(code, [OPEN, ROW])] == ["missing check"]
    assert plan_misses(_chain(code, [OPEN, ROW]), [OPEN, ROW]) == []


@pytest.mark.parametrize("lines", [
    [READ, NAME, "${again}=    Get Text    ${first_row}"],  # read twice
    ["IF    True", f"    {READ}", "END", NAME],
    [READ, NAME, "${row}=    Get Text    id=other"],  # the name set twice
    [READ, NAME, NAME],  # two such checks: which one?
    [READ, "Should Be Equal    ${row}    Clark Evans"],  # the whole text: 18 cannot be in it
    ["FOR    ${i}    IN RANGE    3", f"    {READ}", f"    {NAME}", "END"],
    [READ, "IF    ${row}", f"    {NAME}", "END"],
    ["${row}=    Get Text    id=other", NAME],  # another element
    ["Get Text    ${first_row}    contains    Clark Evans"],
    [READ, NAME, *TRY],
    [READ, NAME, "Log    18"],  # it stands in the test already
])
def test_no_check_of_the_number(lines):
    assert not [line for line in _numbers(*lines)[0] if line.startswith("Should")]


@pytest.mark.parametrize("change", [
    {"element_type": "h3"}, {"element_type": "td"}, {"element_type": "div"}, {"element_type": None},  # a name alone may stand there
    {"found": False}, {"step_description": "Check that the row contains Clark Evans within 18 seconds"}, {"loop_type": "FOR"}])
def test_no_number_of_a_text_that_may_not_have_it(change):
    assert not _numbers(READ, NAME, step={**ROW, **change})[0]


def test_an_amount_behind_a_name_in_another_language():
    step = {**ROW, "step_description": 'Verify the first row contains "Müller, Jörg", 1,299.50', "value": "Müller, Jörg"}
    lines = _done(READ, "Should Contain    ${row}    Müller, Jörg", steps=[OPEN, step], variables=FIRST_ROW)
    assert len([line for line in lines if line.startswith("Should Match Regexp")]) == 2 and "1,299" in lines[2]


# --- 4. a jump on the page the test opened --------------------------------------------------------------------------------

PAGE = "https://docs.example.org/3/library/functions.html"
VISIT = {**OPEN, "value": PAGE}
ZIP = f"Check that the zip link on {PAGE} jumps to zip"
JUMP = _step("Get Url", value=PAGE + "#zip")
GET = "${now}=    Get Url"


def _jumped(*lines, query=ZIP, step=JUMP, visit=VISIT, variables=()):
    steps = [visit, _step("Click", "zip link"), step]
    for at, address in _jump_addresses(steps, query).items():
        steps[at] = {**steps[at], "jump_address": address}
    return _done(*lines, steps=steps, variables=variables)


@pytest.mark.parametrize("before, after", [
    (f"Should Contain    ${{now}}    {PAGE}#zip    ignore_case=True", "Should Contain    ${now}    /functions.html#zip    ignore_case=True"),
    ("Should Contain    ${now}    ${wanted}", "Should Contain    ${now}    /functions.html#zip"),
    (f"Should Be Equal    ${{now}}    {PAGE}#zip", "Should End With    ${now}    /functions.html#zip"),
    ("Should Be Equal As Strings    ${wanted}    ${now}    msg=no jump", "Should End With    ${now}    /functions.html#zip    msg=no jump"),
    (f"Should End With    ${{now}}    {PAGE}#zip", "Should End With    ${now}    /functions.html#zip"),
])
def test_the_last_piece_of_the_address_is_asked_for(before, after):
    assert _jumped(GET, before, variables=(f"${{wanted}}    {PAGE}#zip",))[-1] == after


@pytest.mark.parametrize("operator, now", [("==", "$="), ("equals", "$="), ("should be", "$="), ("contains", "contains"), ("*=", "*="), ("$=", "$=")])
def test_a_get_url_that_compares(operator, now):
    assert _jumped(f"Get Url    {operator}    {PAGE}#zip") == [f"Get Url    {now}    /functions.html#zip"]


@pytest.mark.parametrize("query, step, visit", [
    (f"Check that the link leads to {PAGE}#zip", JUMP, VISIT),  # the request names the whole address
    ("Check that the link leads to docs.example.org/3/library/functions.html#zip", JUMP, VISIT),
    ("Check that the address ends with library/functions.html#zip", JUMP, VISIT),  # a part of it, and more than the last piece
    (ZIP, _step("Get Url", value=PAGE), VISIT),  # no part
    (ZIP, _step("Get Url", value=PAGE + "#"), VISIT),
    (ZIP, _step("Get Url", value="https://docs.example.org/3/library/other.html#zip"), VISIT),  # another page
    (ZIP, _step("Get Url", value="https://docs.example.org/#zip"), {**OPEN, "value": "https://docs.example.org/"}),  # no path
    (ZIP, _step("Get Url", value=PAGE + "?v=3#zip"), {**OPEN, "value": PAGE + "?v=3"}),
    (ZIP, {**JUMP, "condition_type": "IF"}, VISIT),
    (ZIP, _step("Get Text", "address", PAGE + "#zip"), VISIT),
])
def test_the_whole_address_stays(query, step, visit):
    line = f"Should Contain    ${{now}}    {step['value']}"
    assert _jumped(GET, line, query=query, step=step, visit=visit) == [GET, line]


@pytest.mark.parametrize("lines", [
    ["${now}=    Get Attribute    id=a    href", f"Should Be Equal    ${{now}}    {PAGE}#zip"],  # no address of the page
    [GET, "Click    id=x", GET, f"Should Be Equal    ${{now}}    {PAGE}#zip"],
    [GET, f"Should Not Be Equal    ${{now}}    {PAGE}#zip"], [GET, f"Should Not Contain    ${{now}}    {PAGE}#zip"],
    [GET, f"Should Be Equal    ${{now}}    {PAGE}#zip    strip_spaces=True"], [f"Get Url    !=    {PAGE}#zip"], [f"Go To    {PAGE}#zip"],
    [GET, f"Should Contain    {PAGE}#zip    ${{now}}"], [GET, f"Should Be Equal    {PAGE}#zip    ${{other}}"],
])
def test_only_a_check_of_the_pages_address_changes(lines):
    assert _jumped(*lines) == lines


def test_the_last_piece_is_what_the_request_names():
    assert _jumped(GET, f"Should Contain    ${{now}}    {PAGE}#zip", query="Check that the address ends with functions.html#zip")[1].endswith("    /functions.html#zip")
    site = "https://x.example.org/pricing"
    assert _jump_addresses([{**OPEN, "value": site}, _step("Get Url", value=site + "#plans")], "Check the jump") == {1: "/pricing#plans"}
    assert _jump_addresses([{**OPEN, "value": site}, _step("Get Url", value=site + "#plans")], "It opens x.example.org/pricing#plans") == {}


def test_a_folder_a_loop_and_what_the_plan_check_says():
    guide = "https://x.example.org/docs/guide/"
    steps = [{**OPEN, "value": guide}, _step("Get Url", value=guide + "#step-2")]
    steps[1]["jump_address"] = _jump_addresses(steps, "Check the jump")[1]
    assert jumps(steps) == ((guide + "#step-2", "/guide/#step-2"),)
    code = _chain(_test("FOR    ${i}    IN RANGE    2", f"    Get Url    ==    {guide}#step-2", "END"), steps)
    assert "        Get Url    $=    /guide/#step-2" in code and plan_misses(code, steps) == []


def test_the_shorter_address_is_no_missing_check():
    steps = [VISIT, {**JUMP, "step_description": "Check the address", "jump_address": "/functions.html#zip"},
             _step("Should Contain", value="Welcome", step_description="Check that the page says Welcome")]
    code = _chain(_test(GET, f"Should Contain    ${{now}}    {PAGE}#zip"), steps)
    assert [miss.kind for miss in plan_misses(code, steps)] == ["missing check"]


def test_the_plan_keeps_its_own_value():
    result = _plan([JUMP], "Check the jump")
    assert "jump_address" not in result["plan_steps"][1]  # the stand-in opens another page
    result = _plan([{**VISIT, "keyword": "Go To"}, JUMP], "Check the jump")
    assert result["plan_steps"][2]["jump_address"] == "/functions.html#zip" and result["steps"][2]["value"] == PAGE + "#zip"


# --- 5. a number of the writer's own --------------------------------------------------------------------------------------

def _hours(text, other, search="re.search(r'([0-9.]+)\\\\s*hours', $TEXT, re.IGNORECASE)", group=".group(1)"):
    return f"float({search}{group}) if {search} else {other}".replace("TEXT", text)


TEXTS = ("${a}=    Get Text    id=mars", "${b}=    Get Text    id=earth")
MARS, EARTH = f"${{mars}}=    Evaluate    {_hours('a', 24.6)}", f"${{earth}}=    Evaluate    {_hours('b', '24.0')}"
LONGER = "Should Be True    ${mars} > ${earth}"


def _calculations(*lines):
    return [line for line in _done(*lines) if "Evaluate" in line]


STOPS = "float('the page does not show this number')"


def _stopped(line):
    return f"{line.rpartition(' else ')[0]} else {STOPS}"


@pytest.mark.parametrize("lines", [
    [MARS, EARTH, LONGER],
    [MARS, "Should Be True    $mars == 24.6"], [MARS, "Should Be Equal As Numbers    ${mars}    24.6"],
    [MARS, "${earth}=    Evaluate    float($b)", LONGER],  # the other number comes from the page: 24.6 > 23.9 held too
])
def test_a_page_without_the_numbers_is_no_pass(lines):
    assert _calculations(*TEXTS, *lines) == [_stopped(line) if " else " in line else line for line in lines if "Evaluate" in line]


@pytest.mark.parametrize("lines", [
    ["IF    $a", f"    {MARS}", "END", "Should Be True    $mars > 24"],
    ["FOR    ${i}    IN RANGE    2", f"    {MARS}", "    Should Be True    $mars > 24", "END"],
    [MARS, "Should Be True    $mars > 24", *TRY],
])
def test_a_calculation_that_is_left_alone(lines):
    before = [line.strip() for line in lines if "Evaluate" in line]
    assert _calculations(*TEXTS, *lines) == before


@pytest.mark.parametrize("expression, check", [
    (_hours("a", 0), "Should Be True    $n == 0"),  # an empty cart shows no number
    (_hours("a", "0.0"), "Should Be True    $n == 0"), (_hours("a", 1), "Should Be True    $n == 1"),
    (_hours("a", -1), "Should Be True    $n == -1"),
    ("float($a) if $a else 24.6", "Should Be True    $n == 24.6"),
    ("5 if re.search('x', $a) else 6", "Should Be True    $n == 6"),  # a choice, not a way out
    ("float(re.search('[0-9]+', $a)[0]) if re.search('[0-9]', $a) else 6", "Should Be True    $n == 6"),
    (_hours("a", "len($a)"), "Should Be True    $n == 6"), (f"({_hours('a', 24.6)}) * 2", "Should Be True    $n > 24"),
    (_hours("a", "'24.6'"), "Should Be True    $n == 24.6"),
])
def test_only_this_exact_form(expression, check):
    line = f"${{n}}=    Evaluate    {expression}"
    assert _calculations(TEXTS[0], line, check) == [line]


@pytest.mark.parametrize("query, stays", [
    ("Get the hours of Mars. If the hours are not shown, use 24.6.", True), ("Get the hours of Mars, otherwise 24.6", True),
    ("Get the hours of Mars and default to 24.6 when they are missing", True), ("If there are no hours, fall back to the value 24.6", True),
    ("Get the hours of Mars", False), ("Check that Mars has 24.6 hours", False), ("If the page has no hours, use 24.65", False),
    ("If Mars shows 24.6 hours, open its page", False), ("Use 24.6 as the hours of Venus. If the hours of Mars are missing, stop", False),
    ("Use 24.6 if the hours of Mars aren't there", True), ("If the hours of Mars, the red planet, cannot be read, take 24.6", True),
    ("Unless the hours of Mars are shown, use 24.6", True), ("Where the page is empty, use 24.6", True),
    ("If the page has no hours, the default is 24.6", True), ("Get the hours of Mars, use 24.6 as the default", True),
    # an "if" in words no list holds, and what lacks behind a "when"
    ("If the price is N/A, use 24.6", True), ("If the page says Coming soon, use 24.6", True), ("If the price says TBD, use 24.6 instead", True),
    ("If the item is sold out, use 24.6 as its price", True), ("When the price is n/a, use 24.6", True),
    # the number stands in for the missing value, unless it is given to another thing
    ("If the item is sold out, use 24.6 for its price", True), ("If the price says TBD, use 24.6 for it", True),
    ("Get the price of the book. If it is sold out, use 24.6 for the price.", True),
    ("If the price says TBD, use 24.6 as the price", True), ("Use 24.6 as the price if the price says TBD", True), ("If room 3 of the hotel is full, use 24.6", True),
    ("If the item is sold out, use 24.6 as the value", True), ("If the item is sold out, use 24.6 for the missing price", True),
    ("If the hours are above 30, use 24.6 for the limit", False), ("If the hours are above 30, use 24.6 as limit", False),
    ("If the hours are above 30, use 24.6 as the limit", False), ("If a popup opens, close it and use 24.6 for the quantity", False),
    # a limit, and what a box holds: nothing is said of a page without the number
    ("When checking the hours of Mars, use 24.6 as the minimum", False), ("Unless they are above 30, use 24.6 as the minimum", False),
    ("When checking the hours of Mars, use 24.6 as the minimum, it must not be empty", False),
    ("When the page opens, check that the default hours are 24.6", False), ("When checking the hours of Mars, do not use 24.6", False),
    ("Check that the hours of Mars default is 24.6", False), ("Check that the page defaults to 24.6 hours", False),
])
def test_a_number_the_request_gives_for_such_a_page_stays(query, stays):
    steps = _plan([_step("Get Text", "hours of Mars")], query, ["id=mars"])["plan_steps"]
    line = _done(*TEXTS[:1], MARS, steps=steps)[1]
    assert line == (MARS if stays else _stopped(MARS))


def test_another_group_and_the_modules_cell():
    line = f"${{n}}=    Evaluate    {_hours('a', 7, search="re.search('[0-9]+', $a)", group='[0]')}    modules=re"
    assert _calculations(TEXTS[0], line) == [line.replace("else 7", f"else {STOPS}")]


# --- 6. a number box that is never left -----------------------------------------------------------------------------------

BOX = ("${box}    id=n", "${handle}    css=.handle", "${twenty}    20")
LEFT = f"Evaluate JavaScript    ${{box}}    {LEAVE_NUMBER_BOX}"
SLIDER = "Get Attribute    ${handle}    aria-valuenow    ==    20.0"


@pytest.mark.parametrize("typed", ["Fill Text    ${box}    20", "Fill Text    ${box}    ${twenty}", "Type Text    ${box}    -2,5    delay=10ms"])
@pytest.mark.parametrize("read", [SLIDER, "${t}=    Get Text    ${handle}"])
def test_a_typed_number_is_left_before_another_element_is_read(typed, read):
    assert _done(typed, read, variables=BOX)[:2] == [typed, LEFT]
    assert _done("Fill Text    id=a    5", typed, "Sleep    1s", read, variables=BOX)[:4] == ["Fill Text    id=a    5", typed, LEFT, "Sleep    1s"]


@pytest.mark.parametrize("lines", [
    ["Fill Text    ${box}    twenty", SLIDER], ["Fill Text    ${box}    20 EUR", SLIDER], ["Fill Text    ${box}    ${other}", SLIDER],
    ["Fill Text    ${box}    20", "Get Property    ${box}    value    ==    20"],
    ["Fill Text    ${box}    20", "Get Property    css=#n    value    ==    20"],  # the same box in another spelling
    ["Fill Text    ${box}    20", "Press Keys    ${box}    Enter", SLIDER], ["Fill Text    ${box}    20", "Click    id=go", SLIDER],
    ["Fill Text    ${box}    20", "Wait For Elements State    id=list    visible", SLIDER],  # suggestions would close
    ["Fill Text    ${box}    20", "IF    ${twenty}", f"    {SLIDER}", "END"], ["Fill Text    ${box}    20"],
    ["Fill Text    ${box}    20", SLIDER, *TRY],
])
def test_no_other_box_is_left(lines):
    assert not any("blur" in line for line in _done(*lines, variables=BOX))


def test_the_box_is_left_before_the_test_looks_for_the_message():
    """Some pages show the message of a number box only when it is left: a look for the message above that never ends."""
    steps = _plan([_step("Fill Text", "quantity field", "5"),
                   _step("Get Text", "error message", "Only 3 left", step_description="Check that the error message shows Only 3 left")],
                  "Type 5 and check the message Only 3 left", ["id=n", "id=error"])["plan_steps"]
    lines = _done("Fill Text    ${box}    5", "${t}=    Get Text    id=error", "Should Contain    ${t}    Only 3 left", steps=steps, variables=BOX)
    assert lines[:2] == ["Fill Text    ${box}    5", LEFT]
    assert "Wait For Elements State    id=error    visible" in lines[2:lines.index("${t}=    Get Text    id=error")]


def test_a_repaired_test_still_leaves_the_box_before_it_looks_for_the_message():
    """The repair model gets the look for the message without the line above it, and the same test must come back."""
    steps = _plan([_step("Fill Text", "quantity field", "5"),
                   _step("Get Text", "error message", "Only 3 left", step_description="Check that the error message shows Only 3 left")],
                  "Type 5 and check the message Only 3 left", ["id=n", "id=error"])["plan_steps"]
    done = _chain(_test("Fill Text    ${box}    5", "${t}=    Get Text    id=error", "Should Contain    ${t}    Only 3 left", variables=BOX), steps)
    handed = remove_row_click_guard(done)
    assert "blur" not in handed and "Wait For Elements State    id=error    visible" in handed
    assert _chain(handed, steps) == done
    # the writer's own look for the message, too; a look for anything else may be for suggestions
    assert _chain(handed, steps).count("blur") == 1 and "blur" not in _chain(handed.replace("id=error", "id=list"), steps)


def test_a_stored_secret_is_not_touched_and_learning_never_sees_the_line():
    assert not any("blur" in line for line in _done("Fill Text    ${box}    {{PIN}}", SLIDER, variables=BOX))
    code = _test("Fill Text    ${box}    20", "${t}=    Get Text    ${handle}", "Should Contain    ${t}    20", variables=BOX)
    done = _chain(code)
    assert LEFT in done and "blur" not in remove_row_click_guard(done)
    waited = _body(insert_change_waits(done, [{"read_locator": ".handle", "action_locator": "id=n"}]))
    assert [line.split("    ")[0] for line in waited] == ["${handle_before}=", "Fill Text", "Evaluate JavaScript", "Run Keyword And Ignore Error", "${t}=",
                                                          "Should Match Regexp"]
