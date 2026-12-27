"""Tests for src.backend.crew_ai.robot_code_normalizer.

Covers the false-positive regressions the allowlist was designed to fix, plus
the legitimate rewrite cases it must keep working.
"""

import pytest

from src.backend.crew_ai.robot_code_normalizer import (
    ensure_browser_timeout,
    normalize_robot_code,
    rewrite_visibility_checks_to_wait,
    strip_redundant_css_prefix,
)


@pytest.mark.parametrize(
    "label, source, expected",
    [
        # --- False positives that the old global-rewrite version corrupted ---
        (
            "Fill Text: #release is the typed text, not a locator and not a comment (Robot would drop it)",
            "    Fill Text    ${message_locator}    #release",
            "    Fill Text    ${message_locator}    \\#release",
        ),
        (
            "[Tags] takes literal tag values",
            "    [Tags]    #smoke",
            "    [Tags]    #smoke",
        ),
        (
            "Should Be Equal: .NET is an assertion value",
            "    Should Be Equal    ${value}    .NET",
            "    Should Be Equal    ${value}    .NET",
        ),
        (
            "Log with a hashtag literal — unknown-to-allowlist keyword stays untouched",
            "    Log    #hashtag",
            "    Log    #hashtag",
        ),
        (
            "Custom user-defined keyword — conservative skip",
            "    My Custom Keyword    #foo",
            "    My Custom Keyword    #foo",
        ),
        # --- Legitimate rewrites (Browser Library) ---
        (
            "Click with bare id",
            "    Click    #searchBox",
            "    Click    css=#searchBox",
        ),
        (
            "Click with bare class",
            "    Click    .btn-primary",
            "    Click    css=.btn-primary",
        ),
        (
            "Fill Text rewrites position 0 only",
            "    Fill Text    #email    user@example.com",
            "    Fill Text    css=#email    user@example.com",
        ),
        (
            "Drag And Drop rewrites both locator args",
            "    Drag And Drop    #src    #dst",
            "    Drag And Drop    css=#src    css=#dst",
        ),
        (
            "Assignment prefix + known keyword",
            "    ${x}=    Click    #foo",
            "    ${x}=    Click    css=#foo",
        ),
        # --- Legitimate rewrites (SeleniumLibrary) ---
        (
            "Click Element rewrites bare id",
            "    Click Element    #submit",
            "    Click Element    css=#submit",
        ),
        (
            "Input Text locator + literal text",
            "    Input Text    #q    search term",
            "    Input Text    css=#q    search term",
        ),
        (
            "Element Should Be Visible with bare class",
            "    Element Should Be Visible    .result-row",
            "    Element Should Be Visible    css=.result-row",
        ),
        # --- Variable declarations ---
        (
            "*** Variables *** bare id value, used as a locator",
            "${SEARCH}    #searchBox\n    Fill Text    ${search}    milk",
            "${SEARCH}    css=#searchBox\n    Fill Text    ${search}    milk",
        ),
        (
            "*** Variables *** bare class value, used as a locator",
            "${BTN}    .btn-submit\n    Click    ${BTN}",
            "${BTN}    css=.btn-submit\n    Click    ${BTN}",
        ),
        (
            "${x}= Set Variable stores a bare locator value",
            "    ${x}=    Set Variable    #foo\n    Click    ${x} >> css=a",
            "    ${x}=    Set Variable    css=#foo\n    Click    ${x} >> css=a",
        ),
        # --- Canonicalization ---
        (
            "Case-insensitive keyword lookup",
            "    click    #foo",
            "    click    css=#foo",
        ),
        (
            "Underscore-separated keyword name",
            "    fill_text    #x    y",
            "    fill_text    css=#x    y",
        ),
        # --- No-op edges ---
        (
            "Already-prefixed locator — no double-prefix",
            "    Click    css=#searchBox",
            "    Click    css=#searchBox",
        ),
        (
            "XPath locator — untouched",
            "    Click    //button[@id='x']",
            "    Click    //button[@id='x']",
        ),
        (
            "Full-line comment preserved verbatim",
            "# This is a comment about #searchBox",
            "# This is a comment about #searchBox",
        ),
        (
            "Line continuation marker preserved",
            "    ...    #continuation-text",
            "    ...    #continuation-text",
        ),
        (
            "Section header untouched",
            "*** Test Cases ***",
            "*** Test Cases ***",
        ),
        (
            "Empty string",
            "",
            "",
        ),
        (
            "Tab-separated cells",
            "\tClick\t#foo",
            "\tClick\tcss=#foo",
        ),
        # --- Multi-line integrity ---
        (
            "Multi-line input preserves non-locator lines",
            "*** Test Cases ***\nMy Test\n    Click    #x\n    Log    done",
            "*** Test Cases ***\nMy Test\n    Click    css=#x\n    Log    done",
        ),
    ],
)
def test_normalize_robot_code(label, source, expected):
    assert normalize_robot_code(source) == expected, label


