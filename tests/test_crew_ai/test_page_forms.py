"""What the plan was written for, and the form the page has (batch a on release 1.0.89, 31 Dec 2026).

A plan's own expression on the page's text (g05, m03, m07, n07), a hyphen the page writes as a space (g09), a noun behind the
text a check names (k05), a new tab only the plan's sentence names (j07), an entry of a list that must be gone (n01). Each
through the real chain; an expression is run as Robot runs it: `$x` is a name no generator or lambda sees, a module comes by its name.
"""

import builtins
import contextlib
import re
import time
from types import SimpleNamespace

import pytest

from src.backend.crew_ai.element_identification import _says_it_shows, build_elements, identify_elements
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.robot_code_normalizer import _is_quick_pattern, _parse_suite, _whole_word_pattern, fit_plan_expressions
from src.backend.services.dryrun_service import extract_and_normalize_robot_code
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step


def _test(*lines, variables=()):
    return "\n".join(["*** Settings ***", "Library    Browser", "", "*** Variables ***", "${url}    https://example.com", *variables, "",
                      "*** Test Cases ***", "Request", "    New Page    ${url}", *(f"    {line}" for line in lines)])


def _chain(code, steps=()):
    done = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)), (), steps)
    assert extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=done)), (), steps) == done
    return done


def _body(code):
    lines = code.replace("\r", "").split("\n")
    at = next(i for i, line in enumerate(lines) if line.startswith("    New Page"))
    return [line.strip() for line in lines[at + 1:] if line.startswith("    ") and "ALL_REQUESTS_ANSWERED" not in line]


class _Robot(dict):
    """Robot's namespace of an expression: a name nobody set is a module."""

    def __missing__(self, name):
        if name.startswith("RF_VAR_") or hasattr(builtins, name):
            raise KeyError(name)
        return __import__(name)


def _run(condition, keyword="Should Be True", **texts):
    """What the condition gives on a page that shows these texts, after the chain."""
    code = _chain(_test(*(f"${{{name}}}=    Get Text    id={name}" for name in texts), f"{keyword}    {condition}"))
    step = next(step for step in _parse_suite(code).tests[0].steps if step.keyword == keyword.split("    ")[-1].lower())
    cell = step.args[0].replace("\\\\", "\0").replace("\\", "").replace("\0", "\\")
    # a copy of the names in the globals would let a lambda see them: Robot's does not
    return eval(re.sub(r"\$(\w+)", r"RF_VAR_\1", cell), {}, _Robot({f"RF_VAR_{name}": text for name, text in texts.items()}))  # noqa: S307


def _same(condition, keyword="Should Be True"):
    code = _test("${x}=    Get Text    id=x", "${y}=    Get Text    id=y", f"{keyword}    {condition}")
    assert fit_plan_expressions(code) == code


# --- 1a. the digits of a text with two numbers ---------------------------------------------------------------------------

JOINED = "float(''.join(c for c in $x if c.isdigit() or c == '.'))"
LANDER = "Lander Module: 1752 kg including Rover of 26 kg"


def test_the_three_weights_of_the_table_add_up():
    kept = "float(''.join(c for c in ${} if c.isdigit() or c == '.'))"
    total = "{} + {} == {}".format(*(kept.replace("{}", name) for name in ("propulsion", "lander", "total")))
    page = {"propulsion": "Propulsion Module: 2148 kg", "lander": LANDER, "total": "Total: 3900 kg"}
    assert _run(total, **page) is True
    assert _run(total, **{**page, "total": "Total: 3926 kg"}) is False
    assert _run(total, **{**page, "lander": "Lander Module: 1753 kg including Rover of 26 kg"}) is False


@pytest.mark.parametrize("own", [
    JOINED, "float(''.join([ch for ch in $x if ch in '0123456789.']))", "float(''.join(c for c in $x if c.isdigit() or c in '.,'))",
    "float(re.sub('[^0-9.]', '', $x))", r"float(re.sub(r'[^\d.]', '', $x))", r"float(re.sub('[^\\d.]+', '', $x))",
])
def test_every_way_to_join_digits_reads_the_number_behind_the_label(own):
    assert _run(own, "${n}=    Evaluate", x=LANDER) == 1752


