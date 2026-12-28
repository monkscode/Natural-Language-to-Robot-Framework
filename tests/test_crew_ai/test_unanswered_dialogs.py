"""The page asked for a confirmation or a text while the test was made, and the request says no answer: the test presses
Cancel, and the user is told before Run.

Referenced by: the full suite.
Depends on: src/backend/crew_ai/element_identification.py
"""

import pytest

from src.backend.crew_ai.element_identification import (
    identify_elements,
    not_found_lines,
    not_found_notice,
)

OPEN = {"step_description": "Open the orders", "keyword": "New Page", "value": "https://shop.test/orders"}
DELETE = {"step_description": "Click Delete", "keyword": "Click", "element_description": "Delete button"}
RENAME = {"step_description": "Click Rename", "keyword": "Click", "element_description": "Rename button"}
FOOTER = "You can still edit the code or run the test."
CONFIRM = (" — the page asked for a confirmation there, and your request does not say what to answer. We pressed OK to go "
           "on, but the test presses Cancel: what OK starts does not happen in it. Say the answer in your request, for "
           "example “accept the confirmation”, and generate again.")
PROMPT = (" — the page asked for a text in a pop-up there, and your request does not say what to type. The test presses "
          "Cancel. Say it in your request, for example “type Ann into the pop-up and accept it”, and generate again.")


def identified(steps, dialogs, **entry):
    """identify_elements when browser-service answered `dialogs` ({element id: kinds}) by its own choice."""
    def run_tool(elements, url, user_query):
        return {"status": "success", "locator_mapping": {
            e["id"]: {"found": True, "best_locator": f"id={e['id']}", "element_info": {}, **entry,
                      **({"dialogs": dialogs[e["id"]]} if e["id"] in dialogs else {})} for e in elements}}
    return identify_elements([dict(step) for step in steps], "delete the order", run_tool=run_tool)


def test_a_confirmation_is_reported_and_the_steps_stay_the_same():
    out = identified([OPEN, DELETE, RENAME], {"elem_1": ["confirm"]})
    assert out["dialogs"] == [{"kind": "confirm", "description": "Delete button"}]
    assert {**out, "dialogs": []} == identified([OPEN, DELETE, RENAME], {})


def test_also_when_the_element_was_not_found():
    out = identified([OPEN, DELETE], {"elem_1": ["prompt"]}, found=False)
    assert out["dialogs"] == [{"kind": "prompt", "description": "Delete button"}] and out["not_found"]


@pytest.mark.parametrize("told", [["alert"], ["beforeunload"], [], None, "confirm", 7, {"confirm": 1}, [["confirm"]]])
def test_only_a_question_the_test_answers_with_cancel_is_reported(told):
    """An alert has only OK, and the Browser library lets the test leave a page that asks."""
    assert identified([OPEN, DELETE], {"elem_1": told})["dialogs"] == []


def test_a_plan_that_names_a_dialog_in_words_we_cannot_read_is_left_alone():
    """browser-service was told no answer, but the test may hold one."""
    step = {"step_description": "Press OK in the box", "keyword": "Handle Future Dialogs", "value": "press OK"}
    assert identified([OPEN, step, DELETE], {"elem_1": ["confirm"]})["dialogs"] == []


def test_a_name_plans_invent_for_the_dialog_step_tells_the_answer_too():
    sent = []
    step = {"step_description": "Accept the box", "keyword": "Handle Next Dialog", "value": "accept"}
    identify_elements([OPEN, step, DELETE], "delete the order", run_tool=lambda elements, *_: sent.extend(elements) or {})
    assert sent[0]["dialog"] == {"action": "accept"}


def test_an_answer_that_comes_later_in_the_plan_does_not_silence_an_earlier_question():
    later = {"step_description": "Accept the box", "keyword": "Handle Future Dialogs", "value": "accept"}
    out = identified([OPEN, DELETE, OPEN, later, RENAME], {"elem_1": ["confirm"]})
    assert out["dialogs"] == [{"kind": "confirm", "description": "Delete button"}]


def test_the_words():
    asked = [{"kind": "confirm", "description": "Delete button"}, {"kind": "prompt", "description": "Rename button"},
             {"kind": "confirm", "description": "Empty button"}]
    assert not_found_lines([], [], None, dialogs=asked) == [
        "Delivered — the page asked a question your request does not answer",
        "“Delete button”, “Empty button”" + CONFIRM,
        "“Rename button”" + PROMPT,
        FOOTER,
    ]
    assert not_found_notice(0, asked=True) == (
        "The page asked a question your request does not answer — details in Generation Logs below")


def test_beside_another_finding_that_one_keeps_the_title():
    asked = [{"kind": "confirm", "description": "Delete button"}]
    lines = not_found_lines([{"cause": "not_found", "description": "order list"}], [], None, dialogs=asked)
    assert lines[0] == "Delivered — 1 element was not found while this test was generated"
    assert lines[2:] == ["“Delete button”" + CONFIRM, FOOTER]
    assert not_found_lines([], [], 404, dialogs=asked)[0] == "Delivered — the first page of this test answered with an error"
    assert not_found_notice(1, asked=True) == (
        "1 element was not found while generating and the page asked a question your request does not answer — details in "
        "Generation Logs below")
    assert not_found_lines([]) == []