@pytest.mark.parametrize("source, expected", [
    # the name says it is a locator
    ("${order_locator}    #order", "${order_locator}    css=#order"),
    ("${ROW SELECTOR}    .row    # the row", "${ROW SELECTOR}    css=.row    # the row"),
    ("@{menu_locators}    #a    .b", "@{menu_locators}    css=#a    css=.b"),
    # a text, or not clear: `\#` is right as a text and as a locator
    ("${want}    #1234", "${want}    \\#1234"),
    ("${want}    #urgent    # the tag", "${want}    \\#urgent    # the tag"),
    ("${order_locator}    #1234", "${order_locator}    \\#1234"),  # no CSS id starts with a digit
    ("${x}    #a\n    Click    ${x}\n    Should Contain    ${text}    ${x}",
     "${x}    \\#a\n    Click    ${x}\n    Should Contain    ${text}    ${x}"),
    # a Log or a wrapped call does not make a locator a text: the secret link below reads `css=#pw`
    ("${pw}    #pw\n    Fill Text    ${pw}    a\n    Log    ${pw}\n    Run Keyword And Return Status    Click    ${pw}",
     "${pw}    css=#pw\n    Fill Text    ${pw}    a\n    Log    ${pw}\n    Run Keyword And Return Status    Click    ${pw}"),
    ("${x}    #a\n    Click    ${x}\n    Get Text    id=a    ==    ${x}",
     "${x}    \\#a\n    Click    ${x}\n    Get Text    id=a    ==    ${x}"),
    ("${x}    #a\n    Should Be True    $x in $text", "${x}    \\#a\n    Should Be True    $x in $text"),
    ("    ${want}=    Set Variable    #1234", "    ${want}=    Set Variable    \\#1234"),
    ("@{tags}    #a    #b", "@{tags}    \\#a    \\#b"),
    ("    ${on}=    Get Checkbox State    #agree", "    ${on}=    Get Checkbox State    \\#agree"),
    # a text that starts with a dot
    ("${job}    .NET developer\n    Fill Text    ${field}    ${job}", "${job}    .NET developer\n    Fill Text    ${field}    ${job}"),
    ("${BTN}    .btn-submit", "${BTN}    .btn-submit"),  # Browser reads a plain `.btn` as CSS too
    ("    ${on}=    Get Checkbox State    .agree", "    ${on}=    Get Checkbox State    .agree"),
    # comments stay comments
    ("${count}    5    #items", "${count}    5    #items"),
    ("${name}    # not set yet", "${name}    # not set yet"),
    ("    Click    ${b}    #the button", "    Click    ${b}    #the button"),
    ("    Fill Text    id=q    milk    #typed", "    Fill Text    id=q    milk    #typed"),
    ("    Should Contain    ${x}    a    #why", "    Should Contain    ${x}    a    #why"),
    ("    ${n}=    Set Variable    5    ## five", "    ${n}=    Set Variable    5    ## five"),
    ("    ${n}=    Set Variable    5    #five", "    ${n}=    Set Variable    5    #five"),
    ("    ${n}=    Evaluate    2+3    #-- the sum", "    ${n}=    Evaluate    2+3    #-- the sum"),
    ("    ${low}=    Convert To Lower Case    ${x}    #lower", "    ${low}=    Convert To Lower Case    ${x}    #lower"),
    # where any number of values may stand it can be one of them, and a lost one is a check that never runs
    ("@{wanted}    Total    #1234", "@{wanted}    Total    \\#1234"),
    ("@{menu_locators}    .a    #b", "@{menu_locators}    css=.a    css=#b"),
    ("    ${wanted}=    Create List    Total    #1234", "    ${wanted}=    Create List    Total    \\#1234"),
    ("    ${want}=    Catenate    Order    #1234", "    ${want}=    Catenate    Order    \\#1234"),
    ("    ${ok}=    Run Keyword And Return Status    Should Contain    ${x}    #tag",
     "    ${ok}=    Run Keyword And Return Status    Should Contain    ${x}    \\#tag"),
    ("    ${p}=    Split String    ${x}    #order", "    ${p}=    Split String    ${x}    \\#order"),
    ("    ${y}=    Remove String    ${x}    #beta", "    ${y}=    Remove String    ${x}    \\#beta"),
    ("    ${w}=    Set Variable If    $x    abc    #5678", "    ${w}=    Set Variable If    $x    abc    \\#5678"),
    ("    ${s}=    Wait Until Keyword Succeeds    3x    1s    Get Text    id=a    !=    #1234",
     "    ${s}=    Wait Until Keyword Succeeds    3x    1s    Get Text    id=a    !=    \\#1234"),
    ("    ${s}=    Strip String    ${x}    both    #x", "    ${s}=    Strip String    ${x}    both    \\#x"),
    ("    ${ok}=    Run Keyword And Return Status    Click    #go", "    ${ok}=    Run Keyword And Return Status    Click    \\#go"),
    ("    ${ok}=    Run Keyword And Return Status    Run Keyword If    $x    Should Be Equal    ${x}    #1    #why",
     "    ${ok}=    Run Keyword And Return Status    Run Keyword If    $x    Should Be Equal    ${x}    \\#1    #why"),
    ("    @{tags}=    Set Variable    a    #b", "    @{tags}=    Set Variable    a    \\#b"),
    ("    ${x}=    Run Keyword If    $y    Set Variable    #1    ELSE IF    $z    Set Variable    #2    ELSE    Set Variable    #3    #why",
     "    ${x}=    Run Keyword If    $y    Set Variable    \\#1    ELSE IF    $z    Set Variable    \\#2    ELSE    Set Variable    \\#3    #why"),
    ("    ${x}=    IF    $y    Set Variable    #1    ELSE    Set Variable    a    #why",
     "    ${x}=    IF    $y    Set Variable    \\#1    ELSE    Set Variable    a    #why"),
    # a keyword that another one runs and that takes no value there: Robot reads a comment
    *((line, line) for line in (
        "    ${ok}=    Run Keyword And Return Status    No Operation    #123",
        "    ${ok}=    Run Keyword And Return Status    #123",
        "    ${ok}=    Run Keyword And Return Status    Should Be True    ${x}    #why",
        "    ${ok}=    Run Keyword And Return Status    Should Contain    ${x}    a    #why",
        "    ${s}=    Wait Until Keyword Succeeds    3x    1s    Click    id=a    #again",
        )),
    # a text the keyword cannot do without
    ("    Should Contain    ${x}    #1234", "    Should Contain    ${x}    \\#1234"),
    ("    Should Be Equal    #1234    ${x}", "    Should Be Equal    \\#1234    ${x}"),
    ("    Input Text    #q    #1 best", "    Input Text    css=#q    \\#1 best"),
    ("    Get Text    #a    ==    #1234    # why", "    Get Text    css=#a    ==    \\#1234    # why"),
    ("    ${u}=    Get Url    *=    #results", "    ${u}=    Get Url    *=    \\#results"),
    ("    Get Title    contains    #1    #why", "    Get Title    contains    \\#1    #why"),
])
def test_a_value_that_starts_with_a_hash_or_a_dot(source, expected):
    assert normalize_robot_code(source) == expected
    assert normalize_robot_code(expected) == expected


def test_fast_path_returns_input_when_no_selector_chars():
    """Strings without `#` or `.` must short-circuit and return the same object."""
    src = "    Click    ${BTN}\n    Log    hello"
    assert normalize_robot_code(src) is src


def test_none_and_empty():
    assert normalize_robot_code("") == ""
    assert normalize_robot_code(None) is None


