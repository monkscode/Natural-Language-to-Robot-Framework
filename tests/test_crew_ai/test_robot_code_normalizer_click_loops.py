"""Tests for rewrite_row_click_loops in src.backend.crew_ai.robot_code_normalizer (#222).

A generated test for "click the Edit icon in the row for record X" loops over the table rows, clicks inside an IF
that matches the row, then BREAKs. When no row matches (the table had not loaded, the id is not there), the loop ends
without a click and the test PASSES having done nothing: 5 of 5 stored runs of that shape clicked nothing. The rewrite
puts a flag before the FOR, sets it right after the Click and asserts it after the loop's END, so such a test fails.

Every case is written in the assembler's file shape (Settings + Variables + Test Cases) on example.com. The five
"stored" cases keep only the LOOP shapes of the five stored runs (their own pages, logins and locators are not
copied), with a made-up id. Each "left alone" case differs from a case that IS rewritten in one line (or carries its
own tail), so it has a control.
"""

import logging
from unittest.mock import patch

import pytest

from src.backend.core.pass_quality import Finding, check_pass_quality
from src.backend.crew_ai import robot_code_normalizer as normalizer
from src.backend.crew_ai.robot_code_normalizer import (
    insert_change_waits,
    remove_change_waits,
    remove_row_click_guard,
    rewrite_row_click_loops,
    rewrite_should_be_true_messages,
)

LOGGER = "src.backend.crew_ai.robot_code_normalizer"

QUERY = "Go to https://example.com/records and click the Edit icon in the row for record 1000000001"
VERIFY_QUERY = QUERY + " and verify the edit page opens"
READ_QUERY = "Go to https://example.com/records and get the name of record 1000000001"

_HEAD = (
    "*** Settings ***\n"
    "Library    Browser    timeout=30s\n"
    "Library    BuiltIn\n"
    "Library    Collections\n"
    "\n"
    "*** Variables ***\n"
    "${browser}    chromium\n"
    "${headless}    True\n"
    "${url}    https://example.com/records\n"
    "${rows_locator}    css=tbody tr\n"
    "${target_id}    1000000001\n"
    "\n"
    "*** Test Cases ***\n"
    "Generated Test\n"
    "    [Documentation]    Auto-generated test case\n"
    "    New Browser    ${browser}    headless=${headless}\n"
    "    New Context    viewport={'width': 1920, 'height': 1080}\n"
    "    New Page    ${url}\n"
)

_GE = "    @{rows}=    Get Elements    ${rows_locator}"
_FOR = "    FOR    ${row}    IN    @{rows}"
_READ = "        ${text}=    Get Text    ${row}"
_SKIP = "        Exit For Loop If    len($text.strip()) == 0"
_IF = '        IF    "1000000001" in $text'
_GET = "            ${edit_button}=    Get Element    ${row} >> css=a.edit"
_CLICK = "            Click    ${edit_button}"
_BREAK = "            BREAK"
_IF_END = "        END"
_END = "    END"
_CLOSE = "    Close Browser"

_FLAG_OFF = "    ${nlrf_row_clicked}=    Set Variable    ${False}"
_FLAG_ON = "            ${nlrf_row_clicked}=    Set Variable    ${True}"
_ASSERT = "    Should Be True    $nlrf_row_clicked    msg=No row matched, so the requested click never ran"

# The base loop: run ac7dde13's shape.
_LOOP = [_GE, _FOR, _READ, _SKIP, _IF, _GET, _CLICK, _BREAK, _IF_END, _END]


def _code(*lines: str, tail: str = "") -> str:
    """The real file shape: the header, then `lines`, with no trailing newline (as the assembler writes it)."""
    return _HEAD + "\n".join(lines) + tail


def _swap(old: str, new: str, loop: list[str] = _LOOP) -> list[str]:
    """The base loop lines with one line replaced."""
    return [new if line == old else line for line in loop]


def _guarded(code: str, for_line: str = _FOR, click: str = _CLICK, end_index: int = -1,
             flag_off: str = _FLAG_OFF, flag_on: str = _FLAG_ON, assert_line: str = _ASSERT) -> str:
    """`code` with the three lines put where the rewrite puts them (one loop)."""
    lines = code.split("\n")
    lines.insert(lines.index(for_line), flag_off)
    lines.insert(lines.index(click) + 1, flag_on)
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r") == _END]
    lines.insert(ends[end_index] + 1, assert_line)
    return "\n".join(lines)


