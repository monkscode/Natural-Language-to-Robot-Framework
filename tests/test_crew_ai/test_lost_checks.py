"""Five things the plan or the request asks for and the test lost (batch b of 31 Dec 2026).

The name of a downloaded file (j04), the words of a popup's message (h06), a tick that came too early (e08), the element to
drop on (h04), the number behind a name (b06). Each through the real chain, browser-service is a stand-in.
"""

from types import SimpleNamespace

import pytest

from src.backend.core.pass_quality import check_pass_quality, is_tried_tick
from src.backend.crew_ai.element_identification import (
    _named_checks,
    build_elements,
    identify_elements,
)
from src.backend.crew_ai.plan_check import lost_numbers, only_adds, plan_misses
from src.backend.crew_ai.robot_code_normalizer import (
    insert_change_waits,
    remove_row_click_guard,
)
from src.backend.services.dryrun_service import extract_and_normalize_robot_code
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step


def _test(*lines, variables=()):
    return "\n".join(["*** Settings ***", "Library    Browser", "", "*** Variables ***", "${url}    https://example.com", *variables, "",
                      "*** Test Cases ***", "Request", "    New Page    ${url}", *(f"    {line}" for line in lines)])


def _chain(code, steps=()):
    return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)), (), steps)


def _body(code):
    """The test's lines below `New Page`, without the script behind it."""
    lines = code.replace("\r", "").split("\n")
    at = next(i for i, line in enumerate(lines) if line.startswith("    New Page"))
    end = next((i for i in range(at, len(lines)) if i > at and not lines[i].strip()), len(lines))
    return [line.strip() for line in lines[at + 1:end]]


def _plan(steps, query, locators=()):
    """The plan's steps as the code after the assembler gets them; `locators`: the address of each element, None = not found."""
    mapping = {f"elem_{n}": _mapping_entry(locator) if locator else {"found": False} for n, locator in enumerate(locators, 1)}
    return identify_elements([OPEN, *steps], query, run_tool=lambda elements, url, query: {
        "success": True, "status": "success", "locator_mapping": mapping, "summary": {}})


# --- 1. the name of the downloaded file ----------------------------------------------------------------------------------

LOGO = "Download the logo from https://example.com/download.html and check that the file is called webdrivermanager.png"
GET_LOGO = _step("Download", "logo link", "webdrivermanager.png")
NAME = "webdrivermanager.png    ignore_case=True"


def _logo(*lines, query=LOGO, step=GET_LOGO, variables=()):
    code = _test(*lines, variables=("${logo}    id=logo", *variables))
    steps = _plan([step], query, ["id=logo"])["plan_steps"]
    done = _chain(code, steps)
    assert _chain(done, steps) == done
    return _body(done)


@pytest.mark.parametrize("line, answer, file", [
    ("Download    ${logo}", "${nlrf_file}=    Wait For    ${nlrf_download}", "nlrf_file"),
    ("${file}=    Download    ${logo}", "${file}=    Wait For    ${nlrf_download}", "file"),
])
def test_the_name_the_request_asks_for_is_compared(line, answer, file):
    assert _logo(line) == ["${nlrf_download}=    Promise To Wait For Download", "Click    ${logo}", answer,
                           f"Should Be Equal    ${{{file}.suggestedFilename}}    {NAME}"]


@pytest.mark.parametrize("query", [
    "1. Download the logo\n2. Expected: the file is called webdrivermanager.png", "Download the logo. The file must be called webdrivermanager.png.",
    "Given the page, when I download the logo\nThen the file is called WebDriverManager.png"])
def test_a_written_test_case_asks_for_the_name_too(query):
    assert _logo("Download    ${logo}", query=query)[-1] == f"Should Be Equal    ${{nlrf_file.suggestedFilename}}    {NAME}"