# ---------------------------------------------------------------------------
# ensure_browser_timeout — the Browser Library import defaults to 10s, which is
# the single largest failure cause in the bench corpus (33 nav timeouts, every
# one exactly 10000ms). Verified against the runner image's libdoc
# (Browser 19.14.2): the init signature starts `*_`, so `timeout` is
# keyword-only, and `New Page` has no timeout parameter — only the global reaches it.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label, source, expected",
    [
        (
            "Bare import gains the timeout",
            "*** Settings ***\nLibrary    Browser\n",
            "*** Settings ***\nLibrary    Browser    timeout=30s\n",
        ),
        (
            "Import that already declares a timeout is left alone",
            "*** Settings ***\nLibrary    Browser    timeout=10s\n",
            "*** Settings ***\nLibrary    Browser    timeout=10s\n",
        ),
        (
            "Import carrying other arguments is left alone (conservative)",
            "*** Settings ***\nLibrary    Browser    strict=False\n",
            "*** Settings ***\nLibrary    Browser    strict=False\n",
        ),
        (
            "Aliased import is left alone",
            "*** Settings ***\nLibrary    Browser    AS    B\n",
            "*** Settings ***\nLibrary    Browser    AS    B\n",
        ),
        (
            "SeleniumLibrary import untouched",
            "*** Settings ***\nLibrary    SeleniumLibrary\n",
            "*** Settings ***\nLibrary    SeleniumLibrary\n",
        ),
        (
            "Submodule import is a different library — untouched",
            "*** Settings ***\nLibrary    Browser.Playwright\n",
            "*** Settings ***\nLibrary    Browser.Playwright\n",
        ),
        (
            "No Settings block at all — nothing to inject into",
            "*** Test Cases ***\nMy Test\n    Log    hi",
            "*** Test Cases ***\nMy Test\n    Log    hi",
        ),
        (
            "CRLF line endings survive intact",
            "*** Settings ***\r\nLibrary    Browser\r\nLibrary    Collections\r\n",
            "*** Settings ***\r\nLibrary    Browser    timeout=30s\r\nLibrary    Collections\r\n",
        ),
        (
            "Tab-separated import",
            "*** Settings ***\nLibrary\tBrowser\n",
            "*** Settings ***\nLibrary\tBrowser    timeout=30s\n",
        ),
        # Robot Framework's real grammar, measured in the runner image rather than
        # assumed: the SETTING name is case-insensitive (`library    Browser` imports
        # fine), the LIBRARY name is not (`Library    browser` dies with
        # ModuleNotFoundError: No module named 'browser'), and a cell separator is
        # 2+ spaces or a tab (`Library Browser` is read as a setting literally named
        # "Library Browser" and errors).
        (
            "Lowercase setting name is valid Robot Framework",
            "*** Settings ***\nlibrary    Browser\n",
            "*** Settings ***\nlibrary    Browser    timeout=30s\n",
        ),
        (
            "Uppercase setting name is valid Robot Framework",
            "*** Settings ***\nLIBRARY    Browser\n",
            "*** Settings ***\nLIBRARY    Browser    timeout=30s\n",
        ),
        (
            "Lowercase library name is a DIFFERENT (broken) import — untouched",
            "*** Settings ***\nLibrary    browser\n",
            "*** Settings ***\nLibrary    browser\n",
        ),
        (
            "Single-space separator is not a library import at all — untouched",
            "*** Settings ***\nLibrary Browser\n",
            "*** Settings ***\nLibrary Browser\n",
        ),
        (
            "Trailing whitespace on the import line",
            "*** Settings ***\nLibrary    Browser   \n",
            "*** Settings ***\nLibrary    Browser    timeout=30s\n",
        ),
        (
            "Empty string",
            "",
            "",
        ),
    ],
)
def test_ensure_browser_timeout(label, source, expected):
    assert ensure_browser_timeout(source) == expected, label


def test_ensure_browser_timeout_is_idempotent():
    """The dryrun repair path re-runs the whole pipeline, so a second pass must
    not stack a second `timeout=` onto an import the first pass already fixed."""
    once = ensure_browser_timeout("*** Settings ***\nLibrary    Browser\n")
    assert ensure_browser_timeout(once) == once
    assert once.count("timeout=") == 1


def test_ensure_browser_timeout_none():
    assert ensure_browser_timeout(None) is None


def test_ensure_browser_timeout_yields_to_a_continuation_argument():
    """`Library    Browser` followed by `...    timeout=5s` is one import with the
    timeout on a continuation line. Measured in the runner image: Robot Framework
    accepts the resulting duplicate and the LATER value wins (Set Browser Timeout
    reported `5 seconds`), so a pre-existing intent is never overridden."""
    src = "*** Settings ***\nLibrary    Browser\n...    timeout=5s\n"
    assert ensure_browser_timeout(src) == (
        "*** Settings ***\nLibrary    Browser    timeout=30s\n...    timeout=5s\n"
    )


