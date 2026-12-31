"""Tests for drop_one_element_reads (robot_code_normalizer), the wait its loop gets from add_value_waits, and the plan check of it.

"Search for pliers and check that Combination Pliers is in the results": the test looped over the results and looked for
the text, which is right, and above the loop stood `Get Text    ${products}    contains    Combination Pliers`. That
keyword reads one element: on 4 results the test ended there with a strict mode violation (28 Dec 2026, 4 runs).
Every case is written in the shape of those runs.
"""

import logging

import pytest

from src.backend.core.pass_quality import check_pass_quality
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.robot_code_normalizer import add_value_waits, drop_one_element_reads, remove_row_click_guard

_HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\nLibrary    Collections\n\n*** Variables ***\n"
         "${names}    css=[data-test='product-name']\n${cards}    css=div > a.card\n${first}    css=.card >> nth=0\n"
         "${wanted}    Combination Pliers\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n    Click    id=go\n")
_LINE = "    Get Text    ${names}    contains    Combination Pliers"
_GET = "    @{elements}=    Get Elements    ${names}"
_FLAG = "    ${found}=    Set Variable    ${False}"
_FOR = "    FOR    ${element}    IN    @{elements}"
_READ = "        ${text}=    Get Text    ${element}"
_SKIP = "        Continue For Loop If    len($text.strip()) == 0"
_LOOK = "        ${status}=    Run Keyword And Return Status    Should Contain    ${text}    Combination Pliers    ignore_case=True"
_FOUND = ["        IF    ${status}", "            ${found}=    Set Variable    ${True}"]
_BREAK = "            BREAK"
_ENDS = ["        END", "    END"]
_CHECK = "    Should Be True    ${found}"
_LOOP = [_GET, _FLAG, _FOR, _READ, _SKIP, _LOOK, *_FOUND, _BREAK, *_ENDS, _CHECK]
_WAIT = "    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Element Count    "


def _test(*body: str) -> str:
    return _HEAD + "\n".join(body)


def _swap(old: str, new: str) -> list[str]:
    assert old in _LOOP
    return [new if line == old else line for line in _LOOP]


_CARDS = _swap(_GET, "    @{elements}=    Get Elements    ${cards}")


@pytest.mark.parametrize("line, loop", [
    (_LINE, _LOOP),                                                                      # proof2
    ('    Get Text    ${names}    validate    "Combination Pliers" in value', _LOOP),    # proof3
    ("    Get Text    css=.card    *=    Combination Pliers", _CARDS),                   # s07e: each `a.card` is a `.card`
    ("    Get Text    ${cards}    contains    Combination Pliers", _CARDS),
    ('    Get Text    [data-test="product-name"]    contains    ${wanted}', _LOOP),
    ("    Browser.Get Text    ${names}    contains    Combination Pliers    # the results", _LOOP),
    (_LINE, [line for line in _LOOP if line not in (_SKIP, _BREAK)]),
    (_LINE, _swap(_CHECK, "    Should Be True    $found    msg=Expected 'Combination Pliers' in the results")),
    (_LINE, _swap(_LOOK, _LOOK.replace("Combination Pliers", "${wanted}"))),
    (_LINE + "\n\n    # look through all of them", _LOOP),
    ("    Get Text    css=[data-test=product-name]    contains    Combination Pliers", _LOOP),
    (_LINE.replace("Combination Pliers", '15.6" laptop'), _swap(_LOOK, _LOOK.replace("Combination Pliers", '15.6" laptop'))),
])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_line_goes_and_the_loop_stays(line, loop, eol):
    before = _test(line, *loop, "    Close Browser").replace("\n", eol)
    after = drop_one_element_reads(before)
    dropped = line.split("\n")[0] + eol
    assert dropped in before and after == before.replace(dropped, "", 1)
    assert drop_one_element_reads(after) == after
    for query in (None, "Search for pliers and check that Combination Pliers is in the results", "Get the first name"):
        assert check_pass_quality(after, query) == check_pass_quality(before, query)


