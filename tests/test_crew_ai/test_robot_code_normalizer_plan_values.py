"""Tests for the two rewrites that need the plan beside the test: type_planned_texts and read_box_states.

A typing line that names a variable nothing sets (`Fill Secret    id=password    $secret_sauce`) stops the test with
"Direct assignment of values ... as 'secret' is not allowed", and `robot --dryrun` sees nothing: the plan knows the text.
`Get Attribute    LOC    checked    ==    true` reads the page's source, where a ticked box says nothing or "".
"""

import logging
from types import SimpleNamespace

import pytest

from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_HEAD = "*** Settings ***\nLibrary    Browser    timeout=30s\n\n"
_ROWS = "${user_locator}    id=user-name\n${password_locator}    id=password\n"


def _step(value, keyword="Input Text", locator="id=password", found=True, **more):
    return {"keyword": keyword, "value": value, "locator": locator, "found": found, "step_description": "", **more}


_PLAN = (_step("standard_user", locator="id=user-name"), _step("secret_sauce"))


def _suite(*lines, rows=_ROWS, extra=""):
    return (_HEAD + f"*** Variables ***\n{rows}\n*** Test Cases ***\nLogin\n    New Browser    chromium    headless=True\n"
            "    New Page    https://x.test\n" + "".join(f"    {line}\n" for line in lines) + "    Close Browser\n" + extra)


def _chain(code, plan=_PLAN, fields=()):
    out = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)), fields, plan)
    again = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=out)), fields, plan)
    assert again == out  # idempotent
    return out


def _same_as_without_a_plan(code, plan):
    assert _chain(code, plan) == _chain(code, ())


@pytest.mark.parametrize("line, plan, new", [
    ("Fill Secret    ${password_locator}    $secret_sauce", _PLAN, "Fill Text    ${password_locator}    secret_sauce"),
    ("Fill Secret    id=password    ${password}", _PLAN, "Fill Text    id=password    secret_sauce"),
    ("Browser.Type Secret    css=#password    $pw    delay=5 ms    # why", _PLAN,
     "Browser.Type Text    css=#password    secret_sauce    delay=5 ms    # why"),
    ("Type Text    id=password    ${password}", _PLAN, "Type Text    id=password    secret_sauce"),
    ("Fill Text    id=password    $password", _PLAN, "Fill Text    id=password    secret_sauce"),
    ("Input Password    id=password    $password", _PLAN, "Fill Text    id=password    secret_sauce"),
    # one text, typed twice
    ("Fill Secret    id=password    $pw", (*_PLAN, _step("secret_sauce")), "Fill Text    id=password    secret_sauce"),
    # the value is written so that Robot reads it back as it is
    ("Fill Secret    id=password    $pw", (_step(r"#a\b=c  d"),), r"Fill Text    id=password    \#a\\b\=c ${SPACE}d"),
    ("Fill Secret    id=password    $pw", (_step("$pw"),), "Fill Text    id=password    $pw"),
])
def test_a_field_gets_the_text_the_plan_types_there(line, plan, new):
    out = _chain(_suite("Fill Text    ${user_locator}    standard_user", line), plan)
    assert f"    {new}\n" in out
    assert "    Fill Text    ${user_locator}    standard_user\n" in out


def test_two_parts_of_one_unset_name_are_typed_at_once():
    out = _chain(_suite("Fill Text    ${user_locator}    ${user.name}", "Fill Secret    ${password_locator}    ${user.pw}"))
    assert "${user_locator}    standard_user\n" in out and "${password_locator}    secret_sauce\n" in out


def test_the_user_name_and_the_password_get_their_own_text():
    out = _chain(_suite("Fill Text    ${user_locator}    ${user}", "Fill Secret    ${password_locator}    $password"))
    assert "Fill Text    ${user_locator}    standard_user\n" in out
    assert "Fill Text    ${password_locator}    secret_sauce\n" in out


@pytest.mark.parametrize("line, plan, more", [
    ("Fill Secret    id=password    $password", _PLAN, {"rows": "${password}    secret_sauce\n"}),
    ("Fill Secret    id=password    $Pass_Word", _PLAN, {"rows": "${password}    secret_sauce\n"}),
    ("Fill Secret    id=password    %SHOP_PW", _PLAN, {}),
    ("Fill Secret    id=password    ${TEST NAME}", _PLAN, {}),
    ("Fill Secret    id=password    typed $here", _PLAN, {}),
    ("Fill Secret    id=password    secret=$pw", _PLAN, {}),
    ("Fill Secret    id=other    $pw", _PLAN, {}),
    ("Log    id=password    $pw", _PLAN, {}),
    ("Fill Secret    id=password    $pw", (*_PLAN, _step("other")), {}),
    ("Fill Secret    id=password    $pw", (_step("{{SHOP_PW}}"),), {}),
    ("Fill Secret    id=password    $pw", (_step("secret_sauce"), _step("{{SHOP_PW}}")), {}),
    ("Fill Secret    id=password    $pw", (_step("${password}"),), {}),
    ("Fill Secret    id=password    $pw", (_step(None),), {}),
    ("Fill Secret    id=password    $pw", (_step("  "),), {}),
    ("Fill Secret    id=password    $pw", (_step("'secret_sauce'"),), {}),
    ("Fill Secret    id=password    $pw", (_step("secret_sauce", found=False),), {}),
    ("Fill Secret    id=password    $pw", (_step("Enter", keyword="Press Keys"),), {}),
    # a user keyword's own argument
    ("Log in    a", _PLAN, {"extra": "\n*** Keywords ***\nLog in\n    [Arguments]    ${pw}\n    Fill Secret    id=password    $pw\n"}),
])
def test_every_other_typing_line_stays(line, plan, more):
    _same_as_without_a_plan(_suite(line, **more), plan)


