"""A read whose element was looked at too early gets a look of its own (build_elements, looked_too_early).

Three real requests of 30 Dec 2026: one page for each of two animals, a button that says something else after the click, and a
field whose error class comes with the Enter. browser-service is a stand-in here.
"""

import pytest

from src.backend.crew_ai.element_identification import build_elements, change_waits_from, identify_elements
from src.backend.crew_ai.plan_check import plan_misses
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step

B = "https://example.com/b"
BUTTON, FIELD, TOTAL = "button in the innermost frame", "email input field", "base stat total"
CLICK = _step("Click", BUTTON)
READ = _step("Get Text", BUTTON, "clicked", step_description="Verify the button shows clicked")
FILL, ENTER = _step("Fill Text", FIELD, "not-an-email"), _step("Press Keys", FIELD, "Enter")
CLASSES = _step("Get Classes", FIELD)
GO, BACK = _step("New Page", value=B), _step("Go To", value="https://example.com")
TOTAL_READ, OTHER = _step("Get Text", TOTAL), _step("Click", "send button")
SAID = _step("Get Text", BUTTON, "clicked", step_description="Check that the button says it was clicked")  # the real sentence


def _ids(*steps):
    """The element id of every step that has one, and the elements."""
    elements, ids = build_elements([OPEN, *steps])
    return [ids[i] for i in sorted(ids)], elements


@pytest.mark.parametrize("steps, expected", [
    ((TOTAL_READ, GO, TOTAL_READ), ["elem_1", "elem_2"]),                                      # the two animals
    ((TOTAL_READ, GO, TOTAL_READ, BACK, TOTAL_READ), ["elem_1", "elem_2", "elem_3"]),
    ((TOTAL_READ, GO, TOTAL_READ, _step("Get Attribute", TOTAL)), ["elem_1", "elem_2", "elem_2"]),
    ((_step("Get Texts", "book titles"), GO, _step("Get Texts", "book titles")), ["elem_1", "elem_2"]),
    ((CLICK, READ), ["elem_1", "elem_2"]),
    ((CLICK, SAID), ["elem_1", "elem_2"]),                                                     # the button in the frame
    ((CLICK, _step("Wait For Elements State", BUTTON, "visible"), READ), ["elem_1", "elem_1", "elem_2"]),
    ((_step("Get Text", BUTTON), CLICK, _step("Get Text", BUTTON)), ["elem_1", "elem_1", "elem_2"]),
    ((CLICK, READ, READ), ["elem_1", "elem_2", "elem_2"]),
    ((CLICK, _step("Get Text", BUTTON), CLICK, _step("Get Text", BUTTON)), ["elem_1", "elem_2", "elem_1", "elem_3"]),  # an action keeps its element
    ((CLICK, SAID, CLICK, SAID), ["elem_1", "elem_2", "elem_1", "elem_2"]),                     # found by the same words
    ((CLICK, _step("Press Keys", BUTTON, "Enter"), READ), ["elem_1", "elem_1", "elem_2"]),
    ((FILL, ENTER, CLASSES), ["elem_1", "elem_1", "elem_2"]),                                  # the refused address
    ((FILL, CLASSES), ["elem_1", "elem_2"]),
    ((FILL, OTHER, CLASSES), ["elem_1", "elem_2", "elem_3"]),
    ((CLASSES, OTHER, CLASSES), ["elem_1", "elem_2", "elem_3"]),
])
def test_a_read_that_was_looked_at_too_early_gets_its_own_look(steps, expected):
    assert _ids(*steps)[0] == expected


