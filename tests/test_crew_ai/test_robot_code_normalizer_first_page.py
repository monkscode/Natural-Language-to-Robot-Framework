"""Tests for rewrite_opening in src.backend.crew_ai.robot_code_normalizer.

`New Context` opens no page, so a `Go To` right after it always fails with "No page open." (two stage-1 runs of the
2026-12 model test). The rewrite makes that one `Go To` the `New Page` it has to be, and writes every other first page
step without a page (`Open Browser`, a `Go To` or `New Page` without a context) as New Browser headless, New Context
1920x1080, New Page.

Every "left alone" case differs from the rewritten base file in the lines it shows.
"""

import pytest

from src.backend.crew_ai.robot_code_normalizer import rewrite_opening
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
    fixed = rewrite_opening(_file(_CONTEXT + between + go_to))
    assert fixed == _file(_CONTEXT + between + new_page)
    assert rewrite_opening(fixed) == fixed


@pytest.mark.parametrize("body", [
    _CONTEXT + "    New Page    ${url}\n    Go To    ${url}/cart\n",  # a page is open
    _CONTEXT + "    ${page: dict}=    New Page    ${url}\n    Go To    ${url}/cart\n",  # a line the reader drops
    _CONTEXT + "    Open The Shop\n    Go To    ${url}\n",  # a keyword that may open a page
    _CONTEXT + "    Go To    ${url}    timeout=60s\n",  # New Page has no timeout
    _CONTEXT + "    Go To    ${url}\n    ...    timeout=60s\n",
    _CONTEXT + "    ${status}=    Go To    ${url}\n",  # Go To returns the status, New Page the page ids
    _CONTEXT + "    Other.Go To    ${url}\n",
    "    [Template]    Open\n" + _CONTEXT + "    Go To    ${url}\n",
])
def test_other_shapes_are_left_alone(body):
    assert rewrite_opening(_file(body)) == _file(body)


@pytest.mark.parametrize("extra", [
    "\n*** Keywords ***\nGo To\n    [Arguments]    ${u}\n    New Page    ${u}\n",
    "\n*** Keywords ***\nNew Context\n    [Arguments]    ${viewport}\n    New Page\n",
])
def test_a_file_with_its_own_keyword_of_that_name_is_left_alone(extra):
    code = _file(_CONTEXT + "    Go To    ${url}\n", extra)
    assert rewrite_opening(code) == code


@pytest.mark.parametrize("code", ["", "Go To New Context"])
def test_no_suite(code):
    assert rewrite_opening(code) == code


def test_the_chain_of_generation_and_repair_applies_it():
    class Output:
        raw = _file(_CONTEXT + "    Go To    ${url}\n")

    code = extract_and_normalize_robot_code(Output())
    assert "    New Page    ${url}\n" in code and "Go To" not in code


# ── every other opening without a page ───────────────────────────────────────────────────────────────────────────

_BROWSER = "    New Browser    chromium    headless=True\n"
_PAGE = "    New Page    ${url}\n"
_FULL = _BROWSER + _CONTEXT + _PAGE


def _test(body: str, settings: str = "", variables: str = "", extra: str = "") -> str:
    return (f"*** Settings ***\nLibrary    Browser\n{settings}\n*** Variables ***\n${{url}}    https://example.com\n"
            f"{variables}\n*** Test Cases ***\nBuy\n{body}{_CLICK}{extra}")


@pytest.mark.parametrize("body, wanted", [
    ("    Go To    ${url}\n", _FULL),
    (_BROWSER + "    Go To    ${url}\n", _FULL),
    (_BROWSER + _PAGE, _FULL),  # runs, but at the library's own size
    (_PAGE, _FULL),
    (_BROWSER + _CONTEXT + "    Set Browser Timeout    30s\n    Go To    ${url}\n",
     _BROWSER + _CONTEXT + "    Set Browser Timeout    30s\n" + _PAGE),
    (_BROWSER + _CONTEXT + "    Go To    ${url}    wait_until=networkidle\n",
     _BROWSER + _CONTEXT + "    New Page    ${url}    wait_until=networkidle\n"),
    ("    ${day}=    Get Current Date\n    Go To    ${url}\n", "    ${day}=    Get Current Date\n" + _FULL),
    ("    [Documentation]    Buys\n    ...    one thing\n    [Tags]    shop\n    Go To    ${url}    # the shop\n",
     "    [Documentation]    Buys\n    ...    one thing\n    [Tags]    shop\n" + _BROWSER + _CONTEXT
     + "    New Page    ${url}    # the shop\n"),
    # Open Browser is a visible window by default, and the runner has no display
    ("    Open Browser    ${url}    chromium\n", _FULL),
    ("    Open Browser    ${url}\n", _FULL),
    ("    Open Browser    url=${url}    browser=chrome    headless=False\n", _FULL),
    ("    Open Browser    ${url}    firefox\n", _FULL.replace("chromium", "firefox")),
    ("    Open Browser    ${url}    ${browser}\n", _FULL.replace("chromium", "${browser}")),
    ("    Open Browser    ${url}    chromium    bypassCSP=True\n",
     _FULL.replace("1080}\n", "1080}    bypassCSP=True\n")),
    ("    Open Browser    chromium    headless=False\n    Go To    ${url}\n", _FULL),  # it names no page
    ("    Open Browser\n" + _CONTEXT + _PAGE, _FULL),
    ("    Open Browser    about:blank\n    Go To    ${url}\n",
     _BROWSER + _CONTEXT + "    New Page    about:blank\n    Go To    ${url}\n"),
    # the model's own options stay, the size is added
    ("    New Browser    firefox    slowMo=1s\n    New Context    locale=de-DE    # German\n" + _PAGE,
     "    New Browser    firefox    slowMo=1s\n    New Context    locale=de-DE    viewport={'width': 1920, 'height': 1080}"
     "    # German\n" + _PAGE),
    (_BROWSER + "    New Context\n" + _PAGE, _FULL),
    (_BROWSER + "    New Context    viewport=${None}\n" + _PAGE, _FULL),
    ("    New Browser    chrome    headless=False\n" + _CONTEXT + _PAGE, _FULL),
    ("    New Browser    chromium    ${False}\n" + _CONTEXT + _PAGE, _FULL.replace("headless=True", "True")),
    ("    New Browser    chromium    headless=${shown}\n" + _CONTEXT + _PAGE, _FULL),
])
def test_a_first_page_step_without_a_page_gets_the_full_opening(body, wanted):
    variables = "${browser}    chromium\n${shown}    False\n"
    fixed = rewrite_opening(_test(body, variables=variables))
    assert fixed == _test(wanted, variables=variables)
    assert rewrite_opening(fixed) == fixed