# ---------------------------------------------------------------------------
# strip_redundant_css_prefix — the assembler prompt says "always prefix CSS
# selectors with css=", and the model occasionally applies that to a locator
# that already carries a strategy prefix, emitting `css=id=searchBox`. That is
# never valid CSS, so Playwright rejects it at runtime:
#   locator.fill: Unexpected token "=" while parsing css selector "id=searchBox"
# Measured on the 2026-07-29 bench: all 30/30 runs are handed at least one
# non-css strategy-prefixed locator (id= x59, xpath= x22, text= x4), and 1 of
# 30 was mangled this way (q06 rep2). The dryrun gate cannot catch it —
# `robot --dryrun` validates keyword names and arity without resolving
# selectors, so the broken locator passes the gate and fails only at runtime.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label, source, expected",
    [
        (
            "The q06 rep2 failure verbatim: css= stacked on an id= locator",
            "${search_box_locator}    css=id=searchBox",
            "${search_box_locator}    id=searchBox",
        ),
        (
            "css= stacked on xpath=",
            "    Click    css=xpath=//button[@type='submit']",
            "    Click    xpath=//button[@type='submit']",
        ),
        (
            "css= stacked on text=",
            "    Click    css=text=Login",
            "    Click    text=Login",
        ),
        (
            "css= stacked on role=",
            "    Click    css=role=button",
            "    Click    role=button",
        ),
        (
            "css= stacked on data-testid=",
            "    Click    css=data-testid=submit",
            "    Click    data-testid=submit",
        ),
        (
            "css= stacked on itself",
            "    Click    css=css=#submit",
            "    Click    css=#submit",
        ),
        # --- Stacked more than once. `re.subn` does not rescan replaced text,
        # so a pattern matching ONE prefix strips only the outermost: the next
        # `css=` is then preceded by `=` and the cell-boundary rule rejects it,
        # leaving `css=id=searchBox` — still not valid CSS. The prefix count
        # has to be consumed in a single match. ---
        (
            "css= stacked twice on a strategy locator",
            "    Click    css=css=id=searchBox",
            "    Click    id=searchBox",
        ),
        (
            "css= stacked three deep on a strategy locator",
            "${row_locator}    css=css=css=xpath=//tbody/tr",
            "${row_locator}    xpath=//tbody/tr",
        ),
        (
            "css= stacked three deep on a css locator keeps exactly one",
            "    Click    css=css=css=#submit",
            "    Click    css=#submit",
        ),
        # --- Must NOT be rewritten ---
        (
            "A correct css= locator is left alone",
            "    Fill Text    css=#searchBox    Cierra",
            "    Fill Text    css=#searchBox    Cierra",
        ),
        (
            "A bare strategy locator is already correct",
            "${search_box_locator}    id=searchBox",
            "${search_box_locator}    id=searchBox",
        ),
        (
            "CSS attribute selector containing = is valid CSS",
            "    Click    css=[data-x=y]",
            "    Click    css=[data-x=y]",
        ),
        (
            "CSS attribute selector on a tag is valid CSS",
            "    Click    css=input[id=foo]",
            "    Click    css=input[id=foo]",
        ),
        (
            "A strategy-like word that is not a strategy is left alone",
            "    Click    css=idx=5",
            "    Click    css=idx=5",
        ),
        (
            "A tab separator is a cell boundary too",
            "\tClick\tcss=id=searchBox",
            "\tClick\tid=searchBox",
        ),
        # --- Mid-cell occurrences: valid content that merely contains the
        # sequence. Only a match at a cell boundary is the assembler's stacked
        # prefix; anything further in is part of a value that was already
        # written correctly. ---
        (
            "css=<strategy>= inside a CSS attribute value is valid CSS",
            '    Click    css=[data-value="css=id=searchBox"]',
            '    Click    css=[data-value="css=id=searchBox"]',
        ),
        (
            "css=<strategy>= inside an xpath predicate belongs to the xpath",
            '    Click    xpath=//div[@a="css=id=y"]',
            '    Click    xpath=//div[@a="css=id=y"]',
        ),
        (
            "the boundary rule holds for a stacked prefix mid-cell too",
            '    Click    css=[data-value="css=css=id=x"]',
            '    Click    css=[data-value="css=css=id=x"]',
        ),
        (
            "css=<strategy>= in prose is not a locator",
            "    [Documentation]    Never emit css=id=foo from the assembler",
            "    [Documentation]    Never emit css=id=foo from the assembler",
        ),
        (
            "A single space is not a cell separator",
            "    Log    the literal css=id=x is not a cell",
            "    Log    the literal css=id=x is not a cell",
        ),
        (
            "Code with no css= at all takes the fast path",
            "*** Settings ***\nLibrary    Browser\n",
            "*** Settings ***\nLibrary    Browser\n",
        ),
        (
            "Empty string",
            "",
            "",
        ),
    ],
)
def test_strip_redundant_css_prefix(label, source, expected):
    assert strip_redundant_css_prefix(source) == expected, label


def test_strip_redundant_css_prefix_is_idempotent():
    """The dryrun repair path re-runs the whole pipeline, so a second pass over
    already-stripped code must be a no-op."""
    once = strip_redundant_css_prefix("    Click    css=id=searchBox")
    assert strip_redundant_css_prefix(once) == once == "    Click    id=searchBox"


def test_strip_redundant_css_prefix_none():
    assert strip_redundant_css_prefix(None) is None


def test_strip_redundant_css_prefix_handles_the_whole_failing_suite():
    """End-to-end shape of the q06 rep2 file: only the mangled cell changes."""
    src = (
        "*** Variables ***\n"
        "${search_box_locator}    css=id=searchBox\n"
        "${table_rows_locator}    css=tbody tr\n"
        "*** Test Cases ***\n"
        "Verify Web Tables Filtering\n"
        "    Fill Text    ${search_box_locator}    Cierra\n"
    )
    assert strip_redundant_css_prefix(src) == (
        "*** Variables ***\n"
        "${search_box_locator}    id=searchBox\n"
        "${table_rows_locator}    css=tbody tr\n"
        "*** Test Cases ***\n"
        "Verify Web Tables Filtering\n"
        "    Fill Text    ${search_box_locator}    Cierra\n"
    )


# ---------------------------------------------------------------------------
# rewrite_visibility_checks_to_wait — Get Element States looks for the element
# for only 250ms and retries its assertion for ~1s, ignoring the Browser
# import's 30s timeout, so a visibility check right after a page change fails
# before the element appears. Wait For Elements State waits under the timeout.
# ---------------------------------------------------------------------------

_WFES = "Wait For Elements State"


