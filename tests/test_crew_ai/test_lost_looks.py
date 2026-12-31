"""Five requests of 31 Dec 2026 whose element was looked for at the wrong moment, or its address thrown away.

A slider read again after a key (the second look found nothing), two sweets with one description, a key in a field after
another field, an entry looked for after it was cleared. browser-service is a stand-in here.
"""

import logging

import pytest

from src.backend.crew_ai import element_identification
from src.backend.crew_ai.element_identification import build_elements, identify_elements
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step


def _identified(steps, mapping):
    return identify_elements([OPEN, *steps], "", run_tool=lambda elements, url, query: {
        "success": True, "status": "success", "locator_mapping": mapping, "summary": {}})


def _locators(steps, mapping):
    return [step.get("locator") for step in _identified(steps, mapping)["steps"][1:]]


# --- a later look that found nothing keeps the address of the first -------------------------------------------------------

SLIDER = "temperature slider thumb"
READ, CLICK = _step("Get Attribute", SLIDER), _step("Click", SLIDER)
KEY = _step("Press Keys", SLIDER, "PageUp")
LOST = {"found": False, "error": "it is the entire picture"}
OTHER = _step("Click", "send button")


def test_the_slider_is_read_at_its_first_address(caplog):
    mapping = {"elem_1": _mapping_entry("css=#id-temp-slider"), "elem_2": LOST}
    with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
        result = _identified([READ, CLICK, KEY, READ], mapping)
    assert [s.get("locator") for s in result["steps"][1:]] == ["css=#id-temp-slider"] * 4
    assert result["not_found"] == [] and result["summary"] == {"total_elements": 2, "found": 2, "not_found": 0}
    assert "(signal: first-look-kept)" in caplog.text and mapping["elem_2"] is LOST


def test_the_nearest_look_that_found_it_counts():
    mapping = {"elem_1": _mapping_entry("id=a"), "elem_2": _mapping_entry("id=b"), "elem_3": LOST}
    assert _locators([CLICK, READ, CLICK, READ], mapping) == ["id=a", "id=b", "id=a", "id=b"]


def test_what_the_first_look_measured_stays_with_it():
    """Its classes, its count, the browser AI's own step: they belong to the moment before the click."""
    first = _mapping_entry("id=a", element_info={"className": "closed", "tagName": "button"}, changed_by_action="elem_9", idle_enter=True)
    steps = _identified([CLICK, READ], {"elem_1": first, "elem_2": LOST})["steps"]
    assert (steps[1]["element_classes"], steps[2]["element_classes"], steps[2]["locator"]) == ("closed", "", "id=a")


@pytest.mark.parametrize("steps, first, why", [
    ([READ, _step("Go To", value="https://example.com/b"), READ], {}, "another page"),
    ([CLICK, _step("Go Back"), CLICK, READ], {}, "a page came between"),
    ([CLICK, _step("Get Classes", SLIDER)], {}, "its classes were seen before the click"),
    ([CLICK, READ], {"best_locator": "text=CLICK ME"}, "the click may have changed that text"),
    ([CLICK, READ], {"best_locator": 'role=button[name="Click me"]'}, "the same"),
    ([CLICK, READ], {"best_locator": "xpath=//b[contains(., 'Click me')]"}, "the same"),
    ([CLICK, READ], {"best_locator": "xpath=//b[normalize-space()='Click me']"}, "the same"),
    ([CLICK, READ], {"best_locator": "xpath=//b[.='Click me']"}, "the same"),
    ([CLICK, READ], {"best_locator": '[aria-label="Mute"]'}, "it says Unmute now"),
    ([CLICK, READ], {"best_locator": "input[value='Follow']"}, "the same"),
    ([CLICK, READ], {"best_locator": "li:nth-child(1)", "stability": "positional"}, "the click may have moved the rows"),
    ([CLICK, READ], {"found": False}, "there is no first address"),
])
def test_no_address_where_it_may_be_another_element(steps, first, why):
    result = _identified(steps, {"elem_1": {**_mapping_entry("id=a"), **first}, "elem_2": LOST})
    assert result["steps"][-1].get("found") is False, why
    assert "not_found" in [entry["cause"] for entry in result["not_found"]]


@pytest.mark.parametrize("address", ["[role='slider']", "id=my-text-id", "iframe#context >>> id=a", "input[type='text']", "textarea"])
def test_an_address_that_only_looks_like_a_text_is_kept(address):
    assert _locators([READ, CLICK, KEY, READ], {"elem_1": _mapping_entry(address), "elem_2": LOST}) == [address] * 4


def test_a_click_that_opened_a_tab_ends_the_first_look():
    steps = [CLICK, READ, OTHER]
    mapping = {"elem_1": _mapping_entry("id=a", tab=1), "elem_2": LOST, "elem_3": _mapping_entry("id=c", tab=2, tab_opened_by="elem_1")}
    assert [s.get("found") for s in _identified(steps, mapping)["steps"] if s.get("element_description")] == [True, False, True]


