"""Tests for insert_change_waits / remove_change_waits in
src.backend.crew_ai.robot_code_normalizer (F1, Task 4).

browser-service marks a READ whose text changed because of an earlier action.
insert_change_waits puts two never-failing lines around it — a read above the
first action line and a wait above the read — and remove_change_waits is its
exact inverse (learning must see the test without the pair).

Every positive case is written in the assembler's REAL file shape (Settings +
Variables + Test Cases) and asserts the exact lines and where they sit. Every
"left alone" case has a control — the same file with the one blocking detail
changed gets the pair — so "unchanged" cannot pass vacuously (memory
project_get_element_states_no_wait).
"""

import logging
import re
from unittest.mock import patch

import pytest

from src.backend.crew_ai.robot_code_normalizer import (
    insert_change_waits,
    remove_change_waits,
)

LOGGER = "src.backend.crew_ai.robot_code_normalizer"

# ---------------------------------------------------------------------------
# The assembler's file shape and the two inserted lines
# ---------------------------------------------------------------------------

_HEAD = (
    "*** Settings ***\n"
    "Library    Browser    timeout=30s\n"
    "Library    BuiltIn\n"
    "\n"
    "*** Variables ***\n"
    "${url}    https://example.com\n"
    "${btn_locator}    id=go\n"
    "${other_btn_locator}    id=stop\n"
    "${search_locator}    id=q\n"
    "${pw_locator}    id=pw\n"
    "${total_locator}    css=#total\n"
    "${price_locator}    css=#price\n"
    "${other_locator}    css=#other\n"
    "${row_locator}    css=.row\n"
    "\n"
)

_NAME_LINE = "Generated Test"


def _doc(*body: str, head: str = _HEAD, section: str = "*** Test Cases ***", tail: str = "") -> str:
    """A suite in the assembler's shape: `body` lines, LF, ending in a newline."""
    return head + section + "\n" + _NAME_LINE + "\n" + "\n".join(body) + "\n" + tail


def _before(name: str, cell: str, indent: str = "    ") -> str:
    return f"{indent}${{{name}}}=    Run Keyword And Ignore Error    Get Text    {cell}"


def _wait(name: str, cell: str, indent: str = "    ") -> str:
    return (
        f"{indent}Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms"
        f"    Get Text    {cell}    !=    ${{{name}}}[1]"
    )


def _w(read: str = "css=#total", action: str = "id=go") -> dict[str, str]:
    return {"read_locator": read, "action_locator": action}


_W = _w()

_OPEN = ("    New Browser    chromium    headless=True", "    New Page    ${url}")
_CLICK = "    Click    ${btn_locator}"
_READ = "    ${total}=    Get Text    ${total_locator}"
_LOG = "    Log    ${total}"
_CLOSE = "    Close Browser"

_BEFORE_TOTAL = _before("total_locator_before", "${total_locator}")
_WAIT_TOTAL = _wait("total_locator_before", "${total_locator}")

_BASE = _doc(*_OPEN, _CLICK, _READ, _LOG, _CLOSE)
_BASE_INSERTED = _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _LOG, _CLOSE)


def _crlf(text: str) -> str:
    return text.replace("\n", "\r\n")


def _warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


# ---------------------------------------------------------------------------
# A. Insert — the pair IS placed
# ---------------------------------------------------------------------------

# (id, original, waits, expected)
_CASES_A: list[tuple[str, str, list, str]] = []


def _case(case_id: str, original: str, waits: list, expected: str) -> None:
    _CASES_A.append((case_id, original, waits, expected))


_case("base", _BASE, [_W], _BASE_INSERTED)

# 2. the variable's value and what browser-service says compare by element, not by spelling
_case(
    "var css=#total, bs css=#total", _BASE, [_w("css=#total")], _BASE_INSERTED,
)
_ID_HEAD = _HEAD.replace("${total_locator}    css=#total", "${total_locator}    id=total")
_case(
    "var id=total, bs css=#total",
    _doc(*_OPEN, _CLICK, _READ, _LOG, _CLOSE, head=_ID_HEAD),
    [_w("css=#total")],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _LOG, _CLOSE, head=_ID_HEAD),
)
_case(
    "var css=#total, bs id=total",
    _BASE, [_w("id=total")], _BASE_INSERTED,
)
_case(
    "bs sends the css= locator without its prefix",
    _doc(*_OPEN, _CLICK, "    ${t}=    Get Text    ${row_locator}", _CLOSE),
    [_w(".row", "id=go")],
    _doc(
        *_OPEN, _before("row_locator_before", "${row_locator}"), _CLICK,
        _wait("row_locator_before", "${row_locator}"), "    ${t}=    Get Text    ${row_locator}", _CLOSE,
    ),
)
_case(
    "bs sends an upper-case CSS= prefix",
    _doc(*_OPEN, "    Click    css=.go", "    ${t}=    Get Text    css=.total", _CLOSE),
    [_w("CSS=.total", "Css=.go")],
    _doc(
        *_OPEN, _before("read_before_1", "css=.total"), "    Click    css=.go",
        _wait("read_before_1", "css=.total"), "    ${t}=    Get Text    css=.total", _CLOSE,
    ),
)

_DOT_HEAD = _HEAD.replace("${total_locator}    css=#total", "${total.locator}    css=#total")
_DOT_READ = "    ${total}=    Get Text    ${total.locator}"
_case(
    "a dotted variable name is not extended with _before",
    _doc(*_OPEN, _CLICK, _DOT_READ, _CLOSE, head=_DOT_HEAD),
    [_W],
    _doc(
        *_OPEN, _before("read_before_1", "${total.locator}"), _CLICK, _wait("read_before_1", "${total.locator}"),
        _DOT_READ, _CLOSE, head=_DOT_HEAD,
    ),
)

# 3. inline locators
_case(
    "inline locators",
    _doc(*_OPEN, "    Click    id=go", "    ${v}=    Get Text    css=#total", _CLOSE),
    [_W],
    _doc(
        *_OPEN, _before("read_before_1", "css=#total"), "    Click    id=go",
        _wait("read_before_1", "css=#total"), "    ${v}=    Get Text    css=#total", _CLOSE,
    ),
)

# 4. two reads after one click
_case(
    "two inline reads after one click",
    _doc(
        *_OPEN, "    Click    id=go", "    ${a}=    Get Text    css=#total", "    ${b}=    Get Text    css=#price", _CLOSE,
    ),
    [_w("css=#total"), _w("css=#price")],
    _doc(
        *_OPEN,
        _before("read_before_1", "css=#total"),
        _before("read_before_2", "css=#price"),
        "    Click    id=go",
        _wait("read_before_1", "css=#total"),
        "    ${a}=    Get Text    css=#total",
        _wait("read_before_2", "css=#price"),
        "    ${b}=    Get Text    css=#price",
        _CLOSE,
    ),
)
_case(
    "two variable reads after one click",
    _doc(
        *_OPEN, _CLICK, _READ, "    ${price}=    Get Text    ${price_locator}", _CLOSE,
    ),
    [_w("css=#total"), _w("css=#price")],
    _doc(
        *_OPEN,
        _BEFORE_TOTAL,
        _before("price_locator_before", "${price_locator}"),
        _CLICK,
        _WAIT_TOTAL,
        _READ,
        _wait("price_locator_before", "${price_locator}"),
        "    ${price}=    Get Text    ${price_locator}",
        _CLOSE,
    ),
)
_case(
    "a skipped wait keeps its position in the inline name",
    _doc(*_OPEN, "    Click    id=go", "    ${b}=    Get Text    css=#price", _CLOSE),
    [_w("css=#gone"), _w("css=#price")],
    _doc(
        *_OPEN, _before("read_before_2", "css=#price"), "    Click    id=go",
        _wait("read_before_2", "css=#price"), "    ${b}=    Get Text    css=#price", _CLOSE,
    ),
)

# 5. shapes
_case(
    "Browser.Click / Browser.Get Text",
    _doc(*_OPEN, "    Browser.Click    ${btn_locator}", "    ${total}=    Browser.Get Text    ${total_locator}", _CLOSE),
    [_W],
    _doc(
        *_OPEN, _BEFORE_TOTAL, "    Browser.Click    ${btn_locator}", _WAIT_TOTAL,
        "    ${total}=    Browser.Get Text    ${total_locator}", _CLOSE,
    ),
)
_case(
    "Fill Secret is the action",
    _doc(*_OPEN, "    Fill Secret    ${pw_locator}    %{PW}", _READ, _CLOSE),
    [_w("css=#total", "id=pw")],
    _doc(*_OPEN, _BEFORE_TOTAL, "    Fill Secret    ${pw_locator}    %{PW}", _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "tab separators and a tab indent",
    _doc(*_OPEN, "\tClick\t${btn_locator}", "\t${total}=\tGet Text\t${total_locator}", _CLOSE),
    [_W],
    _doc(
        *_OPEN, _before("total_locator_before", "${total_locator}", "\t"), "\tClick\t${btn_locator}",
        _wait("total_locator_before", "${total_locator}", "\t"), "\t${total}=\tGet Text\t${total_locator}", _CLOSE,
    ),
)
_case(
    "a Tasks section",
    _doc(*_OPEN, _CLICK, _READ, _CLOSE, section="*** Tasks ***"),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE, section="*** Tasks ***"),
)
_case(
    "comment lines and a trailing comment on the action line",
    _doc(
        *_OPEN, "    # open the report", "    Click    ${btn_locator}    # the go button", "    # now read",
        _READ, _CLOSE,
    ),
    [_W],
    _doc(
        *_OPEN, "    # open the report", _BEFORE_TOTAL, "    Click    ${btn_locator}    # the go button",
        "    # now read", _WAIT_TOTAL, _READ, _CLOSE,
    ),
)
_case(
    "a read that continues on a ... line",
    _doc(*_OPEN, _CLICK, "    ${total}=    Get Text    ${total_locator}", "    ...    ==    5", _CLOSE),
    [_W],
    _doc(
        *_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, "    ${total}=    Get Text    ${total_locator}", "    ...    ==    5",
        _CLOSE,
    ),
)
_case(
    "a read with its own assertion",
    _doc(*_OPEN, _CLICK, "    Get Text    ${total_locator}    ==    5", _CLOSE),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, "    Get Text    ${total_locator}    ==    5", _CLOSE),
)
_case(
    "click and read of the same locator",
    _doc(*_OPEN, _CLICK, "    ${t}=    Get Text    ${btn_locator}", _CLOSE),
    [_w("id=go", "id=go")],
    _doc(
        *_OPEN, _before("btn_locator_before", "${btn_locator}"), _CLICK,
        _wait("btn_locator_before", "${btn_locator}"), "    ${t}=    Get Text    ${btn_locator}", _CLOSE,
    ),
)
_case(
    "a [Teardown] click plus one body click",
    _doc("    [Teardown]    Click    ${btn_locator}", *_OPEN, _CLICK, _READ, _CLOSE),
    [_W],
    _doc("    [Teardown]    Click    ${btn_locator}", *_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE),
)