@pytest.mark.parametrize("body", [
    [_LINE, *_swap(_LOOK, _LOOK.replace("Combination", "Long Nose"))],                          # another text
    [_LINE.replace("Combination", "combination"), *_LOOP],
    ["    Get Text    text=Combination Pliers    contains    Combination Pliers", *_LOOP],      # green, proof-d1
    ["    Get Text    css=.title    contains    Combination Pliers", *_CARDS],                  # another element
    ["    Get Text    css=b.card    contains    Combination Pliers", *_CARDS],
    ["    Get Text    css=div    contains    Combination Pliers", *_CARDS],                     # the box around the rows
    ["    Get Text    css=.card    contains    Combination Pliers",
     *_swap(_GET, "    @{elements}=    Get Elements    css=h5, .card")],                        # an h5 is no `.card`
    ["    Get Text    css=.card    contains    Combination Pliers",
     *_swap(_GET, "    @{elements}=    Get Elements    text=a .card")],
    ["    Get Text    css=.card    contains    Combination Pliers",
     *_swap(_GET, "    @{elements}=    Get Elements    css=.card >> h5")],
    ["    Get Text    ${first}    contains    Combination Pliers",
     *_swap(_GET, "    @{elements}=    Get Elements    ${first}")],                             # one element by its form
    ["    Get Text    id=list    contains    Combination Pliers", *_swap(_GET, "    @{elements}=    Get Elements    id=list")],
    ["    Get Text    xpath=(//h5)[1]    contains    Combination Pliers",
     *_swap(_GET, "    @{elements}=    Get Elements    xpath=(//h5)[1]")],
    ["    ${shown}=    Get Text    ${names}    contains    Combination Pliers", *_LOOP],        # its text is kept
    [_LINE, "    ${names}=    Set Variable    css=h5", *_LOOP],                                 # a variable set in between
    ["    ${wanted}=    Get Text    id=q", "    Get Text    ${names}    contains    ${wanted}",
     *_swap(_LOOK, _LOOK.replace("Combination Pliers", "${wanted}"))],
    ["    IF    $x", "        ${names}=    Set Variable    css=h5", "    END", _LINE, *_LOOP],
    ["    FOR    ${names}    IN    css=h5    css=h4", "        Log    ${names}", "    END", _LINE, *_LOOP],
    [_LINE, "    Click    id=more", *_LOOP],                                                    # a step in between
    [_LINE, "    ...    message=not there", *_LOOP],
    [_LINE + "    message=not there", *_LOOP],
    [_LINE.replace("contains", "=="), *_LOOP],
    [_LINE.replace("contains", "not contains"), *_LOOP],
    ['    Get Text    ${names}    validate    "Combination Pliers" not in value', *_LOOP],
    [_LINE],
    [_LINE, *_LOOP[:-1]],                                                                       # nothing asks for ${found}
    [_LINE, *_swap(_CHECK, "    Should Be True    ${other}")],
    [_LINE, *_swap(_CHECK, "    Should Not Be True    ${found}")],
    [_LINE, *_swap(_FLAG, "    ${found}=    Set Variable    ${True}")],                         # cannot fail
    [_LINE, *_swap(_READ, "        ${text}=    Get Text    id=other")],
    ["    Get Text    css=.card    contains    Combination Pliers",
     *_swap(_GET, "    @{elements}=    Get Elements    iframe >>> .card")],                      # another document
    [_LINE, *_swap(_LOOK, _LOOK.replace("Should Contain", "Should Not Contain"))],
    [_LINE, *_swap(_BREAK, "            ${found: str}=    Set Variable    ${False}")],          # a line the reader drops
    [_LINE, *_LOOP, "    ...    ${EMPTY}"],
    ["    IF    $x", f"    {_LINE}", *(f"    {line}" for line in _LOOP), "    END"],
    ["    FOR    ${i}    IN RANGE    2", f"    {_LINE}", *(f"    {line}" for line in _LOOP), "    END"],
    ["    TRY", f"    {_LINE}", *(f"    {line}" for line in _LOOP), "    EXCEPT", "        Log    a", "    END"],
    ["    [Template]    Log Many", _LINE, *_LOOP],
    [_LINE, *[line.replace("${text}", "${found}").replace("$text", "$found") for line in _LOOP]],   # the row's text is the flag
    [_LINE, *[line.replace("${status}", "${Fo_und}") for line in _LOOP]],
    [_LINE.replace("Combination Pliers", "item=Oak"),
     *_swap(_LOOK, _LOOK.replace("Combination Pliers", "item=Oak"))],                           # there an argument's name
    ["""    Get Text    css=[title="O'Reilly"]    contains    Combination Pliers""",
     *_swap(_GET, '    @{elements}=    Get Elements    css=[title="OReilly"]')],                 # two elements
    [_LINE.replace("Combination Pliers", "\\{a}"), *_swap(_LOOK, _LOOK.replace("Combination Pliers", "\\{a}"))],  # no wait for it
    ["    [Timeout]    2 minutes", _LINE, *_LOOP],                                              # nor in a test with a limit
])
def test_all_else_stays(body):
    code = _test(*body)
    assert drop_one_element_reads(code) == code