def test_a_second_check_of_another_text_gets_no_address_of_the_first():
    """Two shown texts are two places: the first one's address would read the first text twice."""
    a, b = (_step("Get Text", "message", text, step_description=f"Verify the message shows {text}") for text in ("Saved", "Sent"))
    assert _locators([a, b], {"elem_1": _mapping_entry("id=a"), "elem_2": LOST}) == ["id=a", None]


@pytest.mark.parametrize("steps", [[_step("Hover", "price tag"), _step("Get Text", "price tag")], [_step("Get Text", "price tag"), _step("Hover", "price tag")]])
def test_a_hover_and_a_read_never_share_an_address(steps):
    """They have an element each because a read must not get an address that holds its value (_hovered_and_read)."""
    assert _locators(steps, {"elem_1": _mapping_entry("id=a"), "elem_2": LOST}) == ["id=a", None]


def test_a_read_that_names_no_text_gets_no_address_of_the_first():
    """A click may open another page in the same tab: a text that stands at that address there would pass "it changed"."""
    text = _step("Get Text", SLIDER)
    assert _locators([CLICK, text], {"elem_1": _mapping_entry("id=a"), "elem_2": LOST}) == ["id=a", None]
    named = _step("Get Text", SLIDER, "Clicked", step_description="Check that it shows Clicked")
    assert _locators([CLICK, named], {"elem_1": _mapping_entry("id=a"), "elem_2": LOST}) == ["id=a", "id=a"]


def test_a_tool_that_answers_nothing_stays_without_addresses():
    assert _locators([CLICK, READ], {}) == [None, None]


# --- "is in the basket" names a text the element shows ---------------------------------------------------------------------

def _said(text, sentence):
    return _step("Get Text", "item title in the basket list", text, step_description=sentence)


def _shows(*steps):
    return [element.get("shows") for element in build_elements([OPEN, *steps])[0]]


@pytest.mark.parametrize("form", ["Verify {} is in the basket", "Make sure '{}' is present in the basket", "Check that {} is listed",
                                  "Verify {} is present.", "Check that {} is on the page", "Verify {} is currently listed in the cart"])
def test_two_sweets_are_two_elements(form):
    assert _shows(_said("Bon Bons", form.format("Bon Bons")), _said("Jellies", form.format("Jellies"))) == ["Bon Bons", "Jellies"]


@pytest.mark.parametrize("form", [
    "Verify {} is not in the basket", "Verify {} is no longer listed", "Check that {} is not present", "Verify {} isn't in the basket",
    "Verify {} is in the basket no more", "Verify neither {} is in the basket", "Check that {} is absent in the basket",
    "Verify {} is in the basket or the wish list", "Verify {} is in the basket, not in the wish list", "Get {} which is in the basket",
    "Verify more than {} is in the basket and paid",
])
def test_a_text_that_is_not_there_is_never_promised(form):
    assert _shows(_said("Bon Bons", form.format("Bon Bons"))) == [None]


def test_one_check_that_a_text_is_gone_keeps_both_on_one_element():
    """On the wrong of two elements "no longer listed" could never fail (_checked_as_one)."""
    steps = [_said("Bon Bons", "Verify Bon Bons is in the basket"), OTHER, _said("Jellies", "Verify Jellies is in the basket"),
             _said("Bon Bons", "Verify Bon Bons is no longer in the basket")]
    _, ids = build_elements([OPEN, *steps])
    assert ids[1] == ids[3] == ids[4]


def test_a_secret_or_a_variable_is_never_sent():
    assert _shows(_said("{{NAME}}", "Verify {{NAME}} is in the basket"), _said("${x}", "Verify ${x} is in the basket")) == [None]


# --- a key in a field after another field ---------------------------------------------------------------------------------

FIELD, KIND = "search input field", _step("Select Options By", "type dropdown", "Release Group")
FILL, ENTER = _step("Fill Text", FIELD, "Abbey Road"), _step("Press Keys", FIELD, "Enter")
RESULT = _step("Get Text", "results table", "The Beatles", step_description="Verify the table shows The Beatles")


def _thens(*steps):
    return [element.get("then") for element in build_elements([OPEN, *steps])[0]]


def test_the_enter_after_the_type_was_chosen_is_told():
    elements = build_elements([OPEN, FILL, KIND, ENTER, RESULT])[0]
    assert [e.get("then") for e in elements] == [None, ["click elem_1 again", "press Enter"], None]
    assert elements[2]["shows"] == "The Beatles"  # the page of the results is there


