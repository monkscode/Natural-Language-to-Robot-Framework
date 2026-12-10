"""The pass checker never reads the three lines rewrite_row_click_loops writes (#222).

They are the framework's own: a flag set before a row loop, set again after the row's Click, and asserted after the
loop. Read as the test's own, the assert would count as the user's assertion (hiding "the request asks to verify
something…") and the two setters would change what the select rule can follow. So the checker drops exactly those
three lines, cell for cell; a line that differs in any cell is read as before.
"""

import pytest

from src.backend.core.pass_quality import (
    EMPTY_TEST,
    ROW_CLICK_CHECK,
    ROW_CLICK_FLAG_OFF,
    ROW_CLICK_FLAG_ON,
    VERIFY_WITHOUT_ASSERTION,
    check_pass_quality,
)

VERIFY = "Go to https://example.com/ and click the Edit icon for customer 1000000001 and verify the edit page opens"
READ = "Go to https://example.com/ and get the name of customer 1000000001"

_OFF = "    ${nlrf_row_clicked}=    Set Variable    ${False}"
_ON = "            ${nlrf_row_clicked}=    Set Variable    ${True}"
_CHECK = "    Should Be True    $nlrf_row_clicked    msg=No row matched, so the requested click never ran"


def _test(*body: str) -> str:
    return ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    New Page    https://example.com/\n"
            + "\n".join(body) + "\n    Close Browser")


_LOOP = [
    "    @{rows}=    Get Elements    css=tbody tr",
    "    FOR    ${row}    IN    @{rows}",
    "        ${text}=    Get Text    ${row}",
    '        IF    "1000000001" in $text',
    "            Click    ${row} >> css=a",
    "            BREAK",
    "        END",
    "    END",
]
_GUARDED = [_LOOP[0], _OFF, *_LOOP[1:5], _ON, *_LOOP[5:], _CHECK]


def _shapes(code: str, query: str | None) -> list[str]:
    return [finding.shape for finding in check_pass_quality(code, query)]


def test_the_shared_lines_are_the_ones_the_rewrite_writes():
    assert "    ".join(ROW_CLICK_FLAG_OFF) == _OFF.strip()
    assert "    ".join(ROW_CLICK_FLAG_ON) == _ON.strip()
    assert "    ".join(ROW_CLICK_CHECK) == _CHECK.strip()


@pytest.mark.parametrize("query", [None, VERIFY, READ])
def test_a_guarded_test_is_judged_as_its_original(query):
    assert check_pass_quality(_test(*_GUARDED), query) == check_pass_quality(_test(*_LOOP), query)


def test_the_guard_check_is_no_assertion_of_the_test():
    assert VERIFY_WITHOUT_ASSERTION in _shapes(_test(*_GUARDED), VERIFY)


@pytest.mark.parametrize("line", [
    "    Should Be True    $row_clicked    msg=No row matched, so the requested click never ran",
    "    Should Be True    $nlrf_row_clicked",
    "    Should Be True    $nlrf_row_clicked    msg=No row matched",
    "    Should Be True    ${nlrf_row_clicked}    msg=No row matched, so the requested click never ran",
    "    BuiltIn.Should Be True    $nlrf_row_clicked    msg=No row matched, so the requested click never ran",
], ids=["other-variable", "no-message", "other-message", "braced-variable", "library-prefix"])
def test_a_near_miss_check_is_still_an_assertion(line):
    assert VERIFY_WITHOUT_ASSERTION not in _shapes(_test(*_LOOP, line), VERIFY)


def test_the_exact_setters_are_not_read():
    # Setup-only steps plus the framework's setters: nothing the test does, so the empty-test rule still fires.
    assert EMPTY_TEST in _shapes(_test(_OFF, "    " + _ON.strip()), None)


@pytest.mark.parametrize("line", [
    "    ${row_clicked}=    Set Variable    ${False}",
    "    ${nlrf_row_clicked}=    Set Variable    ${0}",
    "    ${nlrf_row_clicked}=    Set Variable    ${False}    ${True}",
    "    ${nlrf_row_clicked} =    Set Variable    ${True}",
], ids=["other-variable", "other-value", "extra-argument", "spaced-assignment"])
def test_a_near_miss_setter_is_still_read(line):
    assert EMPTY_TEST not in _shapes(_test(line), None)