@pytest.mark.parametrize("extra", ["\n*** Keywords ***\nGet Text\n    [Arguments]    @{a}\n    Log    a\n",
                                   "\n*** Keywords ***\nBuy\n    Log    a\n"])
def test_a_file_with_its_own_keywords_stays(extra):
    code = _test(_LINE, *_LOOP) + extra
    assert drop_one_element_reads(code) == code


@pytest.mark.parametrize("code", ["", None, "Log    a"])
def test_no_test_stays(code):
    assert drop_one_element_reads(code) == code


def test_one_log_line_says_so(caplog):
    with caplog.at_level(logging.INFO, logger="src.backend.crew_ai.robot_code_normalizer"):
        drop_one_element_reads(_test(_LINE, *_LOOP))
    assert "signal: one-element-read" in caplog.text


# --- the wait of the loop -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("loop", [_LOOP, _swap(_LOOK, _LOOK.replace("Combination Pliers", "${wanted}"))])
def test_the_loop_waits_for_a_row_with_the_text(loop):
    before = _test(*loop)
    after = add_value_waits(before)
    assert after == before.replace(_GET, _WAIT + '${names} >> css=:scope:has-text("Combination Pliers")    >    0\n' + _GET)
    assert add_value_waits(after) == after
    assert remove_row_click_guard(after) == before  # what learning and the repair model get


def test_a_text_set_once_above_the_loop_gets_its_wait():
    loop = ["    ${mine}=    Set Variable    Combination Pliers", *_swap(_LOOK, _LOOK.replace("Combination Pliers", "${mine}"))]
    assert _WAIT + '${names} >> css=:scope:has-text("Combination Pliers")    >    0\n' in add_value_waits(_test(*loop))


def test_a_text_in_inches_gets_its_wait():
    loop = _swap(_LOOK, _LOOK.replace("Combination Pliers", '15.6" laptop'))
    assert """${names} >> css=:scope:has-text('15.6" laptop')    >    0\n""" in add_value_waits(_test(*loop))


@pytest.mark.parametrize("loop", [
    _swap(_LOOK, _LOOK.replace("Combination Pliers", "5\" O'Neill pipe")),  # one of the quotes would end the locator's text
    _swap(_LOOK, _LOOK.replace("Combination Pliers", "item=Oak")),
    ["    ${mine}=    Set Variable    A", "    IF    $x", "        ${mine}=    Set Variable    B", "    END",
     *_swap(_LOOK, _LOOK.replace("Combination Pliers", "${mine}"))],     # A or B: only the run knows
    _swap(_LOOK, _LOOK.replace("Combination Pliers", "${unknown}")),
    _LOOP[:-1],
    _swap(_CHECK, "    Should Not Be True    ${found}"),
])
def test_another_loop_gets_no_wait(loop):
    assert add_value_waits(_test(*loop)) == _test(*loop)


# --- the plan check -----------------------------------------------------------------------------------------------------

_PLAN = [{"keyword": "Get Text", "step_description": "Check that Combination Pliers is in the results", "value": "Combination Pliers",
          "element_description": "results", "element_type": "collection", "locator": "css=[data-test='product-name']", "found": True}]


def test_the_loop_is_the_check_the_plan_asked_for():
    """Without the line the plan check asked the model for "the missing check", and the model wrote the line."""
    assert plan_misses(_test(*_LOOP), _PLAN) == []


@pytest.mark.parametrize("loop", [
    _LOOP[:-1],                                                                        # nothing can fail
    _swap(_CHECK, "    Should Be True    ${other}"),
    [line for line in _LOOP if line not in (*_FOUND, _BREAK, _ENDS[0])],               # the status never reaches the flag
])
def test_a_loop_that_checks_nothing_is_still_a_miss(loop):
    code = _test("    ${other}=    Set Variable    ${True}", *loop)
    assert [miss.kind for miss in plan_misses(code, _PLAN)] == ["missing check"]


def test_a_second_loop_that_checks_nothing_is_a_miss_beside_a_right_one():
    """Both loops call their status `${status}`, as the model does: the first one's check is not the second one's."""
    second = [line.replace("${found}", "${also}").replace("Combination Pliers", "Bolt Cutters") for line in _LOOP[:-1]]
    plan = [*_PLAN, {**_PLAN[0], "value": "Bolt Cutters", "step_description": "Check that Bolt Cutters is in the results"}]
    for loops in ([*_LOOP, *second], [*second, *_LOOP]):
        misses = plan_misses(_test(*loops), plan)
        assert [miss.kind for miss in misses] == ["missing check"] and "Bolt Cutters" in misses[0].text
    both = [*_LOOP, *second, "    Should Be True    ${also}"]
    assert plan_misses(_test(*both), plan) == []


