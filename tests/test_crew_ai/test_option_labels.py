"""The test picks an option by the page's own words (runs a4c575c9 and 4f81fa75: "75%" for "Set to 75%", "Release Group" for
"Release group": the exact label was not there and the test stopped after 30 s).

browser-service is a stand-in here (its answer is given); its own side is tests/test_agent/test_picked_option_live.py there.
"""

import pytest

from src.backend.crew_ai.element_identification import identify_elements
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step

KIND = "type dropdown"
LABEL = "Set to 75%"


def pick(value="75%", keyword="Select Options By", **more):
    return _step(keyword, KIND, value, **{"step_description": "Select 75% in the type dropdown", **more})


def read(value=None, description=KIND, keyword="Get Selected Options", **more):
    return _step(keyword, description, value, **{"step_description": "Verify 75% is selected", **more})


def should(value=None, keyword="Should Be Equal", **more):
    return _step(keyword, value=value, **more)


def identified(*steps, label=LABEL, at=("id=kind",)):
    """The merged steps after the first one: every element is found at `at`, in order (the last again), and each select
    step's element carries `label`."""
    def run_tool(elements, url, user_query):
        return {"status": "success", "locator_mapping": {
            e["id"]: _mapping_entry(at[min(i, len(at) - 1)], element_type="select",
                                    **({"option_label": label} if e["action"] == "select" and label is not None else {}))
            for i, e in enumerate(elements)}}
    out = identify_elements([dict(step) for step in (OPEN, *steps)], "pick 75%", run_tool=run_tool)
    assert out["steps"] == [{key: value for key, value in step.items() if key != "wait_for_value"} for step in out["plan_steps"]]
    return out["steps"][1:]


def texts(step):
    return step.get("value"), step.get("condition_expression"), step.get("step_description")


@pytest.mark.parametrize("planned, value", [
    ("75%", LABEL), ("label    75%", f"label    {LABEL}"), ("text 75%", f"text {LABEL}")])
def test_the_select_step_takes_the_words_of_the_page(planned, value):
    assert texts(identified(pick(planned))[0]) == (value, None, f"Select {LABEL} in the type dropdown")


@pytest.mark.parametrize("planned", ["value    75%", "index 75%"])
def test_a_pick_by_value_or_index_stays(planned):
    assert identified(pick(planned)) == identified(pick(planned), label=None)


@pytest.mark.parametrize("keyword", ["Select From List By Value", "Select From List By Index", "select  from list by value"])
def test_a_pick_by_value_or_index_that_the_keyword_says_stays(keyword):
    plan = (pick("3", keyword), read("3"))
    assert identified(*plan, label="3 stars") == identified(*plan, label=None)
    assert identified(pick("3", "Select From List By Label"), label="3 stars")[0]["value"] == "3 stars"


@pytest.mark.parametrize("label", [
    None, "75%", "", 5, ["Set to 75%"], "Set  to 75%", "Set to\n75%", "Set to\u00a075%", "Set ${x} 75%", "a\\b", "x" * 101])
def test_no_label_the_same_or_a_strange_one_changes_nothing(label):
    """No key: an older browser-service."""
    plan = (pick(), read("75%"), should("75%"))
    assert identified(*plan, label=label) == identified(*plan, label=None)


def test_a_stored_secret_stays_its_name():
    assert identified(pick("{{COLOUR}}"))[0]["value"] == "{{COLOUR}}"


@pytest.mark.parametrize("check, at", [
    ((read("75%"),), ("id=kind",)),
    ((read("==    75%", keyword="Get Text"),), ("id=kind",)),
    ((read("75%", "the selected option inside the type dropdown"),), ("id=kind", "css=#kind")),
    ((read("75%", "the selected option inside the type dropdown"),), ("id=kind", "#kind option:checked")),
])
def test_a_later_check_of_the_same_dropdown_expects_them(check, at):
    step = identified(pick(), *check, at=at)[1]
    assert step["value"].endswith(LABEL) and step["step_description"] == f"Verify {LABEL} is selected"


def test_the_check_of_what_was_read_there_too():
    said = {"step_description": "Verify that the value is 75%"}
    steps = identified(pick(), read(), should("75%"),
                       should(None, "Should Be True", condition_expression="'${selected}' == '75%'", **said))
    assert steps[2]["value"] == LABEL
    assert texts(steps[3]) == (None, f"'${{selected}}' == '{LABEL}'", f"Verify that the value is {LABEL}")


def test_a_quote_in_the_label_does_not_break_an_expression():
    check = should(None, "Should Be True", condition_expression="'${selected}' == 'mens'")
    steps = identified(pick("mens"), read("mens"), check, label="Men's")
    assert [steps[0]["value"], steps[1]["value"]] == ["Men's", "Men's"]
    assert steps[2]["condition_expression"] == "'${selected}' == 'mens'"


STARS = "3 stars"


def true(expression, said="Verify that 3 is selected", **more):
    return should(None, "Should Be True", condition_expression=expression, step_description=said, **more)


