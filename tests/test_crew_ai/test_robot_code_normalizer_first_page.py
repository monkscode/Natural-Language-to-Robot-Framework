"""Tests for rewrite_first_go_to in src.backend.crew_ai.robot_code_normalizer.

`New Context` opens no page, so a `Go To` right after it always fails with "No page open." (two stage-1 runs of the
2026-12 model test). The rewrite makes that one `Go To` the `New Page` it has to be.

Every "left alone" case differs from the rewritten base file in the lines it shows.
"""

import pytest

from src.backend.crew_ai.robot_code_normalizer import rewrite_first_go_to
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_CONTEXT = "    New Context    viewport={'width': 1920, 'height': 1080}\n"
_CLICK = "    Click    id=buy\n"


def _file(body: str, extra: str = "") -> str:
    return ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${url}    https://example.com\n\n"
            "*** Test Cases ***\nBuy\n    New Browser    chromium    headless=True\n" + body + _CLICK + extra)


@pytest.mark.parametrize("between, go_to, new_page", [
    ("", "    Go To    ${url}\n", "    New Page    ${url}\n"),
    ("\n    # open the shop\n", "    Go To    https://example.com    # shop\n", "    New Page    https://example.com    # shop\n"),
    ("", "    Browser.go_to  url=${url}\r\n", "    Browser.New Page  url=${url}\r\n"),
])
def test_go_to_right_after_new_context_becomes_new_page(between, go_to, new_page):
    fixed = rewrite_first_go_to(_file(_CONTEXT + between + go_to))
    assert fixed == _file(_CONTEXT + between + new_page)
    assert rewrite_first_go_to(fixed) == fixed


@pytest.mark.parametrize("body", [
    _CONTEXT + "    New Page    ${url}\n    Go To    ${url}/cart\n",  # a page is open
    _CONTEXT + "    ${page: dict}=    New Page    ${url}\n    Go To    ${url}/cart\n",  # a line the reader drops
    _CONTEXT + "    Log    start\n    Go To    ${url}\n",  # any step between: not this shape
    _CONTEXT + "    Go To    ${url}    timeout=60s\n",  # New Page has no timeout
    _CONTEXT + "    Go To    ${url}\n    ...    timeout=60s\n",
    _CONTEXT + "    ${status}=    Go To    ${url}\n",  # Go To returns the status, New Page the page ids
    _CONTEXT + "    Other.Go To    ${url}\n",
    "    [Template]    Open\n" + _CONTEXT + "    Go To    ${url}\n",
])
def test_other_shapes_are_left_alone(body):
    assert rewrite_first_go_to(_file(body)) == _file(body)


@pytest.mark.parametrize("extra", [
    "\n*** Keywords ***\nGo To\n    [Arguments]    ${u}\n    New Page    ${u}\n",
    "\n*** Keywords ***\nNew Context\n    [Arguments]    ${viewport}\n    New Page\n",
])
def test_a_file_with_its_own_keyword_of_that_name_is_left_alone(extra):
    code = _file(_CONTEXT + "    Go To    ${url}\n", extra)
    assert rewrite_first_go_to(code) == code


@pytest.mark.parametrize("code", ["", "Go To New Context"])
def test_no_suite(code):
    assert rewrite_first_go_to(code) == code


def test_the_chain_of_generation_and_repair_applies_it():
    class Output:
        raw = _file(_CONTEXT + "    Go To    ${url}\n")

    code = extract_and_normalize_robot_code(Output())
    assert "    New Page    ${url}\n" in code and "Go To" not in code