@pytest.mark.parametrize("steps, expected", [
    ((FILL, ENTER), ["elem_1", "elem_1"]),
    ((FILL, _step("Get Text", FIELD, "not-an-email")), ["elem_1", "elem_1"]),                  # type X, the field holds X
    ((FILL, ENTER, _step("Get Text", FIELD, "not-an-email")), ["elem_1"] * 3),
    ((TOTAL_READ, TOTAL_READ), ["elem_1", "elem_1"]),
    ((CLASSES, CLASSES), ["elem_1", "elem_1"]),
    ((TOTAL_READ, _step("Go To", value="the reports page"), TOTAL_READ), ["elem_1", "elem_1"]),  # nowhere to go to
    ((READ, CLICK, READ), ["elem_1"] * 3),                                                     # found by this very text
    # the date field after its calendar: it is where it was
    ((_step("Click", "date field"), _step("Click", "day 20"), _step("Get Text", "date field")), ["elem_1", "elem_2", "elem_1"]),
    # what these ask about may be gone, and a look for it would find nothing
    ((CLICK, _step("Wait For Elements State", BUTTON, "hidden")), ["elem_1", "elem_1"]),
    ((CLICK, _step("Get Element States", BUTTON, "detached")), ["elem_1", "elem_1"]),
    ((TOTAL_READ, GO, _step("Get Element Count", TOTAL, "0")), ["elem_1", "elem_1"]),
    ((_step("Check Checkbox", "news box"), _step("Get Checkbox State", "news box", "checked")), ["elem_1", "elem_1"]),
    ((_step("Select Options By", "country list", "India"), _step("Get Selected Options", "country list", "India")), ["elem_1"] * 2),
    ((_step("Select Options By", "country list", "India"), _step("Get Classes", "country list")), ["elem_1"] * 2),
    ((_step("Click", "book titles"), _step("Get Texts", "book titles")), ["elem_1", "elem_1"]),  # a group
    # one loop, and a step that may not run
    ((_step("Click", BUTTON, loop_type="REPEAT"), _step("Get Text", BUTTON, "9", loop_type="UNTIL")), ["elem_1", "elem_1"]),
    ((CLICK, _step("Get Text", BUTTON, condition_type="IF", condition_value="${x} > 1")), ["elem_1", "elem_1"]),
    # browser-service did not take the key: its page is not the test's
    ((_step("Get Text", BUTTON), _step("Press Keys", BUTTON, "PageUp"), _step("Get Text", BUTTON)), ["elem_1"] * 3),
])
def test_every_other_step_keeps_the_first_look(steps, expected):
    assert _ids(*steps)[0] == expected


def test_a_check_that_could_mean_either_text_keeps_one_element():
    """_checked_as_one: on the wrong of two elements a check that a text is NOT there can never fail."""
    said = [_step("Get Text", BUTTON, value, step_description=text) for value, text in (
        ("A", "Verify the button shows A"), ("B", "Verify the button shows B"), ("A", "Verify the button no longer shows A"))]
    assert set(_ids(CLICK, said[0], CLICK, said[1], said[2])[0]) == {"elem_1"}


def test_browser_service_is_sent_to_the_other_page_first():
    _, elements = _ids(TOTAL_READ, GO, TOTAL_READ)
    assert elements == [{"id": "elem_1", "description": TOTAL, "action": "get_text", "group": False},
                        {"id": "elem_2", "description": TOTAL, "action": "get_text", "group": False, "navigate_before": B}]


def test_a_wait_before_the_read_does_not_lose_the_navigation():
    ids, elements = _ids(TOTAL_READ, GO, _step("Wait For Elements State", TOTAL, "visible"), TOTAL_READ)
    assert ids == ["elem_1", "elem_1", "elem_2"] and elements[1]["navigate_before"] == B


def test_the_second_look_is_never_acted_on_and_later_clicks_are_still_told():
    _, elements = _ids(CLICK, READ, CLICK, READ)
    assert [(e["action"], e.get("then")) for e in elements] == [("click", None), ("get_text", ["click elem_1 again"])]


ESCAPE, RESULT = _step("Press Keys", FIELD, "Escape"), _step("Get Text", "result message", "Done", step_description="Verify it says Done")