_PRE = "    Log    open"
_BASE = _code(_PRE, *_LOOP, _CLOSE)

# The loop shapes of the five stored runs, on example.com with a made-up id.
_STORED = {
    "2c0344c5-break-triple-quoted-if": _code(
        _GE, _FOR, _READ, _SKIP, '        IF    "1000000001" in """${text}"""', _GET, _CLICK, _BREAK, _IF_END, _END,
        _CLOSE,
    ),
    "4453c763-exit-for-loop": _code(
        _GE, _FOR, _READ, _SKIP, _IF, _GET, _CLICK, "            Exit For Loop", _IF_END, _END, _CLOSE,
    ),
    "a297699e-evaluate-and-direct-click": _code(
        "    ",
        "    # Find the row with id 1000000001",
        "    @{elements}=    Get Elements    ${rows_locator}",
        "    FOR    ${element}    IN    @{elements}",
        "        ${text}=    Get Text    ${element}",
        _SKIP,
        "        ${contains_id}=    Evaluate    '1000000001' in $text",
        "        IF    ${contains_id}",
        "            # Within this row, click the edit link",
        "            ${edit_icon}=    Get Element    css=a.edit >> visible=true",
        "            Click    ${element} >> css=a.edit",
        "            Exit For Loop",
        _IF_END, _END, _CLOSE,
    ),
    "ac7dde13-break": _code(*_LOOP, _CLOSE),
    "ef5b5750-return-status": _code(
        _GE, _FOR,
        "        ${row_text}=    Get Text    ${row}",
        "        ${status}=    Run Keyword And Return Status    Should Contain    ${row_text}    ${target_id}",
        "        IF    ${status}",
        _GET, _CLICK, _BREAK, _IF_END, _END, _CLOSE,
    ),
}
_A297_FOR = "    FOR    ${element}    IN    @{elements}"
_A297_CLICK = "            Click    ${element} >> css=a.edit"
_STORED_EXPECTED = {
    name: _guarded(code, _A297_FOR, _A297_CLICK) if name.startswith("a297699e") else _guarded(code)
    for name, code in _STORED.items()
}

_ACTS_ON = {
    **_STORED,
    "base-with-a-step-before": _BASE,
    "continue-skip": _code(*_swap(_SKIP, "        Continue For Loop If    len($text.strip()) == 0"), _CLOSE),
    "no-step-before-the-if": _code(_GE, _FOR, _IF, _GET, _CLICK, _BREAK, _IF_END, _END, _CLOSE),
    "only-the-click-in-the-if": _code(_GE, _FOR, _READ, _IF, _CLICK.replace("${edit_button}", "${row} >> css=a"),
                                      _BREAK, _IF_END, _END, _CLOSE),
    "browser-prefix-click": _code(*_swap(_CLICK, "            Browser.Click    ${edit_button}"), _CLOSE),
    "log-attribute-comment-before-the-if": _code(
        _GE, _FOR, _READ, "        Log    ${text}", "        ${href}=    Get Attribute    ${row}    href",
        "        Comment    look at this row", "        ${same}=    Set Variable    ${text}",
        _IF, _GET, _CLICK, _BREAK, _IF_END, _END, _CLOSE,
    ),
    "comment-after-the-if": _code(_GE, _FOR, _READ, _SKIP, _IF, _GET, _CLICK, _BREAK, _IF_END,
                                  "        # done with this row", _END, _CLOSE),
}


def _expected(name: str, code: str) -> str:
    if name in _STORED_EXPECTED:
        return _STORED_EXPECTED[name]
    if name == "browser-prefix-click":
        return _guarded(code, click="            Browser.Click    ${edit_button}")
    if name == "only-the-click-in-the-if":
        return _guarded(code, click=_CLICK.replace("${edit_button}", "${row} >> css=a"))
    return _guarded(code)


def _verdict(code: str, query: str | None) -> list[tuple[str, str]]:
    return [(finding.shape, finding.detail) for finding in check_pass_quality(code, query)]


@pytest.mark.parametrize("name", list(_ACTS_ON), ids=list(_ACTS_ON))
def test_acts_on(name):
    code = _ACTS_ON[name]
    out = rewrite_row_click_loops(code)
    assert out != code
    assert out == _expected(name, code)


