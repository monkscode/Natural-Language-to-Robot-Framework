"""A planned text that stands on the page in another form: "The Hound of the Baskervilles by Arthur Conan Doyle" as a title
above its author, 1101 with a small 2 behind it. browser-service says what it saw (`shown_text`, `shown_tail`); the test asks
for the parts in one element and in order, and only where nothing the user asked for gets lost."""

import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src.backend.crew_ai.element_identification import _forms_on_the_page, identify_elements, texts_as_shown
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.robot_code_normalizer import _is_quick_pattern, _whole_word_pattern, remove_row_click_guard, shown_as
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

HOUND = "The Hound of the Baskervilles by Arthur Conan Doyle"
BOOK = "The Hound of the Baskervilles\nArthur Conan Doyle\n26626 downloads"
CATALAN = "A000108\nCatalan numbers: C(n) = binomial(2n,n)/(n+1).\n(Formerly M1459 N0577)"


def finds(pattern, text):
    return re.search(pattern.replace("\\\\", "\\"), text) is not None


@pytest.mark.parametrize("value, text, parts", [
    (HOUND, BOOK, ["The Hound of the Baskervilles", "Arthur Conan Doyle"]),
    (HOUND.lower(), BOOK.upper(), ["the hound of the baskervilles", "arthur conan doyle"]),
    (HOUND, "The Hound of the Baskervilles\nby Arthur Conan Doyle", ["The Hound of the Baskervilles", "Arthur Conan Doyle"]),
    ("A000108, the Catalan numbers", CATALAN, ["A000108", "Catalan numbers"]),
    ("Status Active", "Status: Active since May", ["Status", "Active"]),
    ("Total 5", "Subtotal: 4\nTotal: 5", ["Total", "5"]),
    ("Anna Berg, New York, flat 7b", "Anna Berg\nNew York | flat 7b", ["Anna Berg", "New York", "flat 7b"]),
    ("Order 5 shipped", "Order 5 is late. Order 5: shipped", ["Order 5", "shipped"]),  # the second place
    ("Заказ 5 отправлен вчера", "Заказ 5\nотправлен вчера", ["Заказ 5", "отправлен вчера"]),
    ("Alpha one by by Bravo two", "Alpha one\nby by Bravo two", ["Alpha one", "Bravo two"]),
])
def test_the_parts_the_page_sets_apart(value, text, parts):
    pattern, *found = shown_as(value, text)
    assert found == parts
    assert finds(pattern, text) and finds(pattern, value), "what passed before passes now"
    assert not finds(pattern, parts[0]) and not finds(pattern, "\n".join(parts[::-1]))
    assert not finds(pattern, "\nnot ".join(parts))
    assert _is_quick_pattern(pattern.replace("\\\\", "\\"))


