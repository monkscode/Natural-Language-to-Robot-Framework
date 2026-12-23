"""Tests for rewrite_check_expressions in src.backend.crew_ai.robot_code_normalizer.

`robot --dryrun` reads no expression and no pattern, so these reach the user: `'undefined' not in "$x"` compares with
the two letters `$x` and always passes; `${x}.lower()` pastes the page text in as Python code; `$x` in a generator's
element is a name Robot cannot see there; `\\d{2}` reaches `re` as `d{2}`, so "dd items" passes and "12 items" fails.
Run against Robot 7.3.2 with a right and a broken page on 2026-12-23.
"""

from types import SimpleNamespace

import pytest

from src.backend.crew_ai.robot_code_normalizer import rewrite_check_expressions
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_READ = "${x}=    Get Text    id=a"


def _file(*steps: str, variables: str = "", extra: str = "") -> str:
    return ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n" + (f"*** Variables ***\n{variables}\n" if variables else "")
            + "*** Test Cases ***\nT\n" + "".join(f"    {step}\n" for step in steps) + extra)


def _chain(code: str) -> str:
    return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)))


@pytest.mark.parametrize("old, new", [
    # a page text in quotes is the letters `$x`, or breaks on a quote or a line break
    ("Should Be True    'undefined' not in \"$x\"", "Should Be True    'undefined' not in $x"),
    ("Should Be True    'Saved' in '${x}'", "Should Be True    'Saved' in $x"),
    ('Should Be True    """${x}""" == \'Saved\'', "Should Be True    $x == 'Saved'"),
    ("Should Be True    '${x}'.strip() != ''    msg=\"${x}\" is empty", "Should Be True    $x.strip() != ''    msg=\"${x}\" is empty"),
    ("${n}=    Evaluate    float('${x}')", "${n}=    Evaluate    float($x)"),
    # a page text pasted in as code
    ("Should Be True    'undefined' not in ${x}.lower()", "Should Be True    'undefined' not in $x.lower()"),
    ("Should Be True    'a' in ${x} and len(${x}) > 0", "Should Be True    'a' in $x and len($x) > 0"),
    ("Should Be True    ${x} == 'Active' or 'On' != ${ X }".replace("${ X }", "${X}"), "Should Be True    $x == 'Active' or 'On' != $X"),
    # the name alone
    ("Should Be True    'undefined' not in x.lower() and len(x) > 0", "Should Be True    'undefined' not in $x.lower() and len($x) > 0"),
    ("${d}=    Evaluate    any(c.isdigit() for c in x)", "${d}=    Evaluate    any(c.isdigit() for c in $x)"),
    ("IF    'a' in ${x}", "IF    'a' in $x"),
    ("Run Keyword If    ${x}.isdigit()    Log    ${x}", "Run Keyword If    $x.isdigit()    Log    ${x}"),
    # a name Robot cannot see inside the generator
    ("Should Be True    any(d in $x for d in ['Tue', 'Wed'])",
     "Should Be True    (lambda x: any(d in x for d in ['Tue', 'Wed']))($x)"),
    ("Should Be True    'a' in $x and not any(o in $all for o in ['b', '$x!'])    # why",
     "Should Be True    (lambda x, all_: 'a' in x and not any(o in all_ for o in ['b', '$x!']))($x, $all)    # why"),
    ("${d}=    Evaluate    re.search('a', $x) and [d for d in ['b'] if d in $x]",
     "${d}=    Evaluate    (lambda x, re: re.search('a', x) and [d for d in ['b'] if d in x])($x, re)"),
    ("${d}=    Evaluate    any(x in ${x} for x in ['a'])", "${d}=    Evaluate    (lambda x_: any(x in x_ for x in ['a']))($x)"),
    # a backslash Robot would eat
    (r"Should Match Regexp    ${x}    ^\d{2} items\.$", r"Should Match Regexp    ${x}    ^\\d{2} items\\.$"),
    (r"Should Not Match Regexp    ${x}    \$\d+\.\d{2}    msg=a\.b", r"Should Not Match Regexp    ${x}    \\$\\d+\\.\\d{2}    msg=a\.b"),
    (r"${m}=    Get Regexp Matches    ${x}    (?i)\b\d{1,2}\s+Jan\b", r"${m}=    Get Regexp Matches    ${x}    (?i)\\b\\d{1,2}\\s+Jan\\b"),
    (r"Get Text    id=a    matches    \d+ items", r"Get Text    id=a    matches    \\d+ items"),
    # the whole-word rule's space class in an answer that halved it: `[^S…]` would let "Order not placed" through
    (r"Should Match Regexp    ${x}    Order[^\S\r\n]+placed", r"Should Match Regexp    ${x}    Order[^\\S\r\n]+placed"),
    (r"${d}=    Evaluate    bool(re.search(r'\d', $x))    modules=re", r"${d}=    Evaluate    bool(re.search(r'\\d', $x))    modules=re"),
    (r"Should Be True    any(re.search(p, $x) for p in ['\d+\.\d', 'a\.b'])",  # a pattern is known by its `\d`
     r"Should Be True    (lambda x, re: any(re.search(p, x) for p in ['\\d+\\.\\d', 'a\.b']))($x, re)"),
    (r"Should Be True    len($x.split('\n')) == 2 and '\t' not in $x and 'Don\'t' in $x",
     r"Should Be True    len($x.split('\\n')) == 2 and '\\t' not in $x and 'Don\\'t' in $x"),
])
def test_a_check_reads_the_page_text_it_names(old, new):
    steps = [_READ, old] + (["    Log    a", "END"] if old.startswith("IF") else [])
    fixed = rewrite_check_expressions(_file(*steps))
    assert fixed == _file(_READ, new, *steps[2:])
    assert rewrite_check_expressions(fixed) == fixed