def test_a_look_at_a_new_element_in_between_takes_the_focus_too():
    """browser-service may click while it looks for the next element: the field gets its click again."""
    assert _thens(FILL, RESULT, ENTER) == [None, ["click elem_1 again", "press Enter"]]


def test_a_second_key_goes_where_the_first_one_went():
    assert _thens(FILL, KIND, _step("Press Keys", FIELD, "ArrowDown"), ENTER) == [
        None, ["click elem_1 again", "press ArrowDown", "press Enter"]]


@pytest.mark.parametrize("steps", [
    [_step("Click", "buy button"), KIND, _step("Press Keys", "buy button", "Enter")],              # a click would press it once more
    [_step("Check Checkbox", "news box"), KIND, _step("Press Keys", "news box", "Space")],
    [KIND, _step("Click", "x button"), _step("Press Keys", "type dropdown", "Enter")],
    [FILL, KIND, {**ENTER, "condition_type": "IF"}],
    [FILL, KIND, {**ENTER, "loop_type": "REPEAT"}],
    [FILL, KIND, _step("Press Keys", FIELD, "some words")],                                       # no key
    [FILL, KIND, _step("Press Keys", FIELD, "{{PW}}")],
    [FILL, _step("Go To", value="https://example.com/b"), ENTER],
    [FILL, KIND, _step("Reload"), ENTER],
])
def test_no_other_key_is_told(steps, caplog):
    with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
        assert not any(_thens(*steps))
    assert "(signal: plan-step-not-sent)" in caplog.text


# --- what a click takes away is looked for before the click ---------------------------------------------------------------

NEW, CLEAR = "todo text input field", _step("Click", "clear completed button")
ADD = [_step("Fill Text", NEW, "Call mum"), _step("Press Keys", NEW, "Enter")]
GONE = _step("Wait For Elements State", "todo item label for 'Call mum' in the todo list", "hidden")
LEFT = _step("Get Text", "todo count label", "2 items left", step_description="Check that 2 items are left")


def _looked_at(*steps):
    """The descriptions in the order browser-service looks, and the description each step got."""
    elements, ids = build_elements([OPEN, *steps])
    assert list(ids) == sorted(ids) and [e["id"] for e in elements] == [f"elem_{n}" for n in range(1, len(elements) + 1)]
    name = {e["id"]: e["description"] for e in elements}
    for index, element_id in ids.items():
        assert name[element_id] == steps[index - 1]["element_description"]
    return [e["description"] for e in elements]


BEFORE = [NEW, GONE["element_description"], CLEAR["element_description"]]


def test_the_cleared_entry_is_looked_for_before_it_is_cleared():
    assert _looked_at(*ADD, CLEAR, GONE) == BEFORE
    elements = build_elements([OPEN, *ADD, CLEAR, GONE])[0]
    assert elements[0]["then"] == ["press Enter"] and elements[1] == {
        "id": "elem_2", "description": GONE["element_description"], "action": "get_text", "group": False, "locate_only": True}


@pytest.mark.parametrize("gone", [
    {**GONE, "keyword": "Get Element States"}, {**GONE, "value": "detached"},
    {**GONE, "keyword": "Wait Until Element Is Not Visible", "value": None}, {**GONE, "element_description": "CALL MUM entry"},
])
def test_every_wait_until_it_is_gone(gone):
    assert _looked_at(*ADD, CLEAR, gone)[1] == gone["element_description"]


@pytest.mark.parametrize("name", [
    "message 'Call mum' in the chat", "message 'Call mum' that was sent", "completed todo item 'Call mum'", "in progress card Call mum", "Call mum",
    "card Call mum in the Processing column", "Call mum with status Saving", "'Call mum' entry of the saving account",
])
def test_an_entry_is_there_before_the_click_whatever_it_is_called(name):
    assert _looked_at(*ADD, CLEAR, {**GONE, "element_description": name})[1] == name


def test_a_text_that_only_sounds_busy_is_an_entry():
    add = [_step("Fill Text", NEW, "Loading dock"), ADD[1]]
    assert _looked_at(*add, CLEAR, {**GONE, "element_description": "todo item 'Loading dock'"})[1] == "todo item 'Loading dock'"


def test_a_second_round_keeps_its_click():
    """The entry has its element by now: moving that look would cut the words "click elem_3 again"."""
    elements = build_elements([OPEN, *ADD, CLEAR, GONE, CLEAR, GONE])[0]
    assert [e.get("then") for e in elements] == [["press Enter"], None, ["click it again"]]


@pytest.mark.parametrize("alert", [_step("Wait For Alert", value="accept"), _step("Handle Future Dialogs", value="accept")])
def test_the_steps_between_and_a_confirmed_question_do_not_matter(alert):
    other = {**GONE, "element_description": "the mark of 'Call mum'"}
    assert _looked_at(*ADD, CLEAR, LEFT, GONE, other) == [NEW, GONE["element_description"], other["element_description"],
                                                         CLEAR["element_description"], LEFT["element_description"]]
    elements = build_elements([OPEN, *ADD, CLEAR, alert, GONE])[0]
    assert [e["description"] for e in elements] == BEFORE and elements[2]["dialog"] == {"action": "accept"}