@pytest.mark.parametrize("text, number", [
    (LANDER, 1752),
    ("Lander Module:\n1752.5 kg (with 26 kg Rover)", 1752.5),
    ("Module 3: 1752 kg including Rover of 26 kg", 1752),  # a number in the label, a space behind the colon
    ("Preis: €12.50 inkl. Versand in 3 Tagen", 12.5),
    ("Total: 5 (10)", 5),
    # everything else is joined as before
    ("Total: $8.00", 8), ("3900 kg", 3900), ("1 752 kg", 1752), ("Total: 1 752 kg", 1752), ("Phone: 555 0199", 5550199),
    ("Price: 5 to 10 EUR", 510), ("Price: 5 EUR to 10 EUR", 510), ("Price: 5-10 EUR and more for all", 510), ("Size: 10 x 20 cm", 1020),
    ("Date: 12 May 2026", 122026), ("Opens at 12:30 for all the 5 guests", 12305),
    ("Propulsion: 2148 kg in the first line\nLander: 1752 kg", 21481752),  # two labels: which one is meant?
    ("Propulsion: 2148 kg for all of it, Lander: 1752 kg", 21481752),
    ("Phone: +1 (555) 123-4567", 15551234567), ("Tel: +49 (0) 30 1234567", 490301234567),  # a bracket inside a number
    ("Change: -5 kg since the last 3 days", 53), ("Stars: 12k of the more than 30", 1230), ("12: 5 of the other things 3", 1253),
])
def test_only_label_number_words_number_is_read_that_way(text, number):
    assert _run(JOINED, "${n}=    Evaluate", x=text) == number


@pytest.mark.parametrize("text", ["a" * 50_000, "a: 5 " + "a " * 50_000, "a: 5" + " " * 50_000, "a: 5 a" + " " * 50_000 + "7", ":" * 50_000],
                         ids=["word", "words", "spaces", "spaces-in-between", "colons"])
def test_a_long_text_is_read_at_once(text):
    started = time.perf_counter()
    with contextlib.suppress(ValueError):  # no digit at all
        _run(JOINED, "${n}=    Evaluate", x=text)
    _run("50 in $x", x=text)
    assert time.perf_counter() - started < 2


def test_the_joined_digits_of_anything_else_stay():
    _same("float(''.join(c for c in $z if c.isdigit() or c == '.')) > 5")  # no page text
    _same("''.join(c for c in $x if c.isalpha()) == 'a'")
    _same("''.join(c for c in $x if c.isdigit() or c == '-') == '555-0199'")  # a phone number
    _same("any(c.isdigit() for c in $x)")
    _same("re.sub('[^a-z]', '', $x) == 'a'")


# --- 1b. a number in a text ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, holds", [
    ("Result: 50", True), ("50", True), ("$50.00", True), ("50%", True), ("20% of 250 = 50.", True), ("50\n20", True),
    ("Result: 250", False), ("Result: 500", False), ("50.5", False), ("1.50", False), ("50,000", False), ("1,050", False), ("-50", False),
    ("50k", False), ("50 million", False), ("10 50", False), ("50 000", False), ("A50", False), ("50th", False), ("", False),
])
def test_a_number_is_looked_for_as_a_whole_number(text, holds):
    assert _run("50 in $x", x=text) is holds
    assert _run("50 not in $x", x=text) is not holds


def test_the_result_of_the_calculator():
    own = "50 in $result or float($result) == 50"
    assert _run(own, result="Result: 50") is True
    with pytest.raises(ValueError, match="could not convert"):
        _run(own, result="Result: 40")