def test_also_where_the_writer_waits_for_the_download_itself():
    lines = _logo("${p}=    Promise To    Wait For Download", "Click    ${logo}", "${file} =    Wait For    ${p}")
    assert lines[2:] == ["${file} =    Wait For    ${p}", f"Should Be Equal    ${{file.suggestedFilename}}    {NAME}"]


@pytest.mark.parametrize("query, check", [
    ("Download the logo and check that the file name contains webdrivermanager.png", "Contain"),
    ("Download the logo and check that the file has webdrivermanager.png in its name", "Contain"),
    ("Download the logo and check that the name of the downloaded file should contain webdrivermanager.png", "Contain"),
    ("Download the logo and check that webdrivermanager.png is part of the file name", "Contain"),
    ("Download the logo. Expected: the name of the file ends with webdrivermanager.png", "End With"),
    ("Download the logo. Expected: the file name starts with a date and ends with the text 'webdrivermanager.png'.", "End With"),
    ("Download the logo and check that the file name starts with webdrivermanager.png", "Start With"),
    ("Download the logo and check that its name is one beginning with webdrivermanager.png", "Start With"),
    # which end is not sure for this text: the looser one
    ("Download the logo. Expected: the name starts or ends with webdrivermanager.png", "Contain"),
    ("Download the logo. Expected: the name starts with a date, webdrivermanager.png behind it", "Contain"),
    ("Download the logo. Expected: the name starts with webdrivermanager.png. Expected: it ends with webdrivermanager.png", "Contain"),
    ("Download the logo and check that the file name is webdrivermanager.png and it contains a picture", "Be Equal"),
    ("Download the logo and check that the file name is webdrivermanager.png", "Be Equal"),
    ("Download the logo and check that a file named webdrivermanager.png arrives", "Be Equal"),
])
def test_a_part_of_the_name_is_asked_for_as_a_part(query, check):
    """"report.csv.exe" is not called report.csv, nor does it end with that."""
    assert _logo("Download    ${logo}", query=query)[-1] == f"Should {check}    ${{nlrf_file.suggestedFilename}}    {NAME}"


@pytest.mark.parametrize("asked, enough", [
    ("contains", ("Contain", "Start With", "End With", "Be Equal")), ("starts with", ("Start With", "Be Equal")),
    ("ends with", ("End With", "Be Equal")), ("is", ("Be Equal",)),
])
def test_the_writers_own_check_is_enough_when_it_is_at_least_as_strict(asked, enough):
    query = f"Download the logo and check that the file name {asked} webdrivermanager.png"
    for check in ("Contain", "Start With", "End With", "Be Equal"):
        before = ["${p}=    Promise To Wait For Download", "Click    ${logo}", "${file}=    Wait For    ${p}",
                  f"Should {check}    ${{file.suggestedFilename}}    webdrivermanager.png"]
        assert (_logo(*before, query=query) == before) == (check in enough), check


@pytest.mark.parametrize("line, row", [
    ("Should Be Equal    ${file.suggestedFilename}    webdrivermanager.png", ""),
    ("Should Be Equal    ${file.suggestedFilename}    ${name}", "${name}    WebDriverManager.png"),
    ("Run Keyword And Continue On Failure    Should Be Equal As Strings    ${name}    ${file.suggestedFilename}", "${name}    webdrivermanager.png"),
])
def test_a_name_that_is_compared_already_gets_no_second_check(line, row):
    before = ["${p}=    Promise To Wait For Download", "Click    ${logo}", "${file}=    Wait For    ${p}", line]
    assert not any("ignore_case" in each for each in _logo(*before, variables=[row] if row else []))