@pytest.mark.parametrize(
    "label, source, expected",
    [
        ("contains visible",
         "    Get Element States    ${h}    contains    visible",
         f"    {_WFES}    ${{h}}    visible"),
        ("*= is the same operator",
         "    Get Element States    ${h}    *=    visible",
         f"    {_WFES}    ${{h}}    visible"),
        ("operator case is ignored, as Robot ignores it",
         "    Get Element States    ${h}    CONTAINS    visible",
         f"    {_WFES}    ${{h}}    visible"),
        ("not contains visible becomes hidden",
         "    Get Element States    ${p}    not contains    visible",
         f"    {_WFES}    ${{p}}    hidden"),
        ("not_contains spelling",
         "    Get Element States    ${p}    not_contains    visible",
         f"    {_WFES}    ${{p}}    hidden"),
        ("NotContains spelling",
         "    Get Element States    ${p}    NotContains    visible",
         f"    {_WFES}    ${{p}}    hidden"),
        ("plain message is kept",
         "    Get Element States    ${h}    contains    visible    message=Heading missing",
         f"    {_WFES}    ${{h}}    visible    message=Heading missing"),
        ("Browser. prefix is kept",
         "    Browser.Get Element States    ${h}    contains    visible",
         f"    Browser.{_WFES}    ${{h}}    visible"),
        ("an import alias prefix is kept",
         "    B.Get Element States    ${h}    contains    visible",
         f"    B.{_WFES}    ${{h}}    visible"),
        ("snake_case keyword, tab separators kept",
         "\tget_element_states\t${h}\tcontains\tvisible",
         f"\t{_WFES}\t${{h}}\tvisible"),
        ("CRLF line ending kept",
         "    Get Element States    ${h}    contains    visible\r",
         f"    {_WFES}    ${{h}}    visible\r"),
        ("CRLF line ending kept on the hidden form",
         "    Get Element States    ${h}    not contains    visible\r",
         f"    {_WFES}    ${{h}}    hidden\r"),
        ("trailing comment kept",
         "    Get Element States    ${h}    contains    visible    # check heading",
         f"    {_WFES}    ${{h}}    visible    # check heading"),
        ("iframe selector kept",
         "    Get Element States    id=frm >>> id=x    contains    visible",
         f"    {_WFES}    id=frm >>> id=x    visible"),
        ("a comment-eaten locator still reaches dryrun as a broken call",
         "    Get Element States    #1abc    contains    visible",
         f"    {_WFES}    #1abc    visible"),
        ("validate value & visible is Browser's documented idiom for the same check",
         "    Get Element States    ${h}    validate    value & visible",
         f"    {_WFES}    ${{h}}    visible"),
        ("validate value&visible without spaces",
         "    Get Element States    ${h}    validate    value&visible",
         f"    {_WFES}    ${{h}}    visible"),
        ("validate operator case is ignored, as Robot ignores it",
         "    Get Element States    ${h}    VALIDATE    value & visible",
         f"    {_WFES}    ${{h}}    visible"),
        ("validate value & visible with a library prefix keeps the prefix",
         "    Browser.Get Element States    ${h}    validate    value & visible",
         f"    Browser.{_WFES}    ${{h}}    visible"),
        ("validate value & visible with a safe message= is still rewritten",
         "    Get Element States    ${h}    validate    value & visible    message=nope",
         f"    {_WFES}    ${{h}}    visible    message=nope"),
        ("validate value & visible keeps a trailing comment",
         "    Get Element States    ${h}    validate    value & visible    # why",
         f"    {_WFES}    ${{h}}    visible    # why"),
        # --- left unchanged ---
        ("assigned result: WFES returns nothing",
         "    ${s}=    Get Element States    ${h}    contains    visible", None),
        ("no operator, assigned",
         "    ${s}=    Get Element States    ${h}", None),
        ("no operator",
         "    Get Element States    ${h}", None),
        ("then does not assert",
         "    Get Element States    ${h}    then    bool(value & visible)", None),
        ("evaluate",
         "    Get Element States    ${h}    evaluate    'visible' in value", None),
        ("validate with extra spaces splits into cells and is left alone",
         "    Get Element States    ${h}    validate    value  &  visible", None),
        ("validate value & visible & enabled is more than one state",
         "    Get Element States    ${h}    validate    value & visible & enabled", None),
        ("validate not value & visible is the opposite check",
         "    Get Element States    ${h}    validate    not value & visible", None),
        ("validate value & hidden is deliberately out of scope",
         "    Get Element States    ${h}    validate    value & hidden", None),
        ("validate value & VISIBLE is not the lowercase state",
         "    Get Element States    ${h}    validate    value & VISIBLE", None),
        ("an assigned validate result would lose its value",
         "    ${s}=    Get Element States    ${h}    validate    value & visible", None),
        ("then returns a value, not a check",
         "    Get Element States    ${h}    then    value & visible", None),
        ("evaluate returns a value, not a check",
         "    Get Element States    ${h}    evaluate    value & visible", None),
        ("== means the states list equals exactly this",
         "    Get Element States    ${h}    ==    value & visible", None),
        ("validate on its own is not the visible expression",
         "    Get Element States    ${h}    validate    value", None),
        ("validate value & vis ible: a space inside a word is not the idiom",
         "    Get Element States    ${h}    validate    value & vis ible", None),
        ("validate with non-breaking spaces around & is a SyntaxError, not the idiom",
         "    Get Element States    ${h}    validate    value\xa0&\xa0visible", None),
        ("validate with a form feed before visible is a Robot line break, not the idiom",
         "    Get Element States    ${h}    validate    value &\x0cvisible", None),
        ("guard: Robot strips non-breaking-space padding from a cell, so it still converts",
         "    Get Element States    ${h}    validate    \xa0value & visible\xa0",
         f"    {_WFES}    ${{h}}    \xa0visible\xa0"),
        ("== is an exact list compare",
         "    Get Element States    ${h}    ==    visible", None),
        ("contains hidden differs from WFES hidden for a missing element",
         "    Get Element States    ${h}    contains    hidden", None),
        ("enabled is out of scope",
         "    Get Element States    ${h}    contains    enabled", None),
        ("VISIBLE is compared as text by Get Element States",
         "    Get Element States    ${h}    contains    VISIBLE", None),
        ("state from a variable",
         "    Get Element States    ${h}    contains    ${state}", None),
        ("two states",
         "    Get Element States    ${h}    contains    visible    enabled", None),
        ("return_names",
         "    Get Element States    ${h}    contains    visible    return_names=True", None),
        ("timeout is not a Get Element States argument",
         "    Get Element States    ${h}    contains    visible    timeout=5s", None),
        ("message with a format placeholder would raise KeyError in WFES",
         "    Get Element States    ${h}    contains    visible    message=Got {value}", None),
        ("wrapped in Run Keyword And Return Status",
         "    Run Keyword And Return Status    Get Element States    ${h}    contains    visible", None),
        ("wrapped in Run Keyword If",
         "    Run Keyword If    ${c}    Get Element States    ${h}    contains    visible", None),
        ("wrapped in Wait Until Keyword Succeeds",
         "    Wait Until Keyword Succeeds    3x    1s    Get Element States    ${h}    contains    visible", None),
        ("inline IF",
         "    IF    ${c}    Get Element States    ${h}    contains    visible", None),
        ("already Wait For Elements State",
         f"    {_WFES}    ${{h}}    visible", None),
        ("a Wait For Condition line is not ours to touch",
         "    Wait For Condition    Element States    ${h}    contains    visible", None),
        ("full-line comment",
         "# Get Element States    ${h}    contains    visible", None),
        ("continuation line",
         "    ...    Get Element States    ${h}    contains    visible", None),
        ("documentation setting",
         "    [Documentation]    Get Element States    ${h}    contains    visible", None),
        ("named arguments only",
         "    Get Element States    selector=${h}    assertion_operator=contains    assertion_expected=visible", None),
        ("unrelated keyword",
         "    Click    ${login}", None),
        ("commented-out step with a library prefix",
         "    #Browser.Get Element States    ${h}    contains    visible", None),
        ("not indented: Robot reads it as a test name",
         "Get Element States    id=x    contains    visible", None),
        ("one leading space: still a test name",
         " Get Element States    id=x    contains    visible", None),
    ],
)
def test_rewrite_visibility_checks_to_wait(label, source, expected):
    expected = source if expected is None else expected
    assert rewrite_visibility_checks_to_wait(source) == expected, label


def test_rewrite_visibility_checks_operator_on_continuation_line_is_left_alone():
    source = ("*** Test Cases ***\nT\n"
              "    Get Element States    ${h}\n"
              "    ...    contains    visible\n")
    assert rewrite_visibility_checks_to_wait(source) == source


def test_rewrite_visibility_checks_empty_and_none_input():
    assert rewrite_visibility_checks_to_wait("") == ""
    assert rewrite_visibility_checks_to_wait(None) is None


def test_rewrite_visibility_checks_is_idempotent():
    source = "    Get Element States    ${h}    contains    visible"
    once = rewrite_visibility_checks_to_wait(source)
    assert once != source
    assert rewrite_visibility_checks_to_wait(once) == once


