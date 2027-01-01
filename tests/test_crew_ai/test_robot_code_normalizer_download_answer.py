"""Tests for read_download_answer (robot_code_normalizer).

"Check that a file arrives that is not empty" was once written as `Should Be True    ${file.size} > 0`: the answer of a
download has no size, Robot stopped with "AttributeError: size" and the right test was red (30 Dec 2026, twice).
"""

import pytest

from src.backend.crew_ai.robot_code_normalizer import read_download_answer

_HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${button}    id=get\n\n*** Test Cases ***\nT\n"
         "    New Page    https://example.com\n")
_WAITED = "    ${p}=    Promise To Wait For Download\n    Click    ${button}\n    ${file}=    Wait For    ${p}\n"
_FETCHED = "    ${file}=    Download    https://example.com/a.csv\n"
_SIZE = "${{os.path.getsize($file.saveAs)}}"


def _line(line: str, before: str = _WAITED, head: str = _HEAD) -> str:
    code = f"{head}{before}    {line}\n"
    after = read_download_answer(code)
    assert read_download_answer(after) == after
    assert after.startswith(head + before)
    return after[len(head + before):].strip()


@pytest.mark.parametrize("before", [_WAITED, _FETCHED])
@pytest.mark.parametrize("line, wanted", [
    ("Should Be True    ${file.size} > 0", f"Should Be True    {_SIZE} > 0"),
    ("Should Be True    '${file.size}' != '0'", f"Should Be True    '{_SIZE}' != '0'"),
    ("Should Be True    $file.size > 0", "Should Be True    os.path.getsize($file.saveAs) > 0"),
    ("${n}=    Evaluate    int($file.size)", "${n}=    Evaluate    int(os.path.getsize($file.saveAs))"),
    ("Should Not Be Equal As Integers    ${file.size}    0", f"Should Not Be Equal As Integers    {_SIZE}    0"),
    ("Should Not Be Empty    ${file.save_as}", "Should Not Be Empty    ${file.saveAs}"),
    ("Should Be Equal    ${file.suggested_filename}    a.csv", "Should Be Equal    ${file.suggestedFilename}    a.csv"),
])
def test_what_the_answer_does_not_have_is_read_from_the_file(before, line, wanted):
    assert _line(line, before) == wanted


@pytest.mark.parametrize("line", [
    "Should Not Be Empty    ${file.saveAs}",
    "Should Be Equal    ${file.suggestedFilename}    a.csv",
    "Should Be True    os.path.getsize($file.saveAs) > 0",
    "Should Be Equal    ${file.state}    finished",
    "Should Be True    ${file.rows} > 0",             # nobody knows what was meant: Robot says so
    "Should Be True    ${other.size} > 0",
    "Log    $file.size",                              # no expression: a text
    "Should Be True    $file.sizes > 0",
])
def test_left_alone(line):
    assert _line(line) == line


@pytest.mark.parametrize("before, head", [
    ("    ${file}=    Evaluate    {'size': 3}\n", _HEAD),                                          # its own answer
    (_WAITED + "    ${file}=    Evaluate    {'size': 3}\n", _HEAD),                                # two sources
    ("    ${p}=    Promise To    Wait For Response    **/download\n    ${file}=    Wait For    ${p}\n", _HEAD),   # another promise
    (_FETCHED, _HEAD.replace("${button}", "${file}    x\n${button}")),
    (_FETCHED, _HEAD.replace("*** Test Cases ***", "*** Keywords ***\nDownload\n    Log    x\n\n*** Test Cases ***")),
])
def test_another_source_of_the_name_is_left_alone(before, head):
    assert _line("Should Be True    ${file.size} > 0", before, head) == "Should Be True    ${file.size} > 0"


def test_empty_and_unreadable():
    assert read_download_answer("") == ""
    assert read_download_answer("${file.size} download") == "${file.size} download"