@pytest.mark.parametrize("steps, expected", [
    # the key is told to the element of the look, so that the result is looked for after it
    ((FILL, CLASSES, ENTER, RESULT), [("input", None), ("get_text", ["press Enter"]), ("get_text", None)]),
    ((FILL, CLASSES, ESCAPE, RESULT), [("input", None), ("get_text", ["press Escape"]), ("get_text", None)]),
    ((CLICK, SAID, _step("Press Keys", BUTTON, "Enter"), RESULT), [("click", None), ("get_text", ["press Enter"]), ("get_text", None)]),
])
def test_a_second_look_leaves_the_focus_in_the_field(steps, expected):
    elements = _ids(*steps)[1]
    assert [(e["action"], e.get("then")) for e in elements] == expected
    assert elements[-1]["shows"] == "Done"


def test_the_focus_does_not_survive_a_navigation():
    """The field of the page before: browser-service stands on another page now, a key there would go anywhere."""
    elements = _ids(FILL, GO, _step("Get Text", FIELD), ENTER)[1]
    assert [(e["action"], e.get("then")) for e in elements] == [("input", None), ("get_text", None)]


def test_the_text_a_check_expects_goes_to_the_second_look():
    text = _step("Get Text", BUTTON, "Clicked!", step_description="Verify the button shows Clicked!")
    _, elements = _ids(CLICK, text)
    assert [e.get("shows") for e in elements] == [None, "Clicked!"]


def _identified(steps, mapping):
    return identify_elements([OPEN, *steps], "", run_tool=lambda elements, url, query: {
        "success": True, "locator_mapping": mapping, "summary": {}})


def test_each_step_gets_its_own_address_and_classes():
    """The key back to the step is the element's id: two elements of one description overwrite nothing."""
    result = _identified([FILL, ENTER, CLASSES], {
        "elem_1": _mapping_entry("id=email", element_info={"className": "textinput"}),
        "elem_2": _mapping_entry("id=email", element_info={"className": "textinput is-invalid"})})
    assert [s.get("element_classes") for s in result["steps"][1:]] == ["textinput", "textinput", "textinput is-invalid"]
    assert result["summary"] == {"total_elements": 2, "found": 2, "not_found": 0}

    result = _identified([TOTAL_READ, GO, TOTAL_READ], {
        "elem_1": _mapping_entry("css=#tab-25 td"), "elem_2": _mapping_entry("css=#tab-26 td")})
    assert [s.get("locator") for s in result["steps"]] == [None, "css=#tab-25 td", None, "css=#tab-26 td"]


def test_a_second_look_that_finds_nothing_is_named_once_and_leaves_the_click_alone():
    result = _identified([CLICK, READ], {"elem_1": _mapping_entry("text=CLICK ME"), "elem_2": {"found": False}})
    assert [(s.get("found"), s.get("locator")) for s in result["steps"][1:]] == [(True, "text=CLICK ME"), (False, None)]
    assert result["not_found"] == [{"cause": "not_found", "description": BUTTON}]


def test_a_test_with_both_addresses_leaves_nothing_out():
    steps = _identified([CLICK, READ], {"elem_1": _mapping_entry("text=CLICK ME"), "elem_2": _mapping_entry("css=p.done")})["steps"]
    code = ("*** Variables ***\n${button}    text=CLICK ME\n${said}    css=p.done\n\n*** Test Cases ***\nT\n"
            "    New Page    https://example.com\n    Click    ${button}\n    ${text}=    Get Text    ${said}\n"
            "    Should Contain    ${text}    clicked    ignore_case=True\n")
    assert plan_misses(code, steps, "click it and check that it says clicked") == []


def test_the_read_waits_until_the_click_changed_it():
    """The second look may be marked as changed by the click; a read on the click's own element never was."""
    steps = [OPEN, CLICK, READ]
    ids = build_elements(steps)[1]
    mapping = {"elem_1": _mapping_entry("id=b"), "elem_2": _mapping_entry("id=b", changed_by_action="elem_1")}
    assert change_waits_from(steps, ids, mapping) == [{"read_locator": "id=b", "action_locator": "id=b"}]