def test_a_text_the_plan_checked_before_counts_too():
    seen = _step("Get Text", "first row", "Praveen", step_description="Check that the first row shows Praveen")
    assert _looked_at(seen, CLEAR, {**GONE, "element_description": "row of Praveen"})[1] == "row of Praveen"


@pytest.mark.parametrize("steps", [
    [_step("Click", "start button"), _step("Wait For Elements State", "loading bar", "hidden")],                # it comes with the click
    [_step("Fill Text", NEW, "Call dad"), CLEAR, GONE],                                                       # the plan never made it
    [ADD[0], _step("Click", "add button"), {**GONE, "element_description": "notice 'Call mum was added'"}],    # the click makes it
    [ADD[0], _step("Fill Text", "mail field", "x"), CLEAR, {**GONE, "element_description": "'Saving Call mum'"}],
    [_step("Fill Text", NEW, "Call"), CLEAR, {**GONE, "element_description": "Calling sign"}],                 # no whole word
    # typed and sent, and yet the click brings it
    [*ADD, _step("Click", "refresh button"), {**GONE, "element_description": "Loading Call mum overlay"}],
    [*ADD, CLEAR, {**GONE, "element_description": "spinner of 'Call mum'"}],
    [_step("Fill Text", NEW, "Load"), ADD[1], CLEAR, {**GONE, "element_description": "Loading Load"}],
    [*ADD, CLEAR, {**GONE, "element_description": "notice 'Call mum was deleted'"}],
    [*ADD, CLEAR, {**GONE, "element_description": "toast that says 'Call mum' deleted"}],
    [*ADD, CLEAR, {**GONE, "element_description": "message 'Entry Call mum successfully deleted'"}],
    [*ADD, CLEAR, {**GONE, "element_description": "notice 'Call mum is deleted'"}],
    [*ADD, CLEAR, {**GONE, "element_description": "Deleting entry Call mum"}],
    [*ADD, CLEAR, {**GONE, "element_description": "Call mum saving overlay"}],
    [_step("Fill Text", NEW, "2"), CLEAR, {**GONE, "element_description": "row 2"}],                           # a number is no name
    [_step("Fill Text", NEW, "{{NAME}}"), CLEAR, {**GONE, "element_description": "row of {{NAME}}"}],
    [*ADD, CLEAR, {**GONE, "value": "visible"}],
    [*ADD, CLEAR, _step("Get Text", "'Call mum' mark", "hidden")],                                                 # it reads the word "hidden"
    [*ADD, _step("Fill Text", "note field", "x"), GONE],                                                      # no click in front
    [*ADD, GONE],
    [*ADD, CLEAR, _step("Go To", value="https://example.com/b"), GONE],
    [*ADD, {**CLEAR, "loop_type": "REPEAT"}, GONE],
    [*ADD, CLEAR, {**GONE, "loop_type": "UNTIL"}],
    [*ADD, {**CLEAR, "condition_type": "IF"}, GONE],
    [*ADD, CLEAR, {**GONE, "condition_type": "IF"}],
    [*ADD, _step("Click", GONE["element_description"]), GONE],                                                # looked at already
])
def test_every_other_plan_keeps_its_order(steps):
    seen = []
    for step in steps:
        if step.get("element_description") and step["element_description"] not in seen:
            seen.append(step["element_description"])
    assert _looked_at(*steps) == seen


def test_an_entry_added_with_a_click_is_there_too():
    add = [ADD[0], _step("Click", "add button")]
    assert _looked_at(*add, CLEAR, GONE) == [NEW, "add button", GONE["element_description"], CLEAR["element_description"]]


def test_a_navigation_before_the_click_goes_with_the_first_look_on_that_page():
    elements = build_elements([OPEN, *ADD, _step("Go To", value="https://example.com/b"), CLEAR, GONE])[0]
    assert [e.get("navigate_before") for e in elements] == [None, "https://example.com/b", None]


def test_the_test_keeps_the_order_of_the_plan():
    steps = _identified([*ADD, CLEAR, GONE], {
        "elem_1": _mapping_entry("css=.new-todo"), "elem_2": _mapping_entry("text=Call mum"), "elem_3": _mapping_entry("css=.clear")})["steps"]
    assert [(s["keyword"], s.get("locator")) for s in steps[1:]] == [
        ("Fill Text", "css=.new-todo"), ("Press Keys", "css=.new-todo"), ("Click", "css=.clear"), ("Wait For Elements State", "text=Call mum")]