@pytest.mark.parametrize("body", [
    _FULL + "    Go To    ${url}/cart\n",  # a later Go To stays
    _FULL + _PAGE,  # two pages
    _BROWSER + _PAGE + _PAGE,
    _BROWSER + _PAGE + _CONTEXT + _PAGE,  # two contexts
    "    Go To    ${url}\n" + _PAGE,
    _BROWSER + "    New Context    viewport={'width': 375, 'height': 812}\n" + _PAGE,  # a size the user asked for
    _BROWSER + "    New Context    viewport=${phone}\n" + _PAGE,
    _BROWSER + _PAGE + "    Set Viewport Size    375    812\n",
    _BROWSER + "    &{device}=    Get Device    iPhone X\n    New Context    &{device}\n" + _PAGE,
    _BROWSER + "    New Context    isMobile=True\n" + _PAGE,
    _BROWSER + "    New Context\n    ...    locale=de-DE\n" + _PAGE,  # a continued line
    "    Go To    ${url}\n...    wait_until=load\n",
    "    Open Browser    ${url}\n    ...    chromium\n",
    "    Open Browser    ${url}    chrome    options=add_argument(\"--lang=de\")\n",  # not a Browser argument
    "    Open Browser    ${url}    chrome    main\n",  # SeleniumLibrary's alias
    "    ${id}=    Open Browser    ${url}\n",
    "    Sign In And Open    ${url}\n    Go To    ${url}/cart\n",  # a user keyword may open a page
    "    New Persistent Context    url=${url}\n    Go To    ${url}/cart\n",
    "    [Setup]    Open Shop\n    Go To    ${url}/cart\n",
    "    [Setup]    New Page    ${url}\n    Go To    ${url}/cart\n",
    "    [Template]    Go To\n    ${url}\n",
    "    IF    ${x}\n        Open Shop\n    END\n    Go To    ${url}\n",
    "    ${page: dict}=    New Page    ${url}\n    Go To    ${url}/cart\n",  # a line the reader drops
])
def test_an_opening_that_works_or_is_not_clear_stays(body):
    assert rewrite_opening(_test(body)) == _test(body)


@pytest.mark.parametrize("settings", [
    "Suite Setup    Open Shop\n", "Test Setup    Open Shop\n", "Suite Setup    New Page    ${url}\n",
    "Test Setup    Run Keywords    New Browser    AND    New Page    ${url}\n",
    "Suite Setup\n...    Open Shop\n",
])
def test_a_page_opened_in_a_setup_counts_as_a_page(settings):
    code = _test("    Go To    ${url}/cart\n", settings)
    assert rewrite_opening(code) == code


def test_the_test_s_own_setup_replaces_the_shared_one():
    body = "    [Setup]    NONE\n    Go To    ${url}\n"
    assert rewrite_opening(_test(body, "Test Setup    Open Shop\n")) == _test(
        "    [Setup]    NONE\n" + _FULL, "Test Setup    Open Shop\n")


def test_a_browser_or_context_from_a_setup_is_used():
    settings = "Suite Setup    New Browser    chromium    headless=True\n"
    assert rewrite_opening(_test(_PAGE, settings)) == _test(_CONTEXT + _PAGE, settings)
    settings = "Suite Setup    New Context    viewport={'width': 1920, 'height': 1080}\n"
    assert rewrite_opening(_test("    Go To    ${url}\n", settings)) == _test(_PAGE, settings)


def test_a_library_that_keeps_pages_open_between_tests_leaves_the_go_to_alone():
    code = _test(_FULL, extra="Second\n    Go To    ${url}/cart\n").replace(
        "Library    Browser\n", "Library    Browser    auto_closing_level=SUITE\n")
    assert rewrite_opening(code) == code


def test_the_second_test_gets_its_own_page():
    code = _test(_FULL, extra="Second\n    Go To    ${url}/cart\n")
    assert rewrite_opening(code) == _test(
        _FULL, extra="Second\n" + _FULL.replace("${url}", "${url}/cart"))


def test_a_go_to_right_after_each_of_two_contexts_still_opens_a_page():
    two = _BROWSER + _CONTEXT + "    Go To    ${url}\n" + _CONTEXT + "    Go To    ${url}/b\n"
    assert rewrite_opening(_test(two)) == _test(two.replace("Go To", "New Page"))


def test_a_file_with_its_own_open_browser_is_left_alone():
    code = _test("    Open Browser    ${url}\n", extra="\n*** Keywords ***\nOpen Browser\n    [Arguments]    ${u}\n"
                                                      "    New Page    ${u}\n")
    assert rewrite_opening(code) == code


def test_crlf_lines_keep_their_ends():
    code = _test("    Open Browser    ${url}    chromium\n").replace("\n", "\r\n")
    assert rewrite_opening(code) == _test(_FULL).replace("\n", "\r\n")