@pytest.mark.parametrize("line", [
    "${wanted}=    Set Variable    webdrivermanager.png",
    "Should Not Be Empty    ${file.saveAs}    webdrivermanager.png did not arrive",
    "Should Be Equal    ${file.state}    finished    msg=no webdrivermanager.png",
    "Should Be Equal    ${title}    webdrivermanager.png",                                          # another text of the page
    "Should Contain    ${file.suggestedFilename}    webdrivermanager.png",                          # webdrivermanager.png.exe too
    "Run Keyword And Ignore Error    Should Be Equal    ${file.suggestedFilename}    webdrivermanager.png",
])
def test_a_line_that_does_not_compare_the_name_leaves_the_check(line):
    lines = _logo("${p}=    Promise To Wait For Download", "Click    ${logo}", "${file}=    Wait For    ${p}", line, variables=["${title}    x"])
    assert lines[3:] == [f"Should Be Equal    ${{file.suggestedFilename}}    {NAME}", line]


def test_a_check_that_wants_another_name_gets_none_that_wants_this_one():
    before = ["${p}=    Promise To Wait For Download", "Click    ${logo}", "${file}=    Wait For    ${p}",
              "Should Not Contain    ${file.suggestedFilename}    webdrivermanager.png"]
    assert _logo(*before, query="Download the logo and check that the file is not called webdrivermanager.png") == before


def test_a_name_set_in_the_test_and_compared_is_enough():
    before = ["${p}=    Promise To Wait For Download", "Click    ${logo}", "${file}=    Wait For    ${p}", "${wanted}=    Set Variable    webdrivermanager.png",
              "Should Be Equal    ${file.suggestedFilename}    ${wanted}"]
    assert _logo(*before) == before
    part = "Should Contain    ${file.suggestedFilename}    webdrivermanager.png"
    assert _logo(*before[:3], part, query="Download the logo and check that the file name contains webdrivermanager.png") == [*before[:3], part]


def test_a_name_that_is_only_saved_or_clicked_is_not_compared():
    assert _logo("Download    ${logo}    saveAs=/tmp/webdrivermanager.png")[-1].startswith("Should Be Equal    ${nlrf_file.sugg")
    assert _logo("Download    text=webdrivermanager.png", "Log    webdrivermanager.png")[1].startswith("Should Be Equal")


@pytest.mark.parametrize("query, value", [
    ("Download webdrivermanager.png from https://example.com and check that a file arrives", "webdrivermanager.png"),  # which link to use
    ("Check the box. Download webdrivermanager.png", "webdrivermanager.png"),
    ("Check the terms box, then download webdrivermanager.png", "webdrivermanager.png"),
    ("Download the logo and check that a file arrives", "webdrivermanager.png"),  # the planner's own name
    (LOGO, "/tmp/webdrivermanager.png"), (LOGO, "https://example.com/webdrivermanager.png"), (LOGO, "the file"), (LOGO, "10.5"), (LOGO, None),
])
def test_no_name_to_check(query, value):
    assert not any("suggestedFilename" in line for line in _logo("Download    ${logo}", query=query, step=_step("Download", "logo link", value)))


def test_two_downloads_or_two_names_are_left_alone():
    code = _test("Download    ${logo}", "Download    ${logo}", variables=["${logo}    id=logo"])
    assert "suggestedFilename" not in _chain(code, _plan([GET_LOGO], LOGO, ["id=logo"])["plan_steps"])
    two = LOGO + " and check that the second is called b.pdf"
    steps = _plan([GET_LOGO, _step("Download", "second link", "b.pdf")], two, ["id=logo", "id=b"])["plan_steps"]
    assert "suggestedFilename" not in _chain(_test("Download    id=logo"), steps)


def test_the_name_check_in_a_condition_and_with_crlf():
    code = _test("IF    ${True}", "    Download    ${logo}", "END", variables=["${logo}    id=logo"]).replace("\n", "\r\n")
    done = _chain(code, _plan([GET_LOGO], LOGO, ["id=logo"])["plan_steps"])
    assert f"\r\n        Should Be Equal    ${{nlrf_file.suggestedFilename}}    {NAME}\r\n    END" in done
    assert "\n" not in done.replace("\r\n", "")


# --- 2. the message of a popup --------------------------------------------------------------------------------------------

