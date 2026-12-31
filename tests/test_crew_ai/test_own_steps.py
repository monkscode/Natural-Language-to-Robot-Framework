"""The browser AI's own steps in the plan (src/backend/crew_ai/own_steps.py), through identify_elements."""

import pytest

from src.backend.crew_ai.element_identification import _swap_entry, identify_elements, not_found_lines, not_found_notice

FIELD, BUTTON, ITEMS = "id=search_product", "id=submit_search", "css=.productinfo p"
OPEN = {"keyword": "New Page", "step_description": "Open the page", "value": "https://example.com/products"}
TYPE = {"keyword": "Fill Text", "step_description": "Type dress", "element_description": "search field", "value": "dress"}
ENTER = {"keyword": "Press Keys", "step_description": "Press Enter to search", "element_description": "search field",
         "value": "Enter"}
READ = {"keyword": "Get Text", "step_description": "Read each name", "element_description": "product names",
        "loop_type": "FOR", "loop_source": "product names"}
CLICK_OWN = {"action": "click", "instead_of": "press Enter", "best_locator": BUTTON, "element_type": "button",
             "stability": "stable", "element_info": {"tagName": "button"}}
LOGIN_OWN = {**{k: v for k, v in CLICK_OWN.items() if k != "instead_of"}, "before": "elem_3"}
USER = {"keyword": "Fill Text", "step_description": "Type a name", "element_description": "username field", "value": "wrong"}
PASS = {"keyword": "Fill Text", "step_description": "Type a password", "element_description": "password field", "value": "bad"}
FLASH = {"keyword": "Get Text", "step_description": "Check the message", "element_description": "error message",
         "value": "Your username is invalid!"}


def entry(locator, **more):
    return {"found": True, "best_locator": locator, "all_locators": [], "element_info": {}, **more}


def steps_of(plan, mapping, query="search for dress"):
    done = identify_elements([dict(s) for s in plan], query, run_tool=lambda *a, **k: {
        "status": "success", "locator_mapping": mapping})
    return [(s["keyword"], s.get("locator"), s.get("value")) for s in done["steps"]], done


def search(plan=(OPEN, TYPE, ENTER, READ), query="search for dress", **answer):
    return steps_of(plan, {"elem_1": entry(FIELD, **answer), "elem_2": entry(ITEMS)}, query)


PLAIN = [("New Page", None, OPEN["value"]), ("Fill Text", FIELD, "dress"), ("Press Keys", FIELD, "Enter"),
         ("Get Text", ITEMS, None)]


def test_the_click_stands_in_place_of_the_enter():
    steps, done = search(own_step=CLICK_OWN)
    assert steps == [*PLAIN[:2], ("Click", BUTTON, None), PLAIN[3]]
    assert done["steps"][2]["found"] is True and done["idle_enters"] == [] and done["not_found"] == []
    assert done["summary"]["total_elements"] == 2


@pytest.mark.parametrize("enter", [
    {**ENTER, "element_description": None},                                       # gets the field's own name
    {"keyword": "Keyboard Key", "step_description": "Press Enter", "value": "press    Enter"}])
def test_every_way_to_write_the_enter(enter):
    assert search((OPEN, TYPE, enter, READ), own_step=CLICK_OWN)[0][2] == ("Click", BUTTON, None)


def test_a_wait_between_stays():
    wait = {"keyword": "Sleep", "step_description": "Wait", "value": "1s"}
    steps, _ = search((OPEN, TYPE, wait, ENTER, READ), own_step=CLICK_OWN)
    assert [s[0] for s in steps] == ["New Page", "Fill Text", "Sleep", "Click", "Get Text"]


@pytest.mark.parametrize("answer", [
    {},                                                                            # an older browser-service
    {"own_step": None}, {"own_step": "click"}, {"own_step": {**CLICK_OWN, "action": "hover"}},
    {"own_step": {**CLICK_OWN, "best_locator": " "}}, {"own_step": {**CLICK_OWN, "best_locator": 7}},
    {"own_step": {**LOGIN_OWN, "before": "elem_9"}}, {"own_step": {"action": "click"}}, {"idle_enter": "yes"}])
