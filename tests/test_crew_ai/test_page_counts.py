"""The test says how many elements the real page shows: from the plan's number to the finished test and the user's line.

browser-service is a stand-in here (its answer is given); its own side is tests/test_agent/test_page_count_live.py there.
"""

import time

import pytest

from src.backend.crew_ai.element_identification import (
    build_elements,
    identify_elements,
    not_found_lines,
    not_found_notice,
)
from src.backend.crew_ai.robot_code_normalizer import note_page_counts
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step

BOOKS = "book items"
LOC = "article.product_pod"


def count(value="== 20", description=BOOKS, said="Count the books and verify there are 20", **more):
    return _step("Get Element Count", description, value, **{"step_description": said, **more})


def is_true(expression="$count == 20", **more):
    return _step("Should Be True", condition_expression=expression,
                 **{"step_description": "Verify there are 20 books, not 120 or 20.5", **more})


def sent(*steps):
    """The number sent for each element, in order."""
    return [element.get("expects_count") for element in build_elements([OPEN, *steps])[0]]


def identified(*steps, **answer):
    """identify_elements on the plan when browser-service answers `answer` for every element; the elements it was sent."""
    seen = []

    def run_tool(elements, url, user_query):
        seen.extend(dict(element) for element in elements)
        return {"status": "success",
                "locator_mapping": {e["id"]: _mapping_entry(LOC, element_type="collection", **answer) for e in elements}}
    out = identify_elements([dict(step) for step in (OPEN, *steps)], "count the 20 books", run_tool=run_tool)
    return out, seen


SURE = {"page_count": 55, "page_count_sure": True}


# ---------------------------------------------------------------------------
# Which number is sent
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["20", "== 20", "==20", "==    20"])
def test_the_number_in_the_count_step_is_sent(value):
    assert sent(count(value)) == [20]


@pytest.mark.parametrize("expression", ["$count == 20", "${count} == 20", "len($books) == 20", "{count} == 20"])
def test_the_number_in_the_check_right_after_is_sent(expression):
    assert sent(count(None), is_true(expression)) == [20]
    assert sent(_step("Get Elements", BOOKS), is_true(expression)) == [20]
    assert sent(count(None), _step("Should Be True", value=expression)) == [20]


@pytest.mark.parametrize("text", [
    ">= 20", "> 20", "!= 20", "0", "== 0", "20.5", "1,234", "20 items", "at least 20", "${expected}", "== 20 or 21", "-20", ""])
def test_any_other_comparison_sends_nothing(text):
    assert sent(count(text)) == [None]
    assert sent(count(None), is_true(f"$count {text}")) == [None]


@pytest.mark.parametrize("expression", ["$n == $m", "$a == 5 and $b == 20", "int($price) == 20", "$n == '20'", "20 == 20"])
def test_an_expression_that_is_more_than_one_name_and_a_number_sends_nothing(expression):
    assert sent(count(None), is_true(expression)) == [None]


@pytest.mark.parametrize("expression", ["$" * 2_500 + "x" + "}" * 2_500, "$count" + " " * 40_000 + "<= 5", "$count" + "}" * 60_000],
                         ids=["nested", "blanks", "brackets"])
def test_a_long_expression_takes_no_time(expression):
    """The plan's text has no length limit, and the whole server waits while one is matched (3,000 signs: 2 seconds)."""
    start = time.perf_counter()
    assert sent(count(None), is_true(expression)) == [None]
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize("more", [{"loop_type": "FOR"}, {"loop_type": "REPEAT"}, {"condition_type": "IF"},
                                  {"condition_value": "$x"}])
def test_a_step_in_a_loop_or_under_a_condition_sends_nothing(more):
    assert sent(count(**more)) == [None]
    assert sent(count(None), is_true(**more)) == [None]


def test_the_check_must_follow_the_count():
    assert sent(count(None), _step("Log", value="x"), is_true()) == [None]


def test_nothing_is_sent_for_a_page_the_browser_ai_does_not_see():
    lost = _step("Keyboard Key", value="press the red button")  # neither done by browser-service nor told to the AI
    assert sent(_step("Click", "menu"), lost, count()) == [None, None]
    # the element was found before the click that may change its number
    assert sent(_step("Get Text", BOOKS), _step("Click", "next"), count()) == [None, None]
    assert sent(_step("Click", "next"), count()) == [None, 20]