@pytest.mark.parametrize("own, text, holds", [
    ("1050 in $x", "Total 1,050.00", True), ("1050 in $x", "1050", True), ("1050 in $x", "21,050", False), ("1050 in $x", "1,050,000", False),
    ("110.3 in $x", "Sum 110.30", True), ("110.3 in $x", "110.35", False), ("110.3 in $x", "1110.3", False),
    ("50 in $x and 20 in $x", "20 of 50", True),
])
def test_other_numbers(own, text, holds):
    assert _run(own, x=text) is holds


def test_a_number_in_a_list_or_a_text_in_a_text_stays():
    _same("50 in $numbers")
    _same("'50' in $x")
    _same("True in $x")
    _same("50 in [$x, $y]")
    _same("50 in float($x)")


# --- 1c. one amount in another -------------------------------------------------------------------------------------------

BOTH = "$total_price in $unit_price or $unit_price in $total_price"


@pytest.mark.parametrize("unit, total, holds", [
    ("$8.00 x 1", "Total: $8.00", True), ("$8.00", "Total: $8", True), ("€1,590.00", "Total € 1590", True), ("$8.00", "$8.00 $8.00", True),
    ("$8.00 x 2", "Total: $16.00", False), ("$8.00", "Total: $8.50", False), ("$8.00 $9.00", "Total: $8.00 $1.00", False),
    ("$8.00 x 2", "Total: $8.00", False), ("2 x $8.00", "Total: $8.00", False), ("1 x $8.00", "Total: $8.00", True), ("$8 x 1", "Total: $8.00", True),
    ("$8.00", "Total: €8.00", False), ("USD 8.00 x 1", "Total: USD 8.00", True),
    ("$8.00 x 1", "- $8.00", False), ("8 pieces", "Total: 8", False), ("", "Total: $8.00", True),  # an empty text is in every text
])
def test_two_amounts_are_compared_as_numbers(unit, total, holds):
    assert _run(BOTH, total_price=total, unit_price=unit) is holds


@pytest.mark.parametrize("total, holds", [
    ("Total: ($8.00)", False), ("($ 8.00)", False), ("(US$8.00)", False), ("(€8.00)", False),  # a bill's way to write -$8.00
    ("Total: -$8.00", False), ("Total: $8.00", True), ("Total ($8.00 with tax)", True), ("Total (1 item): $8.00", True),
])
def test_an_amount_alone_in_brackets_is_not_the_same_amount(total, holds):
    assert _run("$unit_price in $total_price", total_price=total, unit_price="Unit price: $8.00") is holds


def test_one_direction_too_and_nothing_but_money():
    reads = [f"${{{name}}}=    Get Text    id={name}" for name in ("total_price", "unit_price")]
    assert fit_plan_expressions(_test(*reads, f"Should Be True    {BOTH}")).count("'nan'") == 1
    assert _run("$unit_price in $total_price", total_price="Total: $8.00", unit_price="$8.00 x 1") is True
    assert _run("$unit_price in $total_price and 5 in $total_price", total_price="Total: $8.00", unit_price="$8.00 x 1") is False
    # "$25 Gift Card" and "$25 Book" are no names of one thing
    _same("$x in $y or $y in $x")
    _same("$product_name in $total_price")
    assert _run("$unit_price not in $total_price", total_price="Total: $8.00", unit_price="$8.00 x 1") is True


# --- 1d. the form of a date ----------------------------------------------------------------------------------------------

def _days(form="%B %d, %Y", more=""):
    return (f"(datetime.datetime.strptime($range.split(' - ')[1]{more}, '{form}') - datetime.datetime.strptime($range.split(' - ')[0]{more}"
            f", '{form}')).days + 1 == 7")


@pytest.mark.parametrize("text, holds", [
    ("12/25/2026 - 12/31/2026", True), ("12/25/2026 - 12/30/2026", False), ("25/12/2026 - 31/12/2026", True),
    ("December 25, 2026 - December 31, 2026", True), ("Dec 25, 2026 - Dec 31, 2026", True), ("25.12.2026 - 31.12.2026", True),
    ("2026-12-25 - 2026-12-31", True), ("12/28/2026 - 01/03/2027", True), ("28/12/2026 - 03/01/2027", True),
    ("05/12/2026 - 05/12/2026", False),  # one day, both ways
])
def test_the_range_is_seven_days_long_however_the_page_writes_it(text, holds):
    assert _run(_days(), range=text) is holds
    assert _run(_days(more=".strip()"), range=text) is holds


