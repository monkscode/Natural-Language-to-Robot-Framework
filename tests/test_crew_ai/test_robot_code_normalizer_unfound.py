"""Tests for refuse_unfound_checks and click_to_download in src.backend.crew_ai.robot_code_normalizer.

Both cure a test that cannot fail (30 Dec 2026): "Call mum is gone" waited until an address that matches nothing was hidden,
and `Download    id=server-download` saved an error page and never pressed the button.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.backend.core.failure_sentences import failure_sentence
from src.backend.crew_ai.element_identification import waits_until_gone
from src.backend.crew_ai.optimization.failure_analyzer import FailureClassifier
from src.backend.crew_ai.robot_code_normalizer import (
    _CLICK_OPTION_RE,
    click_to_download,
    insert_change_waits,
    refuse_unfound_checks,
)
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_GUARD = ("Should Not Contain    ${mum}    PLACEHOLDER_FOR    msg=Error: this element was not found when the test was written, "
          "so nothing can be checked on it")


def _file(*steps: str, eol: str = "\n", extra: str = "") -> str:
    return ("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${mum}    xpath=//PLACEHOLDER_FOR_call_mum\n${done}    id=done\n"
            "${button}    id=server-download\n\n*** Test Cases ***\nT\n    New Page    https://x.test\n"
            + "".join(f"    {step}\n" for step in steps) + extra).replace("\n", eol)


def _chain(code: str, plan=()) -> str:
    return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)), (), plan)


# ---------------------------------------------------------------------------
# refuse_unfound_checks
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize("at, steps", [
    (0, ["Wait For Elements State    ${mum}    hidden"]),
    (0, ["Wait For Elements State    ${mum}    detached    timeout=5s"]),
    (0, ["Wait For Elements State    ${mum}    state=hidden"]),
    (0, ["Wait For Elements State    ${mum} >> nth=0    hidden"]),
    (0, ["Get Element States    ${mum}    not contains    visible"]),
    (0, ["Get Element States    ${mum}    ==    detached"]),
    (0, ["Get Element Count    ${mum}    ==    0"]),
    (0, ["Wait For Condition    Element Count    ${mum}    ==    0"]),
    (0, ["Wait Until Keyword Succeeds    5s    1s    Get Element Count    ${mum}    ==    0"]),
    (0, ["Run Keyword And Expect Error    *    Wait For Elements State    ${mum}    visible    1s"]),
    (0, ["Run Keyword And Continue On Failure    Wait For Elements State    ${mum}    hidden"]),
    # what a line answered, compared further down
    (0, ["${n}=    Get Element Count    ${mum}", "Should Be Equal As Integers    ${n}    0"]),
    (0, ["${n}=    Get Element Count    ${mum}", "Log    ${n}", "Should Be True    $n == 0"]),
    (0, ["${n}=    Get Element Count    ${mum}", "Run Keyword If    ${n} > 0    Fail    still there"]),
    (0, ["${n}=    Get Element Count    ${mum}", "IF    ${n} > 0", "    Fail    still there", "END"]),
    # the Fail on the condition's own line or in its own IF ... END, ELSE included
    (0, ["${n}=    Get Element Count    ${mum}", "IF    ${n} == 0    Log    gone    ELSE    Fail    still there"]),
    (0, ["${n}=    Get Element Count    ${mum}", "IF    ${n} == 0", "    Log    gone", "ELSE", "    Fail    still there", "END"]),
    (0, ["${n}=    Get Element Count    ${mum}", "IF    ${n} == 0", "    Log    gone", "ELSE IF    ${n} == 1", "    BuiltIn.Fail    one", "END"]),
    # set anew in a branch only: the first answer may still be the one compared
    (0, ["${n}=    Get Element Count    ${mum}", "IF    ${flag}", "    ${n}=    Get Element Count    ${done}", "END", "Should Be True    ${n} == 0"]),
    (0, ["${n}=    Get Element Count    ${mum}", "${n}=    Evaluate    ${n} + 0", "Should Be True    ${n} == 0"]),
    (0, ["${there}=    Run Keyword And Return Status    Wait For Elements State    ${mum}    visible    1s",
         "Should Not Be True    ${there}"]),
    (0, ["${ok}    ${why}=    Run Keyword And Ignore Error    Wait For Elements State    ${mum}    hidden", "Should Be Equal    ${ok}    PASS"]),
    (0, ["${states}=    Get Element States    ${mum}", "Should Not Contain    ${states}    visible"]),
    (0, ["@{rows}=    Get Elements    ${mum}", "FOR    ${row}    IN    @{rows}", "    ${text}=    Get Text    ${row}",
         "    Should Not Contain    ${text}    Call mum", "END"]),
    (0, ["@{rows}=    Get Elements    ${mum}", "${n}=    Get Length    ${rows}", "${none}=    Evaluate    ${n} == 0", "Should Be True    ${none}"]),
    (1, ["${copy}=    Set Variable    ${mum}", "Wait For Elements State    ${copy}    hidden"]),
    # a check inside a keyword that never fails, and its answer compared
    (0, ["${n}=    Get Element Count    ${mum}", "${ok}=    Run Keyword And Return Status    Should Be True    ${n} == 0", "Should Be True    ${ok}"]),
    (0, ["${n}=    Get Element Count    ${mum}", "${ok}    ${why}=    Run Keyword And Ignore Error    Should Be True    ${n} == 0",
         "Run Keyword If    '${ok}' == 'FAIL'    Fail    still there"]),
    (0, ["${n}=    Get Element Count    ${mum}", "Run Keyword And Continue On Failure    Should Be True    ${n} == 0"]),
    # set anew in a branch only, and from the same address, on the line below too
    (2, ["${mum}=    Catenate    SEPARATOR=", "...    ${mum}    >> nth=0", "Wait For Elements State    ${mum}    hidden"]),
    (4, ["${copy}=    Set Variable    ${mum}", "IF    ${flag}", "    ${copy}=    Set Variable    ${done}", "END",
         "Wait For Elements State    ${copy}    hidden"]),
    (2, ["${copy}=    Set Variable    ${done}", "${copy}=    Set Variable    ${mum}", "Wait For Elements State    ${copy}    hidden"]),
    # in its own place: under a change-wait pair, in a branch
    (1, ["Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Element Count    ${mum}    ==    0",
         "Get Element Count    ${mum}    ==    0"]),
    (1, ["IF    ${flag}", "    Wait For Elements State    ${mum}    hidden", "END"]),
])
def test_a_check_no_page_can_fail_is_stopped(at, steps, eol):
    code = _file(*steps, eol=eol)
    after = refuse_unfound_checks(code)
    lines = [line.strip() for line in after.split("\n")]
    assert lines[lines.index("New Page    https://x.test") + 1 + at] == _GUARD.replace(
        "${mum}", next((cell for cell in ("${mum} >> nth=0", "${copy}") if cell in steps[-1]), "${mum}"))
    assert "\n".join(line for line in after.split("\n") if "PLACEHOLDER_FOR    msg=" not in line) == code  # nothing else changes
    assert after.count("msg=Error") == 1 and (eol == "\n" or "\n" not in after.replace("\r\n", ""))
    assert refuse_unfound_checks(after) == after


@pytest.mark.parametrize("steps", [
    # it fails by itself
    ["Click    ${mum}"], ["${text}=    Get Text    ${mum}", "Should Be Equal    ${text}    a"], ["Wait For Elements State    ${mum}    visible"],
    ["Wait For Elements State    ${mum}"], ["Get Text    ${mum}    ==    a"], ["${v}=    Get Selected Options    ${mum}    label", "Should Be Equal    ${v}    a"],
    # an element that was found
    ["Wait For Elements State    ${done}    hidden"], ["Get Element Count    ${done}    ==    0"],
    # a popup that may not come: the line decides whether the next one runs, it checks nothing
    ["${shown}=    Run Keyword And Return Status    Wait For Elements State    ${mum}    visible    2s", "Run Keyword If    ${shown}    Click    ${mum}"],
    ["${n}=    Get Element Count    ${mum}", "IF    ${n} > 0", "    Click    ${mum}", "END"],
    ["Run Keyword And Ignore Error    Click    ${mum}"], ["Run Keyword And Ignore Error    Wait For Elements State    ${mum}    hidden    5s"],
    # the same popup in a test that fails for something else
    ["${n}=    Get Element Count    ${mum}", "IF    ${n} > 0", "    Click    ${mum}", "END", "${t}=    Get Text    ${done}", "IF    $t != 'ok'",
     "    Fail    wrong", "END"],
    ["${n}=    Get Element Count    ${mum}", "IF    ${n} > 0    Click    ${mum}", "IF    ${flag}    Fail    wrong"],
    ["${n}=    Get Element Count    ${mum}", "IF    ${flag}", "    Run Keyword If    ${n} > 0    Click    ${mum}", "ELSE", "    Fail    wrong", "END"],
    # its name set anew for an element that was found
    ["${shown}=    Run Keyword And Return Status    Wait For Elements State    ${mum}    visible    2s", "Run Keyword If    ${shown}    Click    ${mum}",
     "${shown}=    Run Keyword And Return Status    Wait For Elements State    ${done}    visible    2s", "Should Be True    ${shown}"],
    ["IF    ${flag}", "    ${n}=    Get Element Count    ${mum}", "    Run Keyword If    ${n} > 0    Click    ${mum}", "END",
     "${n}=    Get Element Count    ${done}", "Should Be True    ${n} > 0"],
    # the check inside a keyword that never fails decides about a popup, too
    *(["${n}=    Get Element Count    ${mum}", f"{answer}=    Run Keyword And {kind}    Should Be True    ${{n}} > 0", "Run Keyword If    ${ok}    Click    ${mum}"]
      for answer, kind in (("${ok}", "Return Status"), ("${ok}    ${why}", "Ignore Error"), ("${ok}    ${why}", "Warn On Failure"))),
    # a copy of the address that holds something found by then
    ["${copy}=    Set Variable    ${mum}", "${copy}=    Get Element Count    ${done}", "Should Be Equal As Integers    ${copy}    1"],
    ["${mum}=    Get Element Count    ${done}", "Should Be True    ${mum} == 1"],
    # a line for the reader of the log
    ["Log    no popup at ${mum}"], ["Log To Console    no popup at ${mum}"],
    # nothing compares it
    ["${n}=    Get Element Count    ${mum}", "Log    ${n}"], ["${n}=    Get Element Count    ${mum}", "Log    ${n} should be 0"],
])
def test_every_other_line_stays(steps):
    assert refuse_unfound_checks(_file(*steps)) == _file(*steps)


def test_one_line_for_two_checks_and_one_for_each_branch():
    two = refuse_unfound_checks(_file("Wait For Elements State    ${mum}    hidden", "Get Element Count    ${mum}    ==    0"))
    assert two.count("msg=Error") == 1
    branches = refuse_unfound_checks(_file("IF    ${a}", "    Wait For Elements State    ${mum}    hidden", "END",
                                           "Wait For Elements State    ${mum}    hidden"))
    assert branches.count("msg=Error") == 2 and refuse_unfound_checks(branches) == branches


_COPY = ["${copy}=    Set Variable    ${mum}"]
_ZERO = "Get Element Count    ${copy}    ==    0"


@pytest.mark.parametrize("steps, guards", [
    # found, perhaps set to the lost address in a branch, then set to it for sure (the review of 30 Dec 2026)
    (["${copy}=    Set Variable    id=done", "IF    ${flag}", f"    {_COPY[0]}", "END", "Get Element Count    ${copy}    ==    1", *_COPY, _ZERO], 2),
    (["${copy}=    Set Variable    id=done", "IF    ${flag}", f"    {_COPY[0]}", "END", "Get Element Count    ${copy}    ==    1",
      "IF    ${other}", f"    {_COPY[0]}", "END", _ZERO], 2),
    # another name gets a new value, or none does
    ([*_COPY, _ZERO, "${n}=    Get Element Count    id=done", _ZERO], 1),
    ([*_COPY, _ZERO, "${copy2}=    Set Variable    ${mum}", _ZERO], 1),
])
def test_a_new_value_ends_the_line_written_for_the_old_one(steps, guards):
    code = refuse_unfound_checks(_file(*steps))
    assert code.count("msg=Error") == guards and refuse_unfound_checks(code) == code


def _gone(sentence: str, **more) -> dict:
    return {"keyword": "Wait For Elements State", "step_description": sentence, "value": "hidden", "locator": None, "found": False, **more}


@pytest.mark.parametrize("plan, waits", [
    ([_gone("Wait until the loading spinner disappears")], True),
    ([_gone("Wait for the spinner to vanish", keyword="Wait Until Element Is Not Visible", value=None)], True),
    ([_gone("Check that 'Call mum' is gone")], False),
    ([_gone("Wait and verify the message is gone")], False),
    ([_gone("Wait until the spinner disappears"), _gone("Check that 'Call mum' is gone")], False),
    ([_gone("Wait until the spinner disappears", found=True, locator="id=spin")], False),
    ([], False),
])
def test_a_plan_that_only_waits_for_a_spinner_nobody_saw_keeps_its_line(plan, waits):
    assert waits_until_gone(plan) is waits
    line = "Wait For Elements State    ${mum}    hidden"
    assert (_GUARD in refuse_unfound_checks(_file(line), waits)) is not waits
    assert (_GUARD in _chain(_file(line), plan)) is not waits
    # a count is a check, whatever the sentence of the other step
    assert _GUARD in refuse_unfound_checks(_file("Get Element Count    ${mum}    ==    0"), waits)


def test_the_user_and_learning_read_why():
    said = _GUARD.split("msg=")[1] + ": 'xpath=//PLACEHOLDER_FOR_call_mum' contains 'PLACEHOLDER_FOR'"  # Robot 7.4.2, run 30 Dec 2026
    assert FailureClassifier().classify(said).specific_type == "placeholder_never_resolved"  # anti_pattern_engine skips it
    assert "could not find a working locator" in failure_sentence(said)


@pytest.mark.parametrize("extra", ["\n*** Keywords ***\nShould Not Contain\n    [Arguments]    @{a}\n    Log    a\n"])
def test_a_file_that_means_something_else_by_the_keyword_stays(extra):
    code = _file("Wait For Elements State    ${mum}    hidden", extra=extra)
    assert refuse_unfound_checks(code) == code


def test_the_change_waits_still_go_in():
    code = _file("Click    id=clear", "${left}=    Get Text    ${done}", "Should Be Equal    ${left}    2", "Wait For Elements State    ${mum}    hidden")
    waits = [{"read_locator": "id=done", "action_locator": "id=clear"}]
    before, after = insert_change_waits(code, waits), insert_change_waits(refuse_unfound_checks(code), waits)
    assert before != code and refuse_unfound_checks(before) == after


# ---------------------------------------------------------------------------
# click_to_download
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize("line, new", [
    ("${file}=    Download    ${button}",
     ["${nlrf_download}=    Promise To Wait For Download", "Click    ${button}", "${file}=    Wait For    ${nlrf_download}"]),
    ("Download    css=#server-download",
     ["${nlrf_download}=    Promise To Wait For Download", "Click    css=#server-download", "Wait For    ${nlrf_download}"]),
    ("${file}=    Download    ${button}    ${CURDIR}/a.txt    download_timeout=30s    # save it",
     ["${nlrf_download}=    Promise To Wait For Download    ${CURDIR}/a.txt    download_timeout=30s", "Click    ${button}",
      "${file}=    Wait For    ${nlrf_download}    # save it"]),
    ("${file}=    Browser.Download    ${mum}",  # not found: the click fails, the download of that address did not
     ["${nlrf_download}=    Promise To Wait For Download", "Click    ${mum}", "${file}=    Wait For    ${nlrf_download}"]),
])
def test_a_download_of_an_element_is_a_click(line, new, eol):
    after = click_to_download(_file(line, "Log    ${file.saveAs}", eol=eol), ["id=server-download"])
    assert after == _file(*new, "Log    ${file.saveAs}", eol=eol)
    assert click_to_download(after, ["id=server-download"]) == after


@pytest.mark.parametrize("steps", [
    ["${file}=    Download    https://x.test/a.csv"], ["${file}=    Download    /files/a.csv"],
    ["${href}=    Get Attribute    ${button}    href", "Download    ${href}"], ["Download    ${done}"],
    ["Run Keyword And Ignore Error    Download    ${button}"],
    ["${target}=    Set Variable    https://x.test/a.csv", "IF    ${flag}", "    ${target}=    Set Variable    id=server-download", "END",
     "Download    ${target}"],
])
def test_a_download_of_an_address_stays(steps):  # and one whose cell a branch may have set
    assert click_to_download(_file(*steps), ["id=server-download"]) == _file(*steps)
    assert click_to_download(_file("Download    ${button}"), []) == _file("Download    ${button}")  # no plan names it


def test_a_download_of_a_loops_variable_stays():
    code = _file("FOR    ${button}    IN    https://x.test/a.csv    https://x.test/b.csv", "    Download    ${button}", "END")
    assert click_to_download(code, ["id=server-download"]) == code


@pytest.mark.parametrize("cell", ["${button}", "id=server-download", "${set}"])
def test_a_download_beside_a_popups_branch_is_still_a_click(cell):
    popup = ["${set}=    Set Variable    id=server-download", "${n}=    Get Element Count    ${done}", "IF    ${n} > 0", "    Click    ${done}", "END"]
    assert click_to_download(_file(*popup, f"Download    {cell}"), ["id=server-download"]) == _file(
        *popup, "${nlrf_download}=    Promise To Wait For Download", f"Click    {cell}", "Wait For    ${nlrf_download}")


def test_libdoc_still_says_what_the_two_rules_rest_on():
    """Browser 19.14.2, the version the tests run on."""
    keywords = {keyword["name"]: keyword["args"] for keyword in json.loads(
        (Path(__file__).parents[2] / "data" / "libdocs" / "browser.json").read_text(encoding="utf-8"))["keywords"]}
    names = {name: [arg["name"] for arg in args] for name, args in keywords.items()}
    assert names["Download"] == ["url", *names["Promise To Wait For Download"]]
    only_there = [name for name in names["Click With Options"] if name not in (*names["Click"], "modifiers")]
    assert only_there and all(_CLICK_OPTION_RE.fullmatch(f"{name}=") for name in only_there)
    assert not any(_CLICK_OPTION_RE.fullmatch(f"{name}=") for name in names["Click"])