def test_the_base_shape_line_by_line():
    out = rewrite_row_click_loops(_code(*_LOOP, _CLOSE))
    assert out == _code(_GE, _FLAG_OFF, _FOR, _READ, _SKIP, _IF, _GET, _CLICK, _FLAG_ON, _BREAK, _IF_END, _END, _ASSERT,
                        _CLOSE)


def test_crlf_file_keeps_its_line_ends():
    code = _BASE.replace("\n", "\r\n")
    out = rewrite_row_click_loops(code)
    assert out != code
    assert out == _guarded(_BASE).replace("\n", "\r\n")


def test_crlf_file_ending_at_the_loop_end_keeps_its_line_ends():
    code = _code(*_LOOP).replace("\n", "\r\n")   # the FOR's END is the last line: it has no "\r"
    out = rewrite_row_click_loops(code)
    assert out == _guarded(_code(*_LOOP)).replace("\n", "\r\n")


def test_tab_separated_file():
    code = _code("\t@{rows}=\tGet Elements\t${rows_locator}", "\tFOR\t${row}\tIN\t@{rows}",
                 "\t\t${text}=\tGet Text\t${row}", '\t\tIF\t"1000000001" in $text', "\t\t\tClick\t${row} >> css=a",
                 "\t\t\tBREAK", "\t\tEND", "\tEND", "\tClose Browser")
    out = rewrite_row_click_loops(code)
    assert out == code.replace("\tFOR", "\t${nlrf_row_clicked}=    Set Variable    ${False}\n\tFOR").replace(
        "\t\t\tClick\t${row} >> css=a", "\t\t\tClick\t${row} >> css=a\n\t\t\t${nlrf_row_clicked}=    Set Variable    ${True}"
    ).replace("\tEND\n\tClose", "\tEND\n\tShould Be True    $nlrf_row_clicked    "
              "msg=No row matched, so the requested click never ran\n\tClose")


def test_two_qualifying_loops_in_one_test_are_both_guarded():
    code = _code(*_LOOP, _PRE, *_LOOP, _CLOSE)
    out = rewrite_row_click_loops(code)
    assert out.count(_FLAG_OFF) == 2 and out.count(_FLAG_ON) == 2 and out.count(_ASSERT) == 2
    guarded_loop = [_GE, _FLAG_OFF, _FOR, _READ, _SKIP, _IF, _GET, _CLICK, _FLAG_ON, _BREAK, _IF_END, _END, _ASSERT]
    assert out == _code(*guarded_loop, _PRE, *guarded_loop, _CLOSE)


def test_two_tests_in_one_file_are_both_guarded():
    code = _code(*_LOOP, _CLOSE, "Second Test", *_LOOP, _CLOSE)
    out = rewrite_row_click_loops(code)
    assert out.count(_FLAG_OFF) == 2 and out.count(_FLAG_ON) == 2 and out.count(_ASSERT) == 2


@pytest.mark.parametrize("name", list(_ACTS_ON), ids=list(_ACTS_ON))
def test_idempotent(name):
    out = rewrite_row_click_loops(_ACTS_ON[name])
    assert out != _ACTS_ON[name]
    assert rewrite_row_click_loops(out) == out


# A user keyword the test never calls: the TRY sits outside the test, so only the whole-file guard can refuse it.
_HELPER_TAIL = "\n\n*** Keywords ***\nHelper\n{body}"
_TRY_BODY = "    TRY\n        Log    x\n    EXCEPT\n        Log    y\n    END"

