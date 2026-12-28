"""Tests for check_unread_texts (robot_code_normalizer) and checked_without_words (element_identification).

"Check the success message" names no words: the test read the text into a variable nobody looked at and was green with an
empty message (demo runs l02 and v02, 28 Dec 2026).
"""

import pytest

from src.backend.core.pass_quality import check_pass_quality
from src.backend.crew_ai.element_identification import checked_without_words
from src.backend.crew_ai.robot_code_normalizer import (
    check_unread_texts,
    insert_change_waits,
    remove_change_waits,
    remove_row_click_guard,
)

_HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${box}    id=flash\n${go}    id=go\n\n"
         "*** Test Cases ***\nT\n    New Page    https://example.com\n    Click    ${go}\n")
_READ = "    ${message}=    Get Text    ${box}\n"
_WAIT = "    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    ${box}    !=    ${EMPTY}\n"
_CHECK = "    Should Not Be Empty    ${message}    msg=The element shows no text, so there was nothing to check\n"
_AFTER = "    Click    id=logout\n"


def _step(said, **more):
    return {"step_description": said, "keyword": "Get Text", "value": None, "found": True, "locator": "id=flash", **more}


def test_the_text_must_not_be_empty_and_is_waited_for():
    code = _HEAD + _READ + _AFTER
    after = check_unread_texts(code, ["css=#flash"])
    assert after == _HEAD + _WAIT + _READ + _CHECK + _AFTER
    assert check_unread_texts(after, ["id=flash"]) == after
    # learning and the repair LLM get it without the wait, and the next round of the chain puts that back
    shown = remove_row_click_guard(after)
    assert shown == _HEAD + _READ + _CHECK + _AFTER
    assert check_unread_texts(shown, ["id=flash"]) == after


def test_the_pass_checker_does_not_take_our_line_for_a_check():
    """The text may be a whole section, which is never empty: the suggestion and the learning rule stay as they were."""
    query = "Open https://example.com, press go and check the success message"
    before = _HEAD + _READ + _AFTER
    assert [f.shape for f in check_pass_quality(before, query) if f.hollow] == ["VERIFY_WITHOUT_ASSERTION"]
    after = check_unread_texts(before, ["id=flash"])
    assert after != before and check_pass_quality(after, query) == check_pass_quality(before, query)


def test_the_change_wait_still_finds_its_place():
    after = check_unread_texts(_HEAD + _READ, ["id=flash"])
    both = insert_change_waits(after, [{"read_locator": "id=flash", "action_locator": "id=go"}])
    assert "${box_before}" in both and remove_change_waits(both) == after
    assert check_unread_texts(both, ["id=flash"]) == both


@pytest.mark.parametrize("body", [
    _READ + "    Should Contain    ${message}    Saved\n", _READ + "    Log    ${message}\n",
    _READ + "    Should Be True    len($message) > 3\n", _READ + "    ${low}=    Convert To Lower Case    ${ Message }\n",
    _READ + "    ${message}=    Get Text    id=other\n",
    "    ${message}=    Get Text    ${box}    ==    Saved\n", "    Get Text    ${box}\n",
    "    ${message}=    Get Text    id=other\n", "    ${message}=    Get Text    ${box}\n    ...    ==    Saved\n",
    "    IF    1 > 0\n    " + _READ + "    END\n",
    "    FOR    ${i}    IN RANGE    2\n    " + _READ + "    END\n",
    "    [Timeout]    1 minute\n" + _READ,
    _READ + "\n*** Keywords ***\nShould Not Be Empty\n    [Arguments]    ${x}\n    Log    ${x}\n",
])
def test_left_alone(body):
    assert check_unread_texts(_HEAD + body, ["id=flash"]) == _HEAD + body


def test_nothing_without_such_a_step():
    assert check_unread_texts(_HEAD + _READ) == _HEAD + _READ
    assert check_unread_texts("", ["id=flash"]) == ""


def test_the_last_line_of_a_file_and_windows_line_ends():
    crlf = (_HEAD + _READ).replace("\n", "\r\n")[:-2]
    assert check_unread_texts(crlf, ["id=flash"]) == (_HEAD + _WAIT + _READ + _CHECK).replace("\n", "\r\n")[:-2]


def test_a_timeout_in_any_test_of_the_file_leaves_it_alone():
    code = _HEAD + _READ + _AFTER + "Second\n    [Timeout]    500ms\n    New Page    https://example.com\n" + _READ
    assert check_unread_texts(code, ["id=flash"]) == code
    assert check_unread_texts(code.replace("    [Timeout]    500ms\n", ""), ["id=flash"]).count(_WAIT) == 2


@pytest.mark.parametrize("said", ["Check the success message", "Verify the thank you message after sending the form",
                                  "Get the message and make sure it is shown"])
def test_a_check_that_names_no_words(said):
    assert checked_without_words([_step(said)]) == ("id=flash",)


@pytest.mark.parametrize("step", [
    _step("Get the text from the first row"), _step("Note the title of each book"), _step("Get the check-in date"), _step(None),
    _step("Check the success message", value="Saved"), _step("Check the success message", found=False, locator=None),
    _step("Check the message", keyword="Wait For Elements State"), _step("Check the message of each row", loop_type="FOR"),
    _step("Check the message", condition_type="IF", condition_value="${n} > 1"),
    # the text may have to be empty
    _step("Check that the search field is empty"), _step("Verify the error message is gone"),
    _step("Check that no error is shown"), _step("Check that the message isn't there"),
    _step("Verify the field was cleared"), _step("Check whether an error message is shown"),
])
def test_any_other_step_is_no_such_check(step):
    assert checked_without_words([step]) == ()
