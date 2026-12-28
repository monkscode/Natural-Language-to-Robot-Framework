"""The first page of the test answered 404 or 5xx while the test was made: the user is told before Run.

Referenced by: the full suite.
Depends on: src/backend/crew_ai/element_identification.py
"""

import pytest

from src.backend.crew_ai.element_identification import identify_elements, not_found_lines, not_found_notice

PLAN = [
    {"step_description": "Open the search page", "keyword": "New Page", "value": "https://shop.test/search"},
    {"step_description": "Click the button", "keyword": "Click", "element_description": "search button"},
]
FOOTER = "You can still edit the code or run the test."


def identified(**answer):
    """identify_elements when browser-service found the button, `answer` beside its locators."""
    def run_tool(elements, url, user_query):
        return {"status": "success", "locator_mapping": {
            e["id"]: {"found": True, "best_locator": "id=go", "element_info": {}} for e in elements}, **answer}
    return identify_elements([dict(step) for step in PLAN], "search the shop", run_tool=run_tool)


@pytest.mark.parametrize("status", [404, 410, 500, 503, 599])
def test_a_missing_or_broken_first_page_is_reported_and_the_steps_stay_the_same(status):
    out = identified(page_status=status)
    assert out["page_error"] == status
    assert {**out, "page_error": None} == identified()


@pytest.mark.parametrize("status", [None, 0, 200, 304, 400, 401, 403, 429, 600, "404", 404.0, True, [404], {}])
def test_any_other_answer_says_nothing(status):
    assert identified(page_status=status)["page_error"] is None


def test_an_older_browser_service_sends_no_status():
    assert identified()["page_error"] is None


def test_a_plan_without_an_element_asks_no_page():
    assert identify_elements(PLAN[:1], "open the shop")["page_error"] is None


def test_a_failed_call_still_says_nothing_about_the_page():
    def run_tool(*_):
        raise RuntimeError("no answer")
    assert identify_elements(PLAN, "search the shop", run_tool=run_tool)["page_error"] is None


def test_the_words():
    assert not_found_lines([], [], 404) == [
        "Delivered — the first page of this test answered with an error",
        "The first web address in this test answered 404 (page not found) when we opened it. The test opens the same "
        "address, so its steps may fail there: check the address and generate again.",
        FOOTER,
    ]
    assert not_found_lines([], [], 503)[1] == (
        "The first web address in this test answered 503 (the site had an error) when we opened it. The test opens "
        "the same address, so its steps may fail there: check that the site works and generate again.")
    assert not_found_notice(0, False, 404) == (
        "The first page of this test answered 404 — details in Generation Logs below")


def test_beside_an_element_not_found_the_page_comes_first():
    lines = not_found_lines([{"cause": "not_found", "description": "search button"}], [], 404)
    assert lines[0] == "Delivered — 1 element was not found while this test was generated"
    assert "answered 404" in lines[1] and lines[2].startswith("“search button” — not found on the page")
    assert len(lines) == 4
    assert not_found_notice(1, False, 404) == (
        "The first page of this test answered 404 and 1 element was not found while generating — details in "
        "Generation Logs below")