_LEFT_ALONE = {
    "click-each-loop-no-break": _code(*[line for line in _LOOP if line != _BREAK], _CLOSE),
    "a-step-between-click-and-break": _code(*_swap(_BREAK, "            Log    clicked\n" + _BREAK), _CLOSE),
    "two-clicks-in-the-if": _code(*_swap(_GET, "            Click    ${row}"), _CLOSE),
    "click-before-the-if": _code(*_swap(_SKIP, "        Click    ${row}"), _CLOSE),
    "wrapped-click-before-the-if": _code(
        *_swap(_SKIP, "        ${ok}=    Run Keyword And Return Status    Click    ${row}"), _CLOSE),
    "wrapped-click-in-the-if": _code(*_swap(_GET, "            Run Keyword And Ignore Error    Click    ${row}"), _CLOSE),
    "click-with-options": _code(*_swap(_CLICK, "            Click With Options    ${edit_button}    delay=1s"), _CLOSE),
    "other-library-click": _code(*_swap(_CLICK, "            SeleniumLibrary.Click    ${edit_button}"), _CLOSE),
    "assigned-click": _code(*_swap(_CLICK, "            ${r}=    Click    ${edit_button}"), _CLOSE),
    "step-before-the-if-not-allowed": _code(*_swap(_SKIP, "        Hover    ${row}"), _CLOSE),
    "sleep-before-the-if": _code(*_swap(_SKIP, "        Sleep    1s"), _CLOSE),
    "step-after-the-if": _code(*_swap(_IF_END, _IF_END + "\n        Log    next row"), _CLOSE),
    "else-branch": _code(*_swap(_IF_END, "        ELSE\n            Log    not this row\n" + _IF_END), _CLOSE),
    "else-if-branch": _code(*_swap(_IF_END, '        ELSE IF    "x" in $text\n            Log    x\n' + _IF_END),
                            _CLOSE),
    "two-ifs-in-the-body": _code(*_swap(_END, '        IF    "y" in $text\n            Log    y\n        END\n' + _END),
                                 _CLOSE),
    "nested-for-in-the-if": _code(*_swap(_GET, "            FOR    ${i}    IN    @{rows}\n                Log    ${i}\n"
                                               "            END"), _CLOSE),
    "inline-if-click": _code(_GE, _FOR, _READ, '        IF    "1000000001" in $text    Click    ${row}', _END, _CLOSE),
    "in-range": _code(*_swap(_FOR, "    FOR    ${row}    IN RANGE    10"), _CLOSE),
    "in-enumerate": _code(*_swap(_FOR, "    FOR    ${i}    ${row}    IN ENUMERATE    @{rows}"), _CLOSE),
    "in-zip": _code(*_swap(_FOR, "    FOR    ${row}    IN ZIP    ${rows}"), _CLOSE),
    "scalar-list-cell": _code(*_swap(_FOR, "    FOR    ${row}    IN    ${rows}"), _CLOSE),
    "two-items-in-list": _code(*_swap(_FOR, "    FOR    ${row}    IN    @{rows}    @{rows}"), _CLOSE),
    "lower-case-for": _code(*_swap(_FOR, "    for    ${row}    IN    @{rows}"), _CLOSE),
    "lower-case-break": _code(*_swap(_BREAK, "            break"), _CLOSE),
    "lower-case-end": _code(*_swap(_END, "    end"), _CLOSE),
    "exit-for-loop-with-an-argument": _code(*_swap(_BREAK, "            Exit For Loop    now"), _CLOSE),
    "continue-instead-of-break": _code(*_swap(_BREAK, "            CONTINUE"), _CLOSE),
    "return-instead-of-break": _code(*_swap(_BREAK, "            RETURN"), _CLOSE),
    "no-for-end": _code(*_LOOP[:-1]),
    "continued-click": _code(*_swap(_CLICK, _CLICK + "\n            ...    force=True"), _CLOSE),
    "unindented-continuation-in-the-loop": _code(*_swap(_CLICK, _CLICK + "\n...    force=True"), _CLOSE),
    "continued-end": _code(*_swap(_END, _END + "\n    ...    x"), _CLOSE),
    "one-space-line-in-the-loop": _code(*_swap(_SKIP, " Log    x"), _CLOSE),
    "typed-assignment-in-the-if": _code(*_swap(_GET, "            ${edit_button: str}=    Set Variable    css=a"), _CLOSE),
    "another-for-in-the-test": _code(_GE, "    FOR    ${r}    IN    @{rows}", "        Log    ${r}", "    END", *_LOOP, _CLOSE),
    "loop-inside-an-if": _code("    IF    True", *("    " + line for line in _LOOP), "    END", _CLOSE),
    "already-guarded-name-in-the-test": _code("    ${nlrf_row_clicked}=    Set Variable    ${None}", *_LOOP, _CLOSE),
    "loop-in-a-user-keyword": _code("    Click Edit For Record", _CLOSE,
                                    tail="\n\n*** Keywords ***\nClick Edit For Record\n" + "\n".join(_LOOP)),
    "template-test": _code("    [Template]    Log", *_LOOP, _CLOSE),
    "template-on-the-name-row": _HEAD.replace("Generated Test\n", "Generated Test    [Template]    Log\n")
    + "\n".join([*_LOOP, _CLOSE]),
    "own-click-keyword": _code(*_LOOP, _CLOSE, tail="\n\n*** Keywords ***\nClick\n    [Arguments]    ${x}\n    Log    ${x}"),
    "own-should-be-true-keyword": _code(*_LOOP, _CLOSE, tail="\n\n*** Keywords ***\nShould Be True\n    Log    mine"),
    "own-set-variable-keyword": _code(*_LOOP, _CLOSE, tail="\n\n*** Keywords ***\nSet Variable\n    Log    mine"),
    "try-in-the-file": _code(*_LOOP, _CLOSE, tail=_HELPER_TAIL.format(body=_TRY_BODY)),
    "language-setting": "language: en\n\n" + _code(*_LOOP, _CLOSE),
    "scoped-setter-reader-refuses": _code("    Set Suite Variable    ${x}    1", *_LOOP, _CLOSE),
}