@pytest.mark.parametrize("value, text", [
    (HOUND, "The Adventures of Sherlock Holmes\nArthur Conan Doyle"),
    (HOUND, "Arthur Conan Doyle\nThe Hound of the Baskervilles"),
    ("Arthur Conan Doyle", BOOK),  # stands there as it is
    # a word of the page stands between the parts
    ("Order 5 is shipped", "Order 5 is not shipped"),
    ("Order 5 shipped", "Order 5 was cancelled. Orders that have shipped cannot be changed."),
    ("Заказ 5 отправлен", "Заказ 5\nне отправлен"),
    ("5 items in the cart", "5 items were removed from the cart"),
    ("64 tables in a join", "SQLite does not support joins containing more than 64 tables. One bit per join-table."),
    # a word of the user is missing
    ("not available", "available"),
    ("At least 5 books", "5 books"),
    ("Coffee with milk", "Coffee\nwithout milk"),
    ("Coffee with milk", "Coffee\nmilk"),
    ("Flight from Paris to London", "Flight\nLondon\nParis"),
    ("Flight Paris to London", "Flight\nParis\nLondon"),
    ("only 3 left", "3 left"),
    ("Vitamin A deficiency", "Vitamin: deficiency"),
    ("lights on and off", "lights: off"),
    ("The Beatles", "Beatles"),
    ("299792458 metres per second", "299 792 458 m s-1"),
    # a number whose neighbour belongs to another word
    ("2 items", "Qty 2\nItems per page"),
    ("2 items", "Users\n2\nItems\n5"),
    ("2 items", "Users: 2, Items: 5"),
    ("Total 5", "3\nTotal\n5\nOpen"),
    ("3 of 5", "3\n5"),
    ("Balance 5", "Balance: -5"),
    ("Total 5", "Total: 5,000"),
    ("Total 5", "Total: 5.50"),
    ("5 kg rice", "1.5 kg: rice"),
    ("5 kg rice", "-5 kg: rice"),
    ("Room 1 5 beds", "Room 1:5 beds"),
    ("3 Total", "Open 3: Total 5"),
    # two short words that only stand near each other: a label, or the value of another one
    ("No errors", "Paid\nNo\nErrors\n3"),
    ("No errors", "Paid: No\nErrors: 3"),
    ("No errors", "No, errors were found"),
    ("Not yet shipped today", "Paid: Not yet\nShipped today: 3"),
    ("John is Reporter", "Assignee\nJohn\nReporter\nMary"),
    ("Red and Blue", "Red\nBlue"),
    ("Good morning Anna Berg", "Good morning, Anna Berg"),
    # another label that ends with this one
    ("Status Active", "Status: Inactive | Last status: Active"),
    ("Status Active", "Previous status: Active\nStatus: Blocked"),
    ("Price 20", "Old price: 20\nPrice: 15"),
    ("Total 5", "Sub total: 5\nTotal: 7"),
    ("Статус активен", "Прошлый статус: активен\nСтатус: закрыт"),
    # a piece of a line, not a text of its own
    ("Order shipped", "New Order\nshipped today"),
    ("Order shipped", "Order\nshipped today"),
    ("Item [1] of Anna", "Item [1]\nAnna"),
    ("Order 5 new items", "Order 5\nNew items per page"),
    ("Status Active", "Status: Active" + " x" * 1200),
    # a small word that stands there twice may not be missing (test_a_long_text_is_compared_in_no_time)
    ("Alpha one by by Bravo two", "Alpha one\nBravo two"),
    ("Songs from the The Band", "Songs from\nThe Band"),
    ("", "a\nb"),
    (", ,", "a\nb"),
])
def test_no_cut_where_the_check_would_say_less(value, text):
    assert shown_as(value, text) is None


@pytest.mark.parametrize("call", [
    # the page has another name behind sixty words that are the same
    "shown_as('word ' * 60 + 'Bob', 'word ' * 60 + 'Ann')",
    "shown_as('one by ' * 60 + 'Bob', 'one by ' * 60 + 'Ann')",
    # the pattern of the test on a page full of words that may be missing
    "re.search(shown_as('Alpha one ' + 'by ' * 40 + 'Bravo two', 'Alpha one\\n' + 'by ' * 40 + 'Bravo two')[0]"
    ".replace(chr(92) * 2, chr(92)), 'Alpha one ' + 'by ' * 39 + 'x')",
])
def test_a_long_text_is_compared_in_no_time(call):
    """In a process of its own, for a match cannot be interrupted: it takes milliseconds, and before took years."""
    code = f"import re\nfrom src.backend.crew_ai.robot_code_normalizer import shown_as\nassert ({call}) is None"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=90)


def test_the_label_is_the_same_one_later():
    pattern = shown_as("Price 20", "Price: 20")[0]
    assert finds(pattern, "Price: 20") and finds(pattern, "Sale | Price: 20") and not finds(pattern, "Old price: 20\nPrice: 15")


@pytest.mark.parametrize("value, tail, fits", [
    ("1101", "2", True), ("D", "16", True), ("ff", "16", True), ("1101 0010", "2", True), ("15", "10", True),
    ("1102", "2", False), ("CO", "2", False), ("B", "12", False), ("C", "14", False), ("x", "1", False), ("G", "16", False),
    ("-5", "10", False), ("1101", "2|.*", False), ("1101", "99", False), ("10", "02", False),
])
def test_only_the_base_of_a_number_may_follow_it(value, tail, fits):
    form = shown_as(value, f"{value}{tail}", tail)
    assert (form is not None) is fits
    if fits:
        assert finds(form[0], value + tail) and finds(form[0], value) and form[1:] == (value,)
        assert not any(finds(form[0], other) for other in (value + "3", value + tail + "1", "1" + value + tail, value[:-1] + tail))


# ---------------------------------------------------------------------------
# From the plan to the test
# ---------------------------------------------------------------------------

HEAD = ("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${book}    css=%s\n${title}    %s\n\n*** Test Cases ***\nFind\n"
        "    New Browser    chromium    headless=True\n    New Context    viewport={'width': 1920, 'height': 1080}\n    New Page    https://shop.example/\n")
