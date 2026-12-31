"""Tests for rewrite_check_expressions in src.backend.crew_ai.robot_code_normalizer.

`robot --dryrun` reads no expression and no pattern, so these reach the user: `'undefined' not in "$x"` compares with
the two letters `$x` and always passes; `${x}.lower()` pastes the page text in as Python code; `$x` in a generator's
element is a name Robot cannot see there; `\\d{2}` reaches `re` as `d{2}`, so "dd items" passes and "12 items" fails.
Run against Robot 7.3.2 with a right and a broken page on 2026-12-23.
"""

import re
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


def _number(name: str) -> str:
    """What the rewrite writes for a page text beside a number."""
    return (f"float((re.fullmatch('-?[0-9]+([.][0-9]+)?(?<![.][0-9]{{3}})', ${name}.strip()) "
            f"or {{}}['not one clear number: ' + ${name}])[0])")


_TWO_READS = (_READ, "${y}=    Get Text    id=b")


@pytest.mark.parametrize("old, new", [
    ("$x != 0", "X != 0"),
    ("$x == 6", "X == 6"),
    ("$x < 9999", "X < 9999"),
    ("9999 >= $x", "9999 >= X"),
    ("$x > -5", "X > -5"),
    ("12.5 <= $x", "12.5 <= X"),
    ("0 < $x < 100", "0 < X < 100"),
    ("not ($x) == 0", "not (X) == 0"),
    ("x == 6", "X == 6"),  # the rule above writes `$x` first
    ("\"${x}\" != 0", "X != 0"),
    # every part of an `and`, an `or` and a `not` by itself
    ("$x != 0 and $y == 6 and 'a' in $y", "X != 0 and Y == 6 and 'a' in $y"),
    ("$x != 0 or $y < 5", "X != 0 or Y < 5"),
    ("not ($x == 0 or $x == '')", "not (X == 0 or $x == '')"),
])
def test_a_page_text_beside_a_number_is_compared_as_a_number(old, new):
    new = new.replace("X", _number("x")).replace("Y", _number("y"))
    fixed = rewrite_check_expressions(_file(*_TWO_READS, f"Should Be True    {old}    msg=no    # why"))
    assert fixed == _file(*_TWO_READS, f"Should Be True    {new}    msg=no    # why")
    assert rewrite_check_expressions(fixed) == fixed
    out = _chain(_file(*_TWO_READS, f"Should Be True    {old}"))
    assert f"    Should Be True    {new}    msg='{new}' should be true. " in out and _chain(out) == out


@pytest.mark.parametrize("check, texts", [
    # (a page text, does the check pass on it): never on a wrong page
    ("$x == 9007199254740992", {"9007199254740993": False}), ("9007199254740992 == $x", {"9007199254740993": False}),
    ("$x == -9007199254740992", {"-9007199254740993": False}), ("not ($x != 9007199254740992)", {"9007199254740993": False}),
    ("$x < 9007199254740993", {"9007199254740993": None}), ("0 < $x < 9007199254740993", {"9007199254740993": None}),
    ("$x == 123456789012345678901234567890", {"123456789012345678901234567891": False}),
    # that two numbers differ: as a text it could not fail
    ("$x != 9007199254740992", {"9007199254740992": False, "5": True}), ("not ($x == 9007199254740992)", {"9007199254740992": False}),
    ("$x == 9007199254740991", {"9007199254740991": True, "9007199254740992": False, "9007199254740993": False}),
])
def test_a_number_too_long_for_a_float_never_passes_on_a_wrong_page(check, texts):
    fixed = rewrite_check_expressions(_file(_READ, f"Should Be True    {check}"))
    expression = fixed.splitlines()[-1].split("Should Be True    ")[1].replace("$x", "x")
    for text, passes in texts.items():
        if passes is None:
            with pytest.raises(TypeError):
                eval(expression, {"re": re, "x": text})
        else:
            assert eval(expression, {"re": re, "x": text}) is passes


def test_the_other_part_of_a_check_with_a_long_number_is_still_taken():
    fixed = rewrite_check_expressions(_file(_READ, "Should Be True    $x != 0 and $x == 9007199254740992"))
    assert f"    Should Be True    {_number('x')} != 0 and $x == 9007199254740992" in fixed


@pytest.mark.parametrize("check", [
    "Should Be True    $x == '6' or '0' != $x",  # a quoted number is a text
    "Should Be True    $x < $y and $x != $y",
    "Should Be True    $x == ${limit}",
    "Should Be True    $x == True",
    "Should Be True    float($x) == 6 and len($x) > 0 and $x.count('a') == 2 and $x[0] != 0",
    "Should Be True    $x + 1 == 6 and $x == 6 + 1",
    "Should Be True    $x < 9,999",  # a pair, which is always true: today it stops with an error, and must go on doing so
    "Should Be True    ($x != 0, 'no') and [$x == 6] and bool($x == 6)",
    "Should Be True    $x == 0 or $x == ''",  # an `==` under an `or`: an error would hide the other half
    "Should Be True    'free' in $x or ($x == 0 and $y != '')",
    "Should Be True    $n == 6 and $n != 0",
    "Should Be True    $x ==",
    "Should Not Be True    $x == 0",
    "${b}=    Evaluate    $x == 0",
    "Run Keyword If    $x == 0    Log    a",
])
def test_a_comparison_that_is_no_text_beside_a_number_stays(check):
    code = _file(*_TWO_READS, "${n}=    Get Element Count    css=li", check)
    assert rewrite_check_expressions(code) == code