def test_an_element_that_is_clicked_later_sends_nothing():
    assert sent(count(), _step("Click", BOOKS)) == [None]


def test_a_text_check_and_a_reading_step_send_nothing():
    assert sent(_step("Get Text", "price", "20"), _step("Get Text", "total"), is_true()) == [None, None]


# ---------------------------------------------------------------------------
# What comes back
# ---------------------------------------------------------------------------

def _plan(out):
    return [(s["keyword"], s.get("value"), s.get("condition_expression"), s["step_description"]) for s in out["steps"][1:]]


def test_a_proven_number_replaces_the_requests_in_the_count_step():
    out, seen = identified(count(), **SURE)
    assert _plan(out) == [("Get Element Count", "== 55", None, "Count the books and verify there are 55")]
    assert out["page_counts"] == [{"said": 20, "shows": 55, "sure": True, "description": BOOKS, "locator": LOC}]
    # browser-service gets the sentence's words, and nothing of it is a missing element
    assert seen[0]["expects_count"] == 20 and seen[0]["description"] == BOOKS
    assert out["not_found"] == []


def test_a_proven_number_replaces_it_in_the_check_after_the_count_as_a_whole_number():
    out, _ = identified(count(None, said="Count the 20 books of 2024"), is_true(), **SURE)
    assert _plan(out) == [
        ("Get Element Count", None, None, "Count the 55 books of 2024"),
        ("Should Be True", None, "$count == 55", "Verify there are 55 books, not 120 or 20.5")]


@pytest.mark.parametrize("words", [
    "under £20", "under $ 20", "for 20 €", "20% off", "20 % off", "on 20/12/2026", "on 12-20-2026", "at 20:15", "at 9:20", "rows 1-20",
    "order #20", "20.5 kg", "1,20 m", "120", "B20"])
def test_the_same_number_in_other_words_of_the_step_stays(words):
    """The writer and the repair read these words."""
    out, _ = identified(count(None, said=f"Count the 20 books, {words}"), is_true(), **SURE)
    assert out["steps"][1]["step_description"] == f"Count the 55 books, {words}"


def test_a_number_the_plan_names_in_both_steps_changes_in_both():
    out, _ = identified(count(), is_true(), **SURE)
    assert out["steps"][1]["value"] == "== 55" and out["steps"][2]["condition_expression"] == "$count == 55"
    out, _ = identified(count(), is_true("$total == 7"), **SURE)
    assert out["steps"][1]["value"] == "== 55" and out["steps"][2]["condition_expression"] == "$total == 7"


@pytest.mark.parametrize("counts, expression", [
    (count(None), "$n == 20"), (count(None), "$total == 20"), (count(None), "$num_books == 20"), (count(None), "$product_count == 20"),
    (count(None), "$total_items == 20"), (count(None), "$number_of_books == 20"),
    (count(None), "$bookCount == 20"), (count(None), "len($book_list) == 20"), (count(None), "len($elements) == 20"),
    (_step("Get Elements", "all titles", "stored", step_description="Read them"), "len($stored) == 20"),  # the step names it
    (_step("Get Elements", "the entries", step_description="Count"), "${len(entry_list)} == 20"),
])
def test_a_check_that_names_the_count_gets_the_proven_number(counts, expression):
    out, _ = identified(counts, is_true(expression), **SURE)
    assert out["steps"][2]["condition_expression"] == expression.replace("20", "55") and out["page_counts"][0]["sure"]


@pytest.mark.parametrize("own", [None, "== 20"])
@pytest.mark.parametrize("expression", [
    "$product_price == 20", "$discount == 20", "$account_id == 20", "$x == 20"])
def test_a_check_of_another_name_keeps_its_number_and_the_user_is_told(expression, own):
    """Nothing ties `$product_price` to the books counted before it: 55 books are no price."""
    out, _ = identified(count(own), is_true(expression), **SURE)
    assert out["steps"][1].get("value") == own and out["steps"][2]["condition_expression"] == expression
    assert out["steps"][2]["step_description"] == "Verify there are 20 books, not 120 or 20.5"
    assert [(c["said"], c["shows"], c["sure"]) for c in out["page_counts"]] == [(20, 55, False)]