@pytest.mark.parametrize("text, said", [
    ("12/05/2026 - 12/11/2026", "day and month can be read two ways: 12/11/2026 and 12/05/2026"),
    ("12/25/26 - 12/31/26", "no date in a known form"), ("yesterday - today", "no date in a known form"),
    ("12/25/2026 - 31.12.2026", "no date in a known form"),
])
def test_what_is_not_sure_stops_with_an_error_that_says_so(text, said):
    with pytest.raises(KeyError, match=re.escape(said)):
        _run(_days(), range=text)


def test_the_plans_own_form_wins_where_it_fits():
    assert _run(_days("%m/%d/%Y"), range="12/05/2026 - 12/11/2026") is True
    assert _run(_days("%d/%m/%Y"), range="12/05/2026 - 12/11/2026") is False
    assert _run(_days("%m/%d/%Y"), range="25/12/2026 - 31/12/2026") is True


def test_the_answer_may_be_a_number_and_day_and_month_do_not_matter_for_a_year():
    days = _days().replace(" == 7", "")
    assert _run(days, "${n}=    Evaluate", range="12/25/2026 - 12/31/2026") == 7
    assert _run("datetime.datetime.strptime($x, '%B %d, %Y').year == 2026", x="05/12/2026") is True


def test_a_failure_shows_the_plans_condition_and_the_page():
    code = _chain(_test("${range}=    Get Text    id=range", f"Should Be True    {_days()}"))
    assert f"msg='{_days()}' should be true. range: ${{range}}" in code


@pytest.mark.parametrize("own", [
    "[datetime.datetime.strptime(d, '%B %d, %Y') for d in $x.split(' - ')][0].year == 2026",  # a date of its own loop
    "all(datetime.datetime.strptime(d + $y, '%B %d, %Y').year == 2026 for d in $x.split(' - '))",
    "datetime.datetime.strptime($x, '%B %d, %Y') == datetime.datetime.strptime($y, '%d.%m.%Y')",  # two forms: the plan knows them
    "datetime.datetime.strptime($x, '%d.%m.%Y %H:%M').hour == 5",
    "datetime.datetime.strptime('12/25/2026', '%m/%d/%Y').year == 2026",
    "datetime.datetime.strptime($x, $y).year == 2026",
    "datetime.date.today().strftime('%d.%m.%Y') in $x",
    # nothing but the form is checked
    "bool(datetime.datetime.strptime($x, '%m/%d/%Y'))", "datetime.datetime.strptime($x, '%m/%d/%Y') is not None", "datetime.datetime.strptime($x, '%m/%d/%Y')",
])
def test_other_dates_stay(own):
    _same(own)


@pytest.mark.parametrize("code", [
    _test("${x}=    Get Text    id=x", "Run Keyword And Ignore Error    Should Be True    50 in $x"),
    _test("${x}=    Get Text    id=x", "TRY", "    Should Be True    50 in $x", "EXCEPT", "    Log    a", "END"),
    _test("${x}=    Get Text    id=x", "Should Be True", "...    50 in $x"),
    _test("${x}=    Get Text    id=x", "Should Be True    '50 in $x' == 'a'"),
    "", "no test, 50 in $x",
])
def test_what_the_reader_does_not_follow_stays(code):
    assert fit_plan_expressions(code) == code


def test_in_a_loop_and_under_a_condition():
    code = _test("FOR    ${row}    IN    @{rows}", "    ${x}=    Get Text    ${row}", "    Should Be True    50 in $x", "END")
    assert "(re.search(" in fit_plan_expressions(code)
    code = _test("${x}=    Get Text    id=x", "IF    50 in $x", "    Log    a", "END").replace("\n", "\r\n")
    done = fit_plan_expressions(code)
    assert "IF    (re.search(" in done and done.count("\r\n") == code.count("\r\n") + 1 and "\n" not in done.replace("\r\n", "")