@pytest.mark.parametrize("code", [
    _suite("${pw}=    Set Variable    x", "Fill Secret    id=password    $pw"),
    _suite("Fill Secret    id=password    $pw").replace("\n\n***", "\nVariables    pw.py\n\n***", 1),  # it may come from there
])
def test_a_name_that_may_have_a_value_stays(code):
    _same_as_without_a_plan(code, _PLAN)


def _two_tests(first, second, rows=_ROWS):
    return _suite(*first, rows=rows, extra="\nSecond\n    New Page    https://x.test\n" + "".join(f"    {line}\n" for line in (*second, "Close Browser")))


def test_only_the_test_that_does_not_set_the_name_gets_the_plans_text():
    sets = ("${pw}=    Get Text    id=hint", "Fill Text    id=password    ${pw}")
    reads = ("Fill Text    id=password    $pw",)
    for code in (_two_tests(sets, reads), _two_tests(reads, sets)):
        out = _chain(code)
        assert out.count("    Fill Text    id=password    ${pw}\n") == 1
        assert out.count("    Fill Text    id=password    secret_sauce\n") == 1


def test_a_row_sets_the_name_for_every_test():
    reads = ("Fill Text    id=password    ${pw}",)
    _same_as_without_a_plan(_two_tests(reads, reads, rows="${pw}    alice\n"), _PLAN)
    assert _chain(_two_tests(reads, reads)).count("    Fill Text    id=password    secret_sauce\n") == 2


def test_a_stored_secret_is_still_typed_as_the_secret():
    out = _chain(_suite("Fill Secret    id=password    $pw"), (_step("{{SHOP_PW}}"),), (("id=password", "SHOP_PW"),))
    assert "    Fill Secret    id=password    %NLRF_SECRET_SHOP_PW\n" in out


def test_the_log_names_no_value(caplog):
    with caplog.at_level(logging.INFO):
        _chain(_suite("Fill Secret    id=password    $pw"))
    assert "(signal: planned-text)" in caplog.text
    assert "secret_sauce" not in caplog.text


def test_a_plan_that_cannot_be_read_costs_the_rewrite_only(caplog):
    code = _suite("Fill Secret    id=password    $pw")
    assert _chain(code, ("no step",)) == _chain(code, ())
    assert "type_planned_texts failed" in caplog.text


# --- read_box_states -------------------------------------------------------------------------------------------------

def _box(description="checkbox INPUT element in the Router row", locator="id=box", **more):
    return _step(None, keyword="Get Attribute", locator=locator, element_description=description, **more)


@pytest.mark.parametrize("line, new", [
    ("Get Attribute    id=box    checked    ==    true", "Get Element States    id=box    contains    checked"),
    ("Get Attribute    ${box}    CHECKED    ==    True    # why", "Get Element States    ${box}    contains    checked    # why"),
    ("Browser.Get Attribute    id=box    checked    ==    Checked", "Browser.Get Element States    id=box    contains    checked"),
    ("Get Attribute    id=box    checked    ==    false", "Get Element States    id=box    contains    unchecked"),
    ("Get Attribute    id=box    checked    !=    true", "Get Element States    id=box    contains    unchecked"),
    ("Get Attribute    id=box    checked    !=    ${False}", None),
    ("Get Attribute    id=box    checked    !=    false", "Get Element States    id=box    contains    checked"),
])
@pytest.mark.parametrize("description", ["checkbox INPUT element in the Router row", "the radio button INPUT element for 'male'",
                                         "Radio input for male"])
def test_a_box_is_read_as_it_stands_now(description, line, new):
    code = _suite("Click    id=box", line, rows="${box}    id=box\n")
    out = _chain(code, (_box(description),))
    assert out == (_chain(code, ()) if new is None else _chain(code, ()).replace(line, new))


@pytest.mark.parametrize("line, step", [
    ("Get Attribute    id=box    aria-checked    ==    true", _box()),
    ("Get Attribute    id=box    disabled    ==    true", _box()),
    ("Get Attribute    id=box    selected    ==    true", _box()),
    ("Get Attribute    id=box    checked    ==    ${None}", _box()),
    ("Get Attribute    id=box    checked    ==", _box()),
    ("Get Attribute    id=box    checked", _box()),
    ("Get Attribute    id=box    checked    contains    true", _box()),
    ("${state}=    Get Attribute    id=box    checked    ==    true", _box()),  # what the test does with the text is not known
    ("Get Attribute    id=other    checked    ==    true", _box()),
    ("Get Attribute    id=box    checked    ==    true", _box("switch in the Router row")),
    ("Get Attribute    id=box    checked    ==    true", _box("checkbox label in the Router row")),
    ("Get Attribute    id=box    checked    ==    true", _box("search input beside the checkbox")),
    ("Get Attribute    id=box    checked    ==    true", _box(found=False)),
    ("Get Attribute    id=box    checked    ==    true    not ticked", _box()),  # a message would be one more state
])
def test_every_other_state_stays(line, step):
    _same_as_without_a_plan(_suite(line), (step,))


@pytest.mark.parametrize("locator", ["id=terms", '[role="checkbox"]'])
def test_a_drawn_box_gets_a_check_that_can_fail(locator):
    """`Get Checkbox State` says "unchecked" for a ticked <button role="checkbox">."""
    out = _chain(_suite(f"Get Attribute    {locator}    checked    ==    false"), (_box(locator=locator, element_type="checkbox"),))
    assert f"    Get Element States    {locator}    contains    unchecked\n" in out and "Get Checkbox State" not in out


def test_an_attribute_check_on_the_next_line_stays():
    _same_as_without_a_plan(_suite("Get Attribute    id=box    checked    ==", "...    true"), (_box(),))