EDIT = "Right click the button, choose Edit and check that the popup message is about edit"


def _dialog(value="edit", said="Check that the popup message is about edit", keyword="Handle Future Dialogs"):
    return {**_step(keyword, value=value), "step_description": said}


def _popup(*lines, query=EDIT, dialog=None):
    code = _test(*lines, variables=("${edit}    id=edit",))
    steps = _plan([_step("Click", "Edit option"), dialog or _dialog()], query, ["id=edit"])["plan_steps"]
    done = _chain(code, steps)
    assert _chain(done, steps) == done
    return _body(done), [miss.kind for miss in plan_misses(done, steps, query)]


COMPARED = ("Should Match Regexp    ${%s}    (?i)(?<![0-9a-z_])edit(?![0-9a-z_])    "
            "msg='${%s}' does not contain 'edit' (whole words, any letter case)    values=False")
PROMISED = ["${nlrf_dialog}=    Promise To    Wait For Alert    action=accept", "Click    ${edit}",
            "${nlrf_message}=    Wait For    ${nlrf_dialog}", COMPARED % ("nlrf_message", "nlrf_message")]


def test_the_whole_message_is_no_longer_demanded():
    lines, misses = _popup("${p}=    Promise To    Wait For Alert    action=accept    text=edit", "Click    ${edit}", "Wait For    ${p}")
    assert lines == ["${p}=    Promise To    Wait For Alert    action=accept", "Click    ${edit}",
                     "${nlrf_message}=    Wait For    ${p}", COMPARED % ("nlrf_message", "nlrf_message")]
    assert misses == []


def test_a_message_that_was_dropped_is_read():
    assert _popup("Handle Future Dialogs    action=accept", "Click    ${edit}", "Close Browser") == ([*PROMISED, "Close Browser"], [])


def test_the_name_the_writer_gave_the_message_is_kept():
    lines, _ = _popup("${p}=    Promise To    Wait For Alert    action=accept", "Click    ${edit}", "${text}=    Wait For    ${p}")
    assert lines[2:] == ["${text}=    Wait For    ${p}", COMPARED % ("text", "text")]


def test_a_message_the_test_compares_stays_as_it_is():
    lines = ["${p}=    Promise To    Wait For Alert    action=accept", "Click    ${edit}", "${text}=    Wait For    ${p}",
             "Should Contain    ${text}    edit    ignore_case=True"]
    assert _popup(*lines) == (lines, [])


@pytest.mark.parametrize("lines", [
    ["Handle Future Dialogs    action=accept", "Click    ${edit}", "Click    ${edit}"],     # the line answers the second one too
    ["Handle Future Dialogs    action=accept", "Fill Text    id=a    x", "Click    ${edit}"],
    ["IF    ${True}", "    Handle Future Dialogs    action=accept", "    Click    ${edit}", "END"],
    ["Click    ${edit}"],
])
def test_where_nobody_knows_which_click_opens_it_the_check_is_missing(lines):
    done, misses = _popup(*lines)
    assert not any("nlrf_message" in line for line in done) and misses == ["missing check"]


@pytest.mark.parametrize("query, dialog", [
    ("Launch the prompt, type Maria, press OK and check the page", _dialog("Maria", "Set up the handler to type Maria and accept")),
    ("Launch the prompt, type Maria, press OK and check the page", _dialog("Maria", "Check the prompt and enter Maria")),
    (EDIT, _dialog("accept")), (EDIT, _dialog("action=dismiss")), (EDIT + ", press OK", _dialog("OK")), (EDIT, _dialog(None)),
    (EDIT + ": accept, edit", _dialog("accept, edit")),
    (EDIT, _dialog("delete")),                                                      # not in the request
    (EDIT, _dialog(said="Handle the edit popup")),                                  # no check
    ("Launch the prompt, type Maria, press OK and check the page", _dialog("Maria", "Confirm the prompt with Maria")),
    ("Launch the prompt, type Maria, press OK and check the page", _dialog("Maria", "Check the prompt accepts Maria")),
    (EDIT + " for {{NAME}}", _dialog("{{NAME}}")),                                  # a stored secret
    (EDIT, {**_dialog(), "condition_type": "IF", "condition_value": "x"}),
])
def test_an_answer_is_no_message(query, dialog):
    lines = ["Handle Future Dialogs    action=accept    prompt_input=Maria", "Click    ${edit}"]
    assert _popup(*lines, query=query, dialog=dialog) == (lines, [])