def test_an_answer_that_is_not_plain_changes_nothing(answer):
    steps, done = search(**answer)
    assert steps == PLAIN and done["idle_enters"] == []


@pytest.mark.parametrize("query, kept", [
    ("Search for shoes (Enter)", True), ("Search for shoes, Enter", True), ("type shoes, Enter, and check the list", True), ("type a name, enter the code", False),
    ("search for dress and press Enter", True), ("type dress, hit the return key", True), ("type dress with the Enter key", True),
    ("search for dress by pressing \"Enter\"", True), ("type dress, press on Enter", True), ("type dress, press [Enter]", True),
    ("type dress, press `Enter`", True), ("type dress, press <Enter>", True), ("type dress, press down Enter", True),
    ("type dress, press the key Enter", True), ("type dress and send Enter", True), ("type dress and Enter", True),
    ("type dress + Enter, then read the names", True), ("type dress and enter the shop", False),
    ("type dress and send the form", False),
    ("search for dress", False), ("enter dress in the search field", False), ("press the button and enter dress", False),
    ("on the page Return policy search for dress", False)])
def test_a_request_that_asks_for_enter_keeps_it(query, kept):
    steps, done = search(query=query, own_step=CLICK_OWN)
    assert (steps == PLAIN, done["idle_enters"]) == (kept, ["search field"] if kept else [])


CLICK = {"keyword": "Click", "step_description": "Click search", "element_description": "search button"}
WAIT = {"keyword": "Sleep", "step_description": "Wait", "value": "1s"}
AGAIN = {"keyword": "Fill Text", "step_description": "Type top", "element_description": "filter field", "value": "top"}


@pytest.mark.parametrize("between, kept", [
    ((), ["Click", "Get Text"]),                                       # the plan's click sends it: no Enter, no second click
    ((WAIT,), ["Sleep", "Click", "Get Text"]),
    ((READ,), ["Press Keys", "Get Text", "Click", "Get Text"]),        # what the read needs is not plain: as it was
    ((READ, AGAIN), ["Click", "Get Text", "Fill Text", "Click", "Get Text"])])  # that click sends the second typing
def test_a_plan_that_clicks_the_same_button_itself(between, kept):
    plan = [OPEN, TYPE, ENTER, *between, CLICK, {**READ, "element_description": "names"}]
    own = {"search field": entry(FIELD, own_step=CLICK_OWN), "search button": entry(BUTTON)}
    names = dict.fromkeys(s["element_description"] for s in plan if s.get("element_description"))
    steps, _ = steps_of(plan, {f"elem_{i}": own.get(n, entry(f"id=e{i}")) for i, n in enumerate(names, start=1)})
    assert [s[0] for s in steps[2:]] == kept


NONE_OWN = {"action": "none", "instead_of": "press Enter"}


def test_an_enter_nobody_needs_goes():
    """The page answered the typing, or the plan's next click sends it."""
    steps, done = search(own_step=NONE_OWN)
    assert steps == [*PLAIN[:2], PLAIN[3]] and done["idle_enters"] == [] and done["not_found"] == []


def test_an_enter_that_is_not_plainly_the_one_stays():
    assert search(own_step={"action": "none"})[0] == PLAIN
    loop = (OPEN, TYPE, {**ENTER, "loop_type": "REPEAT"}, READ)
    assert [s[0] for s in search(loop, own_step=NONE_OWN)[0]][2] == "Press Keys"
    steps, done = search(query="search for dress and press Enter", own_step=NONE_OWN)
    assert steps == PLAIN and done["idle_enters"] == []


def marked(plan, query="search for dress"):
    """The elements whose Enter browser-service is told nobody asked for."""
    told = []

    def run_tool(elements, *_args, **_more):
        told.extend(elements)
        return {"status": "success", "locator_mapping": {}}

    identify_elements([dict(s) for s in plan], query, run_tool=run_tool)
    return [e["id"] for e in told if e.get("enter_unasked") is True]


