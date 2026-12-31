"""Tests for wait_for_sent_requests (robot_code_normalizer).

`Click    ${add_to_cart}`, `Click    ${cart}` opened the cart 0.2 s after the first click, before the shop had stored the
product: the cart was empty and the right test red in every second run (30 Dec 2026). The rewrite puts one never-failing
line above both clicks: it waits until what the page is still sending has been answered.
"""

from types import SimpleNamespace

import pytest

from src.backend.core.pass_quality import REQUEST_WAIT, REQUEST_WAIT_SCRIPT, check_pass_quality, is_value_wait
from src.backend.crew_ai.robot_code_normalizer import insert_change_waits, remove_row_click_guard, wait_for_sent_requests
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${add}    id=add\n${cart}    id=cart\n"
         "${price}    id=price\n\n*** Test Cases ***\nT\n    New Page    https://example.com\n")
_LINE = "    " + "    ".join(REQUEST_WAIT)
_ADD, _CART, _PRICE = "    Click    ${add}", "    Click    ${cart}", "    Get Text    ${price}    ==    3"


def _body(*lines: str) -> list[str]:
    before = _HEAD + "\n".join(lines) + "\n"
    after = wait_for_sent_requests(before)
    assert wait_for_sent_requests(after) == after
    assert remove_row_click_guard(after) == before
    assert check_pass_quality(after, "add it") == check_pass_quality(before, "add it")
    assert after.count(REQUEST_WAIT_SCRIPT) == (after != before)
    return after.removesuffix(REQUEST_WAIT_SCRIPT)[len(_HEAD):].rstrip("\n").split("\n")


def test_a_click_right_after_a_click_waits_for_what_the_first_one_sent():
    assert _body(_ADD, _CART, _PRICE) == [_LINE, _ADD, _LINE, _CART, _PRICE]


def test_three_clicks_get_one_line_each():
    assert _body(_ADD, _ADD, _CART) == [_LINE, _ADD, _LINE, _ADD, _LINE, _CART]


@pytest.mark.parametrize("leaves", ["Click    ${cart}", "Go To    https://example.com/cart", "Reload", "Go Back", "Browser.Click    ${cart}"])
def test_every_step_that_can_leave_the_page_waits(leaves):
    assert _body(_ADD, f"    {leaves}") == [_LINE, _ADD, _LINE, f"    {leaves}"]


def test_reads_and_checks_between_the_clicks_change_nothing():
    between = [_PRICE, "    ${t}=    Get Text    ${price}", "    Should Contain    ${t}    3", "    Wait For Elements State    ${price}    visible"]
    assert _body(_ADD, *between, _CART) == [_LINE, _ADD, *between, _LINE, _CART]


def test_another_line_of_ours_between_the_clicks_changes_nothing():
    wait = "    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Element Count    ${price}    ==    3"
    code = _HEAD + "\n".join([_ADD, wait, "    Get Element Count    ${price}    ==    3", _CART])
    assert wait_for_sent_requests(code).count(_LINE) == 2


def test_the_two_clicks_may_stand_in_a_loop_or_a_branch():
    loop = ["    FOR    ${i}    IN RANGE    2", f"    {_ADD}", f"    {_CART}", "    END"]
    assert _body(*loop) == [loop[0], f"    {_LINE}", loop[1], f"    {_LINE}", loop[2], loop[3]]


@pytest.mark.parametrize("lines", [
    [_ADD, _PRICE],                                                              # nothing leaves the page
    [_CART],
    ["    Fill Text    ${add}    x", _CART],                                     # typing stores nothing
    [_ADD, "    Fill Text    ${price}    2", _CART],                             # another action stands between
    [_ADD, "    ${tab}=    Switch Page    NEW", _CART],                          # another page
    [_ADD, "    Sleep    2s", _CART],                                            # the test waits by itself
    [_ADD, "    IF    $x", f"    {_CART}", "    END"],                           # not the same block
    ["    FOR    ${i}    IN RANGE    2", f"    {_ADD}", "    END", _CART],
    ["    Click    ${add}", "    ...    right", _CART],                          # a continued line
    [_ADD, "    Click", "    ...    ${cart}"],
    ["    [Template]    Click", _ADD, _CART],
])
def test_left_alone(lines):
    assert _body(*lines) == lines


@pytest.mark.parametrize("change", [
    lambda c: c.replace("Library    Browser    timeout=30s", "Library    Browser    timeout=30s\nTest Timeout    10s"),
    lambda c: c + "\n*** Keywords ***\nClick\n    [Arguments]    ${x}\n    Log    ${x}\n",
    lambda c: c + "\n*** Keywords ***\nWait For Function\n    [Arguments]    ${x}\n    Log    ${x}\n",
    lambda c: "Language: de\n" + c,
])
def test_whole_files_left_alone(change):
    code = change(_HEAD + _ADD + "\n" + _CART + "\n")
    assert wait_for_sent_requests(code) == code


def test_windows_line_ends():
    code = (_HEAD + _ADD + "\n" + _CART).replace("\n", "\r\n")
    after = wait_for_sent_requests(code)
    assert after == (_HEAD + "\n".join([_LINE, _ADD, _LINE, _CART]) + REQUEST_WAIT_SCRIPT).replace("\n", "\r\n")
    assert remove_row_click_guard(after) == code


def test_the_whole_chain_writes_the_script_once_and_it_comes_out_again():
    def chain(code):
        return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)))
    after = chain(_HEAD + _ADD + "\n" + _CART + "\n")
    assert after.endswith(REQUEST_WAIT_SCRIPT) and chain(after) == after
    assert "ALL_REQUESTS_ANSWERED" not in remove_row_click_guard(after)


def test_the_change_wait_is_still_placed():
    code = wait_for_sent_requests(_HEAD + "\n".join([_ADD, _CART, "    ${t}=    Get Text    ${price}", "    Should Contain    ${t}    3"]) + "\n")
    after = insert_change_waits(code, [{"read_locator": "id=price", "action_locator": "id=add"}])
    assert "${price_before}=    Run Keyword And Ignore Error    Get Text    ${price}" in after
    assert after.count("!=    ${price_before}[1]") == 1


def test_the_line_is_one_robot_reads_as_written():
    assert is_value_wait(REQUEST_WAIT) and not is_value_wait((*REQUEST_WAIT[:3], "timeout=9s"))
    script = " ".join(line.removeprefix("${ALL_REQUESTS_ANSWERED}    ").removeprefix("...    ") for line in REQUEST_WAIT_SCRIPT.strip().split("\n")[2:])
    assert not any(bad in script for bad in ("  ", "\t", "\\", "#", "${", "@{", "&{", "%{", "$"))
    assert script.count("{") == script.count("}") and script.count("(") == script.count(")")
    assert wait_for_sent_requests("") == ""