def test_of_two_dialogs_nobody_knows_which_one_is_read():
    """"Are you sure?", OK, then "Customer deleted": the promise of the one line would get the question."""
    query = "Delete the customer, accept the question and check that the message says deleted"
    steps = _plan([_step("Handle Future Dialogs", value="accept"), _step("Click", "Delete"),
                   {**_step("Wait For Alert", value="deleted"), "step_description": "Check that the message says deleted"}], query, ["id=edit"])["plan_steps"]
    code = _test("Handle Future Dialogs    action=accept", "Click    id=edit")
    assert _body(_chain(code, steps)) == _body(code) and [miss.kind for miss in plan_misses(code, steps, query)] == ["missing check"]


def test_the_repair_that_adds_the_message_is_taken():
    """The repair call answers with a check of its own; the plan check compares both tests."""
    steps = _plan([_step("Click", "Edit option"), _dialog()], EDIT, ["id=edit"])["plan_steps"]
    miss = plan_misses(_chain(_test("Click    id=edit"), steps), steps, EDIT)[0]
    assert "edit" in miss.text and "Promise To    Wait For Alert" in miss.text


# --- 3. a tick that came too early ---------------------------------------------------------------------------------------

TICK = "Check Checkbox    ${box}    force=True"
AGAIN = "Wait Until Keyword Succeeds    10s    2s    "
BOX = ("${box}    id=car",)


@pytest.mark.parametrize("tick", [TICK, "Uncheck Checkbox    ${box}    force=True", "Browser.Check Checkbox    ${box}    force=True"])
def test_a_forced_tick_is_tried_again(tick):
    done = _chain(_test(tick, variables=BOX))
    assert _body(done) == [AGAIN + tick.replace("Browser.", "")]
    assert _chain(done) == done


@pytest.mark.parametrize("lines, variables", [
    (["Check Checkbox    ${box}"], BOX), (["Check Checkbox    ${box}    force=False"], BOX), (["Click    ${box}    force=True"], BOX),
    ([TICK], ("${box}    xpath=//PLACEHOLDER_FOR_car",)),
    (["[Timeout]    1 minute", TICK], BOX), (["TRY", "    " + TICK, "EXCEPT", "    Log    no", "END"], BOX),
])
def test_other_ticks_stay(lines, variables):
    assert not any("10s    2s" in line for line in _body(_chain(_test(*lines, variables=variables))))


def test_only_the_forced_one_of_two_ticks():
    lines = ["Check Checkbox    id=a", "Check Checkbox    id=b    force=False", TICK]
    assert _body(_chain(_test(*lines, variables=BOX))) == [*lines[:2], AGAIN + TICK]


def test_every_reader_sees_the_tick_itself():
    steps = _plan([_step("Check Checkbox", "car box"), _step("Get Checkbox State", "bike box", "unchecked")], "", ["id=car", "id=bike"])["plan_steps"]
    code = _test(TICK, "Get Checkbox State    id=bike    ==    unchecked", variables=BOX)
    done = _chain(code, steps)
    assert is_tried_tick(tuple(_body(done)[0].split("    ")))
    more = remove_row_click_guard(done).replace("    Get Checkbox", "    Get Checkbox State    id=car    ==    checked\n    Get Checkbox")
    assert plan_misses(done, steps, "") == [] and only_adds(remove_row_click_guard(done), more, steps)
    assert check_pass_quality(done, "tick the box") == check_pass_quality(code, "tick the box")
    assert _body(remove_row_click_guard(done)) == _body(code)  # learning, repair
    assert _chain(remove_row_click_guard(done), steps) == done
    assert [miss.kind for miss in plan_misses(done.replace(f"    {AGAIN}{TICK}", ""), steps, "")] == ["dropped step"]