# 6. a CRLF file whose last line is the read, no trailing newline
_CRLF_LAST_READ = _crlf(_doc(*_OPEN, _CLICK, _READ)).rstrip("\r\n")
_case(
    "CRLF, the last line is the read",
    _CRLF_LAST_READ,
    [_W],
    _crlf(_doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL)) + _READ,
)
_case(
    "CRLF, a trailing newline",
    _crlf(_BASE),
    [_W],
    _crlf(_BASE_INSERTED),
)

# 7. a locator variable re-pointed inside the test
_REPOINT = "    ${total_locator}=    Set Variable    id=other"
_case(
    "a re-pointed locator variable, bs marked the new value",
    _doc(*_OPEN, _REPOINT, _CLICK, _READ, _CLOSE),
    [_w("id=other")],
    _doc(*_OPEN, _REPOINT, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE),
)

# 8. several action lines on one element
_FILL = "    Fill Text    ${search_locator}    shoes"
_ENTER = "    Press Keys    ${search_locator}    Enter"
_Q = "id=q"
_case(
    "Fill Text + Press Keys + read",
    _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE),
    [_w("css=#total", _Q)],
    _doc(*_OPEN, _BEFORE_TOTAL, _FILL, _ENTER, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "Type Text + Press Keys Enter + read",
    _doc(*_OPEN, "    Type Text    ${search_locator}    shoes", _ENTER, _READ, _CLOSE),
    [_w("css=#total", _Q)],
    _doc(*_OPEN, _BEFORE_TOTAL, "    Type Text    ${search_locator}    shoes", _ENTER, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "Fill Secret + Press Keys Enter + read",
    _doc(*_OPEN, "    Fill Secret    ${search_locator}    %{PW}", _ENTER, _READ, _CLOSE),
    [_w("css=#total", _Q)],
    _doc(*_OPEN, _BEFORE_TOTAL, "    Fill Secret    ${search_locator}    %{PW}", _ENTER, _WAIT_TOTAL, _READ, _CLOSE),
)
_CLICK_Y = "    Click    ${other_btn_locator}"
_case(
    "Click X, Click Y, read (two elements, one Click each)",
    _doc(*_OPEN, _CLICK, _CLICK_Y, _READ, _CLOSE),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _CLICK_Y, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "Fill Text + Press Keys Enter twice + read",
    _doc(*_OPEN, _FILL, _ENTER, _ENTER, _READ, _CLOSE),
    [_w("css=#total", _Q)],
    _doc(*_OPEN, _BEFORE_TOTAL, _FILL, _ENTER, _ENTER, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "type, read, Enter, read of the same locator",
    _doc(*_OPEN, _FILL, _READ, _ENTER, "    ${after}=    Get Text    ${total_locator}", _CLOSE),
    [_w("css=#total", _Q)],
    _doc(
        *_OPEN, _BEFORE_TOTAL, _FILL, _READ, _ENTER, _WAIT_TOTAL, "    ${after}=    Get Text    ${total_locator}",
        _CLOSE,
    ),
)
_case(
    "Fill, Log, Press Keys Enter, read",
    _doc(*_OPEN, _CLICK, _FILL, "    Log    typed", _ENTER, _READ, _CLOSE),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _FILL, "    Log    typed", _ENTER, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "Fill, Should, BuiltIn Evaluate, Press Keys Enter, read (other proven kinds are skipped)",
    _doc(*_OPEN, _CLICK, _FILL, "    ${n}=    Evaluate    1", "    Should Be Equal    ${n}    ${1}", _ENTER, _READ, _CLOSE),
    [_W],
    _doc(
        *_OPEN, _BEFORE_TOTAL, _CLICK, _FILL, "    ${n}=    Evaluate    1", "    Should Be Equal    ${n}    ${1}", _ENTER,
        _WAIT_TOTAL, _READ, _CLOSE,
    ),
)
_case(
    "Fill, Enter, Enter on an element that is not the marked one",
    _doc(*_OPEN, _CLICK, _FILL, _ENTER, _ENTER, _READ, _CLOSE),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _FILL, _ENTER, _ENTER, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "type, Enter, read, read of the same locator",
    _doc(*_OPEN, _FILL, _ENTER, _READ, "    ${after}=    Get Text    ${total_locator}", _CLOSE),
    [_w("css=#total", _Q)],
    _doc(
        *_OPEN, _BEFORE_TOTAL, _FILL, _ENTER, _WAIT_TOTAL, _READ, "    ${after}=    Get Text    ${total_locator}",
        _CLOSE,
    ),
)

# R17b: a Press Keys after the first action line is proven only as Enter directly after the typing line on the
# SAME element (two variables holding one locator are one element)
_Q2_HEAD = _HEAD + "${q2_locator}    id=q\n"
_ENTER_Q2 = "    Press Keys    ${q2_locator}    Enter"
_case(
    "Press Keys Enter directly after Fill on an element that is not the marked one",
    _doc(*_OPEN, _CLICK, _FILL, _ENTER, _READ, _CLOSE),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _FILL, _ENTER, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "the same with two variables holding one locator",
    _doc(*_OPEN, _CLICK, _FILL, _ENTER_Q2, _READ, _CLOSE, head=_Q2_HEAD),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _FILL, _ENTER_Q2, _WAIT_TOTAL, _READ, _CLOSE, head=_Q2_HEAD),
)
_case(
    "Press Keys Escape BEFORE the first action line stays unchecked",
    _doc(*_OPEN, "    Press Keys    ${search_locator}    Escape", _CLICK, _READ, _CLOSE),
    [_W],
    _doc(*_OPEN, "    Press Keys    ${search_locator}    Escape", _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE),
)

# 9. R17: steps after the first action line that browser-service does not perform are fine only when proven
_KEY_ENTER = "    Keyboard Key    press    Enter"
for _kw, _fill in (
    ("Fill Text", "    Fill Text    ${search_locator}    laptop"),
    ("Type Text", "    Type Text    ${search_locator}    laptop"),
    ("Fill Secret", "    Fill Secret    ${search_locator}    %{PW}"),
):
    _case(
        f"{_kw} + Keyboard Key press Enter + read",
        _doc(*_OPEN, _fill, _KEY_ENTER, _READ, _CLOSE),
        [_w("css=#total", _Q)],
        _doc(*_OPEN, _BEFORE_TOTAL, _fill, _KEY_ENTER, _WAIT_TOTAL, _READ, _CLOSE),
    )
for _between in (
    "    Log    clicked",
    "    Should Be Equal    ${total_locator}    css=#total",
    "    ${n}=    Evaluate    1 + 1",
    "    ${n}=    BuiltIn.Evaluate    1 + 1",
    "    Get Text    ${other_locator}",
    "    ${o}=    Browser.Get Text    ${other_locator}",
):
    _case(
        f"proven step between the action and the read: {_between.strip()}",
        _doc(*_OPEN, _CLICK, _between, _READ, _CLOSE),
        [_W],
        _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _between, _WAIT_TOTAL, _READ, _CLOSE),
    )
_case(
    "an outside keyword BEFORE the first action line",
    _doc(*_OPEN, "    Keyboard Key    press    Escape", _CLICK, _READ, _CLOSE),
    [_W],
    _doc(*_OPEN, "    Keyboard Key    press    Escape", _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE),
)
_case(
    "a [Teardown] setting is not a step of the body",
    _doc(*_OPEN, _CLICK, _READ, "    [Teardown]    Close Browser"),
    [_W],
    _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, "    [Teardown]    Close Browser"),
)

_ORIGINAL_A = {case_id: original for case_id, original, _, _ in _CASES_A}


def _params_a():
    return [pytest.param(o, w, e, id=i) for i, o, w, e in _CASES_A]


class TestInsertPlacesThePair:
    @pytest.mark.parametrize(("original", "waits", "expected"), _params_a())
    def test_exact_lines_at_exact_positions(self, original, waits, expected):
        assert insert_change_waits(original, waits) == expected

    def test_the_two_lines_have_the_exact_text(self):
        out = insert_change_waits(_BASE, [_W]).split("\n")
        i = out.index(_CLICK)
        assert out[i - 1] == (
            "    ${total_locator_before}=    Run Keyword And Ignore Error    Get Text    ${total_locator}"
        )
        assert out[i + 1] == (
            "    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    "
            "Get Text    ${total_locator}    !=    ${total_locator_before}[1]"
        )
        assert out[i + 2] == _READ

    def test_a_generator_of_waits_is_accepted(self):
        assert insert_change_waits(_BASE, iter([_W])) == _BASE_INSERTED

    def test_one_info_line_per_inserted_pair(self, caplog):
        original, waits, _ = next((o, w, e) for i, o, w, e in _CASES_A if i == "two inline reads after one click")
        with caplog.at_level(logging.INFO, logger=LOGGER):
            insert_change_waits(original, waits)
        signals = [r for r in caplog.records if "signal: change-wait-inserted" in r.getMessage()]
        assert len(signals) == 2
        assert all(r.levelno == logging.INFO for r in signals)
        assert _warnings(caplog) == []


_READ_LOCATOR = "css=#tbodyid >> div.col-lg-4 >> nth=0 >> a.hrefch"

