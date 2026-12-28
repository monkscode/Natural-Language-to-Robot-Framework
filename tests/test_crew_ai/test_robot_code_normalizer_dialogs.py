"""Tests for rewrite_dialog_lines in src.backend.crew_ai.robot_code_normalizer.

Browser 19.14.2 never takes a `Handle Future Dialogs` listener away: with two of them the next dialog ends the Playwright
process, and every later test of the suite fails with it (run on a local page, 28 Dec 2026).
"""

import logging

import pytest

from src.backend.core.pass_quality import check_pass_quality
from src.backend.crew_ai.robot_code_normalizer import rewrite_dialog_lines

_HEAD = "*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${a}    id=a\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n"
_ACCEPT = "    Handle Future Dialogs    action=accept\n"
_DISMISS = "    Handle Future Dialogs    action=dismiss\n"
_CLICK = "    Click    ${a}\n"
_READ = "    ${x}=    Get Text    id=out\n    Should Contain    ${x}    Ok\n"


def _changed(body: str, head: str = _HEAD) -> str:
    after = rewrite_dialog_lines(head + body)
    assert after.startswith(head)
    assert rewrite_dialog_lines(after) == after
    for query in (None, "Click delete, accept it and check that it says Ok"):
        assert check_pass_quality(after, query) == check_pass_quality(head + body, query)
    return after[len(head):]


def _promised(answer: str, indent: str = "    ") -> str:
    return (f"{indent}${{nlrf_dialog}}=    Promise To    Wait For Alert    {answer}\n{indent}Click    ${{a}}\n"
            f"{indent}Wait For    ${{nlrf_dialog}}\n")


@pytest.mark.parametrize("again", [
    _ACCEPT, "    Handle Future Dialogs    accept\n", "    Browser.Handle Future Dialogs    action=ACCEPT\n",
    "    Handle Future Dialogs    action=accept    # the second box\n"])
def test_a_line_that_repeats_the_answer_is_dropped(again):
    body = _ACCEPT + _CLICK + _READ + "    Go To    https://example.com/2\n    Reload\n"
    assert _changed(body + again + _CLICK + _READ) == body + _CLICK + _READ


def test_a_repeat_in_a_loop_is_dropped():
    loop = "    FOR    ${{i}}    IN RANGE    3\n{}        Click    ${{a}}\n    END\n"
    assert _changed(_ACCEPT + loop.format("    " + _ACCEPT)) == _ACCEPT + loop.format("")


def test_different_answers_become_one_promise_each():
    prompt = "    Handle Future Dialogs    accept    prompt_input=Ann Lee\n"
    assert _changed(_ACCEPT + _CLICK + _READ + _DISMISS + _CLICK + _READ + prompt + _CLICK) == (
        _promised("action=accept") + _READ + _promised("action=dismiss") + _READ + _promised("accept    prompt_input=Ann Lee"))


_ALERT = "    Wait For Alert    action=dismiss\n"


def test_a_click_with_an_answer_of_its_own_gets_it_and_the_line_holds_for_the_later_ones():
    """As written, the page got OK, and the wait stood there until it failed (Browser 19.14.2, a local page)."""
    own = _promised("action=dismiss")
    assert _changed(_ACCEPT + _CLICK + _ALERT + _READ + _CLICK) == own + _ACCEPT + _READ + _CLICK
    assert _changed(_ACCEPT + _READ + _CLICK + _ALERT + _READ + _CLICK + _ALERT) == _READ + own + _READ + own + _ACCEPT
    text = _ALERT.replace("    Wait", "    ${said}=    Wait", 1)
    assert _changed(_ACCEPT + _CLICK + text) == own.replace("    Wait For    $", "    ${said}=    Wait For    $") + _ACCEPT


def test_a_promise_the_writer_made_is_kept_and_stands_above_the_line():
    promise = "    ${p}=    Promise To    Wait For Alert    action=dismiss\n" + _CLICK + "    Wait For    ${p}\n"
    assert _changed(_ACCEPT + promise + _READ + _CLICK) == promise + _ACCEPT + _READ + _CLICK