def test_two_loops_with_one_flag_need_a_check_each():
    second = [line.replace("Combination Pliers", "Bolt Cutters") for line in _LOOP[:-1]]
    plan = [*_PLAN, {**_PLAN[0], "value": "Bolt Cutters", "step_description": "Check that Bolt Cutters is in the results"}]
    for loops in ([*_LOOP, *second], [*second, *_LOOP]):
        misses = plan_misses(_test(*loops), plan)
        assert [miss.kind for miss in misses] == ["missing check"]
        assert "Bolt Cutters" in misses[0].text
    assert plan_misses(_test(*_LOOP, *second, _CHECK), plan) == []


def test_a_second_loop_over_another_list_needs_its_own_check():
    """Both loops call their row `${element}` and its text `${text}`."""
    second = [line.replace("${names}", "css=.tag").replace("${found}", "${also}").replace("Combination Pliers", "Tools") for line in _LOOP[:-1]]
    plan = [*_PLAN, {**_PLAN[0], "value": "Tools", "step_description": "Check that Tools is in the tags", "element_description": "tags",
                     "locator": "css=.tag"}]
    misses = plan_misses(_test(*_LOOP, *second), plan)
    assert [miss.kind for miss in misses] == ["missing check"]
    assert "Tools" in misses[0].text
    assert plan_misses(_test(*_LOOP, *second, "    Should Be True    ${also}"), plan) == []


def test_the_words_of_the_loops_locator_are_not_checked_text():
    """`css=.tools` holds the word Tools: a loop that looks for another text there does not check "Tools"."""
    plan = [{**_PLAN[0], "locator": "css=.tools", "value": value, "step_description": f"Check that {value} is in the results"}
            for value in ("Combination Pliers", "Tools")]
    for loop, missing in ((_LOOP, "Tools"), ([line.replace("Combination Pliers", "Tools") for line in _LOOP], "Combination Pliers")):
        (miss,) = plan_misses(_test(*[line.replace("${names}", "css=.tools") for line in loop]), plan)
        assert miss.kind == "missing check" and missing in miss.text


@pytest.mark.parametrize("above", [_FLAG, _FOUND[0]])
def test_a_line_of_one_cell_between_makes_it_another_loop(above):
    """The line is no part of the cell before it, and the other findings of the file stay."""
    shorter = [line.replace("    ignore_case=True", "") for line in _LOOP if line != _SKIP]
    at = shorter.index(above)
    loop = [*shorter[:at], "    No Operation", *shorter[at:]]
    code = _test(*loop, "    Log    ${unset}")
    assert {miss.kind for miss in plan_misses(code, _PLAN)} == {"name without a value", "missing check"}
    assert drop_one_element_reads(_test(_LINE, *loop)) == _test(_LINE, *loop)


_TRUE, _FALSE = "        ${found}=    Set Variable    ${True}", "        ${found}=    Set Variable    ${False}"


@pytest.mark.parametrize("lines", [
    [_FLAG, "    IF    'Combination Pliers' in $t", _TRUE, "    END"],
    ["    IF    'Combination Pliers' in $t", _TRUE, "    ELSE", _FALSE, "    END"],
    ["    ${found}=    Set Variable    ${True}", "    IF    'Combination Pliers' in $t", _TRUE, "    END"],     # checks nothing
    [_FLAG, "    IF    'Combination Pliers' in $t", _TRUE, "    END", "    IF    'Bolt Cutters' in $t", _TRUE, "    END"],  # one is enough
])
def test_no_other_flag_is_followed_through_an_if(lines):
    """Some of them are right checks: which, takes a run to know. The writer is asked for the check in plain words."""
    body = ["    ${t}=    Get Text    ${names}", *lines, _CHECK]
    assert [miss.kind for miss in plan_misses(_test(*body), _PLAN)] == ["missing check"]


def test_an_if_beside_the_flag_is_no_check_of_its_words():
    body = ["    ${t}=    Get Text    ${names}", "    IF    'Combination Pliers' in $t", "        Log    a", "    END",
            "    ${ok}=    Set Variable    ${True}", "    Should Be True    ${ok}"]
    assert [miss.kind for miss in plan_misses(_test(*body), _PLAN)] == ["missing check"]