def test_the_plans_words_stand_above_the_long_line():
    lines = _body(_chain(_test("${x}=    Get Text    id=x", "Should Be True    50 in $x")))
    assert lines[-2] == "# The check: 50 in $x" and lines[-1].startswith("Should Be True    (re.search(")


# --- 2. a hyphen or a space ----------------------------------------------------------------------------------------------

def _finds(literal, text):
    return re.search(_whole_word_pattern(literal).replace("\\\\", "\\"), text) is not None


@pytest.mark.parametrize("literal, text, found", [
    ("thank-you", "Thank you for your feedback!", True), ("thank-you", "THANK-YOU!", True), ("thank-you", "Thank\u00a0you", True),
    ("a thank-you, please", "A thank you, please", True), ("“Thank-you.”", "“Thank you.”", True), ("end-to-end", "end to end tests", True),
    ("thank-you", "Thanks", False), ("thank-you", "Thank\nyou", False), ("thank-you", "thankyou", False), ("thank-you", "thank - you", False),
    # no code, no number, no name of a file, no address
    ("A-12", "A 12", False), ("AB-CD", "AB CD", False), ("5-10", "5 10", False), ("2026-12-31", "2026 12 31", False), ("B-day", "B day", True),
    ("my-file.txt", "my file.txt", False), ("report-final_v", "report final_v", False), ("my-site.example.com", "my site.example.com", False),
    ("me@my-site.com", "me@my site.com", False), ("/sign-in", "/sign in", False), ("sku-12-ab", "sku 12 ab", False), ("#main-menu", "#main menu", False),
    ("sign-in/log-in", "sign in/log in", False), ("$5-off-now", "$5 off now", False),
    ("thank you", "Thank-you", False), ("Smith Jones", "Smith-Jones", False),  # the other way round stays
])
def test_a_hyphen_between_letters_may_be_a_space(literal, text, found):
    assert _finds(literal, text) is found
    assert _finds(literal, literal)


def test_the_check_and_its_wait_read_it():
    code = _chain(_test("${m}=    Get Text    id=ty-msg", "Should Contain    ${m}    thank-you    ignore_case=True"))
    assert "does not contain 'thank-you'" in code and _whole_word_pattern("thank-you") in code
    assert _is_quick_pattern(_whole_word_pattern("a well-known end-to-end test").replace("\\\\", "\\"))


# --- 3. a noun behind the text -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("said, shows", [
    ("Check that the first hit contains Catalan numbers description", True), ("Check that the first hit contains the Catalan numbers title", True),
    ("Verify that the header shows the Catalan numbers name", True), ("Verify Catalan numbers label is shown", True),
    ("Check that the first hit does not contain Catalan numbers description", False),
    ("Check that the first hit no longer shows the Catalan numbers title", False),
    ("Check that the first hit contains Catalan numbers description or a link", False),
    ("Check that the first hit contains Catalan numbers descriptions", False), ("Get the Catalan numbers description", False),
])
def test_a_noun_may_stand_behind_the_text(said, shows):
    assert _says_it_shows(said, "Catalan numbers") is shows


def test_only_the_words_around_a_text_have_a_limit():
    text = "All the terms you agree to. " * 100
    assert _says_it_shows(f"Verify the page shows {text}", text.strip())
    assert not _says_it_shows("Verify the page shows " + "the " * 300 + "Saved", "Saved")


def test_number_and_name_get_an_element_each():
    hit = "first hit result in the search results"
    steps = [_step("Get Text", hit, "A000108", step_description="Check that the first hit contains A000108, the Catalan numbers"),
             _step("Get Text", hit, "Catalan numbers", step_description="Check that the first hit contains Catalan numbers description")]
    elements, _ = build_elements([OPEN, *steps])
    assert [element["shows"] for element in elements] == ["A000108", "Catalan numbers"]