def test_the_base_is_rewritten_so_each_left_alone_case_has_a_control():
    for code in (_code(*_LOOP, _CLOSE), _BASE):
        assert rewrite_row_click_loops(code) != code


def test_an_own_keyword_spelled_with_a_long_s_is_left_alone():
    # Robot compares names casefolded: `ſet Variable` (U+017F, long s) IS `Set Variable`, so the inserted lines
    # would run the file's own keyword. Control: the same keyword under another name is no override.
    own = "\n\n*** Keywords ***\n{name}\n    [Arguments]    ${{value}}\n    Log    mine"
    assert rewrite_row_click_loops(_code(*_LOOP, _CLOSE, tail=own.format(name="Get Row Value"))) != _code(
        *_LOOP, _CLOSE, tail=own.format(name="Get Row Value"))
    long_s = _code(*_LOOP, _CLOSE, tail=own.format(name="ſet Variable"))
    assert rewrite_row_click_loops(long_s) == long_s


def test_the_try_case_is_left_alone_by_the_file_guard_alone():
    # Control: the same file with the helper's TRY replaced by a plain step IS rewritten.
    without_try = _code(*_LOOP, _CLOSE, tail=_HELPER_TAIL.format(body="    Log    x"))
    assert rewrite_row_click_loops(without_try) == _guarded(_code(*_LOOP, _CLOSE)) + _HELPER_TAIL.format(
        body="    Log    x")
    assert rewrite_row_click_loops(_LEFT_ALONE["try-in-the-file"]) == _LEFT_ALONE["try-in-the-file"]


@pytest.mark.parametrize("code", list(_LEFT_ALONE.values()), ids=list(_LEFT_ALONE))
def test_left_alone(code):
    assert rewrite_row_click_loops(code) == code


def test_empty_and_click_free_input_come_back_unchanged():
    assert rewrite_row_click_loops("") == ""
    no_click = _code(_GE, _FOR, _READ, "        Should Contain    ${text}    x", _END, _CLOSE)
    assert rewrite_row_click_loops(no_click) == no_click


@pytest.mark.parametrize("name", list(_ACTS_ON), ids=list(_ACTS_ON))
def test_checker_verdict_unchanged(name):
    code = _ACTS_ON[name]
    out = rewrite_row_click_loops(code)
    assert out != code
    for query in (QUERY, VERIFY_QUERY, READ_QUERY, None):
        assert _verdict(code, query) == _verdict(out, query)


def test_a_file_where_the_checker_would_differ_is_left_alone(caplog):
    code = _code(*_LOOP, _CLOSE)

    def checker(text, query):   # reports a finding only on the rewritten text
        return [Finding("EMPTY_TEST", "")] if "nlrf_row_clicked" in text else []

    with patch.object(normalizer, "check_pass_quality", side_effect=checker), \
            caplog.at_level(logging.INFO, logger=LOGGER):
        out = rewrite_row_click_loops(code)
    assert out == code
    assert [r.getMessage() for r in caplog.records if r.name == LOGGER] == [
        "Row click normalizer: left 3 line(s) unchanged — the rewrite would change what the pass checker reports "
        "([] → ['EMPTY_TEST']) (signal: row-click-guard-refused)"
    ]