@pytest.mark.parametrize("wait", [
    _step("Sleep", value="5s"), _step("Wait For Elements State", "spinner", "hidden"), _step("Wait For Condition", value="$x"),
    _step("Wait Until Element Is Visible", "new row")])
def test_a_count_after_a_wait_keeps_its_own_number(wait):
    out, _ = identified(count(), wait, count(), **SURE)
    assert (out["steps"][1]["value"], out["steps"][3]["value"]) == ("== 55", "== 20")
    out, _ = identified(_step("Get Elements", BOOKS), wait, count(), **SURE)  # counted for the first step, before the wait
    assert out["steps"][3]["value"] == "== 20"
    out, _ = identified(wait, count(), _step("Log", value="x"), count(), **SURE)  # a wait before the first count is over
    assert (out["steps"][2]["value"], out["steps"][4]["value"]) == ("== 55", "== 55")


def test_a_wait_for_the_counted_element_itself_is_its_first_step():
    out, _ = identified(_step("Wait For Elements State", BOOKS, "visible"), count(), **SURE)
    assert out["steps"][2]["value"] == "== 55"


def test_the_words_of_another_step_stay():
    out, _ = identified(count(), _step("Click", "book 20", step_description="Open book 20"), **SURE)
    assert out["steps"][2]["step_description"] == "Open book 20"
    assert out["steps"][2]["element_description"] == "book 20"


@pytest.mark.parametrize("answer", [
    {},                                                    # an older browser-service, or the numbers agree
    {"page_count": "55", "page_count_sure": True},
    {"page_count": -3, "page_count_sure": True},
    {"page_count": 0, "page_count_sure": True},
    {"page_count": True, "page_count_sure": True},
    {"page_count": 55.0, "page_count_sure": True},
    {"page_count": None, "page_count_sure": True},
    {"page_count_sure": True},
    {"page_count": 20, "page_count_sure": True},
])
def test_nonsense_changes_nothing_and_says_nothing(answer):
    out, _ = identified(count(), **answer)
    assert _plan(out)[0][1] == "== 20" and out["page_counts"] == []


@pytest.mark.parametrize("answer", [
    {"page_count": 55, "page_count_sure": False}, {"page_count": 55}, {"page_count": 55, "page_count_sure": "true"},
    {"page_count": 1, "page_count_sure": True}])
def test_a_number_that_is_not_proven_leaves_the_plan_and_is_told(answer):
    out, _ = identified(count(), **answer)
    assert _plan(out) == [("Get Element Count", "== 20", None, "Count the books and verify there are 20")]
    (told,) = out["page_counts"]
    assert (told["said"], told["shows"], told["sure"]) == (20, answer["page_count"], False)


def test_a_number_nobody_asked_for_changes_nothing():
    out, _ = identified(count(">= 20"), **SURE)
    assert _plan(out)[0][1] == ">= 20" and out["page_counts"] == []


def test_an_element_that_was_not_found_has_no_number():
    out, _ = identified(count(), **SURE, found=False)
    assert _plan(out)[0][1] == "== 20" and out["page_counts"] == []
    assert out["not_found"] == [{"cause": "not_found", "description": BOOKS}]


def test_two_counts_of_two_elements():
    out, _ = identified(count(), count("== 5", "menu entries", "Verify 5 entries"), **SURE)
    assert [s["value"] for s in out["steps"][1:]] == ["== 55", "== 55"]
    assert [(c["said"], c["description"]) for c in out["page_counts"]] == [(20, BOOKS), (5, "menu entries")]


def test_the_same_element_counted_twice():
    """Right after each other both checks mean the same page; after a click the second one is another page's."""
    out, _ = identified(count(), _step("Get Elements", BOOKS), is_true(), **SURE)
    assert out["steps"][1]["value"] == "== 55" and out["steps"][3]["condition_expression"] == "$count == 55"
    assert len(out["page_counts"]) == 1
    for between in (_step("Click", "next"), _step("Go To", value="https://example.com/2")):
        out, _ = identified(count(), between, count(), **SURE)
        assert (out["steps"][1]["value"], out["steps"][3]["value"]) == ("== 55", "== 20")
    out, _ = identified(count(), count("== 7", said="Verify that 7 of the 20 are new"), **SURE)
    assert (out["steps"][1]["value"], out["steps"][2]["value"]) == ("== 55", "== 7")
    assert out["steps"][2]["step_description"] == "Verify that 7 of the 20 are new"  # another number's check