@pytest.mark.parametrize("check", [
    (read("value    ==    3"),),
    (read("index    3"), should("3")),
    (read("3", keyword="Get Element Count"),),
    (read(keyword="Get Element Count"), should("3", "Should Be Equal As Integers")),
    (read("value    ==    3", keyword="Get Property"),),
    (read(), should("3", "Should Be Equal As Numbers")),
    (read(), should("${3}", step_description="Verify that it is 3")),
    (read(), true("${rating} == 3")),
    (read(), true("len(${rating}) == 3", "Verify that 3 options are selected")),
    (read(), should("${rating} == 3", "Should Be True")),
    (read("validate    len(value) == 3"),),
], ids=lambda check: f"{check[0]['keyword']} {check[-1].get('value') or check[-1].get('condition_expression')}")
def test_a_count_a_number_or_another_attribute_stays(check):
    """"3 stars" in a number is no Python any more, and the value attribute is still 3."""
    plan = (pick("3", step_description="Select 3"), *check)
    steps = identified(*plan, label=STARS)
    assert steps[0]["value"] == STARS
    assert [texts(s) for s in steps[1:]] == [texts(s) for s in identified(*plan, label=None)[1:]]


@pytest.mark.parametrize("check, expected", [
    (read("label    ==    3"), f"label    ==    {STARS}"),
    (read("!=    3", keyword="Get Text"), f"!=    {STARS}"),
    (read("validate    value == '3'"), f"validate    value == '{STARS}'"),
])
def test_a_read_of_the_options_text_expects_them(check, expected):
    assert identified(pick("3"), check, label=STARS)[1]["value"] == expected


@pytest.mark.parametrize("expression, expected", [
    ("'${rating}' == '3'", f"'${{rating}}' == '{STARS}'"),
    ('"3" in ${rating}', f'"{STARS}" in ${{rating}}'),
    ("${rating} == ['3'] and len(${rating}) == 3", f"${{rating}} == ['{STARS}'] and len(${{rating}}) == 3"),
])
def test_only_the_quoted_words_of_an_expression_change(expression, expected):
    steps = identified(pick("3"), read(), true(expression), label=STARS)
    assert texts(steps[2]) == (None, expected, f"Verify that {STARS} is selected")


@pytest.mark.parametrize("words", ["Value pack", "Validate order"])
def test_an_option_that_begins_with_a_word_of_robot(words):
    steps = identified(pick(f"text    {words}"), read(words), label=f"Our {words}")
    assert [s["value"] for s in steps] == [f"text    Our {words}", f"Our {words}"]


GO = _step("Go To", value="https://example.com/again")


@pytest.mark.parametrize("plan, at, values", [
    # picked, then read again on a fresh page: two elements of one description, only the first one has the label
    ((pick(), GO, read("75%")), ("id=kind",), [LABEL, "https://example.com/again", LABEL]),
    ((pick(), GO, read("75%")), ("id=kind", "id=kind-2"), [LABEL, "https://example.com/again", "75%"]),
    ((read("75%"), GO, read("75%"), pick()), ("id=kind",), ["75%", "https://example.com/again", "75%", LABEL]),
    ((pick(), GO, read("75%"), pick("50%")), ("id=kind",), [LABEL, "https://example.com/again", LABEL, "50%"]),
])
def test_the_label_goes_to_its_own_step_beside_a_second_look(plan, at, values):
    assert [s["value"] for s in identified(*plan, at=at)] == values


INSIDE = "the selected option inside the type dropdown"
OTHER = _step("Go To", value="https://example.com/other")
BACK = _step("Go To", value=OPEN["value"] + "/")


@pytest.mark.parametrize("between, description, expected", [
    ((OTHER,), "volume dropdown", "75%"),         # another page, another dropdown: the same id says nothing
    ((OTHER,), KIND, LABEL),                      # the same dropdown opened again
    ((BACK,), INSIDE, LABEL), ((), INSIDE, LABEL), ((OTHER, BACK), INSIDE, LABEL),  # the same page
    ((BACK, OTHER), INSIDE, "75%"),
])
def test_the_same_locator_on_another_page_may_be_another_dropdown(between, description, expected):
    steps = identified(pick(), *between, read("75%", description), should("75%"))
    assert [step["value"] for step in steps[-2:]] == [expected, expected]


def test_another_element_that_shows_the_plans_words_stays():
    """Run a4c575c9: the meter beside the dropdown shows 75%."""
    meter = _step("Get Text", "meter", "75%", step_description="Verify the meter shows 75%")
    plan = (pick(), meter, should("75%"))
    steps = identified(*plan, at=("id=kind", "id=meter"))
    assert steps[1:] == identified(*plan, label=None, at=("id=kind", "id=meter"))[1:]
    assert steps[0]["value"] == LABEL


def test_a_click_ends_what_the_dropdown_said():
    go = _step("Click", "Go button")
    steps = identified(pick(), go, should("75%"), at=("id=kind", "id=go"))
    assert steps[2]["value"] == "75%"


def test_up_to_the_next_pick_of_that_dropdown():
    steps = identified(pick(), read("75%"), pick("50%"), read("75%"))
    assert [step["value"] for step in steps] == [LABEL, LABEL, "50%", "75%"]


def test_only_whole_words_and_never_twice():
    steps = identified(pick("Red", step_description="Select Red, not Redwood"), label="Deep Red")
    assert texts(steps[0]) == ("Deep Red", None, "Select Deep Red, not Redwood")
    steps = identified(pick(step_description="Select 'Set to 75%'"))
    assert steps[0]["step_description"] == "Select 'Set to 75%'"


def test_an_answer_that_breaks_it_costs_the_label_only(caplog):
    import src.backend.crew_ai.element_identification as module
    from unittest.mock import patch
    with patch.object(module, "_canon_locator", side_effect=RuntimeError("x")):
        assert identified(pick())[0]["value"] == "75%"
    assert "option labels skipped" in caplog.text