LOOP = ("    @{elements}=    Get Elements    ${book}\n    ${found}=    Set Variable    ${False}\n    FOR    ${element}    IN    @{elements}\n"
        "        ${text}=    Get Text    ${element}\n        Continue For Loop If    len($text.strip()) == 0\n"
        "        ${status}=    Run Keyword And Return Status    Should Contain    ${text}    ${title}    ignore_case=True\n"
        "        IF    ${status}\n            ${found}=    Set Variable    ${True}\n            BREAK\n        END\n    END\n"
        "    Should Be True    ${found}\n")
READ = "    ${text}=    Get Text    ${book}\n    Should Contain    ${text}    ${title}    ignore_case=True\n"


def plan(value=HOUND, locator="li.book", **seen):
    steps = [
        {"step_description": "Open the shop", "keyword": "New Page", "value": "https://shop.example/"},
        {"step_description": f"Check that {value} is in the search results", "keyword": "Get Text", "value": value,
         "element_description": "search results list"},
    ]

    def tool(elements, url, query, **_):
        assert elements[0]["shows"] == value
        entry = {"found": True, "best_locator": locator, "all_locators": [], "validation": {}, "element_info": {}, **seen}
        return {"success": True, "locator_mapping": {elements[0]["id"]: entry}}

    identified = identify_elements(steps, f"Check that {value} is there", run_tool=tool)
    assert not any(key in step for step in identified["steps"] for key in ("shown_as", "shown_text")), "the writer never sees it"
    return identified["plan_steps"]


def chain(code, steps):
    return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)), (), steps)


def line_with(code, words):
    return next(line for line in code.split("\n") if words in line)


def pattern_of(code):
    return re.split(" {2,}", line_with(code, "Should Match Regexp").split("Should Match Regexp")[1].strip())[1]


@pytest.mark.parametrize("body", [LOOP, READ])
@pytest.mark.parametrize("seen", [{}, {"shown_text": None}, {"shown_text": 5}, {"shown_text": "Something else"}, {"shown_text": BOOK, "shown_tail": 2}])
def test_without_a_sure_answer_the_test_is_todays(body, seen):
    code = HEAD % ("li.book", HOUND) + body
    assert chain(code, plan(**seen)) == chain(code, [{k: v for k, v in step.items() if k != "shown_as"} for step in plan(shown_text=BOOK)])


@pytest.mark.parametrize("code", [
    HEAD % ("li.book", HOUND) + READ,
    HEAD % ("li.book", HOUND) + READ.replace("${title}", HOUND),
    # beside a loop the whole-word rule cannot follow the test
    HEAD % ("li.book", HOUND) + READ + "    FOR    ${n}    IN RANGE    2\n        Log    ${n}\n    END\n",
    # in a branch
    HEAD % ("li.book", HOUND) + "    IF    True\n" + READ.replace("    $", "        $", 1).replace("    Should", "        Should") + "    END\n",
])
def test_one_element_is_asked_for_both_parts(code):
    steps = plan(shown_text=BOOK)
    done = chain(code, steps)
    assert pattern_of(done) == shown_as(HOUND, BOOK)[0]
    assert f"does not contain '{HOUND}'" in line_with(done, "Should Match Regexp")
    assert plan_misses(done, steps, "check it") == []
    assert chain(done, steps) == done


def test_a_loop_asks_for_all_parts_in_one_row_and_its_wait_for_each():
    steps = plan(shown_text=BOOK)
    done = chain(HEAD % ("li.book", HOUND) + LOOP, steps)
    check = line_with(done, "Run Keyword And Return Status")
    assert check.startswith("        ${status}=    Run Keyword And Return Status    Should Match Regexp    ${text}    (?i)")
    assert pattern_of(done) == shown_as(HOUND, BOOK)[0] and check.endswith("values=False")
    wait = line_with(done, "has-text")
    assert wait.endswith('>> css=:scope:has-text("The Hound of the Baskervilles"):has-text("Arthur Conan Doyle")    >    0')
    assert "Should Contain" not in done
    assert chain(done, steps) == done
    assert plan_misses(done, steps, "check it") == []


@pytest.mark.parametrize("body", [LOOP, READ])
def test_a_repaired_test_goes_the_same_way(body):
    """The repair LLM gets the test without the waits; it may keep our line or write its own again."""
    code, steps = HEAD % ("li.book", HOUND) + body, plan(shown_text=BOOK)
    done = chain(code, steps)
    assert chain(remove_row_click_guard(done), steps) == done
    assert chain(remove_row_click_guard(done), plan()) .count("Run Keyword And Ignore Error") == done.count("Run Keyword And Ignore Error")