@pytest.mark.parametrize("plan, ids", [
    ((OPEN, TYPE, ENTER, READ), ["elem_1"]),
    ((OPEN, TYPE, {**ENTER, "element_description": None}, READ), ["elem_1"]),
    ((OPEN, TYPE, WAIT, ENTER, READ), ["elem_1"]),
    ((OPEN, USER, PASS, {**ENTER, "element_description": "password field"}, FLASH), ["elem_2"]),  # after two typing steps
    ((OPEN, TYPE, ENTER, READ, AGAIN, {**ENTER, "element_description": "filter field"}), ["elem_1", "elem_3"])])
def test_an_enter_nobody_asked_for_is_told(plan, ids):
    assert marked(plan) == ids


@pytest.mark.parametrize("plan", [
    (OPEN, TYPE, READ),
    (OPEN, TYPE, {**ENTER, "value": "Tab"}, READ),
    (OPEN, TYPE, {**ENTER, "value": "Escape"}, READ),
    (OPEN, TYPE, {**ENTER, "value": "ArrowDown"}, ENTER, READ),
    (OPEN, TYPE, {**ENTER, "loop_type": "REPEAT"}, READ),
    (OPEN, {**TYPE, "loop_type": "FOR"}, {**ENTER, "loop_type": "FOR"}, READ),
    (OPEN, TYPE, {**ENTER, "condition_type": "IF", "condition_value": "$x"}, READ),
    (OPEN, CLICK, ENTER, READ)])
def test_every_other_key_or_place_is_not_told(plan):
    assert marked(plan) == []


@pytest.mark.parametrize("query", ["search for dress and press Enter", "type dress, hit return", ""])
def test_a_request_that_names_enter_is_not_told(query):
    assert marked((OPEN, TYPE, ENTER, READ), query) == []


def test_a_button_that_opens_a_tab():
    """The click that took the Enter's place opened it: the test goes there right behind that click."""
    def lines(**answer):
        _, done = steps_of((OPEN, TYPE, ENTER, READ), {
            "elem_1": entry(FIELD, tab=1, **answer), "elem_2": entry(ITEMS, tab=2, tab_opened_by="elem_1")})
        return [s.get("line") or s.get("locator") for s in done["steps"]][1:]
    assert lines(own_step=CLICK_OWN) == [FIELD, BUTTON, "${tab_1}=    Switch Page    NEW", ITEMS]
    assert lines() == [FIELD, FIELD, None]  # an Enter that opens one is not followed, as ever


@pytest.mark.parametrize("step", [{**ENTER, "loop_type": "REPEAT"}, {**ENTER, "value": "Tab"},
                                  {**ENTER, "condition_type": "IF", "condition_value": "$x"}])
def test_another_key_or_a_loop_stays(step):
    assert "Click" not in [s[0] for s in search((OPEN, TYPE, step, READ), own_step=CLICK_OWN)[0]]


def login(own, plan=(OPEN, USER, PASS, FLASH)):
    return steps_of(plan, {"elem_1": entry("id=user"), "elem_2": entry("id=pass", own_step=own), "elem_3": entry("id=flash")},
                    "enter a wrong username and password")


def test_a_form_the_plan_never_sends():
    steps, done = login(LOGIN_OWN)
    assert steps[2:] == [("Fill Text", "id=pass", "bad"), ("Click", BUTTON, None), ("Get Text", "id=flash", FLASH["value"])]
    assert done["idle_enters"] == []
    steps, _ = login({"action": "press Enter", "before": "elem_3"})
    assert steps[3] == ("Press Keys", "id=pass", "Enter")


def test_a_check_of_the_typed_field_comes_first():
    check = {"keyword": "Get Text", "step_description": "Read the field", "element_description": "password field"}
    steps, _ = login(LOGIN_OWN, (OPEN, USER, PASS, check, FLASH))
    assert [s[1] for s in steps[2:]] == ["id=pass", "id=pass", BUTTON, "id=flash"]


def test_no_line_for_a_field_that_was_not_found():
    _, done = steps_of((OPEN, TYPE, ENTER, READ), {"elem_1": {"found": False, "idle_enter": True}, "elem_2": entry(ITEMS)})
    assert done["idle_enters"] == []