def test_a_change_wait_still_finds_the_tick():
    code = _chain(_test(TICK, "${sum}=    Get Text    id=sum", "Should Contain    ${sum}    5", variables=BOX))
    waited = insert_change_waits(code, [{"read_locator": "id=sum", "action_locator": "id=car"}])
    assert waited != code and "read_before_1" in waited and AGAIN + TICK in waited


def test_a_tick_in_a_loop_and_with_crlf():
    done = _chain(_test("FOR    ${box}    IN    id=a    id=b", "    " + TICK, "END").replace("\n", "\r\n"))
    assert f"        {AGAIN}{TICK}\r\n    END" in done and "\n" not in done.replace("\r\n", "")


# --- 4. the element to drop on -------------------------------------------------------------------------------------------

DRAG = _step("Drag And Drop", "Item 1 in the list", "Item 3 in the list")


def _drags(code):  # without the lines that bring both ends into the window (test_batch_b_cures.py)
    return _body(remove_row_click_guard(code))


def test_the_element_to_drop_on_is_looked_up():
    result = _plan([DRAG, _step("Get Text", "the list")], "", ["id=three", "#one", "id=list"])
    assert [step["keyword"] for step in result["steps"][1:]] == ["Drag And Drop", "Get Text"]
    drag = result["steps"][1]
    assert (drag["locator"], drag["target_locator"], drag["value"]) == ("#one", "id=three", "Item 3 in the list")
    assert result["summary"] == {"total_elements": 3, "found": 3, "not_found": 0} and result["steps"][2]["locator"] == "id=list"


def test_a_target_that_was_not_found_is_named():
    result = _plan([DRAG], "", [None, "id=one"])
    assert "target_locator" not in result["steps"][1] and [e["description"] for e in result["not_found"]] == ["Item 3 in the list"]


@pytest.mark.parametrize("value", ["100, 0", "100", "x=10 y=20", "to the right", "right", "50px down", "by 100 pixels", "#target", ".box a", "div.target",
                                   "xpath=//div[2]", "//div", "ul > li", "css=.x", "${target}", "{{NAME}}", "Item 1 in the list", "", None])
def test_a_place_or_an_address_is_no_element(value):
    steps = [OPEN, _step("Drag And Drop", "Item 1 in the list", value)]
    result = _plan(steps[1:], "", ["id=one"])
    assert result["summary"]["total_elements"] == 1 and "target_locator" not in result["steps"][1]


@pytest.mark.parametrize("cell, variables", [("${to}", ("${to}    xpath=//PLACEHOLDER_FOR_item_3",)), ("xpath=//PLACEHOLDER_FOR_item_3", ())])
def test_the_placeholder_becomes_the_address(cell, variables):
    steps = _plan([DRAG], "", ["#three", "#one"])["plan_steps"]
    done = _chain(_test(f"Drag And Drop    ${{one}}    {cell}", variables=("${one}    css=#one", *variables)), steps)
    assert _drags(done) == ["Drag And Drop    ${one}    css=#three"] and _chain(done, steps) == done