def test_rewrite_visibility_checks_validate_is_idempotent():
    source = "    Get Element States    ${h}    validate    value & visible"
    once = rewrite_visibility_checks_to_wait(source)
    assert once != source
    assert rewrite_visibility_checks_to_wait(once) == once


def test_rewrite_visibility_checks_validate_respects_the_file_guard():
    source = ("*** Settings ***\nLibrary    Browser\n\n"
              "*** Test Cases ***\nT\n"
              "    TRY\n"
              "        Get Element States    ${h}    validate    value & visible\n"
              "    EXCEPT    AS    ${e}\n"
              "        Log    ${e}\n"
              "    END\n")
    assert rewrite_visibility_checks_to_wait(source) == source


def test_rewrite_visibility_checks_validate_converts_without_the_file_guard():
    """Control for the TRY test above: same file, no TRY, so the line must convert.

    Without this, the guard test passes even when the validate branch never fires.
    """
    source = ("*** Settings ***\nLibrary    Browser\n\n"
              "*** Test Cases ***\nT\n"
              "    Get Element States    ${h}    validate    value & visible\n")
    assert rewrite_visibility_checks_to_wait(source) == (
        "*** Settings ***\nLibrary    Browser\n\n"
        "*** Test Cases ***\nT\n"
        "    Wait For Elements State    ${h}    visible\n"
    )


def test_rewrite_visibility_checks_validate_matches_the_live_u07_line():
    """The exact line two live u07 runs generated on 2026-09-18, which failed in ~1.4s."""
    source = "    Get Element States    ${dashboard_heading}    validate    value & visible"
    assert rewrite_visibility_checks_to_wait(source) == (
        "    Wait For Elements State    ${dashboard_heading}    visible"
    )


def _own_keyword_file(definition: str, operator: str = "contains", expression: str = "visible",
                      header: str = "*** Keywords ***") -> str:
    return ("*** Test Cases ***\nT\n"
            f"    Get Element States    ${{h}}    {operator}    {expression}\n\n"
            f"{header}\n{definition}\n"
            "    [Arguments]    ${a}    ${b}    ${c}\n    Log    own\n")


@pytest.mark.parametrize("label, source", [
    ("TODO row 21: the file's own keyword, contains form",
     _own_keyword_file("Get Element States")),
    ("the file's own keyword, validate form",
     _own_keyword_file("Get Element States", "validate", "value & visible")),
    ("Robot ignores underscores in a keyword name",
     _own_keyword_file("get_element_states")),
    ("Robot ignores spaces in a keyword name — _canon_keyword does not",
     _own_keyword_file("GetElementStates")),
    ("a one-star section header is valid Robot and still counts as a Keywords section",
     _own_keyword_file("Get Element States", header="* Keywords")),
    ("a pipe-separated definition is the file's own keyword too (RF 7.4.2: rc=0)",
     "*** Test Cases ***\nT\n    Get Element States    ${h}    contains    visible\n\n"
     "*** Keywords ***\n| Get Element States | [Arguments] | ${a} | ${b} | ${c} |\n"
     "|    | Log | own |\n"),
    ("an embedded-argument name matches the call (RF 7.4.2: rc=0)",
     _own_keyword_file("Get ${what} States")),
])
def test_rewrite_leaves_a_file_alone_when_it_defines_get_element_states(label, source):
    assert rewrite_visibility_checks_to_wait(source) == source, label


@pytest.mark.parametrize("label, source", [
    ("control: the same file with an unrelated keyword name converts",
     _own_keyword_file("My Helper")),
    ("control: a commented-out definition defines nothing",
     _own_keyword_file("#Get Element States")),
    ("control: a pipe-separated definition of another name converts",
     "*** Test Cases ***\nT\n    Get Element States    ${h}    contains    visible\n\n"
     "*** Keywords ***\n| My Helper | [Arguments] | ${a} | ${b} | ${c} |\n"
     "|    | Log | own |\n"),
    ("control: an embedded-argument name that cannot match converts",
     _own_keyword_file("My ${what} Helper")),
    ("control: the validate form converts when no own keyword is defined",
     _own_keyword_file("My Helper", "validate", "value & visible")),
    ("control: a one-star header file converts when no own keyword is defined",
     _own_keyword_file("My Helper", header="* Keywords")),
])
def test_rewrite_still_converts_when_no_own_keyword_is_defined(label, source):
    assert "Wait For Elements State" in rewrite_visibility_checks_to_wait(source), label


_SUITE = "*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n"


@pytest.mark.parametrize(
    "label, source, expected",
    [
        ("TRY block around the check",
         _SUITE + "    TRY\n        Get Element States    id=x    contains    visible\n"
                  "    EXCEPT\n        Log    no\n    END\n", None),
        ("TRY anywhere leaves every check in the file alone",
         _SUITE + "    Get Element States    id=x    contains    visible\n"
                  "    TRY\n        Click    id=y\n    EXCEPT\n        Log    no\n    END\n", None),
        ("TRY with a trailing comment",
         _SUITE + "    TRY    # probe\n        Get Element States    id=x    contains    visible\n"
                  "    EXCEPT\n        Log    no\n    END\n", None),
        ("own keyword called through an error-catching wrapper",
         _SUITE + "    ${ok}=    Run Keyword And Return Status    Check Dash\n\n"
                  "*** Keywords ***\nCheck Dash\n    Get Element States    id=x    contains    visible\n", None),
        ("singular Keyword section header counts too",
         _SUITE + "    Run Keyword And Ignore Error    Check\n\n"
                  "*** Keyword ***\nCheck\n    Get Element States    id=x    contains    visible\n", None),
        ("own keyword without a wrapper is rewritten",
         _SUITE + "    Check Dash\n\n*** Keywords ***\nCheck Dash\n"
                  "    Get Element States    id=x    contains    visible\n",
         _SUITE + "    Check Dash\n\n*** Keywords ***\nCheck Dash\n"
                  f"    {_WFES}    id=x    visible\n"),
        ("own keyword under Run Keyword And Continue On Failure is rewritten: "
         "that wrapper does not swallow the failure",
         _SUITE + "    Run Keyword And Continue On Failure    Check Dash\n\n"
                  "*** Keywords ***\nCheck Dash\n"
                  "    Get Element States    id=x    contains    visible\n",
         _SUITE + "    Run Keyword And Continue On Failure    Check Dash\n\n"
                  "*** Keywords ***\nCheck Dash\n"
                  f"    {_WFES}    id=x    visible\n"),
        ("a direct wrapper without own keywords does not block other checks",
         _SUITE + "    ${ok}=    Run Keyword And Return Status    Get Element States    id=p    contains    visible\n"
                  "    Get Element States    id=x    contains    visible\n",
         _SUITE + "    ${ok}=    Run Keyword And Return Status    Get Element States    id=p    contains    visible\n"
                  f"    {_WFES}    id=x    visible\n"),
    ],
)
def test_rewrite_visibility_checks_file_guards(label, source, expected):
    expected = source if expected is None else expected
    assert rewrite_visibility_checks_to_wait(source) == expected, label