@pytest.mark.parametrize("code", [
    HEAD % ("li.other", HOUND) + READ,  # another element
    HEAD % ("li.other", HOUND) + LOOP,
    HEAD % ("li.book", "Arthur Conan Doyle") + READ,  # another text
    HEAD % ("li.book", HOUND) + READ.replace("Should Contain", "Should Not Contain"),
    HEAD % ("li.book", HOUND) + READ.replace("Get Text", "Get Attribute").replace("${book}\n", "${book}    title\n"),
    HEAD % ("li.book", HOUND) + READ.replace("    Should", "    ${text}=    Set Variable    x\n    Should"),
    # asked of every row
    HEAD % ("li.book", HOUND) + "    @{elements}=    Get Elements    ${book}\n    FOR    ${element}    IN    @{elements}\n"
    "        ${text}=    Get Text    ${element}\n        Should Contain    ${text}    ${title}    ignore_case=True\n    END\n",
    HEAD % ("li.book", HOUND) + "    TRY\n        Log    x\n    EXCEPT\n        Log    y\n    END\n" + READ,
])
def test_every_other_line_stays(code):
    assert chain(code, plan(shown_text=BOOK)) == chain(code, plan())


def test_an_awaited_text_is_waited_for_in_the_same_form():
    steps = plan(shown_text=BOOK)
    steps[1]["step_description"] = f"Wait until {HOUND} is shown"
    done = chain(HEAD % ("li.book", HOUND) + READ, steps)
    pattern = shown_as(HOUND, BOOK)[0]
    assert done.count(pattern) == 2 and f"matches    {pattern}" in line_with(done, "Wait Until Keyword Succeeds")


def test_a_base_number_behind_the_result():
    steps = plan("1101", "id=r2", shown_text="11012", shown_tail="2")
    done = chain(HEAD % ("#r2", "1101") + READ, steps)
    assert "1101(?:2)?" in pattern_of(done)
    assert plan_misses(done, steps, "check it") == []
    done = chain(HEAD % ("#r2", "1101") + LOOP, steps)
    assert "1101(?:2)?" in pattern_of(done) and 'has-text("1101")' in done


def test_a_text_in_a_frame():
    locator = "iframe#shop >>> li.book"
    code = (HEAD % ("x", HOUND) + READ).replace("css=x", locator)
    assert pattern_of(chain(code, plan(locator=locator, shown_text=BOOK))) == shown_as(HOUND, BOOK)[0]


def test_a_secret_or_a_condition_gets_no_form():
    step = {"keyword": "Get Text", "locator": "id=a", "found": True, "shown_as": ("x", "y"), "step_description": "Check it"}
    assert texts_as_shown([{**step, "value": "{{CODE}} by Anna"}, {**step, "value": "a b", "condition_type": "IF"}, {**step, "value": ""}]) == ()
    assert texts_as_shown([{**step, "value": "a b"}, {**step, "value": "a b", "shown_as": None}]) == (("id=a", "a b", "x", "y"),)


def test_the_whole_word_pattern_is_the_one_of_before():
    assert _whole_word_pattern("costs $5") == ("(?i)(?<![0-9a-z_])costs[^\\\\S\\\\r\\\\n]+[$][^\\\\S\\\\r\\\\n]*5(?:[.,]00?)?(?![.,]?[0-9])(?![0-9a-z_])")


def test_our_pattern_does_not_keep_the_rule_for_typed_values_from_a_repaired_test():
    """rewrite_typed_value_reads leaves a file with any backslash but the chain's own alone."""
    code = HEAD % ("li.book", HOUND) + "    Fill Text    id=q    Sherlock\n    ${q}=    Get Attribute    id=q    value\n    Log    ${q}\n" + READ
    done = chain(code, plan(shown_text=BOOK)).replace("Get Property", "Get Attribute")
    assert "Get Property    id=q    value" in chain(done, plan(shown_text=BOOK))


def test_what_was_seen_counts_for_the_text_it_was_looked_up_with():
    seen = {"e": {"found": True, "best_locator": "id=r2", "shown_text": "1101 11012", "shown_tail": "2"}}
    steps = [{"keyword": "Get Text", "value": value, "step_description": "Check it"} for value in ("1011", "101")]
    assert list(_forms_on_the_page(steps, {0: "e", 1: "e"}, [{"id": "e", "shows": "1011"}], seen)) == [0]