_REAL_HEAD = (
    "*** Settings ***\n"
    "Library    Browser    timeout=30s\n"
    "Library    BuiltIn\n"
    "Library    Collections\n"
    "\n"
    "*** Variables ***\n"
    "${browser}    chromium\n"
    "${headless}    True\n"
    "${url}    https://www.demoblaze.com\n"
)
_REAL_VARS_TAIL = "${first_laptop_name_locator}    css=#tbodyid >> div.col-lg-4 >> nth=0 >> a.hrefch\n"
_REAL_BODY_HEAD = (
    "\n*** Test Cases ***\n"
    "Generated Test\n"
    "    [Documentation]    Auto-generated test case\n"
    "    New Browser    ${browser}    headless=${headless}\n"
    "    New Context    viewport={'width': 1920, 'height': 1080}\n"
    "    New Page    ${url}\n"
)
_REAL_BODY_TAIL = (
    "    ${first_laptop_name}=    Get Text    ${first_laptop_name_locator}\n"
    "    Log    @@ARG@@\n"
    "    Close Browser"
)
# Two real generated files (demoblaze, bench probe p03), inlined as the fixture: CRLF, no trailing newline.
_REAL_60A0 = _crlf(
    _REAL_HEAD
    + "${laptops_category_locator}    a:has-text('Laptops')\n"
    + _REAL_VARS_TAIL
    + _REAL_BODY_HEAD
    + "    Click    ${laptops_category_locator}\n"
    + _REAL_BODY_TAIL.replace("@@ARG@@", "First Laptop Name: ${first_laptop_name}")
)
_REAL_C84F = _crlf(
    _REAL_HEAD
    + "${laptops_link_locator}    xpath=//div/a[3]\n"
    + _REAL_VARS_TAIL
    + _REAL_BODY_HEAD
    + "    # WARNING: locator for 'Laptops link in the left categories sidebar menu' is positional — "
    "may break in a fresh session\n"
    "    Click    ${laptops_link_locator}\n"
    + _REAL_BODY_TAIL.replace("@@ARG@@", "${first_laptop_name}")
)
_REAL_BEFORE = (
    "    ${first_laptop_name_locator_before}=    Run Keyword And Ignore Error    Get Text    "
    "${first_laptop_name_locator}"
)
_REAL_WAIT = (
    "    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    "
    "${first_laptop_name_locator}    !=    ${first_laptop_name_locator_before}[1]"
)
_REAL_READ_LINE = "    ${first_laptop_name}=    Get Text    ${first_laptop_name_locator}"

_REAL_CASES = [
    ("60a0b526", _REAL_60A0, "a:has-text('Laptops')", "    Click    ${laptops_category_locator}"),
    ("c84f4e64", _REAL_C84F, "xpath=//div/a[3]", "    Click    ${laptops_link_locator}"),
]


class TestTheRealFiles:
    @pytest.mark.parametrize(("name", "text", "action", "click"), _REAL_CASES, ids=[c[0] for c in _REAL_CASES])
    def test_the_pair_is_placed_and_nothing_else_changes(self, name, text, action, click):
        out = insert_change_waits(text, [_w(_READ_LOCATOR, action)])
        lines = text.split("\r\n")
        i = lines.index(click)
        j = lines.index(_REAL_READ_LINE)
        expected = lines[:i] + [_REAL_BEFORE] + lines[i:j] + [_REAL_WAIT] + lines[j:]
        assert out == "\r\n".join(expected)
        assert out.count("\n") == out.count("\r\n")  # CRLF kept: no bare LF
        assert not out.endswith("\n")  # still no trailing newline

    def test_the_comment_stays_above_the_before_read(self):
        out = insert_change_waits(_REAL_C84F, [_w(_READ_LOCATOR, "xpath=//div/a[3]")]).split("\r\n")
        i = out.index(_REAL_BEFORE)
        assert out[i - 1].lstrip().startswith("# WARNING")
        assert out[i + 1] == "    Click    ${laptops_link_locator}"


class TestCrlfLastLineIsTheRead:
    def test_both_inserted_lines_end_with_crlf(self):
        original = _CRLF_LAST_READ
        out = insert_change_waits(original, [_W])
        assert not out.endswith("\n")
        assert re.search(r"(?<!\r)\n", out) is None
        lines = out.split("\r\n")
        assert lines[-1] == _READ
        assert lines[-2] == _WAIT_TOTAL
        assert lines[-4] == _BEFORE_TOTAL
        assert lines[-3] == _CLICK


# ---------------------------------------------------------------------------
# A9. A pair already present plus a second, new wait
# ---------------------------------------------------------------------------

class TestAPairIsAlreadyThere:
    def test_only_the_new_pair_is_added(self):
        original = _ORIGINAL_A["two variable reads after one click"]
        w1, w2 = _w("css=#total"), _w("css=#price")
        once = insert_change_waits(original, [w1])
        assert once.count("Wait Until Keyword Succeeds") == 1
        both = insert_change_waits(once, [w1, w2])
        assert both == insert_change_waits(original, [w1, w2])
        assert both.count("Wait Until Keyword Succeeds") == 2
        assert both.count("Get Text") == 6  # 2 reads, 2 before-reads, 2 waits


# ---------------------------------------------------------------------------
# B. Insert — the file stays byte-identical
# ---------------------------------------------------------------------------

R_PARSE = "could not be read as one suite"
R_KEYWORDS = "could define keywords"
R_COUNT = "not one"
R_FOLLOW = "cannot be followed line by line"
R_ACTION = "no action line"
R_READ = "no Get Text"
R_HALF = "only one of its two lines"
R_TIMEOUT = "Robot timeout"
R_REPOINT = "assigned between the first action line and the read"
R_TAKEN = "already assigned"
R_REPEAT = "acted on by several lines other than one Fill/Type line followed by Press Keys Enter"
R_NOT_PERFORMED = "a step after the first action is one browser-service does not perform"


def _blocked(
    blocked: str, control: str, reason: str, case_id: str,
    waits: list | None = None, control_waits: list | None = None,
):
    """A file that must stay as it is, and the control: the same file with the one blocking detail changed."""
    return pytest.param(
        blocked, control, reason,
        waits if waits is not None else [_W],
        control_waits if control_waits is not None else [_W],
        id=case_id,
    )


_NO_ACTION = _doc(*_OPEN, "    Log    nothing to click", _READ, _CLOSE)
_READ_ABOVE = _doc(*_OPEN, _READ, _CLICK, _LOG, _CLOSE)
_OTHER_READ = _doc(*_OPEN, _CLICK, "    ${total}=    Get Text    ${other_locator}", _CLOSE)
_FOR_READ = _doc(
    *_OPEN, _CLICK, "    FOR    ${i}    IN RANGE    1", "        ${total}=    Get Text    ${total_locator}", "    END", _CLOSE,
)
_GROUP_READ = _doc(*_OPEN, _CLICK, "    GROUP    totals", "        ${total}=    Get Text    ${total_locator}", "    END", _CLOSE)
_WITH_KEYWORDS = _BASE + "\n*** Keywords ***\nMy Keyword\n    Log    x\n"
_TWO_TESTS = _BASE + "\nSecond Test\n    Log    other\n"
_ONLY_BEFORE = _BASE_INSERTED.replace(_WAIT_TOTAL + "\n", "")
_ONLY_WAIT = _BASE_INSERTED.replace(_BEFORE_TOTAL + "\n", "")
_PIPE = (
    "| *** Settings *** |\n| Library | Browser |\n\n| *** Test Cases *** |\n| Generated Test |\n"
    "| | Click | id=go |\n| | ${total}= | Get Text | css=#total |\n"
)
_PIPE_CONTROL = (
    "*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nGenerated Test\n"
    "    Click    id=go\n    ${total}=    Get Text    css=#total\n"
)

_OWN_HEAD = _HEAD.replace("${total_locator}    css=#total", "${total}    css=#total")