# --- Section-aware own-keyword / TRY-wrapper guard (Task 1) ---
#
# PR #111's guard checked every non-indented line for a name that could
# resolve to "Get Element States", regardless of which section it was in.
# A Variables entry (${name}    value) is a non-indented line whose first
# cell is ${name} -- an embedded-argument wildcard that matches every
# keyword name -- so the guard fired on ordinary generated tests and the
# rewrite never ran. These tests pin the fix: the guard (and the
# TRY/wrapper guard, which shares the same section classifier) only look
# inside a section that could actually define a keyword.

_U07_LOGIN_TAIL = (
    "*** Settings ***\n"
    "Library    Browser    timeout=30s\n"
    "Library    BuiltIn\n"
    "Library    Collections\n"
    "\n"
    "*** Variables ***\n"
    "${browser}    chromium\n"
    "${headless}    True\n"
    "${url}    https://example.test\n"
    "${username_input}    [name='username']\n"
    "${password_input}    [name='password']\n"
    "${login_button}    button[type='submit']\n"
    "${dashboard_heading}    h6:has-text('Dashboard')\n"
    "\n"
    "*** Test Cases ***\n"
    "Login Test\n"
    "    New Browser    ${browser}    headless=${headless}\n"
    "    New Context    viewport={'width': 1920, 'height': 1080}\n"
    "    New Page    ${url}\n"
    "    Fill Text    ${username_input}    user\n"
    "    Fill Text    ${password_input}    secret\n"
    "    Click    ${login_button}\n"
    "    Get Element States    ${dashboard_heading}    "
)

_U07_LOGIN_TAIL_EXPECTED = (
    "*** Settings ***\n"
    "Library    Browser    timeout=30s\n"
    "Library    BuiltIn\n"
    "Library    Collections\n"
    "\n"
    "*** Variables ***\n"
    "${browser}    chromium\n"
    "${headless}    True\n"
    "${url}    https://example.test\n"
    "${username_input}    [name='username']\n"
    "${password_input}    [name='password']\n"
    "${login_button}    button[type='submit']\n"
    "${dashboard_heading}    h6:has-text('Dashboard')\n"
    "\n"
    "*** Test Cases ***\n"
    "Login Test\n"
    "    New Browser    ${browser}    headless=${headless}\n"
    "    New Context    viewport={'width': 1920, 'height': 1080}\n"
    "    New Page    ${url}\n"
    "    Fill Text    ${username_input}    user\n"
    "    Fill Text    ${password_input}    secret\n"
    "    Click    ${login_button}\n"
    "    Wait For Elements State    ${dashboard_heading}    visible"
)


@pytest.mark.parametrize(
    "label, source, expected",
    [
        (
            "live u07 shape, validate form -- neutralised values, no trailing newline",
            _U07_LOGIN_TAIL + "validate    value & visible",
            _U07_LOGIN_TAIL_EXPECTED,
        ),
        (
            "live u07 shape, contains form -- same file, same result",
            _U07_LOGIN_TAIL + "contains    visible",
            _U07_LOGIN_TAIL_EXPECTED,
        ),
    ],
)
def test_rewrite_converts_the_real_assembler_shape_despite_variables_section(label, source, expected):
    assert rewrite_visibility_checks_to_wait(source) == expected, label
    assert not source.endswith("\n")
    assert not expected.endswith("\n")