def test_an_own_answer_with_crlf_on_the_last_line():
    crlf = (_HEAD + _ACCEPT + _CLICK + _ALERT).replace("\n", "\r\n")
    assert rewrite_dialog_lines(crlf[:-2]) == (_HEAD + _promised("action=dismiss") + _ACCEPT).replace("\n", "\r\n")[:-2]


@pytest.mark.parametrize("body", [
    _ACCEPT + _CLICK + _READ + _CLICK,  # one line holds for every later dialog
    _ACCEPT + "    FOR    ${i}    IN RANGE    3\n        Click    ${a}\n    END\n",
    "    FOR    ${i}    IN RANGE    3\n    " + _ACCEPT + "    " + _CLICK + "    END\n",  # not every turn may ask
    _CLICK + _READ,
    "    ${d}=    Promise To    Wait For Alert    action=accept\n" + _CLICK + "    Wait For    ${d}\n"])
def test_a_test_with_one_answer_stays(body, caplog):
    caplog.set_level(logging.INFO)
    assert _changed(body) == body
    assert "dialog-lines" not in caplog.text


@pytest.mark.parametrize("body", [
    _ACCEPT + _CLICK + "    New Page    https://example.com/2\n" + _ACCEPT + _CLICK,  # another page: it needs its own
    _ACCEPT + _CLICK + "    Switch Page    NEW\n" + _ACCEPT + _CLICK,
    _ACCEPT + _CLICK + "    Open The Shop\n" + _ACCEPT + _CLICK,
    _ACCEPT + _CLICK + _CLICK + _DISMISS + _CLICK,  # the second click had "accept"
    _ACCEPT + _CLICK + _DISMISS + "    Press Keys    ${a}    Enter\n",
    _ACCEPT + _CLICK + _DISMISS + _READ + _CLICK,
    _ACCEPT + _CLICK + _DISMISS + "    ...    prompt_input=\n" + _CLICK,
    _ACCEPT + _CLICK + "    IF    1 > 0\n    " + _DISMISS + "    END\n" + _CLICK,
    _ACCEPT + "    ${x: str}=    Get Text    id=out\n" + _ACCEPT + _CLICK,  # a line the reader cannot read
    _ACCEPT + "    Click    id=b\n" + _CLICK + _ALERT,  # the click before it may need "accept"
    _ACCEPT + _CLICK + _READ + _ALERT,
    _ACCEPT + _CLICK + _ALERT + _CLICK + _CLICK + _ALERT,
    _ACCEPT + "    FOR    ${i}    IN RANGE    3\n    " + _CLICK + "    " + _ALERT + "    END\n",
])
def test_what_it_cannot_say_in_another_way_stays_and_is_logged(body, caplog):
    caplog.set_level(logging.INFO)
    assert _changed(body) == body
    assert "dialog-lines-left" in caplog.text


@pytest.mark.parametrize("more", [
    "\n*** Keywords ***\nWait For Alert\n    [Arguments]    ${a}\n    Log    ${a}\n",
    "\n*** Keywords ***\nTry It\n    Run Keyword And Ignore Error    Click    id=b\n"])
def test_files_with_their_own_keywords_stay(more):
    body = _ACCEPT + _CLICK + _DISMISS + _CLICK + more
    assert _changed(body) == body


def test_each_test_has_a_page_of_its_own_and_line_ends_stay():
    body = _ACCEPT + _CLICK + "Second\n    New Page    https://example.com\n" + _ACCEPT + _CLICK
    assert _changed(body) == body
    crlf = (_HEAD + _ACCEPT + _CLICK + _DISMISS + _CLICK).replace("\n", "\r\n")
    assert rewrite_dialog_lines(crlf[:-2]) == (_HEAD + _promised("action=accept") + _promised("action=dismiss")).replace("\n", "\r\n")[:-2]