@pytest.mark.parametrize("read", ["${x}=    Get Title", "${x}=    Get Url", "${x} =    Browser.Get Text    id=a"])
def test_a_title_and_a_url_are_text_too(read):
    code = _file(read, "Should Be True    'a' in \"$x\"")
    assert rewrite_check_expressions(code) == code.replace('"$x"', "$x")


@pytest.mark.parametrize("read", [
    "${x}=    Get Attribute    id=a    href",  # None when it is missing: '${x}' != 'None' has a meaning
    "${x}=    Get Property    id=a    checked",  # True, not 'True'
    "${x}=    Get Element Count    css=li",
    "${x}=    Get Text    id=a    then    len(value)",
    "${x}=    Convert To Lower Case    ${y}",
    "${x}=    Get Text    id=a\n    ${x}=    Evaluate    len($x)",  # a number later on
    "${x}=    Get Text    id=a\n    FOR    ${x}    IN    1    2\n        Log    a\n    END",
    "${x}=    Get Text    id=a\n    ${x: int}=    Set Variable    5",  # a line the reader drops
    "@{x}=    Get Text    id=a",
    "${other}=    Get Text    id=a",
])
@pytest.mark.parametrize("check", ["Should Be True    '${x}' == '5'", "Should Be True    x.lower() == 'a'",
                                   "Should Be True    ${x}.lower() == 'a'"])
def test_only_a_variable_that_always_holds_page_text_is_touched(read, check):
    code = _file(read, check)
    assert rewrite_check_expressions(code) == code


@pytest.mark.parametrize("step", [
    "Should Be True    ${x} > 5",  # a page text that is a number works as code
    "Should Be True    int(${x}) == 5",
    "Should Be True    'Total ${x}' == 'Total 5'",
    "Should Be True    f'{x}' == '5'",
    "Should Be True    $x.lower() == 'x'",
    "Should Be True    any(x in 'abc' for x in ['a'])",
    "Should Be True    all('a' in row for row in $rows if row.strip())",  # a generator's first list is seen by Robot
    "Should Be True    (lambda x: any(d in x for d in ['a']))($x)",
    "Should Be True    time.x == string.digits",
    "Should Contain    ${x}    \"$x\"",
    "Log    \"$x\"",
    r"Should Match Regexp    ${x}    \\d+\n\${y}",
    r"Should Be True    '\${y}' in $x and '\xa0' not in $x",
    "Run Keyword And Ignore Error    Should Be True    '${x}' == '5'",
    "Should Be True\n    ...    '${x}' == '5'",
    "Should Be True    '${x}",
])
def test_an_expression_that_works_or_is_not_clear_stays(step):
    code = _file(_READ, step)
    assert rewrite_check_expressions(code) == code


def test_a_pattern_held_in_a_variable_is_doubled_where_it_is_written():
    code = _file(_READ, "Should Match Regexp    ${x}    ${pattern}", variables="${pattern}    \\d{2} items\n")
    assert rewrite_check_expressions(code) == code.replace("\\d", "\\\\d")
    used_twice = code + "    Fill Text    id=q    ${pattern}\n"
    assert rewrite_check_expressions(used_twice) == used_twice


@pytest.mark.parametrize("extra", [
    "\n*** Keywords ***\nGet Text\n    [Arguments]    ${l}\n    RETURN    ${5}\n",
    "\n*** Keywords ***\nMine\n    Run Keyword And Ignore Error    Log    a\n",
])
def test_a_file_that_defines_the_keyword_or_catches_errors_is_left_alone(extra):
    code = _file(_READ, "Should Be True    '${x}' == '5'", extra=extra)
    assert rewrite_check_expressions(code) == code


def test_a_templated_test_is_left_alone():
    code = _file("[Template]    Should Be True", _READ, "Should Be True    'a' in \"$x\"")
    assert rewrite_check_expressions(code) == code


@pytest.mark.parametrize("code", ["", None, "Should Be True    'a' in \"$x\""])
def test_no_suite(code):
    assert rewrite_check_expressions(code) == code


def test_the_chain_shows_the_value_of_the_fixed_check():
    out = _chain(_file(_READ, "Should Be True    'undefined' not in \"$x\""))
    assert ("    Should Be True    'undefined' not in $x    "
            "msg=''undefined' not in $x' should be true. x: ${x}") in out
    assert _chain(out) == out


def test_a_blank_row_skip_the_chain_repairs_gets_the_empty_loop_guard_in_the_same_round():
    code = _file("@{rows}=    Get Elements    css=tr", "FOR    ${row}    IN    @{rows}", "    ${text}=    Get Text    ${row}",
                 "    Continue For Loop If    len(${text}.strip()) == 0", "    Should Contain    ${text}    a", "END")
    out = _chain(code)
    assert "    Should Not Be Empty    ${rows}" in out and "len($text.strip()) == 0" in out
    assert _chain(out) == out