def test_rewrite_converts_with_a_pipe_separated_variables_section():
    # The pipe-form header is deliberately the FIRST header in the file (no
    # *** Settings *** ahead of it): a mutant that never recognises pipe headers
    # would leave the guard ON (its pre-first-header default) and this file
    # would stay unchanged, so this shape actually exercises pipe detection.
    source = (
        "| *** Variables *** |\n"
        "| ${x} | value |\n\n"
        "*** Test Cases ***\nT\n"
        "    Get Element States    ${h}    contains    visible\n"
    )
    expected = (
        "| *** Variables *** |\n"
        "| ${x} | value |\n\n"
        "*** Test Cases ***\nT\n"
        f"    {_WFES}    ${{h}}    visible\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == expected


def test_rewrite_converts_with_a_variables_entry_continued_on_a_dots_line():
    source = (
        "*** Variables ***\n"
        "${long_var}    first_part\n"
        "...    second_part\n"
        "\n"
        "*** Test Cases ***\nT\n"
        "    Get Element States    ${h}    contains    visible\n"
    )
    expected = (
        "*** Variables ***\n"
        "${long_var}    first_part\n"
        "...    second_part\n"
        "\n"
        "*** Test Cases ***\nT\n"
        f"    {_WFES}    ${{h}}    visible\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == expected


@pytest.mark.parametrize("section_header", ["*** Test Cases ***", "*** Tasks ***"])
def test_rewrite_converts_when_a_test_or_task_is_named_get_element_states(section_header):
    source = (
        f"{section_header}\n"
        "Get Element States\n"
        "    Log    hi\n"
        "\n"
        "T2\n"
        "    Get Element States    ${h}    contains    visible\n"
    )
    expected = (
        f"{section_header}\n"
        "Get Element States\n"
        "    Log    hi\n"
        "\n"
        "T2\n"
        f"    {_WFES}    ${{h}}    visible\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == expected


def test_rewrite_converts_with_get_element_states_text_in_a_comments_section():
    source = (
        "*** Comments ***\n"
        "Get Element States\n"
        "\n"
        "*** Test Cases ***\nT\n"
        "    Get Element States    ${h}    contains    visible\n"
    )
    expected = (
        "*** Comments ***\n"
        "Get Element States\n"
        "\n"
        "*** Test Cases ***\nT\n"
        f"    {_WFES}    ${{h}}    visible\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == expected


@pytest.mark.parametrize("label, source", [
    ("Keywords section whose keyword name is only dollar-brace-x (matches every call)",
     _own_keyword_file("${x}")),
    ("*** Keyword *** (singular)",
     _own_keyword_file("Get Element States", header="*** Keyword ***")),
    ("*** KEYWORDS *** (uppercase)",
     _own_keyword_file("Get Element States", header="*** KEYWORDS ***")),
    ("*** Keywords (no trailing star)",
     _own_keyword_file("Get Element States", header="*** Keywords")),
    ("pipe-form Keywords header",
     _own_keyword_file("Get Element States", header="| *** Keywords *** |")),
    ("*** Keywords ***    trailing text",
     _own_keyword_file("Get Element States", header="*** Keywords ***    trailing text")),
    ("unrecognized/localized header *** Avainsanat *** -- conservative: could define keywords",
     _own_keyword_file("Get Element States", header="*** Avainsanat ***")),
    ("no section header at all -- guard is ON before the first header",
     "${x}    y\n    Get Element States    ${h}    contains    visible\n"),
])
def test_rewrite_still_leaves_the_file_alone_across_header_spellings(label, source):
    assert rewrite_visibility_checks_to_wait(source) == source, label


def _wrapped_check_file(header):
    return (
        _SUITE + "    Run Keyword And Return Status    Check\n\n"
        f"{header}\nCheck\n    Get Element States    id=x    contains    visible\n"
    )


@pytest.mark.parametrize("header", ["* Keywords", "*** Keywords", "| *** Keywords *** |"])
def test_rewrite_try_wrapper_guard_recognizes_the_same_header_spellings(header):
    source = _wrapped_check_file(header)
    assert rewrite_visibility_checks_to_wait(source) == source, header


def test_rewrite_try_wrapper_guard_control_converts_without_the_wrapper():
    # Control for the row-22(b) case above: same file, no wrapper call, so it must convert.
    source = (
        _SUITE + "    Check\n\n"
        "*** Keywords ***\nCheck\n    Get Element States    id=x    contains    visible\n"
    )
    expected = (
        _SUITE + "    Check\n\n"
        f"*** Keywords ***\nCheck\n    {_WFES}    id=x    visible\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == expected


# --- Fix wave: the guard must never UNDER-match inside a section Robot could
# read as Keywords (whole-branch review finding 1). RF 7.4.2 reads a line as
# pipe-separated whenever the first two characters, stripped, are just "|" --
# that includes a pipe followed by a Unicode space character like NBSP, not
# only "", " " or "\t". And RF's tokenizer splits physical lines on more than
# "\n" (also a lone "\r", vertical tab, form feed, and a handful of rarer
# separator characters) -- a Keywords header that lands after one of those on
# the same "\n"-delimited chunk is invisible to a scan that only splits on
# "\n", so the section state (and therefore the own-keyword guard) can end up
# wrong in the direction that matters: converting a call that Robot would
# actually resolve to the file's own keyword.

def test_rewrite_leaves_the_file_alone_when_the_pipe_header_uses_a_unicode_space():
    """RF: `line[:2].strip() == "|"` accepts a pipe followed by NBSP, not just a
    plain space/tab. Before the fix, `_section_header_name` required the second
    character to be "", " " or "\t" exactly, so this NBSP-padded pipe header was
    invisible to us -- the file stayed classified as *** Test Cases *** through
    the definition, the own-keyword guard was skipped, and the call converted.
    """
    source = (
        "*** Test Cases ***\n"
        "T\n"
        "    Get Element States    ${h}    contains    visible\n"
        "\n"
        "|\xa0*** Keywords ***\xa0|\n"
        "Get Element States\n"
        "    [Arguments]    ${a}    ${b}    ${c}\n"
        "    Log    own\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == source


def test_rewrite_leaves_the_file_alone_when_a_rare_linebreak_hides_a_header():
    """RF's tokenizer splits physical lines on more than "\\n" (also a lone
    "\\r", and rarer separator characters such as "\\x1c"). A Keywords header
    that lands after one of those, glued onto a step line we only split on
    "\\n", is invisible to our header scan: the file stays classified under
    *** Test Cases *** (non-keyword) through the following definition line, so
    without the file-wide fallback this converts the call even though a real
    Robot parse would resolve it to the file's own keyword.
    """
    source = (
        "*** Test Cases ***\n"
        "T\n"
        "    Get Element States    ${h}    contains    visible\n"
        "    Log    done\x1c*** Keywords ***\n"
        "Get Element States\n"
        "    [Arguments]    ${a}    ${b}    ${c}\n"
        "    Log    own\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == source


def test_rewrite_still_converts_a_crlf_file_with_a_variables_section():
    """Control for the rare-linebreak fallback above: an ordinary CRLF file (no
    rare separator characters, just the "\\r\\n" every generated file may use)
    must still convert normally -- "\\r\\n" is not one of the characters that
    trips the conservative fallback.
    """
    source = (
        "*** Variables ***\r\n"
        "${x}    value\r\n"
        "\r\n"
        "*** Test Cases ***\r\n"
        "T\r\n"
        "    Get Element States    ${h}    contains    visible\r\n"
    )
    expected = (
        "*** Variables ***\r\n"
        "${x}    value\r\n"
        "\r\n"
        "*** Test Cases ***\r\n"
        "T\r\n"
        f"    {_WFES}    ${{h}}    visible\r\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == expected


# --- PR #113 review: the rare-linebreak fallback must also gate the
# TRY/wrapper guard, not only the own-keyword guard. When a hidden "*** Keywords
# ***" header is glued (via a rare linebreak Robot honours) onto the end of the
# "\n"-line carrying the wrapper call, `has_keywords_section` stays False --
# so a caught visibility check inside the file's own keyword converted even
# though Robot would resolve the wrapped call to that keyword and a longer
# wait there could flip a caught FAIL or stall for 30s.

def test_rewrite_leaves_the_file_alone_when_a_hidden_header_hides_a_wrapped_own_keyword():
    source = (
        "*** Test Cases ***\n"
        "T\n"
        "    Run Keyword And Return Status    Check\x1c*** Keywords ***\n"
        "Check\n"
        "    Get Element States    id=x    contains    visible\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == source


def test_rewrite_still_converts_the_same_file_without_the_wrapper():
    """Control for the case above: same hidden header, but the test calls the
    keyword directly (no error-catching wrapper), so the TRY/wrapper guard
    never applies and the line must still convert -- both before and after the
    fix, since `has_catching_wrapper` is False either way.
    """
    source = (
        "*** Test Cases ***\n"
        "T\n"
        "    Check\x1c*** Keywords ***\n"
        "Check\n"
        "    Get Element States    id=x    contains    visible\n"
    )
    expected = (
        "*** Test Cases ***\n"
        "T\n"
        "    Check\x1c*** Keywords ***\n"
        "Check\n"
        f"    {_WFES}    id=x    visible\n"
    )
    assert rewrite_visibility_checks_to_wait(source) == expected