@pytest.mark.parametrize("read", ["${x}=    Get Text    id=a\n    ${x}=    Evaluate    float($x)", "${x}=    Get Property    id=a    value",
                                  "${x}=    Get Text    id=a    then    len(value)", "${other}=    Get Text    id=a",
                                  "${x}=    Get Text    id=a\n    IF    $x == ''    ${x}=    Evaluate    0"])
def test_a_name_that_may_hold_a_number_stays(read):
    code = _file(read, "Should Be True    $x != 0")
    assert rewrite_check_expressions(code) == code


# (a page text, what `!= 0`, `== 6` and `< 9999` say about it). None: red with an error that names the text. Before the
# rewrite `!= 0` was true for every text, `== 6` for none and `< 9999` an error for each.
@pytest.mark.parametrize("text, said", [
    ("0", (False, False, True)), ("6", (True, True, True)), (" 6 \n", (True, True, True)), ("1299", (True, False, True)),
    ("12999", (True, False, False)), ("6.00", (True, True, True)), ("-5", (True, False, True)), ("1299.1234", (True, False, True)),
    *((text, None) for text in ("", " ", "₹1,299", "12,999", "NaN", "Infinity", "undefined", "6 items", "1e5", "1_0")),
    ("12.999", None),  # 12999 in half of Europe: `float` alone reads 12.999, and 12.999 < 9999 passes on a wrong page
])
def test_a_wrong_page_never_passes_a_number_check(text, said):
    for check, right in zip(("$x != 0", "$x == 6", "$x < 9999"), said or (None,) * 3, strict=True):
        line = rewrite_check_expressions(_file(_READ, f"Should Be True    {check}")).splitlines()[-1]
        expression = line.split("Should Be True    ")[1].replace("$x", "x")
        if right is None:
            with pytest.raises(KeyError) as error:
                eval(expression, {"re": re, "x": text})
            assert error.value.args == (f"not one clear number: {text}",)
        else:
            assert eval(expression, {"re": re, "x": text}) is right


# ---------------------------------------------------------------------------
# A computed sum of decimals (a real test on 29 Dec 2026: 62.1371192237 against 10 * 6.2137119224)
# ---------------------------------------------------------------------------

_SUMS = ("${a}=    Evaluate    float($s.replace('$', ''))", "${b}=    Convert To Number    ${t}")


def _holds(check: str, **values: float) -> bool:
    for name, value in values.items():
        check = check.replace(f"${{{name}}}", repr(value)).replace(f"${name}", repr(value))
    return eval(check.removeprefix("Should Be True    "))


@pytest.mark.parametrize("old, new", [
    ("${a} == ${b} * 10", "abs(${a} - (${b} * 10)) <= min(1e-5, 1e-9 * abs(${a}))"),
    ("$a == $b * 10", "abs($a - ($b * 10)) <= min(1e-5, 1e-9 * abs($a))"),
    ("${a} + ${b} == 0.3", "abs(${a} + ${b} - 0.3) <= min(1e-5, 1e-9 * abs(0.3))"),
    ("sum($all) == ${a}", "abs(sum($all) - ${a}) <= min(1e-5, 1e-9 * abs(${a}))"),
    ("float($s) / 3 == $a", "abs(float($s) / 3 - $a) <= min(1e-5, 1e-9 * abs($a))"),
    ("${a} == ${ten}", "abs(${a} - ${ten}) <= min(1e-5, 1e-9 * abs(${a}))"),  # computed a line above
])
def test_a_computed_sum_may_differ_by_the_rounding(old, new):
    steps = [*_SUMS, "${ten}=    Evaluate    ${b} * 10"]
    after = rewrite_check_expressions(_file(*steps, f"Should Be True    {old}"))
    assert after == _file(*steps, f"Should Be True    {new}") and rewrite_check_expressions(after) == after


@pytest.mark.parametrize("a, b, equal", [
    (62.1371192237, 6.2137119224, True), (62.1371192337, 6.2137119224, True), (62.1372, 6.2137119224, False), (0.3, 0.03, True), (0.0, 0.0, True),
    (199.9, 19.99, True), (200.0, 19.99, False), (199.91, 19.99, False), (20.0, 2.1, False),
    # whole numbers and money stay exact at any size
    (1e12, 1e11, True), (1e12 + 1, 1e11, False), (1e10 + 0.01, 1e9, False), (0.00000012, 0.000000011, False), (0.0001, 0.0, False), (-5.0, 0.5, False),
])
def test_no_real_difference_passes_as_rounding(a, b, equal):
    after = rewrite_check_expressions(_file(*_SUMS, "Should Be True    ${a} == ${b} * 10")).splitlines()[-1].strip()
    assert _holds(after, a=a, b=b) is equal