def test_a_fault_costs_the_number_never_the_generation(monkeypatch):
    monkeypatch.setattr("src.backend.crew_ai.element_identification._page_counts", lambda *a: 1 / 0)
    out, _ = identified(count(), **SURE)
    assert out["page_counts"] == [] and out["steps"][1]["value"] == "== 20"


# ---------------------------------------------------------------------------
# The finished test
# ---------------------------------------------------------------------------

HEAD = ("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${loc}    css=article.product_pod\n\n"
        "*** Test Cases ***\nT\n    New Page    https://example.com\n")
NOTE = "    # Your request says 20, the page showed 55\n"
TOLD = {"said": 20, "shows": 55, "sure": True, "description": BOOKS, "locator": LOC}


def noted(body, *counts, head=HEAD):
    code, told = note_page_counts(head + body, counts or (TOLD,))
    return code[len(head):], [c["checks"] for c in told]


@pytest.mark.parametrize("before, check", [
    ("", "    Get Element Count    ${loc}    ==    55\n"),
    ("", "    ${n}=    Browser.Get Element Count    article.product_pod    ==    55    Expected 20 books\n"),
    ("    ${n}=    Get Element Count    ${loc}\n", "    Should Be True    ${n} == 55\n"),
    ("    ${n}=    Get Element Count    ${loc}\n    Log    ${n}\n", "    Should Be Equal As Integers    ${n}    55\n"),
    ("    @{books}=    Get Elements    ${loc}\n    ${n}=    Get Length    ${books}\n", "    Should Be True    $n == 55\n"),
    ("    @{books}=    Get Elements    ${loc}\n",
     "    Should Be True    len($books) == 55    msg='len($books) == 55' should be true\n"),
    ("    @{books}=    Get Elements    ${loc}\n", "    Length Should Be    ${books}    55\n"),
    ("    ${x}=    Set Variable    css=article.product_pod\n    ${n}=    Get Element Count    ${x}\n",
     "    Should Be Equal    ${n}    ${55}\n"),
])
def test_the_comment_stands_above_the_check(before, check):
    assert noted(before + check + "    Close Browser\n") == (before + NOTE + check + "    Close Browser\n", [55])


def test_a_test_with_a_loop_keeps_its_bytes_and_gets_the_comment():
    body = ("    @{books}=    Get Elements    ${loc}\n    FOR    ${b}    IN    @{books}\n        Get Text    ${b}\n    END\n"
            "    ${n}=    Get Length    ${books}\n")
    check = "    Should Be True    ${n} == 55\n"
    assert noted(body + check) == (body + NOTE + check, [55])
    crlf = (HEAD + body + check).replace("\n", "\r\n")
    assert note_page_counts(crlf, (TOLD,))[0] == (HEAD + body + NOTE + check).replace("\n", "\r\n")


@pytest.mark.parametrize("body, checks", [
    ("    Get Element Count    ${loc}    ==    20\n", 20),                # the writer kept the old number
    ("    Get Element Count    css=li    ==    55\n", None),              # another element's count
    ("    Get Text    ${loc}    ==    55\n", None),                       # no count
    ("    ${n}=    Get Element Count    ${loc}\n    Log    55\n", None),
    ("    ${n}=    Get Element Count    ${loc}\n    Should Be True    ${n} == 7    55 books\n", None),
    ("    Set Test Variable    ${a}    1\n    Get Element Count    ${loc}    ==    55\n", None),  # a file the reader refuses
])
def test_no_check_of_the_pages_number_no_comment(body, checks):
    assert noted(body) == (body, [checks])