# --- the same loop with its comparison in the IF (a real run of 30 Dec 2026: a right test, asked for "the missing check") ----

def _if_loop(condition: str) -> list[str]:
    return [f"        IF    {condition}" if line == _FOUND[0] else line for line in _LOOP if line != _LOOK]


_REAL = '"Combination Pliers".lower() in $text.lower()'
_HOLDS = [_REAL, "'Combination Pliers' in $text", "'Combination Pliers' in $text.strip()", "'combination pliers' in $text.lower()",
          "'Combination Pliers'.casefold() in $text.strip().casefold()", "'COMBINATION PLIERS' in $text.upper().strip()"]


@pytest.mark.parametrize("condition", _HOLDS)
def test_a_text_compared_in_the_if_is_the_check_and_gets_its_wait(condition):
    code = _test(*_if_loop(condition))
    assert plan_misses(code, _PLAN) == []
    said = condition[1:condition.index(condition[0], 1)]
    after = add_value_waits(code)
    assert after == code.replace(_GET, f'{_WAIT}${{names}} >> css=:scope:has-text("{said}")    >    0\n{_GET}')
    assert add_value_waits(after) == after and remove_row_click_guard(after) == code
    assert drop_one_element_reads(_test(_LINE.replace("Combination Pliers", said), *_if_loop(condition))) == code
    for query in (None, "Search for pliers and check that Combination Pliers is in the results"):
        assert check_pass_quality(after, query) == check_pass_quality(code, query)


@pytest.mark.parametrize("condition", [
    "'Combination Pliers' in $text.lower()",             # never true
    "'Combination Pliers'.lower() in $text",             # another text than the page's
    "'Combination Pliers'.lower() in $text.upper()",
    "'straße'.casefold() in $text.lower()",
    "'Combination Pliers ' in $text.strip()",            # never true at the end of a row
    "'Combination Pliers' not in $text",
    "not 'Combination Pliers' in $text",
    "'Combination Pliers' in $other",
    "$wanted.lower() in $text.lower()",
    "'${wanted}' in $text",
    "'Combination Pliers' in $text or True",
    "'Combination Pliers' in $text and 'Bolt' in $text",
    "'Combination Pliers' in '${text}'",
    "'Combination\\nPliers' in $text",
    "$text == 'Combination Pliers'",                     # a right one, in no stored test
    "' ' in $text",
])
def test_any_other_condition_stays_unknown(condition):
    loop = _if_loop(condition)
    assert add_value_waits(_test(*loop)) == _test(*loop)
    assert drop_one_element_reads(_test(_LINE, *loop)) == _test(_LINE, *loop)
    assert [miss.kind for miss in plan_misses(_test(*loop), _PLAN) if miss.kind == "missing check"] == ["missing check"]


@pytest.mark.parametrize("old, new", [
    (_CHECK, "    Should Be True    ${other}"),
    (_FLAG, "    ${found}=    Set Variable    ${True}"),
    (_BREAK, "            ${found}=    Set Variable    ${False}"),
    (_READ, "        ${text}=    Get Text    id=other"),
    (_FOUND[1], "            Log    ${text}"),
])
def test_the_loop_around_the_if_is_read_as_strictly(old, new):
    loop = [new if line == old else line for line in _if_loop(_REAL)]
    assert drop_one_element_reads(_test(_LINE, *loop)) == _test(_LINE, *loop) and add_value_waits(_test(*loop)) == _test(*loop)


def test_the_loop_with_the_if_may_be_shorter():
    code = _test(*[line for line in _if_loop(_REAL) if line not in (_SKIP, _BREAK)], "    Close Browser")
    assert plan_misses(code, _PLAN) == [] and add_value_waits(code) != code


def test_an_apostrophe_in_the_text_of_the_if():
    code = _test(*_if_loop('"Men\'s Shoes".lower() in $text.lower()'))
    assert "has-text(\"Men\'s Shoes\")" in add_value_waits(code)
    assert plan_misses(code, [{**_PLAN[0], "value": "Men's Shoes"}]) == []


def test_the_real_run_stays_as_it_was_first_written():
    """The whole chain on the first writing: no repair is asked, so the line that ended the test never comes."""
    from types import SimpleNamespace

    from src.backend.services.dryrun_service import extract_and_normalize_robot_code

    done = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=_test(*_if_loop(_REAL)) + "\n")), (), _PLAN)
    assert plan_misses(done, _PLAN, "Search for pliers and check that Combination Pliers is in the results") == []
    assert "contains" not in done and ':has-text("Combination Pliers")' in done