def test_the_writers_own_target_stays():
    steps = _plan([DRAG], "", ["#three", "#one"])["plan_steps"]
    assert _drags(_chain(_test("Drag And Drop    css=#one    text=Item 3"), steps)) == ["Drag And Drop    css=#one    text=Item 3"]
    both = ["Drag And Drop    css=#one    text=Item 3", "Click    xpath=//PLACEHOLDER_FOR_x"]
    assert _drags(_chain(_test(*both), steps)) == both
    twice = _plan([DRAG, _step("Drag And Drop", "Item 1 in the list", "Item 5 in the list")], "", ["#three", "#one", "#five"])["plan_steps"]
    line = "Drag And Drop    css=#one    xpath=//PLACEHOLDER_FOR_x"
    assert _body(_chain(_test(line), twice)) == [line]


def test_a_target_on_a_second_tab_keeps_the_way_there():
    mapping = {"elem_1": _mapping_entry("id=open", tab=1), "elem_2": _mapping_entry("id=to", tab=2, tab_opened_by="elem_1"),
               "elem_3": _mapping_entry("id=from", tab=2)}
    result = identify_elements([OPEN, _step("Click", "link"), DRAG], "", run_tool=lambda elements, url, query: {
        "success": True, "status": "success", "locator_mapping": mapping, "summary": {}})
    assert [step["keyword"] for step in result["steps"][1:]] == ["Click", "Switch Page", "Drag And Drop"]


def test_the_steps_after_a_drag_are_told_as_before():
    elements, _ = build_elements([OPEN, DRAG, _step("Keyboard Key", value="press Enter")], "")
    result = {}
    identify_elements([OPEN, DRAG, _step("Keyboard Key", value="press Enter")], "", run_tool=lambda sent, url, query: result.update(sent=sent) or {
        "success": True, "status": "success", "locator_mapping": {}, "summary": {}})
    assert [(e["description"], e.get("then")) for e in result["sent"]] == [("Item 3 in the list", None), ("Item 1 in the list", None)]
    assert result["sent"][0]["locate_only"] is True and "then" not in elements[0]


# --- 5. the number behind a name -----------------------------------------------------------------------------------------

def _row(said, value="Clark Evans", keyword="Get Text"):
    return {**_step(keyword, "first row"), "step_description": said, "value": value, "locator": "id=row", "found": True}


READS = ("${row}=    Get Text    id=row", "Should Contain    ${row}    Clark Evans")


@pytest.mark.parametrize("said", ["Check that the first row contains Clark Evans, 18", "Verify the first row shows 'Clark Evans' and 18.",
                                  'Verify the row shows "Clark Evans", "18"'])
def test_a_lost_number_is_a_missing_check(said):
    step = _row(said)
    misses = plan_misses(_chain(_test(*READS)), [step], "")
    assert [miss.kind for miss in misses] == ["missing check"] and "the number 18 is not checked" in misses[0].text
    for held in ("Should Contain    ${row}    18", "Should Be Equal As Numbers    ${age}    ${18}", "Should Be True    int($row.split()[2]) == 18"):
        assert lost_numbers(_test(*READS, held), [step]) == []


@pytest.mark.parametrize("said, value", [
    ("Check that the first 3 rows contain Clark Evans", "Clark Evans"), ("Check that Clark Evans is shown within 5 seconds", "Clark Evans"),
    ("Check the title shows Report 2026", "Report"), ("Check that Clark Evans, 18 is in row 2", "Clark Evans"),
    ("Check that the row shows Clark Evans in step 2", "Clark Evans"), ("Get the name Clark Evans, 18", "Clark Evans"),
    ("Check that the row contains Clark Evans, 18", "Clark Evans, 18"), ("Check that the row contains Clark Evans, 18", None),
])
def test_other_numbers_are_none(said, value):
    assert lost_numbers(_test(*READS), [_row(said, value)]) == []


def test_a_number_that_another_step_checks_is_not_lost():
    steps = [_row("Check that the row contains Clark Evans, 18"), _row("Check the age", "18")]
    assert lost_numbers(_test(*READS), steps) == []


def test_named_checks_of_an_odd_plan():
    assert _named_checks([{}, {"keyword": None, "value": 3}, {"keyword": "Download", "value": "a.png"}], None) == {}