def test_the_line_for_the_user():
    steps, done = search(idle_enter=True)
    assert steps == PLAIN and done["idle_enters"] == ["search field"]
    lines = not_found_lines([], idle_enters=done["idle_enters"])
    assert lines[0] == "Delivered — pressing Enter changed nothing on the page"
    assert lines[1].startswith("Pressing Enter in “search field” changed nothing on the page. ") and len(lines) == 3
    assert not_found_notice(0, idle_enter=True) == (
        "Pressing Enter changed nothing on the page — details in Generation Logs below")
    assert not_found_lines([]) == []
    assert not_found_lines([], page_error=404, idle_enters=["x"])[0].endswith("answered with an error")


def test_the_line_to_a_new_tab_stays_before_its_own_step():
    """An own step stands before the message; the tab opened later is still entered right after its link."""
    link = {"keyword": "Click", "step_description": "Open the help", "element_description": "help link"}
    title = {"keyword": "Get Text", "step_description": "Check the title", "element_description": "help title", "value": "Help"}
    mapping = {"elem_1": entry("id=user", tab=1), "elem_2": entry("id=pass", tab=1, own_step=LOGIN_OWN),
               "elem_3": entry("id=flash", tab=1), "elem_4": entry("id=help", tab=1),
               "elem_5": entry("id=title", tab=2, tab_opened_by="elem_4")}
    _, done = steps_of((OPEN, USER, PASS, FLASH, link, title), mapping, "log in with a wrong name")
    assert [s.get("line") or s.get("locator") for s in done["steps"]][1:] == [
        "id=user", "id=pass", BUTTON, "id=flash", "id=help", "${tab_1}=    Switch Page    NEW", "id=title"]


# ---- a hover above a click (31 Dec 2026, x02) ----

CROSS = "xpath=//li[contains(., 'Water plants')]//button[@class='destroy']"
ROW = CROSS + " >> xpath=ancestor::*[1]"
DELETE = {"keyword": "Click", "step_description": "Delete it", "element_description": "delete button for 'Water plants'"}


def delete(step=DELETE, **more):
    return steps_of((OPEN, step), {"elem_1": entry(CROSS, **more)}, "delete it")


def test_the_pointer_goes_over_the_block_right_before_the_click():
    steps, done = delete(hover_first=ROW)
    assert steps[1:] == [("Hover", ROW, None), ("Click", CROSS, None)]
    assert done["steps"][1]["element_description"] == "block around the delete button for 'Water plants'"
    assert [s["keyword"] for s in done["plan_steps"]] == ["New Page", "Hover", "Click"]


@pytest.mark.parametrize("step, more", [
    (DELETE, {}), (DELETE, {"hover_first": None}), (DELETE, {"hover_first": " "}), (DELETE, {"hover_first": ["x"]}),
    (DELETE, {"hover_first": ROW, "found": False}),
    ({**DELETE, "loop_type": "FOR", "loop_source": "items"}, {"hover_first": ROW}),
    ({**DELETE, "condition_type": "IF", "condition_value": "x"}, {"hover_first": ROW}),
    ({**DELETE, "keyword": "Get Text"}, {"hover_first": ROW}),
])
def test_no_hover(step, more):
    assert "Hover" not in [s[0] for s in delete(step, **more)[0]]


@pytest.mark.parametrize("address, swapped", [("id=milk", "id=%{NLRF_SECRET_ITEM}"), ("text=milk", "text=%{NLRF_SECRET_ITEM}"),
                                              ("[title='milk']", "[title='%{NLRF_SECRET_ITEM}']")])
def test_a_stored_value_in_the_address_of_the_hover_is_swapped_as_in_the_click(address, swapped):
    out = _swap_entry(entry(address, hover_first=f"{address} >> xpath=ancestor::*[1]"), {"milk": "{{ITEM}}"})
    assert (out["best_locator"], out["hover_first"]) == (swapped, f"{swapped} >> xpath=ancestor::*[1]")