# --- 4. the tab the sentence names ---------------------------------------------------------------------------------------

NEW = "${tab_1}=    Switch Page    NEW"
CLICK = _step("Click", "click button")
WINDOWS = "Press the click button. The Selenium website should open in a new tab."


def _url(said="Verify the Selenium website URL opened in the new tab", keyword="Get Url", **more):
    return _step(keyword, value="selenium", step_description=said, **more)


def _written(*steps, found=("role=button[name=\"click\"]",), marks=None):
    mapping = {f"elem_{n}": _mapping_entry(locator, **(marks or {})) for n, locator in enumerate(found, 1)}
    out = identify_elements([OPEN, *steps], WINDOWS, run_tool=lambda elements, url, query: {
        "success": True, "status": "success", "locator_mapping": mapping, "summary": {}})
    return [step.get("line") or step["keyword"] for step in out["steps"]][1:], out


@pytest.mark.parametrize("said, keyword", [
    ("Verify the Selenium website URL opened in the new tab", "Get Url"), ("Check the title of the new browser tab", "Get Title"),
    ("Get the new tab's title", "Get Title"), ("Verify that the Selenium website opens in a new window", "Get Url"),
])
def test_the_line_stands_right_behind_the_click(said, keyword):
    lines, out = _written(CLICK, _url(said, keyword), _step("Close Browser"))
    assert lines == ["Click", NEW, keyword, "Close Browser"]
    code = _test("Click    role=button[name=\"click\"]", "${u}=    Get Url", "Should Contain    ${u}    selenium    ignore_case=True")
    assert [miss.kind for miss in plan_misses(_chain(code, out["plan_steps"]), out["plan_steps"], WINDOWS)] == ["lost tab line"]
    code = code.replace("    ${u}=    Get Url", f"    {NEW}\n    ${{u}}=    Get Url")
    assert plan_misses(_chain(code, out["plan_steps"]), out["plan_steps"], WINDOWS) == []


@pytest.mark.parametrize("steps, found", [
    ([CLICK, _url("Verify the URL holds selenium")], 1),
    ([CLICK, _url("Verify that the page does not open in a new tab")], 1),
    ([CLICK, _url("Verify the URL of the first tab, not of the new tab")], 1),
    ([CLICK, _url("Verify the URL after the page in the new tab was closed")], 1),
    ([CLICK, _url("Verify the new table URL")], 1),
    ([_url()], 0),  # no click in front of it
    ([_step("Press Keys", "search field", "Enter"), _url()], 1),
    ([CLICK, _url(condition_type="if", condition_value="x")], 1),
    ([{**CLICK, "loop_type": "FOR"}, _url()], 1),
    ([CLICK, _step("Switch Page", value="NEW"), _url()], 1),  # the plan does it
    ([CLICK, _url(), _step("Click", "second button")], 2),  # that one was looked up on the first tab
    ([CLICK, _url(), _step("Go To", value="https://example.com/b")], 1),
])
def test_no_line_where_the_tab_is_not_sure(steps, found):
    assert NEW not in _written(*steps, found=[f"id=e{n}" for n in range(found)])[0]


def test_a_tab_browser_service_saw_is_reached_as_before():
    lines, _ = _written(CLICK, _step("Get Text", "heading", "Selenium"), found=["id=a"], marks={"tab": 1})
    assert NEW not in lines


# --- 5. an entry that is gone --------------------------------------------------------------------------------------------

TODO = "add Buy milk and Call mum, tick off Call mum, clear the completed one and check that it is gone"
FIELD = "todo input field"


def _todo(place, *between, element="todo item text for 'Call mum' in the todo list", value="hidden"):
    add = [each for text in ("Buy milk", "Call mum") for each in (_step("Fill Text", FIELD, text), _step("Press Keys", FIELD, "Enter"))]
    steps = [*add, _step("Click", "Clear completed button"), *between, _step("Wait For Elements State", element, value)]
    elements, _ = build_elements([OPEN, *steps])
    names = {FIELD: "id=new", "Clear completed button": "id=clear", element: place}
    mapping = {each["id"]: _mapping_entry(names.get(each["description"], "id=other")) for each in elements}
    out = identify_elements([OPEN, *steps], TODO, run_tool=lambda elements, url, query: {
        "success": True, "status": "success", "locator_mapping": mapping, "summary": {}})
    return out["plan_steps"]