_BLOCKED_CASES = [
    _blocked(_NO_ACTION, _BASE, R_ACTION, case_id="no action line"),
    _blocked(_READ_ABOVE, _BASE, R_READ, case_id="the read only above the action"),
    _blocked(_OTHER_READ, _BASE, R_READ, case_id="no read of that locator"),
    _blocked(_FOR_READ, _BASE, R_FOLLOW, case_id="the read inside FOR ... END"),
    _blocked(_GROUP_READ, _BASE, R_FOLLOW, case_id="the read inside GROUP ... END"),
    _blocked(_WITH_KEYWORDS, _BASE, R_KEYWORDS, case_id="a *** Keywords *** section"),
    _blocked(_TWO_TESTS, _BASE, R_COUNT, case_id="two test cases"),
    _blocked(_ONLY_BEFORE, _BASE, R_HALF, case_id="only the before-read present"),
    _blocked(_ONLY_WAIT, _BASE, R_HALF, case_id="only the wait present"),
    _blocked(
        _doc(*_OPEN, "    Set Test Variable    ${total_locator}    id=other", _CLICK, _READ, _CLOSE),
        _doc(*_OPEN, "    Log    ${total_locator}", _CLICK, _READ, _CLOSE),
        R_PARSE, case_id="the variable re-pointed by Set Test Variable",
    ),
    _blocked(
        _doc(*_OPEN, _REPOINT, _CLICK, _READ, _CLOSE),
        _doc(*_OPEN, _REPOINT, _CLICK, _READ, _CLOSE),
        R_READ, case_id="the variable re-pointed by Set Variable, bs marked the old value",
        waits=[_w("css=#total")], control_waits=[_w("id=other")],
    ),
    _blocked(
        _doc(*_OPEN, "    VAR    ${total_locator}    css=#total", _CLICK, _READ, _CLOSE),
        _doc(*_OPEN, "    Log    ${total_locator}", _CLICK, _READ, _CLOSE),
        R_PARSE, case_id="the variable re-pointed by VAR",
    ),
    _blocked(
        _doc(*_OPEN, "    ${total_locator}=    Get Variable Value    ${missing}    css=#total", _CLICK, _READ, _CLOSE),
        _doc(*_OPEN, "    ${total_locator}=    Set Variable    css=#total", _CLICK, _READ, _CLOSE),
        R_READ, case_id="a variable assigned from a keyword",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD.replace("${total_locator}    css=#total", "${total_locator}    #total")),
        _BASE, R_READ, case_id="a bare #total variable value",
    ),
    _blocked(
        _doc(*_OPEN, " Click    ${btn_locator}", _READ, _CLOSE), _BASE, R_FOLLOW, case_id="a step indented by one space",
    ),
    _blocked(
        _doc(*_OPEN, "    IF    ${ready}    Click    ${btn_locator}", _READ, _CLOSE), _BASE, R_FOLLOW,
        case_id="the Click inside an inline IF",
    ),
    _blocked(
        _doc(*_OPEN, "    Run Keyword And Continue On Failure    Click    ${btn_locator}", _READ, _CLOSE),
        _BASE, R_ACTION, case_id="the Click under Run Keyword And Continue On Failure",
    ),
    _blocked(
        _doc(*_OPEN, "    SeleniumLibrary.Click    ${btn_locator}", _READ, _CLOSE),
        _BASE, R_ACTION, case_id="another library's SeleniumLibrary.Click",
    ),
    # F1: the read variable re-pointed between the first action line and the read
    _blocked(
        _doc(*_OPEN, _CLICK, _REPOINT, _READ, _CLOSE),
        _doc(*_OPEN, _REPOINT, _CLICK, _READ, _CLOSE),
        R_REPOINT, case_id="the read variable re-pointed between the Click and the read",
        waits=[_w("id=other")], control_waits=[_w("id=other")],
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _REPOINT, _READ, _CLOSE, head=_HEAD.replace("${total_locator}    css=#total\n", "")),
        _doc(*_OPEN, _REPOINT, _CLICK, _READ, _CLOSE, head=_HEAD.replace("${total_locator}    css=#total\n", "")),
        R_REPOINT, case_id="the read variable first assigned between the Click and the read",
        waits=[_w("id=other")], control_waits=[_w("id=other")],
    ),
    _blocked(
        _doc(*_OPEN, _FILL, _REPOINT, _ENTER, _READ, _CLOSE),
        _doc(*_OPEN, _REPOINT, _FILL, _ENTER, _READ, _CLOSE),
        R_REPOINT, case_id="the read variable re-pointed between two action lines",
        waits=[_w("id=other", "id=q")], control_waits=[_w("id=other", "id=q")],
    ),
    # F2: a Robot timeout is not caught by Run Keyword And Ignore Error or Wait Until Keyword Succeeds
    _blocked(
        _doc(*_OPEN, "    [Timeout]    5s", _CLICK, _READ, _CLOSE),
        _doc(*_OPEN, "    [Documentation]    5s", _CLICK, _READ, _CLOSE),
        R_TIMEOUT, case_id="a [Timeout] setting in the test",
    ),
    _blocked(
        _doc(*_OPEN, "    [timeout]    5s", _CLICK, _READ, _CLOSE),
        _doc(*_OPEN, "    [documentation]    5s", _CLICK, _READ, _CLOSE),
        R_TIMEOUT, case_id="a lower-case [timeout] setting in the test",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD.replace("Library    BuiltIn\n", "Library    BuiltIn\nTest Timeout    5s\n")),
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD.replace("Library    BuiltIn\n", "Library    BuiltIn\nDocumentation    5s\n")),
        R_TIMEOUT, case_id="a Test Timeout line in the Settings section",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD.replace("Library    BuiltIn\n", "Library    BuiltIn\nTEST_TIMEOUT    5s\n")),
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD.replace("Library    BuiltIn\n", "Library    BuiltIn\nDocumentation    5s\n")),
        R_TIMEOUT, case_id="TEST_TIMEOUT in the Settings section",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD.replace("Library    BuiltIn\n", "Library    BuiltIn\nTask Timeout    5s\n"),
             section="*** Tasks ***"),
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD.replace("Library    BuiltIn\n", "Library    BuiltIn\nDocumentation    5s\n"),
             section="*** Tasks ***"),
        R_TIMEOUT, case_id="a Task Timeout line in the Settings section",
    ),
    # F6: one definition of "our pair"; a name the assembler already assigned is never reused or silent
    _blocked(
        _doc(
            *_OPEN, "    ${total_before}=    Get Text    ${total}", _CLICK, "    ${total_after}=    Get Text    ${total}",
            "    Should Not Be Equal    ${total_before}    ${total_after}", _CLOSE, head=_OWN_HEAD,
        ),
        _doc(
            *_OPEN, "    ${total_old}=    Get Text    ${total}", _CLICK, "    ${total_after}=    Get Text    ${total}",
            "    Should Not Be Equal    ${total_old}    ${total_after}", _CLOSE, head=_OWN_HEAD,
        ),
        R_TAKEN, case_id="the assembler's own variable has the name the before-read would take",
    ),
    _blocked(
        _BASE_INSERTED.replace("30s    250ms", "10s    250ms"), _BASE, R_HALF,
        case_id="a framework before-read whose wait a repair edited",
    ),
    # F1 (R15): several action lines on the marked element only as one Fill/Type line + Press Keys Enter
    _blocked(
        _doc(*_OPEN, _CLICK, _CLICK, _READ, _CLOSE), _BASE, R_REPEAT, case_id="Click X twice (a toggle that undoes itself)",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _CLICK_Y, _CLICK, _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _CLICK_Y, _READ, _CLOSE),
        R_REPEAT, case_id="Click X, Click Y, Click X",
    ),
    _blocked(
        _doc(*_OPEN, "    Check Checkbox    ${btn_locator}", "    Uncheck Checkbox    ${btn_locator}", _READ, _CLOSE),
        _doc(*_OPEN, "    Check Checkbox    ${btn_locator}", _READ, _CLOSE),
        R_REPEAT, case_id="Check Checkbox then Uncheck Checkbox",
    ),
    _blocked(
        _doc(
            *_OPEN, "    Select Options By    ${btn_locator}    value    a",
            "    Select Options By    ${btn_locator}    value    b", _READ, _CLOSE,
        ),
        _doc(*_OPEN, "    Select Options By    ${btn_locator}    value    a", _READ, _CLOSE),
        R_REPEAT, case_id="Select Options By twice",
    ),
    _blocked(
        _doc(*_OPEN, _FILL, "    Fill Text    ${search_locator}    boots", _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _READ, _CLOSE),
        R_REPEAT, case_id="Fill Text twice", waits=[_w("css=#total", _Q)], control_waits=[_w("css=#total", _Q)],
    ),
    _blocked(
        _doc(*_OPEN, _ENTER, _FILL, _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE),
        R_REPEAT, case_id="Press Keys first, then Fill Text", waits=[_w("css=#total", _Q)],
        control_waits=[_w("css=#total", _Q)],
    ),
    _blocked(
        _doc(*_OPEN, _FILL, _ENTER, "    Fill Text    ${search_locator}    boots", _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE),
        R_REPEAT, case_id="Fill Text, Press Keys Enter, Fill Text", waits=[_w("css=#total", _Q)],
        control_waits=[_w("css=#total", _Q)],
    ),
    _blocked(
        _doc(*_OPEN, _FILL, "    Press Keys    ${search_locator}    Enter    Tab", _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE),
        R_REPEAT, case_id="Press Keys Enter Tab", waits=[_w("css=#total", _Q)], control_waits=[_w("css=#total", _Q)],
    ),
    _blocked(
        _doc(*_OPEN, _FILL, "    Press Keys    ${search_locator}    Tab", _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE),
        R_REPEAT, case_id="Press Keys Tab", waits=[_w("css=#total", _Q)], control_waits=[_w("css=#total", _Q)],
    ),
    _blocked(
        _doc(*_OPEN, _ENTER, _ENTER, _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE),
        R_REPEAT, case_id="Press Keys Enter twice, no Fill", waits=[_w("css=#total", _Q)],
        control_waits=[_w("css=#total", _Q)],
    ),
    # M2: a `...` continuation is the same keys as one line
    _blocked(
        _doc(*_OPEN, _FILL, _ENTER, "    ...    Tab", _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE),
        R_REPEAT, case_id="Press Keys Enter continued with ... Tab", waits=[_w("css=#total", _Q)],
        control_waits=[_w("css=#total", _Q)],
    ),
    # M1: a name the *** Variables *** section defines is taken too
    _blocked(
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD + "${total_locator_before}    0 items\n"),
        _doc(*_OPEN, _CLICK, _READ, _CLOSE, head=_HEAD + "${total_locator_after}    0 items\n"),
        R_TAKEN, case_id="a Variables-section name the before-read would take",
    ),
    # R17: after the first action line only proven kinds of step may run before the read
    _blocked(
        _doc(*_OPEN, _CLICK, "    Keyboard Key    press    Escape", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, "    Log    escape", _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Keyboard Key press Escape after the Click",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, "    Go Back", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, "    Log    back", _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Go Back after the Click",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, "    Reload", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, "    Log    reload", _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Reload after the Click",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, "    Hover    ${other_locator}", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, "    Log    hover", _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Hover after the Click",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, "    Evaluate JavaScript    ${other_locator}    (e) => e.remove()", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, "    Evaluate    1 + 1", _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Evaluate JavaScript after the Click (BuiltIn Evaluate is the control)",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _KEY_ENTER, _READ, _CLOSE),
        _doc(*_OPEN, "    Fill Text    ${btn_locator}    x", _KEY_ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Keyboard Key press Enter after a Click, not after typing",
    ),
    _blocked(
        _doc(*_OPEN, "    Fill Text    ${btn_locator}    x", "    Log    typed", _KEY_ENTER, _READ, _CLOSE),
        _doc(*_OPEN, "    Fill Text    ${btn_locator}    x", _KEY_ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Keyboard Key press Enter after typing but with a step between",
    ),
    _blocked(
        _doc(*_OPEN, "    Fill Text    ${btn_locator}    x", "    Keyboard Key    press    Enter", "    ...    Tab",
             _READ, _CLOSE),
        _doc(*_OPEN, "    Fill Text    ${btn_locator}    x", _KEY_ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Keyboard Key press Enter continued with ... Tab",
    ),
    _blocked(
        _doc(*_OPEN, "    Fill Text    ${btn_locator}    x", "    Keyboard Key    press    Tab", _READ, _CLOSE),
        _doc(*_OPEN, "    Fill Text    ${btn_locator}    x", _KEY_ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Keyboard Key press Tab after typing",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _READ, "    Keyboard Key    press    Escape", _CLOSE),
        _doc(*_OPEN, _CLICK, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="an outside keyword AFTER the read still counts (at or after the first action)",
    ),
    # R17b: NLRF maps `Press Keys` to a click for browser-service, which never presses the key
    _blocked(
        _doc(*_OPEN, _FILL, _CLICK, "    Press Keys    ${search_locator}    Escape", _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _CLICK, "    Log    escape", _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="E3: Fill, Click, Press Keys Escape, read",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _FILL, "    Press Keys    ${pw_locator}    Enter", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Press Keys Enter on another element after Fill",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, "    Click    ${search_locator}", _ENTER, _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Press Keys Enter after a Click, not after typing",
    ),
    _blocked(
        _doc(*_OPEN, _FILL, _CLICK, _ENTER, _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Fill q, Click menu, Press Keys q Enter (the most recent action is the Click)",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _FILL, "    Click    ${search_locator}", "    Log    x", _ENTER, _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, "    Log    x", _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Fill, Click on the same element, Log, Press Keys Enter",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _FILL, "    Keyboard Key    press    Enter", _ENTER, _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, "    Log    x", _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Fill, Keyboard Key Enter, Press Keys Enter (the Keyboard Key is an unproven action between)",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _FILL, "    Press Keys    ${search_locator}    Enter    Tab", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Press Keys Enter Tab (several keys) after Fill on another element",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, "    ...    Tab", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Press Keys Enter continued with ... Tab after Fill on another element",
    ),
    _blocked(
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, "    Press Keys    ${search_locator}    Escape", _READ, _CLOSE),
        _doc(*_OPEN, _CLICK, _FILL, _ENTER, _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Fill, Enter, Escape (another key after a proven Enter)",
    ),
    _blocked(
        _doc(*_OPEN, _FILL, _ENTER, "    Press Keys    ${pw_locator}    Enter", _READ, _CLOSE),
        _doc(*_OPEN, _FILL, _ENTER, _ENTER, _READ, _CLOSE),
        R_NOT_PERFORMED, case_id="Fill q, Enter q, Enter on another element",
        waits=[_w("css=#total", _Q)], control_waits=[_w("css=#total", _Q)],
    ),
    _blocked(_PIPE, _PIPE_CONTROL, R_PARSE, case_id="a pipe-separated file"),
    _blocked("*** Test Cases ***\n\x00", _BASE, R_ACTION, case_id="garbage"),
]


class TestInsertLeavesTheFileAlone:
    @pytest.mark.parametrize(("blocked", "control", "reason", "waits", "control_waits"), _BLOCKED_CASES)
    def test_unchanged_with_one_warning_naming_the_reason(self, blocked, control, reason, waits, control_waits, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(blocked, waits)
        assert out == blocked
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert reason in warnings[0].getMessage()
        assert "Change-wait" in warnings[0].getMessage()

    @pytest.mark.parametrize(("blocked", "control", "reason", "waits", "control_waits"), _BLOCKED_CASES)
    def test_the_control_gets_the_pair(self, blocked, control, reason, waits, control_waits, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(control, control_waits)
        assert out != control
        assert out.count("Wait Until Keyword Succeeds") == 1
        assert _warnings(caplog) == []

    def test_no_waits_returns_the_same_object(self, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(_BASE, []) is _BASE
            assert insert_change_waits(_BASE, None) is _BASE
            assert insert_change_waits(_BASE, iter([])) is _BASE
        assert caplog.records == []
        # control: the same file with a wait gets the pair
        assert insert_change_waits(_BASE, [_W]) != _BASE

    @pytest.mark.parametrize("empty", ["", None])
    def test_empty_text_returns_the_same_object(self, empty, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(empty, [_W]) is empty
        assert caplog.records == []

    def test_a_pair_already_present_is_left_alone_without_a_log(self, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(_BASE_INSERTED, [_W]) == _BASE_INSERTED
        assert caplog.records == []
        # control: the same file without the pair is changed
        assert insert_change_waits(_BASE, [_W]) == _BASE_INSERTED

    def test_half_a_pair_leaves_the_whole_file_even_when_another_wait_could_be_placed(self, caplog):
        original = _ORIGINAL_A["two variable reads after one click"]
        half = insert_change_waits(original, [_w("css=#total")]).replace(_WAIT_TOTAL + "\n", "")
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(half, [_w("css=#total"), _w("css=#price")])
        assert out == half
        assert len(_warnings(caplog)) == 1
        # control: a file with no half pair gets both
        assert insert_change_waits(original, [_w("css=#total"), _w("css=#price")]).count("Wait Until") == 2

    def test_two_waits_that_would_share_one_variable_never_assign_it_twice(self, caplog):
        original = _doc(*_OPEN, _CLICK, _CLICK_Y, _READ, _CLOSE)
        both = [_W, _w("css=#total", "id=stop")]
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(original, both)
        assert out == _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _CLICK_Y, _WAIT_TOTAL, _READ, _CLOSE)
        assert out.count("${total_locator_before}=") == 1
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert R_TAKEN in warnings[0].getMessage()
        # control: each wait alone is placed
        assert insert_change_waits(original, [both[1]]) != original

    def test_one_wait_skipped_the_others_still_placed(self, caplog):
        original = _doc(*_OPEN, _CLICK, _READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(original, [_w("css=#gone"), _W])
        assert out == _doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE)
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert R_READ in warnings[0].getMessage()


_PRICE_READ = "    ${price}=    Get Text    ${price_locator}"
_CLICK_Y_TWICE = _doc(*_OPEN, _CLICK, _CLICK_Y, _CLICK_Y, _READ, _PRICE_READ, _CLOSE)
_REPEAT_MESSAGE = (
    "Change-wait inserter: left the file unchanged — the element of wait {n} is acted on by several lines "
    "other than one Fill/Type line followed by Press Keys Enter (signal: change-wait-refused)"
)


class TestSeveralActionLinesOnlyAsTypeThenEnter:
    def test_one_refused_wait_leaves_the_whole_file_even_when_another_wait_is_fine(self, caplog):
        ok = _w("css=#total", "id=go")             # one Click on ${btn_locator}: placed on its own
        refused = _w("css=#price", "id=stop")      # two Clicks on ${other_btn_locator}
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(_CLICK_Y_TWICE, [ok, refused])
        assert out == _CLICK_Y_TWICE
        assert [r.getMessage() for r in _warnings(caplog)] == [_REPEAT_MESSAGE.format(n=2)]
        # the only signal is the refusal itself (no change-wait-inserted for the OK wait)
        assert [r.getMessage() for r in _signals(caplog)] == [_REPEAT_MESSAGE.format(n=2)]
        # control: the OK wait alone is placed
        assert insert_change_waits(_CLICK_Y_TWICE, [ok]) != _CLICK_Y_TWICE

    def test_the_refused_wait_first_gives_the_same_whole_file_answer(self, caplog):
        ok = _w("css=#total", "id=go")
        refused = _w("css=#price", "id=stop")
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(_CLICK_Y_TWICE, [refused, ok])
        assert out == _CLICK_Y_TWICE
        assert [r.getMessage() for r in _warnings(caplog)] == [_REPEAT_MESSAGE.format(n=1)]

    def test_a_refusal_after_a_pair_is_already_there_is_still_a_refusal(self, caplog):
        placed = insert_change_waits(_CLICK_Y_TWICE, [_w("css=#total", "id=go")])
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(placed, [_w("css=#total", "id=go"), _w("css=#price", "id=stop")])
        assert out == placed
        assert len(_warnings(caplog)) == 1

    @pytest.mark.parametrize(("original", "waits"), [
        pytest.param(_doc(*_OPEN, _CLICK, _CLICK, _READ, _CLOSE), [_W], id="Click twice"),
        pytest.param(_CLICK_Y_TWICE, [_w("css=#price", "id=stop")], id="the second element clicked twice"),
    ])
    def test_a_refused_crlf_file_is_byte_identical(self, original, waits):
        crlf = _crlf(original)
        out = insert_change_waits(crlf, waits)
        assert out == crlf
        assert out.count("\r\n") == out.count("\n")

    def test_a_placed_type_then_enter_crlf_file_keeps_crlf(self):
        original = _crlf(_doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE))
        expected = _crlf(_doc(*_OPEN, _BEFORE_TOTAL, _FILL, _ENTER, _WAIT_TOTAL, _READ, _CLOSE))
        out = insert_change_waits(original, [_w("css=#total", _Q)])
        assert out == expected
        assert out.count("\r\n") == out.count("\n")

    def test_the_pair_goes_above_the_fill_and_above_the_first_read_after_the_last_enter(self):
        original = _doc(*_OPEN, _FILL, _READ, _ENTER, _ENTER, "    ${after}=    Get Text    ${total_locator}", _CLOSE)
        out = insert_change_waits(original, [_w("css=#total", _Q)])
        assert out == _doc(
            *_OPEN, _BEFORE_TOTAL, _FILL, _READ, _ENTER, _ENTER, _WAIT_TOTAL,
            "    ${after}=    Get Text    ${total_locator}", _CLOSE,
        )

    def test_crlf_variants_of_the_press_keys_rule(self):
        e3 = _crlf(_doc(*_OPEN, _FILL, _CLICK, "    Press Keys    ${search_locator}    Escape", _READ, _CLOSE))
        assert insert_change_waits(e3, [_W]) == e3                                   # refused: byte-identical
        placed_in = _crlf(_doc(*_OPEN, _CLICK, _FILL, _ENTER, _READ, _CLOSE))
        placed_out = insert_change_waits(placed_in, [_W])
        assert placed_out == _crlf(_doc(*_OPEN, _BEFORE_TOTAL, _CLICK, _FILL, _ENTER, _WAIT_TOTAL, _READ, _CLOSE))
        assert placed_out.count("\r\n") == placed_out.count("\n")

    def test_the_e3_shape_logs_one_warning_naming_press_keys(self, caplog):
        e3 = _doc(*_OPEN, _FILL, _CLICK, "    Press Keys    ${search_locator}    Escape", _READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(e3, [_W]) == e3
        assert [r.getMessage() for r in _warnings(caplog)] == [
            "Change-wait inserter: left the file unchanged — a step after the first action is one "
            "browser-service does not perform (Press Keys) (signal: change-wait-refused)"
        ]


_NOT_PERFORMED_MESSAGE = (
    "Change-wait inserter: left the file unchanged — a step after the first action is one browser-service "
    "does not perform ({keyword}) (signal: change-wait-refused)"
)


class TestStepsBrowserServiceDoesNotPerform:
    def test_the_exact_warning_names_the_keyword_as_written(self, caplog):
        original = _doc(*_OPEN, _CLICK, "    keyboard_key    PRESS    Escape", _READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(original, [_W])
        assert out == original
        assert [r.getMessage() for r in _warnings(caplog)] == [_NOT_PERFORMED_MESSAGE.format(keyword="keyboard_key")]
        assert _signals(caplog) == [_warnings(caplog)[0]]
        # control: the proven step in its place is placed
        control = insert_change_waits(_doc(*_OPEN, _CLICK, "    Log    x", _READ, _CLOSE), [_W])
        assert control.count("Wait Until Keyword Succeeds") == 1

    def test_one_warning_even_when_several_steps_are_outside(self, caplog):
        original = _doc(*_OPEN, _CLICK, "    Go Back", "    Reload", _READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(original, [_W]) == original
        assert [r.getMessage() for r in _warnings(caplog)] == [_NOT_PERFORMED_MESSAGE.format(keyword="Go Back")]

    def test_one_wait_with_an_outside_step_refuses_the_whole_file(self, caplog):
        # the price wait's action (stop) is after Go Back; the total wait's action (go) is before it
        original = _doc(*_OPEN, _CLICK, "    Go Back", _CLICK_Y, _READ, _PRICE_READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(original, [_w("css=#total", "id=go"), _w("css=#price", "id=stop")])
        assert out == original
        assert len(_warnings(caplog)) == 1
        # control: nothing outside, both placed
        ok = _doc(*_OPEN, _CLICK, "    Log    x", _CLICK_Y, _READ, _PRICE_READ, _CLOSE)
        assert insert_change_waits(ok, [_w("css=#total", "id=go"), _w("css=#price", "id=stop")]).count(
            "Wait Until Keyword Succeeds") == 2

    def test_only_the_waits_asked_for_set_the_boundary(self):
        # Go Back is after the go-Click but BEFORE the stop-Click: only the stop wait is asked for, so it is placed
        original = _doc(*_OPEN, _CLICK, "    Go Back", _CLICK_Y, _PRICE_READ, _CLOSE)
        out = insert_change_waits(original, [_w("css=#price", "id=stop")])
        assert out != original
        assert out.count("Wait Until Keyword Succeeds") == 1

    def test_a_refused_crlf_file_is_byte_identical(self):
        crlf = _crlf(_doc(*_OPEN, _CLICK, "    Go Back", _READ, _CLOSE))
        assert insert_change_waits(crlf, [_W]) == crlf
        # control: the same CRLF file with a proven step is placed
        assert insert_change_waits(crlf.replace("Go Back", "Log    x"), [_W]).count("Wait Until Keyword Succeeds") == 1

    def test_a_placed_crlf_file_keeps_crlf(self):
        original = _crlf(_doc(*_OPEN, "    Fill Text    ${search_locator}    laptop", _KEY_ENTER, _READ, _CLOSE))
        expected = _crlf(_doc(
            *_OPEN, _BEFORE_TOTAL, "    Fill Text    ${search_locator}    laptop", _KEY_ENTER, _WAIT_TOTAL, _READ, _CLOSE,
        ))
        out = insert_change_waits(original, [_w("css=#total", _Q)])
        assert out == expected
        assert out.count("\r\n") == out.count("\n")

    def test_the_frameworks_own_pair_lines_are_not_outside_steps(self):
        placed = insert_change_waits(_doc(*_OPEN, _CLICK, _READ, _CLOSE), [_W])
        assert placed.count("Wait Until Keyword Succeeds") == 1
        # a second wait is added next to the first pair without being refused for it
        two = insert_change_waits(
            placed.replace(_READ, _READ + "\n" + _PRICE_READ), [_W, _w("css=#price", "id=go")])
        assert two.count("Wait Until Keyword Succeeds") == 2


_ATTR = "    ${pressed}=    Get Attribute    ${btn_locator}    aria-pressed"
_OTHER_GETS = (
    ("Get Attribute", _ATTR),
    ("Get Classes", "    ${c}=    Get Classes    ${btn_locator}"),
    ("Get Selected Options", "    ${s}=    Get Selected Options    ${btn_locator}    label"),
    ("Get Element Count", "    ${n}=    Get Element Count    ${btn_locator}"),
    ("Get Url", "    ${u}=    Get Url"),
    ("Get Property", "    ${p}=    Get Property    ${btn_locator}    value"),
    ("Get Element States", "    Get Element States    ${btn_locator}    contains    visible"),
    ("Get Title", "    ${t}=    Get Title"),
    ("Get Checkbox State", "    ${k}=    Get Checkbox State    ${btn_locator}"),
)


class TestOnlyGetTextIsProvenAfterTheFirstAction:
    """R17c: browser-service compares TEXT and NLRF sends every `Get …` keyword to it as a text read, so
    at or after the first action line only `Get Text` is a proven kind (dc13: a Get Attribute after the
    waited read passes today and failed 3/3 with the pair)."""

    @pytest.mark.parametrize(("keyword", "line"), _OTHER_GETS, ids=[k for k, _ in _OTHER_GETS])
    def test_another_get_after_the_first_action_refuses_the_whole_file(self, keyword, line, caplog):
        original = _doc(*_OPEN, _CLICK, line, _READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(original, [_W]) == original
        assert [r.getMessage() for r in _warnings(caplog)] == [_NOT_PERFORMED_MESSAGE.format(keyword=keyword)]
        assert _signals(caplog) == [_warnings(caplog)[0]]
        # control: the same file with Get Text in that place is placed
        control = _doc(*_OPEN, _CLICK, "    ${x}=    Get Text    ${other_locator}", _READ, _CLOSE)
        assert insert_change_waits(control, [_W]).count("Wait Until Keyword Succeeds") == 1

    def test_the_get_after_the_waited_read_refuses_too(self, caplog):
        original = _doc(*_OPEN, _CLICK, _READ, _ATTR, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(original, [_W]) == original
        assert len(_warnings(caplog)) == 1 and "Get Attribute" in _warnings(caplog)[0].getMessage()

    def test_get_attribute_before_the_first_action_line_stays_unchecked(self):
        original = _doc(*_OPEN, _ATTR, _CLICK, _READ, _CLOSE)
        assert insert_change_waits(original, [_W]) == _doc(
            *_OPEN, _ATTR, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE
        )

    def test_get_text_reads_between_the_action_and_the_waited_read_are_placed(self):
        other = "    ${o}=    Get Text    ${other_locator}"
        original = _doc(*_OPEN, _CLICK, other, "    Browser.Get Text    ${other_locator}", _READ, _CLOSE)
        out = insert_change_waits(original, [_W])
        assert out == _doc(
            *_OPEN, _BEFORE_TOTAL, _CLICK, other, "    Browser.Get Text    ${other_locator}", _WAIT_TOTAL, _READ, _CLOSE
        )

    def test_the_dc13_shape_toggle_on_off_then_laptops_then_an_attribute_read_is_refused(self, caplog):
        # click on, click off (the toggle), click Laptops, read the first product, read the toggle's aria-pressed
        original = _doc(*_OPEN, _CLICK, _CLICK, _CLICK_Y, _READ, _ATTR, _CLOSE)
        waits = [_w("css=#total", "id=stop")]
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(original, waits) == original
        assert [r.getMessage() for r in _warnings(caplog)] == [_NOT_PERFORMED_MESSAGE.format(keyword="Get Attribute")]
        # control: without the attribute read the wait for the first product is placed
        control = insert_change_waits(_doc(*_OPEN, _CLICK, _CLICK, _CLICK_Y, _READ, _CLOSE), waits)
        assert control.count("Wait Until Keyword Succeeds") == 1

    def test_a_crlf_file_is_refused_byte_identical_and_the_control_is_placed_in_crlf(self):
        original = _crlf(_doc(*_OPEN, _CLICK, _ATTR, _READ, _CLOSE))
        assert insert_change_waits(original, [_W]) == original
        control = insert_change_waits(original.replace("Get Attribute    ${btn_locator}    aria-pressed", "Get Text    ${other_locator}"), [_W])
        assert control.count("Wait Until Keyword Succeeds") == 1
        assert control.count("\r\n") == control.count("\n")

    def test_the_look_back_of_the_enter_rule_no_longer_skips_another_get(self):
        # Fill, a Get Attribute, Press Keys Enter: the Get Attribute refuses the file (it is not skipped,
        # not proven); with Get Text in its place the Enter is still the Enter after typing and is placed.
        refused = _doc(*_OPEN, _CLICK, _FILL, _ATTR, _ENTER, _READ, _CLOSE)
        assert insert_change_waits(refused, [_W]) == refused
        placed = _doc(*_OPEN, _CLICK, _FILL, "    ${g}=    Get Text    ${other_locator}", _ENTER, _READ, _CLOSE)
        assert insert_change_waits(placed, [_W]).count("Wait Until Keyword Succeeds") == 1


_VISIBLE_WAIT = "    Wait For Elements State    ${total_locator}    visible"


class TestAVisibilityWaitAfterTheActionIsProven:
    """Owner, 2026-10-09 ("Allow it in F1"): `Wait For Elements State` cannot change the page, it only
    waits, so it may follow the first action line. Only that keyword: a sleep, a load-state wait or a
    wrapper around the visibility wait still refuse the whole file."""

    def test_the_pair_goes_around_the_click_and_directly_above_the_read(self):
        original = _doc(*_OPEN, _CLICK, _VISIBLE_WAIT, _READ, _CLOSE)
        assert insert_change_waits(original, [_W]) == _doc(
            *_OPEN, _BEFORE_TOTAL, _CLICK, _VISIBLE_WAIT, _WAIT_TOTAL, _READ, _CLOSE
        )

    def test_a_hidden_wait_on_another_element_is_placed(self):
        hidden = "    Wait For Elements State    ${other_locator}    hidden"
        original = _doc(*_OPEN, _CLICK, hidden, _READ, _CLOSE)
        assert insert_change_waits(original, [_W]) == _doc(
            *_OPEN, _BEFORE_TOTAL, _CLICK, hidden, _WAIT_TOTAL, _READ, _CLOSE
        )

    def test_the_browser_prefix_and_a_timeout_cell_are_placed(self):
        prefixed = "    Browser.Wait For Elements State    ${total_locator}    visible    timeout=10s"
        original = _doc(*_OPEN, _CLICK, prefixed, _READ, _CLOSE)
        assert insert_change_waits(original, [_W]) == _doc(
            *_OPEN, _BEFORE_TOTAL, _CLICK, prefixed, _WAIT_TOTAL, _READ, _CLOSE
        )

    @pytest.mark.parametrize(("keyword", "line"), [
        ("Sleep", "    Sleep    1s"),
        ("Wait For Load State", "    Wait For Load State    networkidle"),
        ("Run Keyword And Ignore Error", "    Run Keyword And Ignore Error    Wait For Elements State    "
                                         "${total_locator}    visible"),
    ], ids=["sleep", "load-state", "wrapped-visibility-wait"])
    def test_other_waits_after_the_click_still_refuse_the_whole_file(self, keyword, line, caplog):
        original = _doc(*_OPEN, _CLICK, line, _READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(original, [_W]) == original
        assert [r.getMessage() for r in _warnings(caplog)] == [_NOT_PERFORMED_MESSAGE.format(keyword=keyword)]

    def test_a_visibility_wait_between_typing_and_enter_still_refuses(self, caplog):
        # The Enter-after-typing rule stays conservative: the wait is not skipped when it looks back.
        wait = "    Wait For Elements State    ${search_locator}    visible"
        original = _doc(*_OPEN, _FILL, wait, _ENTER, _READ, _CLOSE)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(original, [_w("css=#total", _Q)]) == original
        assert [r.getMessage() for r in _warnings(caplog)] == [_NOT_PERFORMED_MESSAGE.format(keyword="Press Keys")]
        # control: the same file without the wait is placed
        control = _doc(*_OPEN, _FILL, _ENTER, _READ, _CLOSE)
        assert insert_change_waits(control, [_w("css=#total", _Q)]).count("Wait Until Keyword Succeeds") == 1

    def test_remove_undoes_it_and_a_second_insert_changes_nothing(self):
        original = _doc(*_OPEN, _CLICK, _VISIBLE_WAIT, _READ, _CLOSE)
        placed = insert_change_waits(original, [_W])
        assert placed != original  # control: there is a pair to undo
        assert remove_change_waits(placed) == original
        assert insert_change_waits(placed, [_W]) == placed


class TestVariablesSectionNameIsTaken:
    def test_the_taken_wait_is_skipped_and_the_others_are_placed(self, caplog):
        head = _HEAD + "${total_locator_before}    0 items\n"
        original = _doc(*_OPEN, _CLICK, _READ, _PRICE_READ, _CLOSE, head=head)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(original, [_w("css=#total"), _w("css=#price")])
        assert out == _doc(
            *_OPEN, _before("price_locator_before", "${price_locator}"), _CLICK, _READ,
            _wait("price_locator_before", "${price_locator}"), _PRICE_READ, _CLOSE, head=head,
        )
        warnings = [r.getMessage() for r in _warnings(caplog)]
        assert len(warnings) == 1 and R_TAKEN in warnings[0]


def _signals(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and "signal:" in r.getMessage()]


class TestSignalOnlyForPairsWritten:
    def test_a_half_pair_for_a_later_wait_logs_no_signal(self, caplog):
        original = _doc(
            *_OPEN, _CLICK, "    ${total_locator_before}=    Run Keyword And Ignore Error    Get Text    ${total_locator}",
            "    ${a}=    Get Text    css=#price", _READ, _CLOSE,
        )
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(original, [_w("css=#price"), _w("css=#total")])
        assert out == original
        assert _signals(caplog) == []
        assert len(_warnings(caplog)) == 1
        # control: the price wait alone is written, and signalled
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(original, [_w("css=#price")]) != original
        assert len(_signals(caplog)) == 1

    def test_a_bad_wait_after_a_good_one_logs_no_signal(self, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(_BASE, [_W, {"read_locator": "css=#total"}])
        assert out == _BASE
        assert _signals(caplog) == []
        assert len(_warnings(caplog)) == 1

    def test_exactly_one_signal_per_pair_written(self, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(_BASE, [_W]) == _BASE_INSERTED
        assert len(_signals(caplog)) == 1


# ---------------------------------------------------------------------------
# The comparison key: browser-service's spelling vs what the file holds
# ---------------------------------------------------------------------------

def _inline(action_cell: str, read_cell: str) -> str:
    return _doc(*_OPEN, f"    Click    {action_cell}", f"    ${{t}}=    Get Text    {read_cell}", _CLOSE)


_KEY_CASES = [
    # (bs read locator, read cell in the file, bs action locator, action cell in the file, pair placed)
    ("#total", "css=#total", "id=go", "id=go", True),
    ("#total", "id=total", "id=go", "id=go", True),
    ("CSS=#total", "css=#total", "id=go", "id=go", True),
    (".title", "css=.title", "id=go", "id=go", True),
    ("#a.b", "css=#a.b", "id=go", "id=go", True),
    ("id=a.b", "id=a.b", "id=go", "id=go", True),
    ("#a.b", "id=a.b", "id=go", "id=go", False),
    ("css=#a.b", "id=a.b", "id=go", "id=go", False),
    ("css=#total", "css=#total", "#go", "css=#go", True),
    ("css=#total", "css=#total", "#go", "css=.go", False),
]


class TestComparisonKey:
    @pytest.mark.parametrize(("read_bs", "read_cell", "action_bs", "action_cell", "placed"), _KEY_CASES)
    def test_bare_and_prefixed_spellings_of_one_element(self, read_bs, read_cell, action_bs, action_cell, placed,
                                                        caplog):
        text = _inline(action_cell, read_cell)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            out = insert_change_waits(text, [_w(read_bs, action_bs)])
        if placed:
            assert out.count("Wait Until Keyword Succeeds") == 1
            assert _warnings(caplog) == []
        else:
            assert out == text
            assert len(_warnings(caplog)) == 1


# ---------------------------------------------------------------------------
# Two waits for one element are one wait
# ---------------------------------------------------------------------------

class TestDuplicateWaits:
    def test_inline_form_writes_one_pair(self, caplog):
        text = _inline("id=go", "css=#total")
        with caplog.at_level(logging.INFO, logger=LOGGER):
            one = insert_change_waits(text, [_w("css=#total", "id=go")])
            caplog.clear()  # the first insert's own signal is not what is counted below
            two = insert_change_waits(text, [_w("css=#total", "id=go"), _w("id=total", "css=#go")])
        assert two == one
        assert two.count("Wait Until Keyword Succeeds") == 1
        assert two.count("${read_before_1}=") == 1
        assert _warnings(caplog) == []
        assert len(_signals(caplog)) == 1

    def test_variable_form_writes_one_pair(self):
        assert insert_change_waits(_BASE, [_W, _w("id=total")]) == _BASE_INSERTED

    def test_a_different_action_is_not_a_duplicate(self):
        # control: same read, another action element -> a second wait, which the shared name then refuses
        original = _doc(*_OPEN, _CLICK, _CLICK_Y, _READ, _CLOSE)
        out = insert_change_waits(original, [_W, _w("css=#total", "id=stop")])
        assert out.count("Wait Until Keyword Succeeds") == 1  # the shared name refused it, it was not deduplicated away
        assert insert_change_waits(original, [_w("css=#total", "id=stop")]) != original


# ---------------------------------------------------------------------------
# F6: our pair is recognised by its forms, whatever the variable is called
# ---------------------------------------------------------------------------

class TestOurPairIsRecognisedByForm:
    _RENAMED = _doc(
        *_OPEN,
        "    ${old_text}=    Run Keyword And Ignore Error    Get Text    ${total_locator}",
        _CLICK,
        "    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    "
        "${total_locator}    !=    ${old_text}[1]",
        _READ, _LOG, _CLOSE,
    )

    def test_a_pair_a_repair_renamed_is_present(self, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(self._RENAMED, [_W]) == self._RENAMED
        assert caplog.records == []
        # control: the same file without the pair gets one
        assert insert_change_waits(_BASE, [_W]) != _BASE

    def test_the_renamed_pair_is_removed_too(self):
        assert remove_change_waits(self._RENAMED) == _BASE

    def test_a_wait_form_whose_variable_has_no_before_read_is_half_a_pair(self, caplog):
        text = self._RENAMED.replace("${old_text}=", "${other_text}=")
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(text, [_W]) == text
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert R_HALF in warnings[0].getMessage()


# ---------------------------------------------------------------------------
# C. Properties over every case in A
# ---------------------------------------------------------------------------

class TestProperties:
    @pytest.mark.parametrize(("original", "waits", "expected"), _params_a())
    def test_a_second_insert_changes_nothing(self, original, waits, expected):
        first = insert_change_waits(original, waits)
        assert insert_change_waits(first, waits) == first

    @pytest.mark.parametrize(("original", "waits", "expected"), _params_a())
    def test_remove_gives_back_the_original(self, original, waits, expected):
        assert remove_change_waits(insert_change_waits(original, waits)) == original

    @pytest.mark.parametrize(("original", "waits", "expected"), _params_a())
    def test_insert_after_remove_gives_the_inserted_text_again(self, original, waits, expected):
        inserted = insert_change_waits(original, waits)
        assert insert_change_waits(remove_change_waits(inserted), waits) == inserted

    @pytest.mark.parametrize(("original", "waits", "expected"), _params_a())
    def test_remove_twice_equals_once(self, original, waits, expected):
        once = remove_change_waits(insert_change_waits(original, waits))
        assert remove_change_waits(once) == once

    @pytest.mark.parametrize(("name", "text", "action", "click"), _REAL_CASES, ids=[c[0] for c in _REAL_CASES])
    def test_the_real_files_round_trip(self, name, text, action, click):
        waits = [_w(_READ_LOCATOR, action)]
        inserted = insert_change_waits(text, waits)
        assert remove_change_waits(inserted) == text
        assert insert_change_waits(inserted, waits) == inserted


# ---------------------------------------------------------------------------
# D. Remove
# ---------------------------------------------------------------------------

_HAND_WAIT = (
    "    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    css=#x    !=    old"
)
_OWN_IGNORE_CLICK = "    Run Keyword And Ignore Error    Click    ${btn_locator}"

_SWAPPED = _doc(*_OPEN, _WAIT_TOTAL, _BEFORE_TOTAL, _CLICK, _READ, _LOG, _CLOSE)
_OTHER_NAME_WAIT = _wait("price_locator_before", "${total_locator}")
_OTHER_CELL_WAIT = _wait("total_locator_before", "${price_locator}")

_REMOVE_STAYS = [
    pytest.param(_BASE, id="a file without a pair"),
    pytest.param(_ONLY_BEFORE, id="only the before-read"),
    pytest.param(_ONLY_WAIT, id="only the wait"),
    pytest.param(_BASE_INSERTED.replace("30s    250ms", "10s    250ms"), id="the timeout edited to 10s"),
    pytest.param(_BASE_INSERTED.replace("30s    250ms", "30s    1s"), id="the interval edited"),
    pytest.param(_BASE_INSERTED.replace(_WAIT_TOTAL, _OTHER_CELL_WAIT), id="the wait reads another locator"),
    pytest.param(_BASE_INSERTED.replace(_WAIT_TOTAL, _OTHER_NAME_WAIT), id="the wait names another variable"),
    pytest.param(_SWAPPED, id="the wait written above its before-read"),
    pytest.param(_doc(*_OPEN, _OWN_IGNORE_CLICK, _READ, _CLOSE), id="the assembler's own Run Keyword And Ignore Error"),
    pytest.param(_doc(*_OPEN, _CLICK, _HAND_WAIT, _READ, _CLOSE), id="a hand-written wait against another value"),
    pytest.param(_BASE_INSERTED.replace("!=    ${total_locator_before}[1]", "!=    ${total_locator_before}[0]"),
                 id="the wait compares another item"),
    pytest.param(_BASE_INSERTED.replace("    !=    ${total_locator_before}[1]", "    ==    ${total_locator_before}[1]"),
                 id="the wait compares with == instead of !="),
    pytest.param(_BASE_INSERTED.replace(_WAIT_TOTAL, _WAIT_TOTAL + "    # kept"), id="a wait line with a comment"),
    pytest.param("*** Test Cases ***\n\x00", id="garbage"),
]


class TestRemove:
    def test_the_control_pair_is_removed(self):
        assert remove_change_waits(_BASE_INSERTED) == _BASE

    @pytest.mark.parametrize("text", _REMOVE_STAYS)
    def test_stays_byte_identical(self, text):
        out = remove_change_waits(text)
        assert out == text
        assert out is text  # nothing to drop returns the same object

    def test_a_pair_inside_other_edits_drops_only_the_pair(self):
        text = _doc(
            *_OPEN, _OWN_IGNORE_CLICK, _BEFORE_TOTAL, _HAND_WAIT, _CLICK, _WAIT_TOTAL, _READ, _LOG, _CLOSE,
        )
        assert remove_change_waits(text) == _doc(*_OPEN, _OWN_IGNORE_CLICK, _HAND_WAIT, _CLICK, _READ, _LOG, _CLOSE)

    def test_the_inline_name_is_removed_too(self):
        text = insert_change_waits(_ORIGINAL_A["inline locators"], [_W])
        assert "read_before_1" in text
        assert remove_change_waits(text) == _ORIGINAL_A["inline locators"]

    def test_a_pair_with_different_separators_than_ours_is_still_exactly_matched_by_cells(self):
        # tabs between the cells hold the same cells; the cells are what is compared
        before = _BEFORE_TOTAL.replace("    Run", "\tRun")
        text = _doc(*_OPEN, before, _CLICK, _WAIT_TOTAL, _READ, _CLOSE)
        assert remove_change_waits(text) == _doc(*_OPEN, _CLICK, _READ, _CLOSE)

    def test_one_leftover_before_read_stays_when_two_befores_share_one_wait(self):
        text = _doc(*_OPEN, _BEFORE_TOTAL, _BEFORE_TOTAL, _CLICK, _WAIT_TOTAL, _READ, _CLOSE)
        out = remove_change_waits(text)
        assert out.count("Get Text") == 2  # one before-read stays, the read itself
        assert remove_change_waits(out) == out

    def test_crlf_lines_leave_with_their_own_line_ends(self):
        text = _crlf(_BASE_INSERTED)
        assert remove_change_waits(text) == _crlf(_BASE)

    @pytest.mark.parametrize("empty", ["", None])
    def test_empty_text_returns_the_same_object(self, empty):
        assert remove_change_waits(empty) is empty

    def test_no_pair_returns_the_same_object(self):
        assert remove_change_waits(_BASE) is _BASE
        # control: a pair is dropped
        assert remove_change_waits(_BASE_INSERTED) is not _BASE_INSERTED


# ---------------------------------------------------------------------------
# E. Neither function ever raises
# ---------------------------------------------------------------------------

class TestNeverRaises:
    @pytest.mark.parametrize("text", ["\x00", "\n\n", "*** Test Cases ***\n\x00", "|", "***", "    Click\n", "\r\n\r\n"])
    def test_garbage_in_both_directions(self, text):
        assert insert_change_waits(text, [_W]) == text
        assert remove_change_waits(text) == text

    @pytest.mark.parametrize(
        "waits",
        [
            [{"read_locator": "css=#total"}],
            [{"action_locator": "id=go"}],
            [None],
            ["css=#total"],
            [{"read_locator": 5, "action_locator": "id=go"}],
            [_W, {"read_locator": "css=#total"}],
        ],
        ids=["no action key", "no read key", "None entry", "a string entry", "a non-text locator", "good then bad"],
    )
    def test_a_bad_wait_leaves_the_file_with_one_warning(self, waits, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER):
            assert insert_change_waits(_BASE, waits) == _BASE
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert warnings[0].exc_info is not None
        # control: the good wait alone is placed
        assert insert_change_waits(_BASE, [_W]) == _BASE_INSERTED

    def test_a_bug_inside_the_insert_leaves_the_file_with_one_warning(self, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER), patch(
            "src.backend.crew_ai.robot_code_normalizer._parse_suite", side_effect=RuntimeError("boom")
        ):
            assert insert_change_waits(_BASE, [_W]) == _BASE
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert warnings[0].exc_info is not None

    def test_a_bug_inside_the_remove_leaves_the_file_with_one_warning(self, caplog):
        with caplog.at_level(logging.INFO, logger=LOGGER), patch(
            "src.backend.crew_ai.robot_code_normalizer._content_cells", side_effect=RuntimeError("boom")
        ):
            assert remove_change_waits(_BASE_INSERTED) == _BASE_INSERTED
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert warnings[0].exc_info is not None
        # control: without the bug the pair is removed
        assert remove_change_waits(_BASE_INSERTED) == _BASE


# ---------------------------------------------------------------------------
# Task 6: a recorded dropdown option locator must survive assembly
# ---------------------------------------------------------------------------

_OPTION_CELL = 'role=option[name="Germany"]'
_OPTION_CODE = (
    "*** Variables ***\n"
    f"${{option_locator}}    {_OPTION_CELL}\n"
    "\n"
    "*** Test Cases ***\n"
    "Generated Test\n"
    "    Click    ${option_locator}\n"
)


class TestMissingOptionLocators:
    def test_a_cell_in_a_variables_line_is_not_missing(self):
        from src.backend.crew_ai.robot_code_normalizer import missing_option_locators
        assert missing_option_locators(_OPTION_CODE, [_OPTION_CELL]) == []

    def test_a_cell_absent_from_the_code_is_missing(self):
        from src.backend.crew_ai.robot_code_normalizer import missing_option_locators
        mangled = _OPTION_CODE.replace('"Germany"', "'Germany'")  # control: the cell is in the unmangled file
        assert missing_option_locators(mangled, [_OPTION_CELL]) == [_OPTION_CELL]

    def test_only_the_absent_cells_are_returned_in_order(self):
        from src.backend.crew_ai.robot_code_normalizer import missing_option_locators
        gone = 'role=option[name="France"]'
        assert missing_option_locators(_OPTION_CODE, [gone, _OPTION_CELL]) == [gone]

    def test_no_cells_means_nothing_is_missing(self):
        from src.backend.crew_ai.robot_code_normalizer import missing_option_locators
        assert missing_option_locators(_OPTION_CODE, []) == []
        assert missing_option_locators(_OPTION_CODE, None) == []

    @pytest.mark.parametrize("body", [
        f"    # Click    {_OPTION_CELL}\n    Click    x\n",  # a comment line inside the test
        f"    Click    x    # {_OPTION_CELL}\n",  # a trailing comment after real cells
        f"    Click    x    #    {_OPTION_CELL}\n",  # a cell after the comment cell is still comment
        f"# {_OPTION_CELL}\n    Click    x\n",  # a comment line at column 0
    ])
    def test_a_cell_only_inside_a_comment_is_missing(self, body):
        from src.backend.crew_ai.robot_code_normalizer import missing_option_locators
        code = "*** Test Cases ***\nGenerated Test\n" + body
        assert missing_option_locators(code, [_OPTION_CELL]) == [_OPTION_CELL]
        # control: the same cell as the step's argument is there
        assert missing_option_locators(code + f"    Click    {_OPTION_CELL}\n", [_OPTION_CELL]) == []

    @pytest.mark.parametrize("cell", ["css=#opt-1", "\\#opt-1", "css=li\\#opt-1"])
    def test_a_hash_inside_a_cell_or_escaped_is_not_a_comment(self, cell):
        from src.backend.crew_ai.robot_code_normalizer import missing_option_locators
        code = f"*** Test Cases ***\nGenerated Test\n    Click    {cell}\r\n"
        assert missing_option_locators(code, [cell]) == []

    def test_the_warning_helper_logs_one_line_per_miss_and_returns_nothing(self, caplog):
        from src.backend.crew_ai.robot_code_normalizer import warn_missing_option_locators
        mangled = _OPTION_CODE.replace('"Germany"', "'Germany'")
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert warn_missing_option_locators(mangled, [_OPTION_CELL, "x=1"]) is None
        lines = [r.getMessage() for r in caplog.records]
        assert lines == [
            f"recorded dropdown option locator missing from the assembled test: {_OPTION_CELL}",
            "recorded dropdown option locator missing from the assembled test: x=1",
        ]

    def test_the_warning_helper_is_silent_when_every_cell_is_there(self, caplog):
        from src.backend.crew_ai.robot_code_normalizer import warn_missing_option_locators
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            warn_missing_option_locators(_OPTION_CODE, [_OPTION_CELL])
            warn_missing_option_locators(_OPTION_CODE, ())
        assert caplog.records == []

    def test_an_exception_in_the_check_logs_a_warning_and_never_raises(self, caplog):
        from src.backend.crew_ai.robot_code_normalizer import warn_missing_option_locators
        with patch("src.backend.crew_ai.robot_code_normalizer.missing_option_locators",
                   side_effect=RuntimeError("boom")), caplog.at_level(logging.WARNING, logger=LOGGER):
            warn_missing_option_locators(_OPTION_CODE, [_OPTION_CELL])
        assert len(caplog.records) == 1
        assert caplog.records[0].exc_info is not None