@pytest.mark.parametrize("before", [
    "    @{books}=    Get Elements    ${loc}\n    ${n}=    Evaluate    len($books)\n",
    "    @{books}=    Get Elements    ${loc}\n    @{t}=    Create List\n    FOR    ${b}    IN    @{books}\n"
    "        Append To List    ${t}    ${b}\n    END\n    ${n}=    Get Length    ${t}\n",
])
def test_a_count_the_reader_cannot_follow_is_the_only_check_of_that_number(before):
    check, other = "    Should Be True    ${n} == 55\n", "    Should Be True    ${m} == 55\n"
    assert noted(before + check) == (before + NOTE + check, [55])
    assert noted(before + check.replace("55", "20"), {**TOLD, "sure": False}) == (before + check.replace("55", "20"), [20])
    assert noted(before + check + other) == (before + check + other, [None])  # which of the two is not known


def test_a_name_that_is_filled_again_is_no_count_any_more():
    first = "    ${n}=    Get Element Count    ${loc}\n    Should Be Equal As Integers    ${n}    20\n"
    other = "    Should Be Equal As Integers    ${n}    55\n"
    for again in ("    ${n}=    Get Element Count    css=li\n", "    ${n}=    Get Text    id=total\n", "    ${N}=    Set Variable    55\n"):
        body = first + again + other
        assert noted(body) == (body, [20])
    for derived in ("    ${n}=    Convert To Integer    ${n}\n", "    ${n}=    Get Element Count    ${loc}\n", "    ${m}=    Get Text    id=a\n"):
        body = first.replace("20", "7") + derived
        assert noted(body + other) == (body + NOTE + other, [55])


def test_a_number_that_is_not_proven_gets_no_comment():
    body = "    Get Element Count    ${loc}    ==    20\n"
    assert noted(body, {**TOLD, "sure": False}) == (body, [20])
    other = "    Get Element Count    ${loc}    ==    55\n"
    assert noted(other, {**TOLD, "sure": False}) == (other, [55])


def test_two_counts_get_a_comment_each():
    first, second = "    Get Element Count    ${loc}    ==    55\n", "    Get Element Count    css=li    ==    55\n"
    menu = {**TOLD, "said": 5, "locator": "li"}
    assert noted(first + second, TOLD, menu) == (NOTE + first + NOTE.replace("20", "5") + second, [55, 55])
    assert noted(first + first, TOLD, {**TOLD, "said": 7}) == (NOTE + first + NOTE.replace("20", "7") + first, [55, 55])


def test_no_number_keeps_the_very_text_and_a_fault_keeps_it_too(monkeypatch):
    code = HEAD + "    Get Element Count    ${loc}    ==    55\n"
    assert note_page_counts(code, ()) == (code, [])
    monkeypatch.setattr("src.backend.crew_ai.robot_code_normalizer._parse_suite", lambda *_: 1 / 0)
    assert note_page_counts(code, (TOLD,)) == (code, [{**TOLD, "checks": None}])


# ---------------------------------------------------------------------------
# What the user reads
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("change, line", [
    ({"checks": 55}, "Your request says 20, the page shows 55 (“book items”). The test checks 55: please check which one is right."),
    ({"checks": 20}, "Your request says 20, the page shows 55 (“book items”). The test still checks 20."),
    ({"checks": 20, "sure": False}, "Your request says 20, we counted 55 (“book items”) but are not sure these are the "
                                    "right elements. The test still checks 20."),
    ({"checks": None}, "Your request says 20, the page shows 55 (“book items”). We could not find this check in the test: "
                       "please read which number it expects."),
])
def test_the_line_follows_the_finished_test(change, line):
    lines = not_found_lines([], [{**TOLD, **change}])
    assert lines == ["Delivered — we counted another number of elements than your request says", line,
                     "You can still edit the code or run the test."]


def test_a_missing_element_and_a_number_stand_together():
    missing = [{"cause": "not_found", "description": "main heading"}]
    lines = not_found_lines(missing, [{**TOLD, "checks": 55, "description": 'the "new" books'}])
    assert lines[0] == "Delivered — 1 element was not found while this test was generated"
    assert "“main heading”" in lines[1] and '(“the "new" books”)' in lines[2] and len(lines) == 4
    assert not_found_lines(missing) == [lines[0], lines[1], lines[3]]


def test_the_cards_line_speaks_of_the_number():
    end = " — details in Generation Logs below"
    assert not_found_notice(0, True) == "We counted another number of elements than your request says" + end
    assert not_found_notice(1) == "1 element was not found while generating" + end
    assert not_found_notice(2, True) == (
        "2 elements were not found while generating and we counted another number of elements than your request says" + end)