def _gone(place, *lines, state="hidden", steps=None):
    code = _test("Fill Text    id=new    Call mum", "Press Keys    id=new    Enter", *(lines or ("Click    id=clear",)),
                 f"Wait For Elements State    ${{entry}}    {state}", variables=(f"${{entry}}    {place}",))
    steps = _todo(place) if steps is None else steps
    done = _chain(code, steps)
    assert [miss for miss in plan_misses(done, steps, TODO) if "gone" in miss.text or "hidden" in miss.text] == []
    return _body(done)[2:]


@pytest.mark.parametrize("place, words", [
    (".todo-list li:nth-child(2) label", 'css=.todo-list li:has-text("Call mum") label'),
    ("li.item >> nth=1 >> span", 'li.item:has-text("Call mum") >> span'),
    ("table tr:nth-child(2) td:nth-child(5) button", 'table tr:has-text("Call mum") td:nth-child(5) button'),
    ("li:nth-child(2) >> text=Call mum", 'li:has-text("Call mum") >> text=Call mum'),  # an entry that only moved is there
    ("ul > li:nth-of-type(2)", 'ul > li:has-text("Call mum")'),
    ("iframe#f >>> ul li:nth-child(2)", 'iframe#f >>> ul li:has-text("Call mum")'),
    ("xpath=//ul/li[2]/label", 'xpath=//ul/li[contains(normalize-space(), "Call mum")]/label'),
])
def test_the_entry_is_known_by_its_words_and_was_there_before(place, words):
    entry = f"{words} >> visible=true >> nth=0"
    assert _gone(place) == [f"Wait For Elements State    {entry}    visible", "Click    id=clear", f"Wait For Elements State    {entry}    hidden"]


@pytest.mark.parametrize("place", [
    'li:has-text("Call mum") label',  # its words already
    "id=entry", ".entry", "div:nth-child(2) > span",  # no place of an entry for sure
    "tr:nth-child(2) >> li:nth-child(3)",  # two places
    "td:nth-child(2)", "ul:nth-child(2) .last",
])
def test_every_other_address_stays(place):
    code = _gone(place)
    assert len(code) == 2 and code[1].endswith("${entry}    hidden")


@pytest.mark.parametrize("lines, state", [
    (("Click    id=clear",), "detached"), (("Click    id=clear",), "visible"),
    (("Click    id=clear", "Press Keys    id=new    Enter"), "hidden"),
    (("Run Keyword If    ${True}    Click    id=clear",), "hidden"),
    (("IF    ${True}", "    Click    id=clear", "END"), "hidden"),
])
def test_both_lines_or_none(lines, state):
    assert not any("has-text" in line for line in _gone(".todo-list li:nth-child(2) label", *lines, state=state))


def test_two_texts_in_the_description_are_not_sure():
    place = ".todo-list li:nth-child(2) label"
    assert "gone_address" not in _todo(place, element="todo 'Call mum' in the list 'Buy milk'")[-1]


def test_no_step_of_the_plan_says_so():
    steps = _todo(".todo-list li:nth-child(2) label")
    assert steps[-1]["gone_address"]
    for other in (_todo(".todo-list li:nth-child(2) label", _step("Click", "Filter")),  # two clicks: the last one takes it away
                  _todo(".todo-list li:nth-child(2) label", value="visible"),
                  _todo(".todo-list li:nth-child(2) label", element="loading bar")):
        assert all("gone_address" not in step or step is not other[-1] or "Filter" in str(other) for step in other)
    assert not any("has-text" in line for line in _gone(".todo-list li:nth-child(2) label", steps=()))