@pytest.mark.parametrize("check", [
    "${a} == ${b}", "${a} == 19.99", "${a} != ${b} * 10", "${a} < ${b} * 10", "round(${a} * 3, 2) == ${b}", "${a} == ${b} * 10 and ${a} > 5",
    "int(${a}) + int(${b}) == 1300", "$s + $t == '53'", "$s + $t == $u", "${n} == ${before} + 1", "'${a}' == '1' + '2'", "${a} == ${b} ** 2",
    # the page's own 0 leaves no room: a longer line that forgives nothing
    "${a} - ${b} == 0", "0 == ${a} - ${b}", "${a} - ${b} * 10 == 0.0",
    "len($all) == ${n} + 1", "${a} == ${twice} * 10", "${a} == ${b} * 10 == ${n}"])
def test_every_other_comparison_stays_exact(check):
    code = _file(*_SUMS, "${n}=    Get Element Count    li", "${before}=    Get Element Count    li", "${twice}=    Convert To Number    1",
                 "${twice}=    Get Text    id=z", f"Should Be True    {check}")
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


# A list of whole rows never holds the searched text itself as an item: only a part of each row does.
_ANY = "any('Cierra' in row for row in $rows)"


@pytest.mark.parametrize("old, new", [
    ("'Cierra' in $rows and all('Cierra' in row for row in $rows if row.strip())",
     f"{_ANY} and all('Cierra' in row for row in $rows if row.strip())"),
    ("'Cierra' in $rows and not any(row for row in $rows if 'Cierra' not in row and row.strip())",
     f"{_ANY} and not any(row for row in $rows if 'Cierra' not in row and row.strip())"),
    # the other order, other names, other quotes, a third part, inside a longer condition
    ("len($rows) > 0 and all(\"Cierra\" in r or not r for r in $rows) and 'Cierra' in $rows",
     "len($rows) > 0 and all(\"Cierra\" in r or not r for r in $rows) and any('Cierra' in r for r in $rows)"),
    ("$n == '1' or ('Müller €' in $rows and all(['Müller €' in row for row in $rows]))",
     "$n == '1' or (any('Müller €' in row for row in $rows) and all(['Müller €' in row for row in $rows]))"),
    ("'Cierra' in ${rows} and all('Cierra' in row for row in ${rows})",
     "any('Cierra' in row for row in ${rows}) and all('Cierra' in row for row in ${rows})"),
])
@pytest.mark.parametrize("keyword", ["Should Be True", "${ok}=    Evaluate"])
def test_a_text_searched_in_a_list_of_rows_is_searched_in_each_row(keyword, old, new):
    steps = ("@{rows}=    Create List", "{}    {}    # why")
    code = _file(*(step.format(keyword, old) if "{}" in step else step for step in steps))
    out = rewrite_check_expressions(code)
    assert out == code.replace(old, new)
    assert rewrite_check_expressions(out) == out


@pytest.mark.parametrize("rows, passes", [
    (["Cierra Vega", "Vega Cierra", " "], True), (["Cierra Vega", "Alden Cantrell"], False), ([], False), ([" "], False)])
def test_the_new_condition_means_what_the_old_one_was_written_for(rows, passes):
    out = rewrite_check_expressions(_file("Should Be True    'Cierra' in $rows and all('Cierra' in row for row in $rows if row.strip())"))
    condition = out.split("Should Be True    ")[1].split("\n")[0]
    assert eval(condition.replace("$", ""), {"rows": rows}) is passes


@pytest.mark.parametrize("condition", [
    "'Blue' in $options",  # a whole option: a part of one would pass on "Light Blue"
    "'Blue' in $options and len($options) == 3",
    "'Blue' in $options and all('Red' not in o for o in $options)",
    "'Blue' in $options and all('Blue' in o for o in $others)",
    "'Blue' in $options and any('Blue' in o for o in $options)",
    "'Blue' in $options or all('Blue' in o for o in $options)",
    "'Blue' not in $options and all('Blue' in o for o in $options)",
    "'Blue' in $options and all('Blue' not in o for o in $options)",
    "'Blue' in $options and all(not ('Blue' in o) for o in $options)",
    "'Blue' in $options and not any('Blue' in o for o in $options if o != 'Blue')",
    "'Blue' in $options and all(o for o in $options if 'Blue' in o)",
    "'Blue' in $text.split() and all('Blue' in o for o in $text.split())",
    "'Blue' in $options and all('Blue' in o for o in",
])
def test_every_other_search_in_a_list_stays(condition):
    code = _file(f"Should Be True    {condition}")
    assert rewrite_check_expressions(code) == code
