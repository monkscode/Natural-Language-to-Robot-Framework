"""Tests for drop_empty_names in src.backend.crew_ai.robot_code_normalizer.

A row `${xx}` without a value is an empty text to Robot, so `Should Not Contain    ${xx}    undefined` passes on any page:
the writer declared a name, read the page into another one and checked the empty one. Without the row Robot says
"Variable '${xx}' not found", and the plan check asks for the repair. Run against Robot 7.3.2 on 2026-12-23.
"""

from types import SimpleNamespace

import pytest

from src.backend.crew_ai.plan_check import unset_names
from src.backend.crew_ai.robot_code_normalizer import drop_empty_names
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_READ = "${x}=    Get Text    id=a"


def _file(*steps: str, row: str = "${xx}", variables: str = "", extra: str = "") -> str:
    return (f"*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${{url}}    https://x.test\n{row}\n{variables}"
            "\n*** Test Cases ***\nT\n    New Page    ${url}\n" + "".join(f"    {step}\n" for step in steps) + extra)


@pytest.mark.parametrize("row", ["${xx}", "${xx}    ", "${ X_x }=", "${xx}    # filled later"])
@pytest.mark.parametrize("check", [
    "Should Not Contain    ${xx}    undefined",
    "Should Not Contain    ${xx}    undefined    ignore_case=True",
    "Should Not Match Regexp    ${xx}    \\\\bundefined\\\\b",
    "Should Not Be Equal    ${xx}    undefined",
    "Should Not Be Equal    ${xx}    undefined    msg=${x}",
    "Should Not Be Equal As Strings    undefined    ${xx}",
    "Should Be True    'undefined' not in $xx",
    "Should Be True    len($xx) < 500 and 'a' not in $xx.lower()    msg=${x}",
    "Get Text    ${xx}",
    "Click    css=${xx}",
])
def test_a_check_of_an_empty_name_loses_its_row(check, row):
    code = _file(_READ, check, row=row)
    fixed = drop_empty_names(code)
    changed = [(a, b) for a, b in zip(code.split("\n"), fixed.split("\n"), strict=True) if a != b]
    assert len(changed) == 1 and changed[0][0] == row and changed[0][1].startswith("# ${")
    assert drop_empty_names(fixed) == fixed
    assert unset_names(code) == [] and len(unset_names(fixed)) == 1  # the plan check sees it now


@pytest.mark.parametrize("steps", [
    ["${xx}=    Get Text    id=a", "Should Not Contain    ${xx}    undefined"],                          # filled
    ["FOR    ${xx}    IN    a    b", "    Should Not Contain    ${xx}    undefined", "END"],
    ["IF    1 == 1    ${xx}=    Get Text    id=a", "Should Not Contain    ${xx}    undefined"],
    ["IF    1 == 1    ${xx}    Get Text    id=a", "Should Not Contain    ${xx}    undefined"],
    ["Set Test Variable    ${xx}    a", "Should Not Contain    ${xx}    undefined"],
    ["VAR    ${xx}    a", "Should Not Contain    ${xx}    undefined"],
    ["${xx: str}=    Get Text    id=a", "Should Not Contain    ${xx}    undefined"],
    ["${xx}=", "...    Get Text    id=a", "Should Not Contain    ${xx}    undefined"],
    [_READ, "Should Be Equal    ${x}    ${xx}"],                       # the page must show nothing
    [_READ, "Should Be Equal    ${xx}    ${x}"],
    [_READ, "Should Not Be Equal    ${xx}    ${x}"],                   # the page must show something
    [_READ, "Should Not Be Equal As Strings    ${x}    ${xx}"],
    [_READ, "Should Be True    $x == $xx"],
    [_READ, "Should Be True    $xx == $x"],
    ["Fill Text    id=a    ${xx}"],                                    # an empty text typed on purpose
    ["${all}=    Catenate    ${xx}    a", "Should Contain    ${all}    a"],
    ["Log    ${xx}"],
    ["New Page    ${xx}"],
    ["TRY", "    Should Not Contain    ${xx}    a", "EXCEPT", "    Log    a", "END"],
    ["[Template]    Should Not Contain", "${xx}    undefined"],
])
def test_a_name_that_may_be_empty_keeps_its_row(steps):
    code = _file(*steps)
    assert drop_empty_names(code) == code


@pytest.mark.parametrize("kept", [
    {"row": "${xx}    a"}, {"row": "${xx}    ${EMPTY}"}, {"row": "@{xx}"}, {"row": "&{xx}"}, {"row": "${xx}\n...    a"},
    {"row": "${xx}\n${xx}"}, {"row": "${xx}\n${y}    ${xx}"},
    {"extra": "\n*** Keywords ***\nK\n    Log    ${xx}\n"},            # its own keyword may set or need it
])
def test_other_rows_and_other_readers_stay(kept):
    code = _file("Should Not Contain    ${xx}    undefined", **kept)
    assert drop_empty_names(code) == code


@pytest.mark.parametrize("code", ["", "no robot code", "*** Variables ***\n${xx}\n"])
def test_nothing_to_do(code):
    assert drop_empty_names(code) == code


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_chain_drops_the_row_and_says_so(eol, caplog):
    code = _file(_READ, "Should Not Contain    ${xx}    undefined").replace("\n", eol)
    with caplog.at_level("INFO"):
        out = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)))
    assert f"{eol}# ${{xx}} " in out and f"{eol}${{xx}}{eol}" not in out
    assert "(signal: empty-name)" in caplog.text
    assert extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=out))) == out