def test_logs_one_signal_line_when_it_rewrites(caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        rewrite_row_click_loops(_code(*_LOOP, _CLOSE))
    assert [r.getMessage() for r in caplog.records if r.name == LOGGER] == [
        "Row click normalizer: rewrote 3 line(s) to guard 1 loop(s) so the test fails when no row was clicked "
        "(signal: row-click-guard)"
    ]


def test_logs_one_line_for_a_test_with_a_click_loop_it_leaves_alone(caplog):
    with caplog.at_level(logging.INFO, logger=LOGGER):
        rewrite_row_click_loops(_LEFT_ALONE["click-each-loop-no-break"])
    assert [r.getMessage() for r in caplog.records if r.name == LOGGER] == [
        "Row click normalizer: left 1 test(s) with a loop and a Click after it unchanged — not the one shape it "
        "guards (signal: row-click-guard-refused)"
    ]


def test_the_should_be_true_rewrite_never_adds_a_second_message():
    out = rewrite_row_click_loops(_code(*_LOOP, _CLOSE))
    assert rewrite_should_be_true_messages(out) == out
    assert out.count("msg=") == 1


_OPEN = "    Click    id=open"
_TITLE = "    ${title}=    Get Text    id=title"
_WAITS = [{"read_locator": "id=title", "action_locator": "id=open"}]


def test_change_waits_never_land_in_a_guarded_loop():
    loop_free = _code(_OPEN, _TITLE, _CLOSE)
    assert insert_change_waits(loop_free, _WAITS) != loop_free   # control: this pair IS placed in a test without a loop
    out = rewrite_row_click_loops(_code(_OPEN, _TITLE, *_LOOP, _CLOSE))
    assert _ASSERT in out                                        # the same test with a guarded loop
    assert insert_change_waits(out, _WAITS) == out               # a test with a FOR is never followed by the inserter
    assert remove_change_waits(out) == out                       # none of the three lines is a change-wait line


# remove_row_click_guard: learning and the repair LLM get the test without the framework's three lines.
@pytest.mark.parametrize("name", list(_ACTS_ON), ids=list(_ACTS_ON))
def test_remove_undoes_the_rewrite(name):
    out = rewrite_row_click_loops(_ACTS_ON[name])
    assert out != _ACTS_ON[name]
    assert remove_row_click_guard(out) == _ACTS_ON[name]


@pytest.mark.parametrize("code", [
    _BASE.replace("\n", "\r\n"),
    _code(*_LOOP).replace("\n", "\r\n"),   # the guard check is the file's last line
    _code(*_LOOP, _PRE, *_LOOP, _CLOSE),
], ids=["crlf", "crlf-ending-at-the-loop", "two-loops"])
def test_remove_undoes_the_rewrite_byte_for_byte(code):
    out = rewrite_row_click_loops(code)
    assert out != code
    assert remove_row_click_guard(out) == code


@pytest.mark.parametrize("line", [
    "    ${row_clicked}=    Set Variable    ${False}",
    "    ${nlrf_row_clicked}=    Set Variable    ${0}",
    "    Should Be True    $nlrf_row_clicked",
    "    Should Be True    $nlrf_row_clicked    msg=No row matched",
    "    BuiltIn.Should Be True    $nlrf_row_clicked    msg=No row matched, so the requested click never ran",
], ids=["other-variable", "other-value", "no-message", "other-message", "library-prefix"])
def test_remove_keeps_a_near_miss_line(line):
    code = _code(line, *_LOOP, _CLOSE)
    assert remove_row_click_guard(code) == code


def test_remove_keeps_a_guard_line_continued_below():
    code = _code(*_LOOP, _ASSERT, "    ...    extra", _CLOSE)   # the `...` cell belongs to it: not our line
    assert remove_row_click_guard(code) == code


def test_remove_never_raises(caplog):
    code = rewrite_row_click_loops(_code(*_LOOP, _CLOSE))
    with patch.object(normalizer, "_remove_row_click_guard", side_effect=RuntimeError("boom")), \
            caplog.at_level(logging.WARNING, logger=LOGGER):
        assert remove_row_click_guard(code) == code
    assert [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING] == [
        "Row click guard remover: left the file unchanged — it raised"]
