"""
Deterministic post-processor for Robot Framework code emitted by the Code Assembler.

Two problems motivate this pass:

1. Parse-level (`#`): Robot Framework treats `#` at the start of a cell as a
   comment marker. A bare CSS selector like `#searchBox` becomes an empty
   string at parse time, and tests fail with
   `locator.fill: Unexpected token "" while parsing css selector ""`.

2. Strategy-level (`.`): Locators without an explicit strategy prefix fall
   back to each library's default strategy. SeleniumLibrary's implicit
   strategy tries id/name/identifier first and may mis-route `.button`;
   Browser Library defaults to CSS but gains nothing from ambiguity either.
   Prefixing with `css=` makes the strategy explicit for both libraries.

This module deterministically prefixes bare CSS selectors (`#id`, `.class`, or combined
forms like `#id.active`, `.btn.primary`, `#id[attr='v']`) with `css=` — but ONLY at
cell positions that are actually locator arguments. Non-locator data such as tag
values, assertion values, or the text argument of `Fill Text` never gets a `css=`.

Scope rules (conservative: no rewrite beats a wrong rewrite):
    - Keyword calls: rewrite only the arg positions declared in _LOCATOR_KEYWORDS.
      Unknown keywords cause the line to be left untouched.
    - Variable declarations (assignment prefix with no recognized keyword):
      `css=` when the variable is plainly a locator (its name, or used as one
      and never as a text), else `\\#`, which is right as a text and as a locator.
      Matches the common pattern `${SEARCH}    #searchBox` in *** Variables *** sections.
    - A text that starts with `#` where the keyword cannot do without it
      (`Should Contain    ${x}    #1234`): `\\#`, or Robot drops it as a comment.
    - Setting markers ([Tags], [Documentation], ...): always skipped.
    - Full-line comments and `...` continuations: preserved verbatim.

Runs AFTER the Code Assembler returns. Complements the prompt guidance in
`library_context/browser_context.py` as a belt-and-suspenders guarantee, since
the LLM occasionally ignores prompt rules.

The same cleanup step also applies thirty-five smaller deterministic rules defined
here: `ensure_browser_timeout`, `strip_redundant_css_prefix`,
`rewrite_visibility_checks_to_wait`, `rewrite_keyword_names`, `rewrite_select_text_reads`,
`rewrite_typed_value_reads`, `rewrite_text_checks_whole_word`, `read_loop_texts`, `rewrite_check_expressions`, `read_short_numbers`,
`drop_empty_names`,
`rewrite_empty_loop_checks`, `guard_collected_lists`, `drop_one_element_reads`,
`rewrite_should_be_true_messages`, `fit_plan_expressions`, `rewrite_row_click_loops`, `rewrite_opening`, `rewrite_dialog_lines`, and with the plan
`type_planned_texts`, `click_to_download`, `read_download_answer`, `refuse_unfound_checks`, `make_upload_file`, `read_box_states`, `check_unread_texts`, `add_value_waits`, `check_texts_as_shown`, `wait_for_sent_requests`,
`use_drag_target`, `bring_drag_into_view`, `leave_number_boxes`, `follow_gone_entries`, `follow_jumps`, `check_lost_numbers`, `drop_made_up_numbers`, `check_download_name`, `check_dialog_message` and `try_ticks_again`.
The org-secret rules have their own section: `link_secret_fields` (right after the keyword names, #166),
`rewrite_secret_fills` (last, #131), `restore_secret_placeholders` (for the repair LLM) and
`typed_secret_names` (the workflow's secret-not-typed signal).

Two further public functions are not part of that cleanup step:
`insert_change_waits` puts a before-read and a never-failing wait around a read
browser-service marked as changed by an earlier action, and
`remove_change_waits` is its exact inverse. `insert_change_waits` runs after
generation and after every dryrun repair; `remove_change_waits` hands the repair
LLM and the learning system the test without the pair. `remove_row_click_guard`
does the same for the three lines `rewrite_row_click_loops` writes and for the waits of `add_value_waits`, `check_unread_texts`
and `wait_for_sent_requests`.
`demanded_words` tells the user's page which words of a message `check_unread_texts` took from the page.
`remove_tab_switches` hands learning the test without the lines that move it to another tab.
`note_page_counts` runs last of all, on the finished test: a comment above each
count check whose number is the page's and not the request's.

Referenced by:
    src.backend.services.dryrun_service.extract_and_normalize_robot_code
    src.backend.services.dryrun_service.validate_and_repair
        (insert_change_waits after every repair, remove_change_waits and remove_row_click_guard before it)
    src.backend.services.workflow_service.run_agentic_workflow
        (insert_change_waits after generation, typed_secret_names and note_page_counts after the gate)
    src.backend.services.workflow_service._stream_docker_execution
        (remove_change_waits, remove_row_click_guard and remove_tab_switches for the learning hand-off)

Depends on:
    src.backend.core.pass_quality
        (check_pass_quality, norm_locator, the ROW_CLICK_* guard lines, the value-wait lines, PAGE_COUNT_NOTE — standard library only)
"""

import ast
import builtins
import io
import logging
import re
import sys
import tokenize
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from itertools import pairwise
from keyword import iskeyword

from src.backend.core.pass_quality import (
    _COUNTERS,
    _OPERATORS,
    ITEM_IN_VIEW,
    LEAVE_NUMBER_BOX,
    PAGE_COUNT_NOTE,
    REQUEST_WAIT,
    REQUEST_WAIT_SCRIPT,
    ROW_CLICK_CHECK,
    ROW_CLICK_FLAG,
    ROW_CLICK_FLAG_OFF,
    ROW_CLICK_FLAG_ON,
    ROW_CLICK_LINES,
    TARGET_IN_VIEW,
    TICK_KEYWORDS,
    TRY_TICK,
    UNFOUND_MESSAGE,
    UNREAD_TEXT_MESSAGE,
    _whole_numbers,
    check_pass_quality,
    held_check,
    is_tried_tick,
    is_value_wait,
    norm_locator,
)

logger = logging.getLogger(__name__)


# A cell qualifies as a bare CSS selector when it starts with `#` or `.` followed
# by a CSS identifier character. Anchoring on the start is enough: a cell can
# legitimately contain CSS combinators with single spaces (e.g. `#id > .child`)
# because RF cell boundaries require 2+ spaces or a tab, so single spaces live
# inside one cell. Enumerating all valid CSS syntax in a regex would be brittle;
# start-of-cell anchoring avoids that and still rejects comments like `# note`
# (space after `#` fails the second-char test).
_BARE_CSS_RE = re.compile(r"^[#.][A-Za-z_]")
# A value Robot would read as a comment (`# words` after a space is one).
_HASH_VALUE_RE = re.compile(r"#\S")
# A variable name that says the value is a locator.
_LOCATOR_NAME_RE = re.compile(r"locator|selector|xpath|css|(?:^|[_ ])loc(?:$|[_ ])", re.IGNORECASE)

# Robot Framework cell boundary: two-or-more spaces, or one-or-more tabs (a lone
# tab is a valid RF separator — see the tab-separated-cells test). Possessive
# quantifiers (\s{2,}+ / \t++) make every quantifier non-backtracking, so the
# match runs in linear time (verified: 0.017ms on an 80k-char whitespace run)
# with a matched language identical to the original `(\s{2,}|\t+)`.
#
# NOTE: SonarCloud python:S5852 flags this as a polynomial-ReDoS hotspot. That
# is a false positive — it fires on the `|` alternation regardless of the
# possessive quantifiers that make backtracking impossible, and the alternation
# is unavoidable (tab separators need their own branch). Resolve it by marking
# the hotspot "Safe" in SonarCloud, not by removing tab support.
_CELL_SPLIT_RE = re.compile(r"(\s{2,}+|\t++)")

# Variable-assignment prefix: a cell that is exactly a scalar/list/dict variable
# (`${x}`, `@{list}`, `&{dict}`) with an optional trailing `=`. Used to detect
# lines of the form `${x}=    Keyword    ...` or `${X}    value` in Variables.
# Possessive quantifiers ([^}]++ / \s*+) make this non-backtracking: the prior
# `\s*=?\s*$` tail could take seconds on a long whitespace run that fails the
# end-anchor (a ReDoS reachable from LLM-generated input); possessive forms run
# in linear time with an identical matched language (verified by fuzzing).
_ASSIGN_PREFIX_RE = re.compile(r"^[$@&]\{[^}]++\}\s*+=?\s*+$")

# Setting markers. When these are the first cell of a line, the rest of the line
# holds literal values, never locators — never rewrite.
_SETTING_MARKERS = frozenset({
    "[tags]", "[documentation]", "[arguments]", "[setup]", "[teardown]",
    "[timeout]", "[template]", "[return]",
})

# re.sub patterns for what Robot ignores when it compares names: one space or
# underscore, or a run of them.
_SPACE_UNDERSCORE = r"[\s_]"
_SPACE_UNDERSCORE_RUN = r"[\s_]+"

# Browser's Type Text and Type Secret, as _canon_keyword spells them.
_TYPE_TEXT = "type text"
_TYPE_SECRET = "type secret"


def _canon_keyword(name: str) -> str:
    """Canonicalize an RF keyword cell: lowercase, single-space between words,
    library prefix stripped. RF itself is case- and space-insensitive for keyword
    names, so `Fill Text`, `fill_text`, and `fill  text` all map to `fill text`.
    """
    stripped = re.sub(_SPACE_UNDERSCORE_RUN, " ", name.strip().lower())
    # Strip library prefix (e.g., "browser.click" -> "click"). A leading `.` is
    # a bare CSS selector — not a library prefix — so guard against that.
    if "." in stripped and not stripped.startswith("."):
        stripped = stripped.rsplit(".", 1)[-1].strip()
    return stripped


# Keyword -> tuple of 0-indexed argument positions that accept a locator.
# Any argument at a position NOT listed here (e.g., the text arg at position 1
# of Fill Text) is left untouched. Keywords not in this dict cause the whole
# line to skip keyword-path rewriting (see normalize_robot_code for the variable-
# declaration fallback).
_LOCATOR_KEYWORDS: dict[str, tuple[int, ...]] = {
    # Browser Library (Playwright-based)
    "click": (0,),
    "click with options": (0,),
    "fill text": (0,),
    "fill secret": (0,),
    _TYPE_TEXT: (0,),
    _TYPE_SECRET: (0,),
    "check checkbox": (0,),
    "uncheck checkbox": (0,),
    "select options by": (0,),
    "hover": (0,),
    "focus": (0,),
    "press keys": (0,),
    "get text": (0,),
    "get attribute": (0,),
    "get property": (0,),
    "get style": (0,),
    "get element": (0,),
    "get elements": (0,),
    "get element count": (0,),
    "get element states": (0,),
    "get select options": (0,),
    "wait for elements state": (0,),
    "scroll to element": (0,),
    "upload file by selector": (0,),
    # SeleniumLibrary
    "click element": (0,),
    "click button": (0,),
    "click link": (0,),
    "click image": (0,),
    "input text": (0,),
    "input password": (0,),
    "select checkbox": (0,),
    "unselect checkbox": (0,),
    "select from list by label": (0,),
    "select from list by index": (0,),
    "select from list by value": (0,),
    "mouse over": (0,),
    "mouse out": (0,),
    "submit form": (0,),
    "choose file": (0,),
    "upload file": (0,),
    "set input files": (0,),
    "clear element text": (0,),
    "scroll element into view": (0,),
    "wait until element is visible": (0,),
    "wait until element is enabled": (0,),
    "wait until element is not visible": (0,),
    "wait until element contains": (0,),
    "wait until page contains element": (0,),
    "wait until page does not contain element": (0,),
    "element should be visible": (0,),
    "element should be enabled": (0,),
    "element should be disabled": (0,),
    "element should contain": (0,),
    "element should not contain": (0,),
    "element should not be visible": (0,),
    "element text should be": (0,),
    "page should contain element": (0,),
    "page should not contain element": (0,),
    "get webelement": (0,),
    "get webelements": (0,),
    "get element attribute": (0,),
    # Two-locator keywords
    "drag and drop": (0, 1),
}
# Keywords that fail without their first two arguments: a `#…` cell there is a text, not a comment.
_TWO_TEXT_KEYWORDS = frozenset({
    "fill text", _TYPE_TEXT, "input text", "element should contain", "element should not contain",
    "element text should be", *(f"should {check}" for check in (
        "contain", "not contain", "be equal", "not be equal", "be equal as strings", "not be equal as strings",
        "start with", "not start with", "end with", "not end with", "match", "not match", "match regexp",
        "not match regexp")),
})
# Calls that are whole with one value: a `#…` cell after it is a comment. In every other call it stays a value, because
# a lost one can make a check pass on a broken page (`Split String    ${x}    #order`).
_ONE_VALUE_KEYWORDS = re.compile(r"set variable|evaluate|get length|convert to .+")
# Keywords that run another one: the place of its name.
_NAME_OF_THE_KEYWORD_RUN = {
    "run keyword": 0, "run keyword and return status": 0, "run keyword and ignore error": 0, "run keyword and return": 0,
    "run keyword and continue on failure": 0, "run keyword and warn on failure": 0, "run keyword and expect error": 1,
    "run keyword if": 1, "run keyword unless": 1, "if": 1, "wait until keyword succeeds": 2,
}
# The Browser assertion operators that compare with a text.
_ASSERTION_OPERATORS = frozenset({
    "==", "equal", "equals", "should be", "!=", "inequal", "should not be", "*=", "contains", "not contains",
    "^=", "starts", "should start with", "$=", "ends", "should end with", "matches",
})


# Browser Library's import default is `timeout=10s` (verified against the runner
# image's libdoc, Browser 19.14.2). Every timeout in the bench failure corpus is
# exactly 10000ms, and 0 of 797 generated tests set a timeout, so the default
# stands everywhere. 30s is a ceiling, not a wait: `get_timeout()` returns it as an
# upper bound and Playwright proceeds the instant the element is actionable, so
# passing runs are unaffected.
#
# The import is the only lever that reaches navigation: `New Page(url, wait_until)`
# has no timeout parameter and accounts for 26 of 33 navigation-timeout failures.
_BROWSER_TIMEOUT = "30s"

# Matches ONLY a bare `Library  Browser` import — the line must end right after the
# library name. An import that already carries arguments (`timeout=`, `AS`, or
# anything else) is left untouched, which makes the injection idempotent across the
# dryrun repair path's second pass. `Browser.Playwright` is a different library and
# is excluded by the end-of-line anchor. `\r` is captured so CRLF files survive.
#
# The casing is asymmetric on purpose — measured in the runner image, not assumed:
#   `library    Browser`  imports fine (the SETTING name is case-insensitive)
#   `Library    browser`  dies with ModuleNotFoundError: No module named 'browser'
#                         (the LIBRARY name is a Python module — case-sensitive)
# The separator is RF's cell rule (2+ spaces or a tab), the same rule _CELL_SPLIT_RE
# encodes below. `Library Browser` with one space is not an import at all — RF reads
# it as a setting literally named "Library Browser" and errors — so it is left alone
# rather than rewritten into something equally broken.
# Possessive quantifiers per this module's convention (see _CELL_SPLIT_RE): every
# quantifier is non-backtracking, so the match is linear regardless of input.
_BARE_BROWSER_IMPORT_RE = re.compile(
    r"^((?i:Library)(?:[ \t]{2,}+|\t++)Browser)[ \t]*+(\r?)$", re.MULTILINE
)


def ensure_browser_timeout(robot_code: str) -> str:
    """Emit `timeout=30s` on a bare `Library    Browser` import.

    Deterministic rather than a prompt rule: an assembler instruction would cost
    tokens on every run and be honoured inconsistently.

    Leaves the code unchanged when the import already carries any argument, when
    the import is absent, or when the suite uses SeleniumLibrary.

    Args:
        robot_code: The Robot Framework source as a string.

    Returns:
        The same string with the timeout argument appended to a bare Browser import.
    """
    if not robot_code:
        return robot_code

    injected, count = _BARE_BROWSER_IMPORT_RE.subn(
        rf"\1    timeout={_BROWSER_TIMEOUT}\2", robot_code
    )
    if count:
        logger.info(f"Browser timeout: set timeout={_BROWSER_TIMEOUT} on the Browser import")
    return injected


# Robot Framework locator strategies that the identify stage and the assembler
# both emit. A cell of the form `css=<strategy>=value` is the assembler applying
# the "always prefix CSS selectors with css=" prompt rule to a locator that
# already carries a strategy prefix. The result is never valid CSS — Playwright
# rejects it with `Unexpected token "=" while parsing css selector` — so the
# redundant `css=` is always safe to drop.
#
# The strategy name must sit immediately after `css=` and be followed by `=`,
# which is what keeps genuine CSS untouched: `css=[data-x=y]` starts with `[`,
# `css=input[id=foo]` starts with `input`, and `css=idx=5` fails because `id`
# is not followed by `=`. `css=` is included in the alternation because
# `css=css=#foo` is the same mistake applied to an already-css locator.
#
# `(?:css=)+` consumes the WHOLE run of prefixes in one match, which single
# `css=` could not: `re.subn` does not rescan replaced text, so stripping only
# the outermost left the next `css=` preceded by `=`, where the boundary rule
# below rejects it — `css=css=id=searchBox` came out as `css=id=searchBox`,
# still not valid CSS. The repetition is greedy and the lookahead still has to
# hold after it, so backtracking leaves exactly one `css=` when the locator
# underneath is genuinely css: `css=css=css=#foo` -> `css=#foo`, while
# `css=css=css=xpath=//tbody/tr` -> `xpath=//tbody/tr`.
#
# The match must also START a cell — line start, or immediately after a Robot
# cell separator (tab, or two spaces). A stacked prefix is only ever the first
# thing in the locator cell; the same sequence further in is part of a value
# that was written correctly, and rewriting it silently changes what the test
# selects. `css=[data-value="css=id=x"]` and `xpath=//div[@a="css=id=y"]` are
# both valid and are both left alone by the boundary requirement — the run
# length makes no difference to that, `css=[data-value="css=css=id=x"]` is
# left alone for the same reason.
_REDUNDANT_CSS_PREFIX_RE = re.compile(
    r"(?:^|(?<=\t)|(?<= {2}))(?:css=)+(?=(?:id|xpath|text|role|data-testid|css)=)",
    re.MULTILINE,
)


def strip_redundant_css_prefix(robot_code: str) -> str:
    """Drop a `css=` prefix that was stacked onto an already-prefixed locator.

    Deterministic counterpart to the prompt carve-out in
    `library_context/browser_context.py`: the prompt lowers how often the model
    makes this mistake, this guarantees the mistake never reaches the runner.
    The `robot --dryrun` gate cannot cover it — dryrun validates keyword names
    and arity without resolving selectors, so `css=id=searchBox` passes the gate
    and fails only at runtime.

    Scope note — this does not walk cells the way `normalize_robot_code` does,
    because it does not need to: `css=<strategy>=` is not valid CSS, not a
    valid Robot locator and not plausible prose, so a bare match is far less
    ambiguous than the bare `#` that forces the cell walk there. It does still
    require the match to START a cell, which is where a stacked prefix can
    only ever appear. Mid-cell the same sequence is part of a value that was
    already written correctly, and rewriting it would silently change what the
    test selects — `css=[data-value="css=id=x"]` is valid CSS and
    `xpath=//div[@a="css=id=y"]` is a valid xpath.

    What the boundary rule still cannot separate is a cell that is genuinely
    prose yet starts with the sequence, e.g. a `[Documentation]` value of
    exactly `css=id=foo`. Telling that from a locator needs the row's keyword,
    which is the cell walk. Accepted: generated output does not contain it.

    Args:
        robot_code: The Robot Framework source as a string.

    Returns:
        The same string with every `css=<strategy>=` collapsed to `<strategy>=`.
        Returns the input unchanged when it contains no `css=` at all.
    """
    if not robot_code or "css=" not in robot_code:
        return robot_code

    stripped, cells = _REDUNDANT_CSS_PREFIX_RE.subn("", robot_code)
    if cells:
        # One match can now carry several prefixes, so the match count is
        # locators, not prefixes. Every character the pattern removes belongs
        # to a `css=` — the boundary alternatives and the lookahead are all
        # zero-width — so the length delta divides exactly into the real total.
        dropped = (len(robot_code) - len(stripped)) // len("css=")
        logger.info(
            f"Locator normalizer: dropped {dropped} redundant `css=` prefix(es) "
            f"from {cells} already-prefixed locator(s)"
        )
    return stripped


# Get Element States operator cells, with case, spaces and underscores removed as
# Robot Framework does when converting them, mapped to the Wait For Elements State
# state that means the same thing for a `visible` check. `contains hidden` is not
# here on purpose: a missing element reports only `detached`, yet
# `Wait For Elements State    hidden` passes for it.
_VISIBILITY_OPERATORS = {"contains": "visible", "*=": "visible", "notcontains": "hidden"}

# The `validate` operator takes a Python expression over the states list. Browser's own
# libdoc gives `Get Element States    h1    validate    value & visible` as the way to fail
# on an invisible element (data/libdocs/browser.json), so the assembler emits it — and it is
# the same check as `contains visible`. Only this exact expression converts: every other one
# either returns a value, names another state, or says something a single
# Wait For Elements State cannot. At most one ordinary space may sit either side of `&`
# (`value&visible` is the same Python expression); a space inside a word, a non-breaking space
# or a form feed is not the idiom and stays unchanged. Case is kept — `VISIBLE` is not a state
# Get Element States itself accepts.
_VALIDATE_VISIBLE_RE = re.compile(r"value ?& ?visible")

# Keywords that run another keyword and swallow or retry its failure. A check
# inside one of the file's own keywords can be reached through them, and there a
# 30s wait instead of a ~1s check changes the outcome (a probe that used to
# return False quickly now waits, or flips to True when the element is late).
# `Run Keyword And Continue On Failure` is left out on purpose: the failure still
# fails the test, so a longer wait there only removes false failures.
_ERROR_CATCHING_WRAPPERS = frozenset({
    "run keyword and return status",
    "run keyword and ignore error",
    "run keyword and expect error",
    "run keyword and warn on failure",
    "wait until keyword succeeds",
})

# Section names Robot Framework recognizes that can never define a keyword. Anything
# else — a Keywords/Keyword header (any case, singular/plural, with or without a
# trailing "*"), an empty name, or an unrecognized/localized header — is treated as
# "could define keywords": a `Language:` setting can make an unfamiliar spelling a
# valid, localized Keywords header, so an unrecognized name is not proof it isn't one.
_NON_KEYWORD_SECTIONS = frozenset({
    "Settings", "Setting", "Variables", "Variable",
    "Test Cases", "Test Case", "Tasks", "Task", "Comments", "Comment",
})


def _section_header_name(line: str) -> str | None:
    """Return the normalized name of a section-header line, or None when the line
    is not a header.

    Robot Framework recognizes a line as a section header when its first cell
    starts with `*` (`*** Settings ***`, `*Keywords`, `| *** Variables *** |`, ...),
    regardless of case, of how many `*` follow, and of whether pipe or space
    separation is used; a trailing cell after the header cell does not matter.
    This returns that first cell with its leading/trailing `*` and spaces
    stripped, internal whitespace collapsed to single spaces, and title-cased —
    what this comparison needs, not a claim that it is Robot's own normalization.
    """
    if line[:1] == "|" and line[:2].strip() == "|":
        cell = line.split("|")[1].strip()
    else:
        cell = _CELL_SPLIT_RE.split(line)[0]
    if not cell.startswith("*"):
        return None
    return " ".join(cell.split()).strip("* ").title()


def _names_keyword(line: str, first_part: str, keyword: str) -> bool:
    """True when a non-indented line's name is (or could resolve to) `keyword`.

    `keyword` is given the way Robot compares names: lowercase, no spaces, no
    underscores (`getelementstates`). Robot picks the separator format per line,
    so a pipe-separated definition (`| Get Element States | ... |`) can mix
    legally with space-separated steps elsewhere in the same file; there the name
    is the first pipe cell, not the whole line. Robot also matches an
    embedded-argument name (`Get ${what} States`) against the literal call, so
    `${...}` segments are treated as a wildcard — greedily, so a custom embedded
    regex containing `}` can only over-match, never under-match.
    """
    if line[:1] == "|" and line[:2].strip() == "|":
        cell = line.split("|")[1].strip()
        if not cell:
            return False
        name = cell
    else:
        name = first_part
    if not name:
        return False
    canon = re.sub(_SPACE_UNDERSCORE, "", name.casefold())
    pattern = ".*".join(re.escape(piece) for piece in re.split(r"\$\{.*\}", canon))
    return re.fullmatch(pattern, keyword) is not None


# Robot's tokenizer splits physical lines on more than "\n" — also a lone "\r"
# (one not paired into "\r\n"), and the rarer separator characters below. A
# section header that lands after one of those, glued onto whatever line we
# split on "\n", would be invisible to a header scan — meaning the section
# state (and every guard gated on it) could end up wrong in the direction that
# matters: rewriting a call Robot would actually resolve to the file's own
# keyword.
_OTHER_LINEBREAK_CHARS = "\r\v\f\x1c\x1d\x1e\x85" + chr(0x2028) + chr(0x2029)


@dataclass(frozen=True)
class _FileGuard:
    """What a rewrite must know about the whole file before it changes one line.

    own_keywords: which of the asked-for keyword names the file defines itself.
        Robot resolves such a call to the file's own keyword before any library.
    catches_errors: the file has a `TRY`, or its own keywords together with an
        error-catching wrapper — a changed check there can be caught and turn
        into a pass/fail flip or a stall the line cannot see.
    unsafe_section_state: the file holds a line break Robot honours but a "\n"
        split does not, so section state cannot be trusted anywhere in it.
    """

    own_keywords: frozenset[str]
    catches_errors: bool
    unsafe_section_state: bool


def _scan_file_guard(robot_code: str, keywords: tuple[str, ...]) -> _FileGuard:
    """Scan the whole file once for the facts every Robot-code rewrite guards on.

    `keywords` are names in `_names_keyword` form. When section state is unsafe
    (see `_OTHER_LINEBREAK_CHARS`), the own-keyword check falls back to every
    non-indented line regardless of section, and the TRY/wrapper check treats the
    file as if it had a Keywords section, since a hidden header could be one.
    """
    unsafe_section_state = any(
        c in robot_code.replace("\r\n", "\n") for c in _OTHER_LINEBREAK_CHARS
    )
    own = set()
    has_try = False
    has_keywords_section = False
    has_catching_wrapper = False
    in_non_keyword_section = False
    for line in robot_code.split("\n"):
        section_name = _section_header_name(line)
        if section_name is not None:
            in_non_keyword_section = section_name in _NON_KEYWORD_SECTIONS
            if not in_non_keyword_section:
                has_keywords_section = True
        stripped = line.lstrip()
        if stripped.startswith("#") or stripped.startswith("..."):
            continue
        parts = _CELL_SPLIT_RE.split(line)
        cells = [i for i, p in enumerate(parts) if p and not _CELL_SPLIT_RE.fullmatch(p)]
        # A non-indented line names a test or a keyword. Robot resolves a keyword name
        # to the file's own keyword before any library, ignoring case, spaces and
        # underscores, and also matching an embedded-argument name or a pipe-separated
        # definition. Only a section that could define a keyword counts: a
        # *** Variables *** entry is `${name}    value`, a non-indented line whose first
        # cell is an embedded-argument wildcard that over-matches every keyword name;
        # a test, a setting and a comment cannot define keywords either. An
        # unrecognized header might be a localized Keywords header, so it counts as
        # "could". When section state is unsafe, the section is ignored entirely.
        if unsafe_section_state or not in_non_keyword_section:
            for keyword in keywords:
                if keyword not in own and _names_keyword(line, parts[0], keyword):
                    own.add(keyword)
        # parts[0] is empty only for an indented line; anything else is a
        # section header or a test/keyword name, never a step.
        if not cells or parts[0]:
            continue
        first = 0
        while first < len(cells) and _ASSIGN_PREFIX_RE.match(parts[cells[first]]):
            first += 1
        if first < len(cells):
            step_keyword = parts[cells[first]]
            if step_keyword.strip() == "TRY":
                has_try = True
            elif _canon_keyword(step_keyword) in _ERROR_CATCHING_WRAPPERS:
                has_catching_wrapper = True
    return _FileGuard(
        own_keywords=frozenset(own),
        catches_errors=has_try or (
            has_catching_wrapper and (has_keywords_section or unsafe_section_state)
        ),
        unsafe_section_state=unsafe_section_state,
    )


def rewrite_visibility_checks_to_wait(robot_code: str) -> str:
    """Rewrite `Get Element States    <loc>    contains    visible` and
    `Get Element States    <loc>    validate    value & visible` to
    `Wait For Elements State    <loc>    visible` (`not contains` -> `hidden`).

    `Get Element States` looks for the element for only 250ms and retries its
    assertion for `retry_assertions_for` (1s); the Browser import's `timeout`
    never applies to it, so a visibility check right after a page-changing
    action fails before the element appears. `Wait For Elements State` waits
    under the library timeout. It is a plain keyword with fixed arguments, so
    Robot resolves its arguments once (backslash escapes survive) and dryrun
    still checks them — `Wait For Condition` does neither.

    Only an indented step that is exactly that check is rewritten; anything
    whose meaning could change is left alone: an assigned result (WFES returns
    nothing), any state other than lowercase `visible`, any operator other than
    `contains`/`not contains` (except `validate` with exactly `value & visible`,
    which converts), any extra cell except a `message=` without `{}`
    placeholders (WFES formats the message with only selector/function/timeout)
    and a trailing comment, wrapped calls, settings, comments and continuation
    lines. Every other `validate` expression is left alone.

    The whole file is left unchanged when it catches errors around code the
    line cannot see: a `TRY` block, or its own keywords together with an
    error-catching wrapper. There a longer wait can turn a caught failure into
    a pass/fail flip or a 30s stall. It is also left unchanged when the file
    defines its own keyword named `Get Element States`, in a Keywords section,
    under a header this function cannot name as a non-keyword section, or before
    the first header — Robot resolves that name to the file's own keyword before
    the Browser library, so rewriting the call would swap in a different
    keyword. Idempotent.

    Args:
        robot_code: The Robot Framework source as a string.

    Returns:
        The same string with matching lines rewritten. Returns the input
        unchanged when it contains no "element states" text (fast path).
    """
    if not robot_code:
        return robot_code
    lower = robot_code.lower()
    if "element states" not in lower and "element_states" not in lower:
        return robot_code

    guard = _scan_file_guard(robot_code, ("getelementstates",))
    rewrote = 0
    out_lines = []
    for line in robot_code.split("\n"):
        stripped = line.lstrip()
        if stripped.startswith(("#", "...")):
            out_lines.append(line)
            continue

        parts = _CELL_SPLIT_RE.split(line)
        cells = [i for i, p in enumerate(parts) if p and not _CELL_SPLIT_RE.fullmatch(p)]
        # parts[0] is empty only for an indented line; anything else is a
        # section header or a test/keyword name, never a step.
        if not cells or parts[0]:
            out_lines.append(line)
            continue

        first = 0
        while first < len(cells) and _ASSIGN_PREFIX_RE.match(parts[cells[first]]):
            first += 1
        if first or len(cells) < 4:
            out_lines.append(line)
            continue

        keyword_idx, _, operator_idx, state_idx = cells[:4]
        keyword_cell = parts[keyword_idx]
        if _canon_keyword(keyword_cell) != "get element states":
            out_lines.append(line)
            continue

        operator = re.sub(_SPACE_UNDERSCORE_RUN, "", parts[operator_idx].lower())
        state_cell = parts[state_idx]
        if operator == "validate":
            target_state = (
                "visible" if _VALIDATE_VISIBLE_RE.fullmatch(state_cell.strip()) else None
            )
        else:
            target_state = _VISIBILITY_OPERATORS.get(operator)
            if state_cell.strip() != "visible":
                target_state = None
        if target_state is None:
            out_lines.append(line)
            continue

        extras_ok = True
        for i in cells[4:]:
            cell = parts[i].strip()
            if cell.startswith("#"):
                break
            if not cell.startswith("message=") or "{" in cell or "}" in cell:
                extras_ok = False
                break
        if not extras_ok:
            out_lines.append(line)
            continue

        name = keyword_cell.strip()
        prefix = (
            name.rsplit(".", 1)[0].strip() + "."
            if "." in name and not name.startswith(".")
            else ""
        )
        parts[keyword_idx] = f"{prefix}Wait For Elements State"
        # The whole cell becomes the state: for `contains`/`not contains` the cell is already
        # `visible`, but a `validate` cell is the expression `value & visible`. Replacing the
        # stripped content keeps any whitespace the cell carries.
        parts[state_idx] = state_cell.replace(state_cell.strip(), target_state, 1)
        # Cells sit at even indices with their separators between them, so the
        # separator in front of the operator is the part just before it.
        del parts[operator_idx - 1 : operator_idx + 1]
        out_lines.append("".join(parts))
        rewrote += 1

    if not rewrote:
        return robot_code
    if guard.own_keywords:
        logger.info(
            f"Visibility check normalizer: left {rewrote} Get Element States line(s) "
            "unchanged — the file defines its own keyword of that name, which Robot "
            "resolves ahead of the Browser library"
        )
        return robot_code
    if guard.catches_errors:
        logger.info(
            f"Visibility check normalizer: left {rewrote} Get Element States line(s) "
            "unchanged — the file catches errors (TRY, or its own keywords under an "
            "error-catching wrapper), where a longer wait could change the outcome"
        )
        return robot_code
    logger.info(
        f"Visibility check normalizer: rewrote {rewrote} Get Element States "
        "line(s) to Wait For Elements State"
    )
    return "\n".join(out_lines)


# ---------------------------------------------------------------------------
# Reads that cannot see what the test just did to the same element:
# rewrite_select_text_reads and rewrite_typed_value_reads. Both follow each
# test top to bottom, so they share one reader of the suite.
# ---------------------------------------------------------------------------

_TEST_SECTIONS = frozenset({"Test Cases", "Test Case", "Tasks", "Task"})
_VARIABLE_SECTIONS = frozenset({"Variables", "Variable"})
_SETTING_SECTIONS = frozenset({"Settings", "Setting"})

# A test that uses one of these is left alone by both rewrites: a step inside a
# branch or a loop may run zero, one or many times, so it cannot be followed
# line by line. Robot only recognizes these markers in upper case. (`VAR` is
# refused for the whole file instead — see _SCOPED_SETTERS.)
_UNFOLLOWED_MARKERS = frozenset({
    "FOR", "WHILE", "IF", "ELSE IF", "ELSE", "END", "TRY", "EXCEPT", "FINALLY",
    "BREAK", "CONTINUE", "RETURN", "GROUP",
})

# A file where a content cell anywhere names one of these keywords (compared
# lower-cased without spaces or underscores, anywhere in the cell), or is
# exactly `VAR` (Robot only recognizes it in upper case), is left alone as a
# whole by both rewrites. The scoped setters and `Import Variables` / `Import
# Resource` set variables beyond the line they sit on, and `Set Selector
# Prefix` changes the element every later selector names, in later tests too —
# as a step, as a wrapper's argument, in the file's own keyword, in another
# test, in a setup, or as a Python call inside `Evaluate` — so no test-by-test
# reading can tell which element a locator names when a read runs.
_SCOPED_SETTERS = ("settestvariable", "settaskvariable", "setsuitevariable",
                   "setglobalvariable", "setlocalvariable",
                   "importvariables", "importresource", "setselectorprefix")

_BROWSER_PREFIXES = frozenset({"", "browser"})
_BUILTIN_PREFIXES = frozenset({"", "builtin"})

# One cell that is exactly one scalar variable, e.g. `${dropdown_locator}`.
_SCALAR_CELL_RE = re.compile(r"\$\{([^{}]+)\}")
# Anything that is still a variable after resolution: the value is unknown.
_ANY_VARIABLE_RE = re.compile(r"[$@&%]\{")
# Every `${name}` / `@{name}` / `&{name}` / `%{name}` in a line, and every `$name`
# inside an evaluated expression (`Should Be True    $x == 'a'`).
_VARIABLE_REF_RE = re.compile(r"[$@&%]\{([^{}]*)\}")
_EXPRESSION_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
# A variable reference inside another one (`${a${b}}`): a name Robot computes at run time.
_NESTED_VARIABLE_RE = re.compile(r"[$@&%]\{[^{}]*[$@&%]\{")
# A *** Variables *** entry's name cell with a plain name: `${x}`, `@{x}`, `&{x}`, `${x: str}`, `${x}=`.
_VARIABLE_ENTRY_RE = re.compile(r"([$@&])\{([^{}]+)\}\s*=?")
# A leading assignment cell, capturing the variable name.
_ASSIGNED_NAME_RE = re.compile(r"[$@&]\{([^}]+)\}")
# `id=x` and `css=#x` name the same element when x is a plain CSS identifier (no
# `.`: `css=#a.b` is id `a` with class `b`, `id=a.b` is id `a.b`). A bare `#x` is
# not listed: normalize_robot_code turns a locator `#x` into `css=#x`, and
# _canon_locator does the same for one it left as `\#x` (also read as a text).
_ID_LOCATOR_RE = re.compile(r"(?:id=|css=#)([A-Za-z_][\w-]*)")


def _canon_variable(name: str) -> str:
    """A variable name the way Robot compares it: case, spaces and underscores ignored."""
    return re.sub(_SPACE_UNDERSCORE, "", name.lower())


def _keyword_prefix(cell: str) -> str:
    """The library prefix of a keyword cell (`Browser.Get Text` -> `browser`), or ''."""
    name = cell.strip()
    if "." in name and not name.startswith("."):
        return re.sub(_SPACE_UNDERSCORE, "", name.rsplit(".", 1)[0].lower())
    return ""


def _canon_locator(value: str | None) -> str | None:
    """A resolved locator in a form where `id=x`, `css=#x` and `#x` compare equal."""
    if value is None:
        return None
    text = value.strip()
    text = f"css={text}" if text.startswith("#") else text
    match = _ID_LOCATOR_RE.fullmatch(text)
    return f"id={match.group(1)}" if match else text


def _mentions_variable(text: str, canon: str) -> bool:
    """True when `text` holds a braced reference whose name compares equal to
    `canon` — `${x}`, `@{x}`, `&{x}`, `%{x}`, also `${x}[0]`, `${x.attr}`, `${x + 1}` or
    `${ X }` — or `$x` in an expression, and whenever it holds a variable
    nested inside another (`${x${EMPTY}}`), whose name may resolve to `x`. It
    does not see a name Robot builds from text (`@x`, `RF_VAR_x`, `\\x24x`,
    `${vars}[x]`); the select rewrite allows only its check, a Log and a close
    after the read for that reason. Over-matching only makes a rewrite skip,
    never fire."""
    if _NESTED_VARIABLE_RE.search(text):
        return True
    for ref in _VARIABLE_REF_RE.findall(text):
        if canon in (_canon_variable(ref), _canon_variable(re.split(r"[^\w\s]", ref, maxsplit=1)[0])):
            return True
    return any(_canon_variable(name) == canon for name in _EXPRESSION_VAR_RE.findall(text))


def _resolve(cell: str, state: dict[str, str | None]) -> str | None:
    """The literal a cell stands for: the cell itself, or the known value of a
    whole-cell `${var}`; None when it cannot be known without running the test."""
    match = _SCALAR_CELL_RE.fullmatch(cell)
    if match:
        return state.get(_canon_variable(match.group(1)))
    return None if _ANY_VARIABLE_RE.search(cell) else _without_hash_escape(cell)


def _without_hash_escape(cell: str) -> str:
    """`#x` for the `\\#x` that normalize_robot_code writes: what the keyword gets."""
    return cell[1:] if cell.startswith("\\#") else cell


@dataclass
class _Step:
    """One line of a test body that a rewrite may read or change."""

    line_no: int
    parts: list[str]
    eol: str
    assigns: list[str]
    scalar_assign: bool
    keyword_idx: int | None
    keyword: str
    prefix: str
    arg_idx: list[int]
    args: list[str]
    setting: bool
    continued: bool = False


@dataclass
class _Test:
    steps: list[_Step]
    line_nos: list[int]
    followable: bool = True
    name_row_template: bool = False
    name_row_step: bool = False


@dataclass
class _Suite:
    lines: list[str]
    variables: dict[str, str | None]
    settings_line_nos: list[int]
    tests: list[_Test]


def _content_cells(parts: list[str]) -> list[int]:
    """Indices of the content cells of a split line, up to a comment cell."""
    cells = []
    for i, part in enumerate(parts):
        if not part or _CELL_SPLIT_RE.fullmatch(part):
            continue
        if part.lstrip().startswith("#"):
            break
        cells.append(i)
    return cells


def _line_content(line: str) -> str:
    """A line's content cells joined, without separators or a trailing comment."""
    parts = _CELL_SPLIT_RE.split(line)
    return " ".join(parts[i] for i in _content_cells(parts))


def _parse_step(line_no: int, line: str, eol: str) -> _Step | None:
    """One indented test-body line as a _Step, or None when this reader cannot
    read it as one: no separator before its first cell (Robot reads a line
    indented by one space as a NEW test), no keyword after its assignments
    (`${x}=` alone, its keyword on the next `...` line), a typed assignment
    (`${x: str}=`: Robot assigns `${x}`), or a nested or item assignment
    target (`${a${b}}=`, `${x}[0]=`: Robot assigns, it never calls a keyword)."""
    parts = _CELL_SPLIT_RE.split(line)
    cells = _content_cells(parts)
    # parts[0] is empty only for a properly indented line.
    if parts[0] or not cells:
        return None
    first = 0
    assigns = []
    while first < len(cells) and _ASSIGN_PREFIX_RE.match(parts[cells[first]]):
        name = _ASSIGNED_NAME_RE.match(parts[cells[first]]).group(1)
        if ":" in name:
            return None  # a typed assignment: Robot strips the type, so `${x: str}=` re-points `${x}`
        assigns.append(_canon_variable(name))
        first += 1
    if first == len(cells):
        return None
    if not first and is_tried_tick([parts[i].strip() for i in cells]):
        first = len(TRY_TICK)  # the step is the tick inside
    head = parts[cells[first]].strip()
    if re.match(r"[$@&%]\{", head):
        return None  # a nested or item assignment target: Robot assigns it, so its name is not a keyword
    setting = head.startswith("[") and head.endswith("]")
    return _Step(
        line_no=line_no, parts=parts, eol=eol, assigns=assigns,
        scalar_assign=len(assigns) == 1 and parts[cells[0]].lstrip().startswith("${"),
        keyword_idx=None if setting else cells[first],
        keyword=head.lower() if setting else _canon_keyword(head),
        prefix="" if setting else _keyword_prefix(head),
        arg_idx=cells[first + 1:],
        args=[parts[i].strip() for i in cells[first + 1:]],
        setting=setting,
    )


def _read_variable(line: str, variables: dict[str, str | None], last: str | None) -> str | None:
    """Record one *** Variables *** line; return the base name it defined (for `...`).

    A list (`@{x}`), a dict (`&{x}`) or a typed value (`${x: str}`) makes the
    base name `x` unknown, and so does any later definition of it: Robot keeps
    the first of `${x}` / `@{x}`, and `${x}` then names that list."""
    parts = _CELL_SPLIT_RE.split(line)
    cells = [parts[i].strip() for i in _content_cells(parts)]
    if not cells:
        return last
    if cells[0].startswith("..."):
        if last is not None:
            variables[last] = None  # a value continued on a `...` line is not one plain literal
        return last
    match = _VARIABLE_ENTRY_RE.fullmatch(cells[0])
    if not match:
        return None
    name = _canon_variable(match.group(2).split(":", 1)[0])
    values = [_without_hash_escape(cell) for cell in cells[1:]]
    if name in variables or match.group(1) != "$" or ":" in match.group(2):
        variables[name] = None  # defined twice, or not one plain scalar: which value `${x}` has is unknown
    elif not values:
        variables[name] = ""
    elif len(values) == 1 and not _ANY_VARIABLE_RE.search(values[0]) and "\\" not in values[0]:
        variables[name] = values[0]
    else:
        variables[name] = None
    return name


def _holds_template(cells: list[str]) -> bool:
    """True when one of the cells is Robot's `[Template]` setting (any case, spaces or underscores)."""
    return any(re.sub(_SPACE_UNDERSCORE, "", cell.lower()) == "[template]" for cell in cells)


def _parse_suite(robot_code: str) -> _Suite | None:
    """Read the suite as a top-to-bottom list of tests, or None when this reader
    cannot be trusted with the file: a pipe-separated line, a template, a line
    break Robot honours that a "\\n" split does not (`_OTHER_LINEBREAK_CHARS`),
    a *** Variables *** entry whose name holds another variable (`${a${b}}`:
    Robot defines a name this reader cannot compute), or — on any line of any
    section — a scoped setter, `Import Variables`, `Import Resource`, `Set
    Selector Prefix` or `VAR` (`_SCOPED_SETTERS`). A test is read but marked
    not followable when it holds
    a control structure or `[Template]`, when its name line carries more than
    the name or a `...` line continues its name line (Robot runs that as the
    test's first step), when an unindented `...` line follows (Robot continues
    the previous step with it: it starts no test), or when any other body line
    is not a step this reader can read (`_parse_step`: an assignment-only line,
    a typed assignment, a nested or item assignment target, a line Robot reads
    as a new test)."""
    if any(c in robot_code.replace("\r\n", "\n") for c in _OTHER_LINEBREAK_CHARS):
        return None
    lines = robot_code.split("\n")
    variables: dict[str, str | None] = {}
    settings_line_nos: list[int] = []
    tests: list[_Test] = []
    section = None
    current = None
    last_variable = None
    for line_no, raw in enumerate(lines):
        line, eol = (raw[:-1], "\r") if raw.endswith("\r") else (raw, "")
        if line.startswith("|") and line[:2].strip() == "|":
            return None
        header = _section_header_name(line)
        if header is not None:
            section, current, last_variable = header, None, None
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = _CELL_SPLIT_RE.split(line)
        content = [parts[i].strip() for i in _content_cells(parts)]
        if any(setter in re.sub(_SPACE_UNDERSCORE, "", cell.lower()) for cell in content for setter in _SCOPED_SETTERS):
            return None
        if "VAR" in content:
            return None
        if section in _SETTING_SECTIONS:
            settings_line_nos.append(line_no)
            if _canon_keyword(_CELL_SPLIT_RE.split(stripped)[0]) in ("test template", "task template"):
                return None
        elif section in _VARIABLE_SECTIONS:
            if re.match(r"[$@&]\{", content[0]) and not _VARIABLE_ENTRY_RE.fullmatch(content[0]):
                return None  # a name built from another variable: which name Robot defines is unknown here
            last_variable = _read_variable(line, variables, last_variable)
        elif section in _TEST_SECTIONS:
            if not line[:1].isspace():
                if content[0] == "...":
                    if current is not None:
                        current.followable = False  # Robot continues the previous step with it, even unindented
                        if not current.steps:
                            current.name_row_step = True
                            current.name_row_template |= _holds_template(content[1:])  # it continues the name row
                    continue
                current = _Test(steps=[], line_nos=[])
                tests.append(current)
                if len(content) > 1:
                    current.followable = False  # Robot runs the rest of a test-name line as its first step
                    current.name_row_step = True
                    current.name_row_template = _holds_template(content[1:])
                continue
            if current is None:
                continue
            current.line_nos.append(line_no)
            if stripped.startswith("..."):
                if current.steps:
                    current.steps[-1].continued = True
                else:
                    current.followable = False  # it continues the test-name line: Robot runs it as the first step
                    current.name_row_step = True
                    current.name_row_template |= _holds_template(content[1:])
                continue
            step = _parse_step(line_no, line, eol)
            if step is None:
                current.followable = False  # a line this reader cannot read as a step (see _parse_step)
                continue
            if (step.keyword == "[template]"
                    or (step.keyword_idx is not None and step.parts[step.keyword_idx].strip() in _UNFOLLOWED_MARKERS)):
                current.followable = False
            current.steps.append(step)
    return _Suite(lines=lines, variables=variables, settings_line_nos=settings_line_nos, tests=tests)


def _follow(test: _Test, variables: dict[str, str | None]) -> list[list[str | None]]:
    """Each step's arguments resolved with the variables as they stand when the step runs."""
    state = dict(variables)
    resolved_steps = []
    for step in test.steps:
        resolved = [_resolve(arg, state) for arg in step.args]
        resolved_steps.append(resolved)
        for name in step.assigns:
            state[name] = None
        if (len(step.assigns) == 1 and step.keyword == "set variable" and step.prefix in _BUILTIN_PREFIXES
                and len(step.args) == 1 and not step.continued):
            state[step.assigns[0]] = resolved[0]
    return resolved_steps


def _rebuild(step: _Step, keyword: str, *, insert_after_locator: str | None = None,
             replace_second_arg: str | None = None) -> str:
    """The step's line with its keyword renamed (library prefix kept) and one cell
    inserted after the locator or the second argument replaced; separators kept."""
    parts = list(step.parts)
    name = parts[step.keyword_idx].strip()
    prefix = name.rsplit(".", 1)[0].strip() + "." if "." in name and not name.startswith(".") else ""
    parts[step.keyword_idx] = parts[step.keyword_idx].replace(name, prefix + keyword, 1)
    if replace_second_arg is not None:
        cell = parts[step.arg_idx[1]]
        parts[step.arg_idx[1]] = cell.replace(cell.strip(), replace_second_arg, 1)
    if insert_after_locator is not None:
        locator_idx = step.arg_idx[0]
        parts[locator_idx + 1:locator_idx + 1] = [parts[locator_idx - 1], insert_after_locator]
    return "".join(parts) + step.eol


def _apply_rewrites(robot_code: str, suite: _Suite, rewrites: dict[int, str],
                    guard_keywords: tuple[str, ...], label: str, noun: str, target: str) -> str:
    """Apply line rewrites unless a whole-file guard says the file must stay as it is."""
    if not rewrites:
        return robot_code
    guard = _scan_file_guard(
        robot_code, tuple(re.sub(_SPACE_UNDERSCORE, "", k.lower()) for k in guard_keywords)
    )
    count = len(rewrites)
    if guard.own_keywords:
        own = ", ".join(k for k in guard_keywords if re.sub(_SPACE_UNDERSCORE, "", k.lower()) in guard.own_keywords)
        logger.info(
            f"{label}: left {count} {noun} unchanged — the file defines its own "
            f"keyword ({own}), which Robot resolves ahead of the Browser library"
        )
        return robot_code
    if guard.catches_errors:
        logger.info(
            f"{label}: left {count} {noun} unchanged — the file catches errors (TRY, "
            "or its own keywords under an error-catching wrapper), where a check that "
            "can now fail could change the outcome"
        )
        return robot_code
    lines = list(suite.lines)
    for line_no, text in rewrites.items():
        lines[line_no] = text
    logger.info(f"{label}: rewrote {count} {noun} to {target}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Keyword names: a model that copies SeleniumLibrary names gets the Browser
# keyword with the same meaning. First in the chain, so every rewrite below
# (the org-secret ones above all) reads Browser names only.
# ---------------------------------------------------------------------------

# Old name (lower case, no spaces) -> the Browser call: a number is that argument of the old call, a text is a new cell.
# Only calls that mean the same argument by argument; the rest stays for `robot --dryrun` to refuse.
_OLD_CALLS: dict[str, tuple[str | int, ...]] = {
    **dict.fromkeys(("clickelement", "clickbutton", "clicklink", "clickimage"), ("Click", 0)),
    **dict.fromkeys(("inputtext", "inputpassword"), ("Fill Text", 0, 1)),
    **dict.fromkeys(("choosefile", "uploadfile", "setinputfiles"), ("Upload File By Selector", 0, 1)),
    "clearelementtext": ("Clear Text", 0),
    "selectcheckbox": ("Check Checkbox", 0),
    "unselectcheckbox": ("Uncheck Checkbox", 0),
    "selectfromlistbylabel": ("Select Options By", 0, "label", 1),
    "selectfromlistbyvalue": ("Select Options By", 0, "value", 1),
    "selectfromlistbyindex": ("Select Options By", 0, "index", 1),
    "mouseover": ("Hover", 0),
    "scrollelementintoview": ("Scroll To Element", 0),
    "doubleclickelement": ("Click With Options", 0, "clickCount=2"),
    "getwebelement": ("Get Element", 0),
    "getwebelements": ("Get Elements", 0),
    "getlocation": ("Get Url",),
    "reloadpage": ("Reload",),
    "closeallbrowsers": ("Close Browser", "ALL"),
    **{name: ("Wait For Elements State", 0, state) for name, state in {
        "elementshouldbevisible": "visible", "waituntilelementisvisible": "visible",
        "elementshouldnotbevisible": "hidden", "waituntilelementisnotvisible": "hidden",
        "elementshouldbeenabled": "enabled", "waituntilelementisenabled": "enabled",
        "elementshouldbedisabled": "disabled",
        "pageshouldcontainelement": "attached", "waituntilpagecontainselement": "attached",
        "pageshouldnotcontainelement": "detached", "waituntilpagedoesnotcontainelement": "detached",
    }.items()},
    "elementshouldcontain": ("Get Text", 0, "contains", 1),
    "elementshouldnotcontain": ("Get Text", 0, "not contains", 1),
    "elementtextshouldbe": ("Get Text", 0, "==", 1),
    "titleshouldbe": ("Get Title", "==", 0),
    "locationshouldbe": ("Get Url", "==", 0),
    "locationshouldcontain": ("Get Url", "contains", 0),
}
# An argument given by its SeleniumLibrary name: Browser's arguments have other names.
_OLD_NAMED_ARGUMENT_RE = re.compile(
    r"(?:locator|password|file_path|modifier|clear|expected|message|ignore_case|error|url|title)=")
# What `Click With Options` takes and `Click` does not.
_CLICK_OPTION_RE = re.compile(r"(?:clickCount|delay|position_x|position_y|force|noWaitAfter|trial)=")
# `Click Button    Submit`: SeleniumLibrary looks for an id, a name or the words, Browser for a <Submit> tag.
_BARE_WORDS_RE = re.compile(r"[A-Za-z][\w -]*")
# A locator Browser cannot read (Playwright raises on each): a SeleniumLibrary strategy with `:`, or one that is no
# Playwright engine (`name=q`). `id=`, `css=` and `xpath=` mean the same in both, in lower case only (`ID=q` raises).
_SELENIUM_LOCATOR_RE = re.compile(
    r"(?!(?:id|css|xpath)\s*=)(?i:id|name|identifier|class|tag|css|xpath|dom|link|partial ?link|data|jquery|sizzle|default)"
    r"\s*[:=]")
_STRING_KEYWORDS = frozenset({
    "converttolowercase", "converttouppercase", "converttotitlecase", "encodestringtobytes", "decodebytestostring",
    "formatstring", "getlinecount", "splittolines", "getline", "getlinescontainingstring", "getlinesmatchingpattern",
    "getlinesmatchingregexp", "getregexpmatches", "replacestring", "replacestringusingregexp", "removestring",
    "removestringusingregexp", "splitstring", "splitstringfromright", "splitstringtocharacters", "fetchfromleft",
    "fetchfromright", "generaterandomstring", "getsubstring", "stripstring", "shouldbestring", "shouldnotbestring",
    "shouldbeunicodestring", "shouldbebytestring", "shouldbelowercase", "shouldbeuppercase", "shouldbetitlecase",
})
# With any other import a keyword name may be that library's.
_KNOWN_LIBRARIES = frozenset({
    "Browser", "SeleniumLibrary", "BuiltIn", "Collections", "String", "DateTime", "OperatingSystem", "Process", "XML",
    "Dialogs", "Screenshot",
})


def _squash(name: str) -> str:
    return re.sub(_SPACE_UNDERSCORE, "", name.lower())


def _replace_call(step: _Step, cells: list[str]) -> str:
    """The step's line with the cells from its keyword to its last argument replaced; assignments, indent and a
    trailing comment are kept."""
    end = (step.arg_idx or [step.keyword_idx])[-1] + 1
    separator = step.parts[step.keyword_idx + 1] if step.arg_idx else "    "
    return "".join(step.parts[:step.keyword_idx]) + separator.join(cells) + "".join(step.parts[end:]) + step.eol


def _is_templated(test: _Test) -> bool:
    """Robot runs every row of a templated test as the template's arguments."""
    return test.name_row_template or any(step.setting and _squash(step.keyword) == "[template]" for step in test.steps)


def _line_cells(line: str) -> list[str]:
    """A line's content cells, stripped."""
    parts = _CELL_SPLIT_RE.split(line)
    return [parts[i].strip() for i in _content_cells(parts)]


def _old_call_line(step: _Step, resolved: list[str | None]) -> str | None:
    """The step's line with the Browser call, or None when it is no old call or would change its meaning."""
    if step.keyword == "click" and step.prefix in _BROWSER_PREFIXES and any(map(_CLICK_OPTION_RE.match, step.args[1:])):
        return _rebuild(step, "Click With Options")
    call = _OLD_CALLS.get(_squash(step.keyword))
    if call is None or step.prefix not in ("", "browser", "seleniumlibrary"):
        return None
    wanted = sum(isinstance(cell, int) for cell in call)
    args, extra = step.args[:wanted], step.args[wanted:]
    timeout = (len(extra) == 1 and _squash(step.keyword).startswith("waituntil")
               and ("=" not in extra[0] or extra[0].startswith("timeout=")))
    if (len(args) < wanted or (extra and not timeout) or any(_OLD_NAMED_ARGUMENT_RE.match(arg) for arg in args)
            or any(arg.startswith("text=") for arg in args[1:])
            or (len(call) > 1 and call[1] == 0 and (
                _BARE_WORDS_RE.fullmatch(resolved[0] or args[0]) or _SELENIUM_LOCATOR_RE.match(resolved[0] or "")))):
        return None
    cells = [args[cell] if isinstance(cell, int) else cell for cell in call]
    return _replace_call(step, [("Browser." if step.prefix == "browser" else "") + cells[0], *cells[1:], *extra])


def rewrite_keyword_names(robot_code: str) -> str:
    """Write a SeleniumLibrary call as the Browser call with the same meaning (`Click Element    id=a` ->
    `Click    id=a`), `Library    SeleniumLibrary` as `Library    Browser`, and import `String` when one of its
    keywords is used. A `Click` with an option it does not have (`clickCount=2`) becomes `Click With Options`.

    The library of every generated test is Browser, so an old name fails `robot --dryrun` and costs a repair call.
    `_OLD_CALLS` maps argument by argument. Left alone, for the dryrun to refuse: another number of arguments, an
    argument given by its SeleniumLibrary name, bare words or a SeleniumLibrary strategy (`name=q`, `id:q`; also held by
    a variable) as a locator, a name the table does not hold, a continued
    line, a call inside a `Run Keyword …` or an inline IF, a user keyword's body, a templated test, and whole files that
    hold `language:`, another library or a resource (the name may be theirs), a `TRY`, or their own keyword of the old
    or the new name, or that the reader refuses. Idempotent.
    """
    if not robot_code or "language:" in robot_code.lower():
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    rows = [(line_no, _line_cells(suite.lines[line_no])) for line_no in suite.settings_line_nos]
    imports = {cells[1]: line_no for line_no, cells in rows if cells[0].lower() == "library" and len(cells) > 1}
    if not imports or not _KNOWN_LIBRARIES.issuperset(imports) or any(
            cells[0].lower() in ("resource", "variables") for _, cells in rows):
        return robot_code
    rewrites, names = {}, set()
    for test in suite.tests:
        for step, resolved in () if _is_templated(test) else zip(test.steps, _follow(test, suite.variables)):
            if step.setting or step.continued or _is_continued_below(suite.lines, step.line_no):
                continue
            line = _old_call_line(step, resolved)
            if line is not None:
                rewrites[step.line_no] = line
                names |= {step.keyword, _OLD_CALLS.get(_squash(step.keyword), ("Click With Options",))[0]}
    for line_no, cells in rows:
        if (cells[0].lower() == "library" and cells[1:2] == ["SeleniumLibrary"]
                and not {"AS", "WITH NAME"} & set(cells) and not _is_continued_below(suite.lines, line_no)):
            rewrites[line_no] = "Library    Browser" + ("\r" if suite.lines[line_no].endswith("\r") else "")
    fixed = _apply_rewrites(robot_code, suite, rewrites, tuple(sorted(names)), "Keyword name normalizer",
                            "SeleniumLibrary line(s)", "Browser (signal: keyword-names)")
    used = {_squash(_canon_keyword(cell)) for line in suite.lines if line[:1].isspace()
            for cell in _line_cells(line)} & _STRING_KEYWORDS
    if "String" in imports or not used - _scan_file_guard(robot_code, tuple(used)).own_keywords:
        return fixed
    lines = fixed.split("\n")
    first = min(imports.values())
    eol = "\r" if lines[first].endswith("\r") else ""
    lines[first] = f"Library    String{eol}\n{lines[first]}"
    logger.info("Keyword name normalizer: imported String (signal: string-import)")
    return "\n".join(lines)


# The keyword a select read is rewritten to.
_GET_SELECTED_OPTIONS = "Get Selected Options"
_SELECT_ATTRIBUTES = frozenset({"label", "value", "text"})
_CONTAINS_OPERATORS = frozenset({"contains", "*="})
# Get Text / Get Selected Options / Select Options By are the rewrite's own evidence; Set Variable, Should Contain,
# Log and the three close keywords are the keywords whose library meaning the reader relies on (_follow, the steps
# allowed after the read).
_SELECT_READ_GUARD = ("Get Text", _GET_SELECTED_OPTIONS, "Select Options By", "Set Variable", "Should Contain", "Log",
                      "Close Browser", "Close Context", "Close Page")
# The keywords that change a <select>'s selection, compared lower-cased without spaces or underscores.
_SELECTION_CHANGES = ("selectoptionsby", "deselectoptions")
# A `$` that starts no variable, or an escaped `\${`: Robot can build a variable name from it at run time.
_BARE_OR_ESCAPED_DOLLAR_RE = re.compile(r"\$(?!\{)|\\\$\{")
# Browser's close keywords, compared lower-cased without spaces: allowed after a rewritten read.
_CLOSE_KEYWORDS = frozenset({"closebrowser", "closecontext", "closepage"})
# A character that can name or build a variable: a cell without one is literal text.
_NOT_LITERAL_RE = re.compile(r"[$@&%\\{}]")


def _only_checked_as_selected(suite: _Suite, test: _Test, read_at: int, name: str,
                              values: frozenset[str], resolved: list[list[str | None]]) -> bool:
    """True when only allowed steps run after the read and at least one is the
    check `Should Contain ${name} V` with V a selected value, optionally with
    one more cell that is exactly `ignore_case=True` (then V is compared with
    the selected values ignoring letter case, as the check itself does).

    Every line of the test after the read must be that check, a `Log` of the
    bare `${name}` whose other cells are literal, or Browser's `Close Browser`
    / `Close Context` / `Close Page` with literal arguments (none of
    `$ @ & % \\ { }`); a `...` line never is, and blank and comment lines hold
    no step.
    Anything else — another keyword, an assignment, a second read, a [Setting]
    line — leaves the read alone: Robot can reach `${name}` through a name it
    builds at run time (`@name`, `RF_VAR_name`, `\\x24name`, `Get Variables`),
    which no reading of the text follows. A teardown runs after the read too,
    so the test may hold no [Teardown] and the Settings section no Test, Task
    or Suite Teardown. The test's [Setting] lines before the read and the
    Settings section may not mention `${name}` either.
    """
    by_line = {step.line_no: (step, resolved[i]) for i, step in enumerate(test.steps)}
    read_line = test.steps[read_at].line_no
    checked = False

    def allowed(line_no: int) -> str:
        """'skip' (no mention), 'check', 'log' or 'no'."""
        content = _line_content(suite.lines[line_no])
        if not _mentions_variable(content, name):
            return "skip"
        step, args = by_line.get(line_no, (None, None))
        if step is None or step.setting or step.continued or step.assigns:
            return "no"
        if step.keyword == "log" and step.prefix in _BUILTIN_PREFIXES:
            # Only the bare `${name}`, outside any other `{…}`: `${x.upper()}`, `${x}[0]`, `$x`, `@{x}` or
            # `${{ … }}` would work on the list the rewrite returns, not on the text Get Text returned. Its other
            # cells must be literal: `level=${{ … RF_VAR_x … }}` would evaluate the list too.
            rest = re.sub(r"\$\{([^{}]*)\}(?!\[)", lambda m: "" if (
                _canon_variable(m.group(1)) == name
                and m.string.count("{", 0, m.start()) == m.string.count("}", 0, m.start())) else m.group(0), content)
            return "no" if _mentions_variable(rest, name) or _NOT_LITERAL_RE.search(rest) else "log"
        target = _SCALAR_CELL_RE.fullmatch(step.args[0]) if step.args else None
        ignore_case = len(step.args) == 3 and step.args[2] == "ignore_case=True"
        if (step.keyword == "should contain" and step.prefix in _BUILTIN_PREFIXES
                and (len(step.args) == 2 or ignore_case)
                and target and _canon_variable(target.group(1)) == name
                and (args[1] in values if not ignore_case
                     else args[1] is not None and args[1].casefold() in {v.casefold() for v in values})):
            return "check"
        return "no"

    def closes(line_no: int) -> bool:
        """True for Browser's Close Browser / Close Context / Close Page with literal arguments only."""
        step = by_line.get(line_no, (None, None))[0]
        return (step is not None and not step.setting and not step.continued and not step.assigns
                and step.keyword.replace(" ", "") in _CLOSE_KEYWORDS and step.prefix in _BROWSER_PREFIXES
                and not any(_NOT_LITERAL_RE.search(arg) for arg in step.args))

    for line_no in (no for no in test.line_nos if no > read_line):
        verdict = allowed(line_no)
        if verdict == "no" or (verdict == "skip" and not closes(line_no)):
            return False
        checked = checked or verdict == "check"
    if any(s.setting and "teardown" in re.sub(r"[\s_\[\]]", "", s.keyword) for s in test.steps):
        return False  # a [Teardown] runs after the read, wherever it sits
    if any("teardown" in re.sub(_SPACE_UNDERSCORE, "", _CELL_SPLIT_RE.split(suite.lines[no].strip())[0].lower())
           for no in suite.settings_line_nos):
        return False  # so does a Test, Task or Suite Teardown
    elsewhere = [s.line_no for s in test.steps if s.setting and s.line_no < read_line] + suite.settings_line_nos
    if any(allowed(line_no) != "skip" for line_no in elsewhere):
        return False
    return checked


def _update_selected(step: _Step, args: list[str | None],
                     selected: dict[str, tuple[str, frozenset[str]]]) -> bool:
    """Apply a step that may change a selection to `selected` (canonical locator
    -> the select's attribute and values); True when the step is one.

    A select or deselect this reader cannot follow forgets every selection: one
    named as another step's argument (`Run Keyword    Select Options By …`), one
    spelled without spaces (`SelectOptionsBy`), another library's, or one on an
    element it cannot name. A select or deselect on element L also forgets every
    other selection unless both are plain `id=` locators with different ids: an
    xpath or css spelling may name the same element.
    """
    if any(name in re.sub(_SPACE_UNDERSCORE, "", arg.lower()) for arg in step.args for name in _SELECTION_CHANGES):
        selected.clear()
        return True
    if step.keyword.replace(" ", "") not in _SELECTION_CHANGES:
        return False
    locator = _canon_locator(args[0]) if args else None
    if (step.keyword not in ("select options by", "deselect options") or step.prefix not in _BROWSER_PREFIXES
            or locator is None):
        selected.clear()  # a select the reader cannot follow may have changed any of them
        return True
    for other in [key for key in selected if key != locator]:
        if not (_ID_LOCATOR_RE.fullmatch(other) and _ID_LOCATOR_RE.fullmatch(locator)):
            del selected[other]
    if step.keyword == "deselect options":
        selected.pop(locator, None)
        return True
    attribute = step.args[1] if len(step.args) > 1 else ""
    values = args[2:]
    if step.continued or attribute.lower() not in _SELECT_ATTRIBUTES or not values or None in values:
        selected.pop(locator, None)
    else:
        selected[locator] = (attribute, frozenset(values))
    return True


def _select_read_rewrites(suite: _Suite) -> dict[int, str]:
    """line number -> rewritten line, for every Get Text read the select rule accepts."""
    rewrites = {}
    for test in suite.tests:
        if not test.followable:
            continue
        resolved = _follow(test, suite.variables)
        selected: dict[str, tuple[str, frozenset[str]]] = {}
        for i, step in enumerate(test.steps):
            args = resolved[i]
            if step.setting or _update_selected(step, args, selected):
                continue
            if step.keyword != "get text" or step.prefix not in _BROWSER_PREFIXES or step.continued or not args:
                continue
            locator = _canon_locator(args[0])
            if locator not in selected:
                continue
            attribute, values = selected[locator]
            if step.assigns:
                if (step.scalar_assign and len(step.args) == 1
                        and _only_checked_as_selected(suite, test, i, step.assigns[0], values, resolved)):
                    rewrites[step.line_no] = _rebuild(step, _GET_SELECTED_OPTIONS, insert_after_locator=attribute)
            elif (len(step.args) == 3 and re.sub(_SPACE_UNDERSCORE_RUN, "", step.args[1].lower()) in _CONTAINS_OPERATORS
                  and args[2] in values):
                rewrites[step.line_no] = _rebuild(step, _GET_SELECTED_OPTIONS, insert_after_locator=attribute)
    return rewrites


def rewrite_select_text_reads(robot_code: str) -> str:
    """Rewrite a `Get Text` read of a native `<select>` the test just set, into
    `Get Selected Options` on the same attribute — q08's check that cannot fail.

    `Get Text` on a `<select>` returns every option's label ("Please select an
    option\\nOption 1\\nOption 2"), so `Should Contain    ${x}    Option 2` after
    selecting Option 2 passes whatever is selected. `Get Selected Options    <L>
    <attr>` returns the selected options as a list, and Robot's `Should Contain`
    checks list membership, so the same assertion now fails when the selection
    did not hold.

    Rewritten, inside one test: `${x}=    Get Text    <L>` when an earlier
    `Select Options By    <L>    label|value|text    <V>...` targets the same
    element — the same text once `${var}`s are resolved (from *** Variables ***
    or an earlier `Set Variable`), with `id=x` and `css=#x` equal — and
    after the read the test runs only `Should Contain    ${x}    <V>` (V one of
    the selected values; at least one such line; one more cell is allowed
    when it is exactly `ignore_case=True`, and then V matches a selected
    value in any letter case), a `Log` of the bare `${x}`
    whose other cells are literal, and Browser's `Close Browser` / `Close
    Context` / `Close Page` with literal arguments (blank and comment lines
    between are fine), and no teardown: Robot can reach `${x}` through a name
    it builds at run time (`@x`, `RF_VAR_x`, `\\x24x`, `Get Variables`, a name a
    keyword or Python computes), so no other step may follow the read. Also
    the inline form `Get Text    <L>    contains|*=    <V>`, which assigns
    nothing a later step could reach. `<attr>` is the attribute the select
    used; the `Browser.` prefix is kept.
    Nothing else: `index` selects, custom dropdowns (no `Select Options By`), a
    read of the selected `<option>` itself, `Should Be Equal` or any other step
    after the read (a second read, a `Click`: such a test gets no fix), a
    [Teardown] in the test or a Test, Task or Suite Teardown in Settings, a V
    that is not selected (a "still listed" check), a different element, a `...`
    continuation on either line, a read before the select, a select or
    deselect in between that this reader cannot follow (behind a wrapper,
    spelled without spaces, on an element it cannot name, or on another element
    not named by a plain `id=`), a locator that *** Variables *** defines as a
    list, a dict or a typed value, a test with a control structure, a template,
    a step on its name line or a line this reader cannot read as a step (a
    nested or item assignment target among them), and whole files that define
    their own `Get Text` / `Get Selected Options` / `Select Options By` / `Set
    Variable` / `Should Contain` / `Log` / `Close Browser` / `Close Context` /
    `Close Page`, catch errors (TRY, or own keywords under an error-catching
    wrapper), use pipe-separated lines, contain `language:` anywhere (a
    language setting makes Robot accept translated settings and headers, a
    teardown among them), name a
    *** Variables *** entry through another variable, hold a scoped `Set …
    Variable`, `Import Variables`, `Import Resource`, `Set Selector Prefix` or
    `VAR` anywhere, or hold anywhere a `$` that starts no variable (a `$name`
    expression, a lone `$`, a price) or an escaped `\\${`: Robot can build a
    variable name from either at run time. Not seen: a library, resource or
    listener from outside the file, including one that provides a keyword
    named like an allowed step, and a hook that Python run before the read
    sets up. Idempotent.

    Covers the generation path and every dryrun repair round (both run
    `extract_and_normalize_robot_code`); pasted code and re-runs of stored code
    never pass through here.
    """
    if not robot_code:
        return robot_code
    squashed = re.sub(_SPACE_UNDERSCORE, "", robot_code.lower())
    if "selectoptionsby" not in squashed or "gettext" not in squashed:
        return robot_code
    if _BARE_OR_ESCAPED_DOLLAR_RE.search(robot_code):
        return robot_code  # Robot can build a variable name at run time from any `$` the reader cannot follow
    # A language setting makes Robot accept translated settings and headers (a teardown among them) the reader
    # cannot see. Robot honours it in more than one line shape (after a byte-order mark, on a `...` line), and
    # each holds the text `language:`, so any file holding it is left alone.
    if "language:" in robot_code.lower():
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(
        robot_code, suite, _select_read_rewrites(suite), _SELECT_READ_GUARD,
        "Select read normalizer", "Get Text line(s) on a select", _GET_SELECTED_OPTIONS,
    )


# Behind the address of a drop-down: its chosen option. One with several choices stays the whole list: `Get Text` stops at two.
CHOSEN_OPTION = " >> css=:scope[multiple], :scope:not([multiple]) option:checked"


def read_chosen_options(robot_code: str, numbers) -> str:
    """Read the chosen option of a drop-down whose number the plan checks (`numbers`, element_identification.chosen_numbers):

        ${quantity}=    Get Text    ${quantity_locator} >> css=:scope[multiple], :scope:not([multiple]) option:checked

    `Get Text` on the drop-down gives "1 2 3 … 15", so "the quantity is 1" passed with 5 in the box. Not `Get Selected
    Options`, which gives a list: `Should Contain` then wants the whole option, and "Qty: 1" is no "1".
    Changed: a read whose first check wants that number. Left alone: a check that a number is not there, templated tests,
    user keywords, files with a TRY or an own `Get Text`, and that the reader refuses. Idempotent."""
    suite = _parse_suite(robot_code) if robot_code and numbers else None
    if suite is None:
        return robot_code
    wanted = {(_change_wait_key(locator), number) for locator, number in numbers}
    rewrites = {}
    for test in suite.tests:
        steps, paths = test.steps, None if _is_templated(test) else _block_paths(test.steps)
        if paths is None:
            continue
        resolved = _follow(test, suite.variables)
        for i, step in enumerate(steps):
            check = _text_check(steps, resolved, paths, i)
            if (check and check[2] and _needs_a_text(check[0], check[2])
                    and any(_change_wait_key(resolved[i][0]) == key and _holds_for(check[0], check[2], number) for key, number in wanted)):
                at = step.arg_idx[0]
                rewrites[step.line_no] = "".join([*step.parts[:at + 1], CHOSEN_OPTION, *step.parts[at + 1:]]) + step.eol
    return _apply_rewrites(robot_code, suite, rewrites, _TEXT_CHECK_GUARD, "Chosen option", "read(s)",
                           "read the chosen option (signal: chosen-option)")


# Keywords that write a field's value AND fail on an element that is not a field
# (measured, Browser 19.14.2: each raises "Element is not an <input>, <textarea>,
# <select> or [contenteditable]" on a <div value>, <li value> or custom element).
# Type Text only fails there because it clears the field first; with `clear`
# switched off it types into anything, as `Press Keys` does — so then it is no
# proof that the element is a field. Fill Secret and Type Secret are not listed:
# rewrite_typed_value_reads leaves alone any file that names either.
_TYPING_KEYWORDS = frozenset({"fill text", "clear text", _TYPE_TEXT})
# The keyword a typed-value read is rewritten to.
_GET_PROPERTY = "Get Property"
# Set Variable: the shared reader trusts BuiltIn's meaning of it (_follow); Should Be True: so does _CONDITION_LINE_RE.
_TYPED_READ_GUARD = ("Get Attribute", _GET_PROPERTY, "Fill Text", "Clear Text", "Type Text", "Set Variable", "Should Be True")
# A line whose `$name` is a variable in a condition (`len($v) > 0`), never an argument Fill Secret could get.
_CONDITION_LINE_RE = re.compile(r"^[ \t]+(?:BuiltIn\.)?Should Be True(?: {2}|\t).*", re.IGNORECASE | re.MULTILINE)
# Browser's two secret keywords, compared case-folded without spaces or underscores.
_SECRET_KEYWORDS = ("fillsecret", "typesecret")


def _names_secret_keyword(robot_code: str) -> bool:
    """True when a content cell on any line of any section names Fill Secret or
    Type Secret the way Robot matches a keyword name: case-folded (`ſ` is `s`)
    and without spaces or underscores, it ends with `fillsecret` /
    `typesecret`. Any prefix counts — a library name or alias with `.`, a BDD
    word (`Given`, `When`, a translated one), anything — which only makes the
    rewrite skip. A step, a wrapper's argument, a keyword definition or a
    setting all count; a comment does not."""
    for line in robot_code.split("\n"):
        parts = _CELL_SPLIT_RE.split(line)
        for i in _content_cells(parts):
            if re.sub(_SPACE_UNDERSCORE, "", parts[i].casefold()).endswith(_SECRET_KEYWORDS):
                return True
    return False


def _proves_a_field(step: _Step) -> bool:
    """True when the typing step could only have succeeded on a field."""
    if step.keyword == _TYPE_TEXT:
        if any(a.startswith(("@{", "&{")) for a in step.args):
            return False  # an expanded list or dict may carry `clear`
        rest = step.args[1:]  # `clear=` may be named before the text
        # Robot resolves an argument name at run time (`${n}=`, `cl\ear=`): deny every name but these.
        return len(rest) <= 2 and not any(
            "=" in a and a.split("=", 1)[0] not in ("txt", "delay") for a in rest
        )
    return True


def _typed_value_rewrites(suite: _Suite, fields: set[str]) -> dict[int, str]:
    """line number -> rewritten line, for every Get Attribute read the typed-value rule accepts."""
    rewrites = {}
    for test in suite.tests:
        if not test.followable:
            continue
        resolved = _follow(test, suite.variables)
        typed: set[str] = set()
        clicked = False
        for i, step in enumerate(test.steps):
            args = resolved[i]
            if step.setting or step.prefix not in _BROWSER_PREFIXES or step.continued or not args:
                continue
            clicked = clicked or step.keyword in _DIALOG_CLICKS
            if step.keyword in _TYPING_KEYWORDS:
                locator = _canon_locator(args[0])
                if locator is not None and _proves_a_field(step):
                    typed.add(locator)
                continue
            if (step.keyword == "get attribute" and len(step.args) >= 2
                    and step.args[1] in ("value", "attribute=value")
                    and (_canon_locator(args[0]) in typed or clicked and args[0] and _field_key(args[0]) in fields)):
                rewrites[step.line_no] = _rebuild(
                    step, _GET_PROPERTY,
                    replace_second_arg="property=value" if step.args[1] == "attribute=value" else None,
                )
    return rewrites


def rewrite_typed_value_reads(robot_code: str, fields=()) -> str:
    """Rewrite `Get Attribute    <L>    value` to `Get Property    <L>    value`
    when the same test typed into <L> earlier, or clicked anything and <L> is a text field — a read that cannot
    see what the field shows now.

    `fields`: the locators the plan proves to be text fields (element_identification.text_fields). A script may fill
    one after any click (a day in a calendar), and only in the property. There the property is always the text the
    field shows, so a click that changed nothing costs nothing. Without a click before it, the read stays: it may
    want the start value.

    The `value` ATTRIBUTE is the field's initial value; what the test typed
    lives in the `value` PROPERTY. So after `Fill Text    <L>    NewYork`,
    `Get Attribute    <L>    value` returns '' (or the prefilled default) and a
    correct test fails. Only after a typing step on the same element (same
    resolution rules as `rewrite_select_text_reads`) that proves the element is
    a field: Fill Text, Clear Text, and Type Text unless an argument could
    switch `clear` off (a second argument after the text, `clear` by
    position; any cell after the locator holding `=` whose name before the
    first `=` is not `txt` or `delay`; an expanded
    `@{…}` / `&{…}`). The named form `attribute=value` becomes
    `property=value` (swapping only the keyword would ask for a property
    literally named "attribute=value", which dryrun cannot catch); inline
    assertion arguments keep their positions. Nothing else: an element nothing
    typed into (`<div value>`, `<li value>`, custom elements, `<option>`, a
    prefilled field the test never typed into — there the property is None or
    an int), a read in another test, a `...` continuation, a locator that
    *** Variables *** defines as a list, a dict or a typed value, a test with a
    control structure, a template, a step on its name line or a line the reader
    cannot read as a step (a nested or item assignment target among them), and
    whole files that define their own `Get Attribute` / `Get Property` / typing
    keyword / `Set Variable`, catch errors, use pipe-separated lines, name a
    *** Variables *** entry through another variable, hold a scoped `Set …
    Variable`, `Import Variables`, `Import Resource`, `Set Selector Prefix` or
    `VAR` anywhere, hold a `$` that starts no variable (but `$name` on a `Should Be True` line), an escaped `\\${`, any
    `%` or any backslash but a `\\#`'s, `_ANY_SPACE`'s and `_PART_GAP`'s, or name Fill Secret or Type Secret in any cell (a
    step, a wrapper's argument, a keyword definition or a setting; matched as
    Robot matches keyword names, case-folded, so any prefix counts: a library
    name or alias, a BDD word): Browser takes a secret as `$name`, `%NAME` or
    an RF `Secret`, Robot escapes (`\\x24`, `\\x25`, `\\${`) produce those
    forms at run time, and the rewritten read would log the secret. Not seen:
    a keyword name built at run time together with an argument whose value is
    only known at run time (built by Python, read from the page or from the
    environment) in the same call (`Run Keyword    Fill ${EMPTY}Secret    <L>
    ${{chr(36)+'pw'}}`), and a `Secret` passed in from outside the file (a
    `--variable`, a variable file, a library; the runner passes none).
    A `{{NAME}}` org-secret placeholder anywhere in the file counts too: it
    becomes Fill Secret after this rewrite runs.
    Idempotent.
    """
    if not robot_code:
        return robot_code
    if "getattribute" not in re.sub(_SPACE_UNDERSCORE, "", robot_code.lower()):
        return robot_code
    # `\#` is only the text `#` (normalize_robot_code writes it); a backslash before it stays a backslash here.
    unconditioned = _CONDITION_LINE_RE.sub(lambda line: re.sub(r"\$(?=[A-Za-z_])", "", line[0]), robot_code)
    if (_BARE_OR_ESCAPED_DOLLAR_RE.search(unconditioned) or "%" in robot_code
            or "\\" in robot_code.replace("\\#", "#").replace(_ANY_SPACE[:-1], " ").replace(_PART_GAP, " ").replace(_NOT_BEHIND_A_WORD, "")):
        return robot_code  # a secret form ($name, %NAME) or a Robot escape that builds one: the read would log it
    if _names_secret_keyword(robot_code) or _SECRET_PLACEHOLDER_RE.search(robot_code):
        # Fill Secret / Type Secret, whatever its arguments — or a `{{NAME}}` placeholder that the secret rewrite
        # (last in the chain) turns into Fill Secret: the read would log the secret
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(
        robot_code, suite, _typed_value_rewrites(suite, {_field_key(locator) for locator in fields}), _TYPED_READ_GUARD,
        "Typed value normalizer", "Get Attribute … value line(s)", _GET_PROPERTY,
    )


# ---------------------------------------------------------------------------
# Text checks: `Should Contain` on a Get Text read becomes a whole-word,
# any-letter-case `Should Match Regexp`. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

_SHOULD_MATCH_REGEXP = "Should Match Regexp"
# Get Text and Select Options By are the rewrite's own evidence; Set Variable is the keyword whose meaning the
# reader relies on (_follow); Should Contain is what it rewrites and Should Match Regexp what it writes.
_TEXT_CHECK_GUARD = ("Get Text", "Should Contain", _SHOULD_MATCH_REGEXP, "Set Variable", "Select Options By")
# Should Contain's argument names: a second cell `name=…` with one of these is a named argument, not the text.
_SHOULD_CONTAIN_ARGUMENTS = frozenset({
    "container", "item", "msg", "values", "ignore_case", "strip_spaces", "collapse_spaces",
})
# Characters a literal may not hold: `{`/`}` (a variable or a quantifier), `\` (a Robot escape), `^` and `[`/`]`
# (a literal `[` needs `[[]`, which Python's `re` warns about as a possible nested set).
_NOT_IN_TEXT_CHECK_RE = re.compile(r"[\\{}^\[\]]")
# The other regex metacharacters, each written as a one-character class.
_CLASS_ESCAPED = frozenset(".*+?()|$")
# A word character next to the words: under `(?i)` it covers A-Z too.
_WORD_CLASS = "[0-9a-z_]"
# A space of the literal, as it stands in the file (Robot makes it `[^\S\r\n]+`): any space of one line, a `&nbsp;` or
# several included. A line break is no space: "Qty 2" above "Items per page" does not say "2 items".
_ANY_SPACE = r"[^\\S\\r\\n]+"
_MAYBE_SPACE = _ANY_SPACE[:-1] + "*"
# An amount behind its currency sign. Shops write one price as "$1698", "$ 1698.00" or "€1698,00"; "$1698.50" is another.
_AMOUNT_RE = re.compile(r"([$\u00a2-\u00a5\u0e3f\u20a0-\u20c0])\s*([0-9]+(?:[.,][0-9]+)*?)(?:[.,]00)?(?![.,]?[0-9])")
_NO_CENTS = "(?:[.,]00?)?(?![.,]?[0-9])"  # "$1698.0" is a float a page printed

# A whole number of five digits or more: pages write 299792458 as "299 792 458". Not a date, a code, a phone number.
_LONG_NUMBER_RE = re.compile(r"(?<![\w.,/:#+-])([1-9][0-9]{4,})(?![\w/:-]|[.,][0-9])")
_ONE_SPACE = _ANY_SPACE[:-1]
_NOT_BEHIND_A_GROUP, _NOT_BEFORE_A_GROUP = f"(?<![0-9]{_ONE_SPACE})", f"(?!{_ONE_SPACE}[0-9][0-9][0-9])"


# A word with a hyphen between letters ("thank-you", "e-mail"): a page may write a space there. Not a code (A-12, AB-CD), a file
# name, an address or a part of one. The other way round is left alone: "Smith Jones" is not Smith-Jones.
_JOINED_WORD_RE = re.compile(r"(?<![^\s\"'“‘«(])[^\W\d_]+(?:-[^\W\d_]+)+(?=[\s\"'”’»),;:!?]|\.(?!\w)|$)")
_HYPHEN = f"(?:-|{_ANY_SPACE})"


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _spelled(literal: str) -> str:
    """The literal with its metacharacters as one-character classes and its spaces as `_ANY_SPACE`. An amount
    (_AMOUNT_RE) may have a space behind its sign and `.00` behind its number, and no other decimals. A long whole number
    (_LONG_NUMBER_RE) may have one space between its groups of three, and no fourth group beside them. A hyphen inside a
    word (_JOINED_WORD_RE) may be a space."""
    def spelled(text: str) -> str:
        loose = {i for word in _JOINED_WORD_RE.finditer(text) if not word[0].isupper()
                 for i in range(*word.span()) if text[i] == "-"}
        return "".join(_ANY_SPACE if c.isspace() else _HYPHEN if i in loose else f"[{c}]" if c in _CLASS_ESCAPED else c
                       for i, c in enumerate(text))

    def worded(text: str) -> str:
        parts = _LONG_NUMBER_RE.split(text)  # every second one is such a number
        parts[1::2] = [f"(?:{number}|{_NOT_BEHIND_A_GROUP}{f'{int(number):,}'.replace(',', _ONE_SPACE)}{_NOT_BEFORE_A_GROUP})"
                       for number in parts[1::2]]
        parts[::2] = map(spelled, parts[::2])
        return "".join(parts)

    body, at = "", 0
    for amount in _AMOUNT_RE.finditer(literal):
        body += worded(literal[at:amount.start()] + amount[1]) + _MAYBE_SPACE + spelled(amount[2]) + _NO_CENTS
        at = amount.end()
    return body + worded(literal[at:])


def _whole_word_pattern(literal: str, body: str = "") -> str:
    """`(?i)` + a not-a-word-before guard + the literal (_spelled, or `body` in its place) + a not-a-word-after guard; each
    guard only on a side where the literal itself ends in a word character."""
    head = f"(?<!{_WORD_CLASS})" if _is_word_char(literal[0]) else ""
    tail = f"(?!{_WORD_CLASS})" if _is_word_char(literal[-1]) else ""
    return "(?i)" + head + (body or _spelled(literal)) + tail


# What may stand between two parts of a planned text on the page, and which of its words may be missing there. Not "in",
# "on", "at", "to", "from", "with", "is": without them the parts can say something else ("on" of "lights on and off").
_PART_MARKS = ",;:|•·"
_PART_GAP = rf"[\\s{_PART_MARKS}]+"
_PART_WORDS = ("the", "by", "of", "and")
_OWN_GAP = re.escape(_PART_GAP.replace("\\\\", "\\"))
_OWN_GAP_RE = re.compile(rf"{_OWN_GAP}(?:\(\?:(?:{'|'.join(_PART_WORDS)}){_OWN_GAP}\)\?)*")
_APART_RE = re.compile(r"[\n\t;|•·]")
_LINE_START_RE = re.compile(r"(?:^|[\n\t;|•·])[^\S\n\t]*$")
# "Status" is not the label of "Last status: Active", nor "Price" of "Old price: 20".
_NOT_BEHIND_A_WORD = r"(?<!\\w[^\\S\\n])"
_LINE_END_RE = re.compile(rf"[^\S\n\t]*(?:$|[\n\t.!?(){_PART_MARKS}])")
_LONGEST_SHOWN = 2000
# "5" is not the 5 of "1.5", "-5", "5,000" or "5.50".
_NUMBER_STARTS, _NUMBER_ENDS = "(?<![.,−-])", "(?![.,]?[0-9])"


def _is_sure_cut(left: str, gap: str, right: str) -> bool:
    """Does the page itself set the two parts apart, and do they belong together? A label and what stands behind its colon do
    ("Total: 5"). Two texts on two lines do when neither is a single word or a bare number, which could be the value or the
    label of a third one ("Paid / No / Errors / 3"); a code with a letter and a digit is no such word."""
    if left[-1].isdigit() and right[0].isdigit():
        return False
    named = [any(c.isalpha() for c in part) for part in (left, right)]
    if re.match(r"\s*:", gap):
        return named[0]
    return _APART_RE.search(gap) is not None and all(named) and all(
        " " in part or any(c.isdigit() for c in part) for part in (left, right))


def _has_base(number: str, base: str) -> bool:
    """Is it a number that can be written with this base, 1101 with a small 2, D with a small 16? Letters only with 16: "CO" is
    not CO2, "B" not B12."""
    if not re.fullmatch("[0-9]+" if base != "16" else "[0-9A-Fa-f]+", number) or not re.fullmatch("[2-9]|[12][0-9]|3[0-6]", base):
        return False
    return all(int(digit, 16) < int(base) for digit in number)


def shown_as(value: str, text: str, tail: str = "") -> tuple[str, ...] | None:
    """(the pattern, the parts of `value` it asks for, in order) when the page's `text` holds the planned value in another
    form; None when it holds the value as it is, or when nothing sure can be said: then the check stays as it is.

    In parts: "The Hound of the Baskervilles by Arthur Conan Doyle" on a page with the title above the author. All words in
    their order; at a cut the page has a colon, a line break or a mark (_is_sure_cut), no other word, none in front of it on its line, and at most words of
    _PART_WORDS are missing. The pattern still matches the whole value. No cut
      - where a word stands between: "Order 5 is not shipped", "5 items were removed from the cart";
      - beside a bare number or a single word, but at a colon: in "Users / 2 / Items / 5" nothing says "2 items";
      - at a line break when a part is only a piece of its line: "Qty 2 left" above "Items per page".
    With a base (`tail`, _has_base): 1101 with a small 2 behind it reads "11012".
    shortcut: _PART_WORDS are English; upgrade when a plan in another language needs one.
    """
    value = " ".join(value.split())
    if not value or len(text) > _LONGEST_SHOWN or _NOT_IN_TEXT_CHECK_RE.search(value):
        return None
    if re.search(_whole_word_pattern(value).replace("\\\\", "\\"), text):
        return None
    first, last = _NUMBER_STARTS if value[0].isdigit() else "", _NUMBER_ENDS if value[-1].isdigit() else ""
    if tail:
        form = _whole_word_pattern(value, f"{first}{_spelled(value)}(?:{tail})?{last}"), value
        return form if _has_base(value.replace(" ", ""), tail) else None
    words = [(m.end() - len(m[0].lstrip(_PART_MARKS)), m.start() + len(m[0].rstrip(_PART_MARKS))) for m in re.finditer(r"\S+", value)]
    kept = [(a, b) for a, b in words if a == 0 or b == len(value) or a < b and value[a:b] not in _PART_WORDS]
    if len(kept) < 2 or kept[0][0] > 0 or kept[-1][1] < len(value):
        return None  # it begins or ends with a mark
    first = _NOT_BEHIND_A_WORD + first
    joins = []  # between two words: as the value writes it, and as a cut
    for (_, end), (start, stop) in pairwise(kept):
        small = [value[a:b] for a, b in words if end <= a < b <= start]
        # "by by": were each free to be missing, a page full of them would fit in endless ways, in the test too.
        doubled = len({*small, value[start:stop].split("-")[0].casefold()}) <= len(small)
        joins.append((_spelled(value[end:start]), _PART_GAP + "".join(
            f"{word}{_PART_GAP}" if doubled else f"(?:{word}{_PART_GAP})?" for word in small)))
    # Atomic, each gap with its word: a space is both, and trying the two at every word doubled the time with each.
    either = first + _spelled(value[:kept[0][1]]) + "".join(
        f"(?>(?:{whole}|(?P<g{i}>{cut})){_spelled(value[a:b])})" for i, ((whole, cut), (a, b)) in enumerate(zip(joins, kept[1:]))) + last
    for match in re.finditer(_whole_word_pattern(value, either).replace("\\\\", "\\"), text):
        cuts = [i for i in range(len(joins)) if match[f"g{i}"] is not None]
        parts = [value[a:b] for a, b in zip([0, *(kept[i + 1][0] for i in cuts)], [*(kept[i][1] for i in cuts), len(value)])]
        gaps = [match[f"g{i}"] for i in cuts]
        if (cuts and all(map(_is_sure_cut, parts, gaps, parts[1:]))
                and (_LINE_START_RE.search(text[:match.start()]) or not re.search(r"[\n\t]", gaps[0]))
                and (_LINE_END_RE.match(text[match.end():]) or not re.search(r"[\n\t]", gaps[-1]))):
            body = first + _spelled(parts[0]) + "".join(joins[i][1] + _spelled(part) for i, part in zip(cuts, parts[1:])) + last
            return _whole_word_pattern(value, body), *parts
    return None


def _not_shown_message(variable: str, literal: str) -> str:
    return f"msg='{variable}' does not contain '{literal}' (whole words, any letter case)"


def _checker_locator(value: str | None) -> str | None:
    """A resolved locator under this module's rule and then the pass checker's, which also reads `css=select#x`,
    `css=[id="x"]` and `xpath=//select[@id='x']` as `id=x`; None stays None."""
    canon = _canon_locator(value)
    return None if canon is None else norm_locator(canon)


def _whole_word_line(step: _Step, steps: list[_Step], resolved: list[list[str | None]],
                     assigner: dict[str, int], selects: set[str | None]) -> str | None:
    """The rewritten line of one `Should Contain` the rule accepts, or None."""
    if (step.setting or step.continued or step.assigns or step.keyword != "should contain"
            or step.prefix not in _BUILTIN_PREFIXES or len(step.args) not in (2, 3)
            or step.args[2:] not in ([], ["ignore_case=True"])):
        return None
    target = _SCALAR_CELL_RE.fullmatch(step.args[0])
    literal = step.args[1]
    if (target is None or not literal or _NOT_IN_TEXT_CHECK_RE.search(literal)
            or ("=" in literal and literal.split("=", 1)[0] in _SHOULD_CONTAIN_ARGUMENTS)):
        return None
    at = assigner.get(_canon_variable(target.group(1)))
    read = steps[at] if at is not None else None
    if (read is None or read.setting or read.continued or read.keyword != "get text"
            or read.prefix not in _BROWSER_PREFIXES or not read.scalar_assign or len(read.assigns) != 1
            or len(read.args) != 1):
        return None
    locator = _checker_locator(resolved[at][0])
    if selects and (locator is None or None in selects or locator in selects):
        # A read of a <select>, in any spelling the pass checker reads as the same id, stays for
        # rewrite_select_text_reads (which follows `id=x` / `css=#x` only) and the pass checker.
        return None
    parts = list(step.parts)
    literal_at = step.arg_idx[1]
    separator = parts[literal_at - 1]
    message = _not_shown_message(step.args[0], literal)
    # The cells after the literal up to the last argument (the `ignore_case=True` cell, if any) become the two new
    # cells; a trailing comment stays after them.
    parts[literal_at + 1:step.arg_idx[-1] + 1] = [separator, message, separator, "values=False"]
    return _rebuild(_Step(**{**vars(step), "parts": parts}), _SHOULD_MATCH_REGEXP,
                    replace_second_arg=_whole_word_pattern(literal))


def _text_check_rewrites(suite: _Suite) -> dict[int, str]:
    """line number -> rewritten line, for every Should Contain the whole-word rule accepts."""
    rewrites = {}
    followed = [(test, _follow(test, suite.variables)) for test in suite.tests if test.followable]
    # The selects of the WHOLE file: a select in another test sets the same <select> a read here reads.
    select_args = [
        args for test, resolved in followed for step, args in zip(test.steps, resolved)
        if not step.setting and not step.continued and step.keyword == "select options by"
    ]
    selects = {_checker_locator(args[0]) if args else None for args in select_args}
    # Fail-closed: the keyword named anywhere it was not read as such a step (a user keyword's body, a test the
    # reader cannot follow, a setting, a `Run Keyword …` argument, a `...` line, a comment) selects on an
    # unknown element. Counted: the mentions in the file text against the steps read above.
    mentions = re.sub(_SPACE_UNDERSCORE, "", "\n".join(suite.lines).lower()).count("selectoptionsby")
    if mentions > len(select_args):
        selects.add(None)
    for test, resolved in followed:
        assigner: dict[str, int] = {}  # canonical variable name -> index of the most recent step assigning it
        for i, step in enumerate(test.steps):
            line = _whole_word_line(step, test.steps, resolved, assigner, selects)
            if line is not None:
                rewrites[step.line_no] = line
            for name in step.assigns:
                assigner[name] = i
    return rewrites


def _pass_checker_would_differ(robot_code: str, suite: _Suite, rewrites: dict[int, str],
                               label: str = "Text check normalizer", noun: str = "Should Contain line(s)",
                               signal: str = "text-check-refused") -> bool:
    """True, with one INFO line, when the pass checker would report the rewritten file differently.

    The checker pools the statements of every test and user-keyword body and reads each variable as declared; the
    rewrite reads the selects of the whole file but follows a read and its check inside one test. A
    cannot-fail select check the checker sees through a select elsewhere in the file would stop being reported
    once its `Should Contain` is gone. Compared without the query, which is not available here: the checker's
    query-free rules, the select check among them (its one rule keyed on the keyword name `should contain`).
    `label`, `noun` and `signal` name the calling rewrite in the INFO line.
    """
    lines = list(suite.lines)
    for line_no, text in rewrites.items():
        lines[line_no] = text
    before, after = (
        [(finding.shape, finding.detail) for finding in check_pass_quality(code, None)]
        for code in (robot_code, "\n".join(lines))  # the second is the text _apply_rewrites would return
    )
    if before == after:
        return False
    logger.info(
        f"{label}: left {len(rewrites)} {noun} unchanged — the rewrite would change "
        f"what the pass checker reports ({[shape for shape, _ in before]} → {[shape for shape, _ in after]}) "
        f"(signal: {signal})"
    )
    return True


def rewrite_text_checks_whole_word(robot_code: str) -> str:
    """Rewrite `Should Contain    ${v}    LITERAL` (optionally with `ignore_case=True`) on a `Get Text` read into
    `Should Match Regexp    ${v}    PATTERN    msg=…    values=False`: the words, as whole words, in any letter case.

    `Should Contain` is a substring test. With `ignore_case=True` it passes "Active" on "Inactive",
    "Available" on "Unavailable" and "1" on "10 items"; without it, it fails CSS-uppercased text (MUI shows
    "Contained" as `CONTAINED`, and Get Text returns `innerText`). PATTERN is `(?i)` + LITERAL + a guard on each
    end where LITERAL ends in a word character: `(?<![0-9a-z_])` before, `(?![0-9a-z_])` after. Each of
    `. * + ? ( ) | $` in LITERAL is written as a one-character class (`[.]`), a space as `_ANY_SPACE` (any space
    of one line, never a line break), every other character as is. `$1698` also finds "$ 1698.00", never "$1698.50"
    (_AMOUNT_RE), `12345` also "12 345" (_LONG_NUMBER_RE).
    Example: `Should Contain    ${status}    Active    ignore_case=True` becomes `Should Match
    Regexp    ${status}    (?i)(?<![0-9a-z_])Active(?![0-9a-z_])    msg='${status}' does not contain 'Active'
    (whole words, any letter case)    values=False` — the failure message keeps Should Contain's shape.
    `_ANY_SPACE` holds the only backslashes of PATTERN, doubled because Robot unescapes a cell before the keyword
    sees it (`\\w` reaches `re` as `w`); `rewrite_typed_value_reads`, which leaves alone a file holding any
    other, reads past them, so a repair round reads the file as before.

    Rewritten, inside one test the shared reader can follow: a BuiltIn `Should Contain` (no prefix or
    `BuiltIn.`, kept) — not a setting, not continued on a `...` line, assigning nothing — whose arguments are
    exactly `${v}` and LITERAL, or those and `ignore_case=True` (dropped), where the most recent step before it
    that assigns `${v}` (names compared as Robot compares them) is a Browser `Get Text` (no prefix or
    `Browser.`) with one argument, the locator, and one scalar assignment, not continued; the read's locator
    (resolved like the read rewrites) is no `Select Options By` locator of the WHOLE FILE (every plain select
    step — not a setting, not continued — of every test the reader can follow, resolved in its own test: a
    select in another test sets the same `<select>`) under the pass checker's locator rule (`id=x`, `css=#x`,
    `css=select#x`, `css=[id="x"]`, `xpath=//select[@id='x']` equal) — that read stays for
    `rewrite_select_text_reads` and the pass checker — and, when the file has a select, both locators are
    known; LITERAL is non-empty and holds none of `\\ { } ^ [ ]`, and is not a named
    argument (its text before the first `=` is not `container`, `item`, `msg`, `values`, `ignore_case`,
    `strip_spaces` or `collapse_spaces`). A trailing comment stays after the new cells.
    Left alone: a variable or any other `{…}` in LITERAL, any other or a further cell (`ignore_case=False`,
    `strip_spaces=True`, `msg=…`), a container that is not one plain `${v}` (`${v}[0]`), a value read by another
    keyword (`Get Texts`, `Get Selected Options`, `Get Elements`, `Get Attribute`, a `Get Text` with an inline
    assertion) or re-assigned after the read (`Set Variable`, any assignment), a variable no step of the test
    assigns, another library's or a BDD-prefixed `Should Contain`, a test with a control structure (FOR, IF,
    TRY…), a template or a line the reader cannot read, and whole files the reader refuses (pipe-separated
    lines, a scoped `Set … Variable`, `VAR`, …), that hold `language:` anywhere (translated settings, a
    template among them, which the reader cannot see), or that define their own `Get Text` / `Should Contain` /
    `Should Match Regexp` / `Set Variable` / `Select Options By` or catch errors (TRY, or own keywords under an
    error-catching wrapper), every check of a file that names `Select Options By` anywhere the reader does not
    read it as a plain step of a followable test (a user keyword's body, a test it cannot follow, a setting, a
    `Run Keyword …` argument, a `...` line, a comment: a select on an unknown element), and a file where the
    rewrite would change what the pass checker reports (a cannot-fail select check only the checker reports:
    it reads a variable as declared where the reader follows a `Set Variable`; one INFO
    line, `signal: text-check-refused`). Residual: a non-ASCII letter next to the words counts as a boundary
    (`Active` matches inside `éActive`); a select and its read under two spellings neither rule equates; a select
    whose keyword name the file never spells (`Select${SPACE}Options${SPACE}By` built at run time, `ſ` for `s`).
    Idempotent: a rewritten line is no longer `Should Contain`.
    """
    if not robot_code:
        return robot_code
    squashed = re.sub(_SPACE_UNDERSCORE, "", robot_code.lower())
    if "shouldcontain" not in squashed or "gettext" not in squashed:
        return robot_code
    if "language:" in robot_code.lower():
        return robot_code  # a language setting makes Robot accept translated settings (a template) the reader cannot see
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    rewrites = _text_check_rewrites(suite)
    if rewrites and _pass_checker_would_differ(robot_code, suite, rewrites):
        return robot_code
    return _apply_rewrites(
        robot_code, suite, rewrites, _TEXT_CHECK_GUARD,
        "Text check normalizer", "Should Contain line(s)", f"{_SHOULD_MATCH_REGEXP} (whole words, any letter case)",
    )


def _loop_text_rewrites(suite: _Suite) -> dict[int, str]:
    """line number -> the line with `collapse_spaces=True`, for each text a loop of tries waits for (read_loop_texts)."""
    rewrites = {}
    for test in suite.tests:
        paths = None if _is_templated(test) else _block_paths(test.steps)
        if paths is None:
            continue
        texts = _text_variables(suite, test)
        # A loop that uses its counter reads another row each time: its text may stand across a line break.
        tries = {i for i, step in enumerate(test.steps) if _is_marker(step, "FOR") and step.args[1:2] == ["IN RANGE"]
                 and not any(_mentions_variable(cell, _canon_variable(step.args[0][2:-1]))
                             for inner, path in zip(test.steps, paths) if i in path for cell in inner.args)}
        checks = []  # (step, what it compares, does it end a try)
        for step, path in zip(test.steps, paths):
            wrapped = step.keyword == "run keyword and return status"
            cells = step.args[wrapped:]
            if (step.setting or step.continued or step.prefix not in _BUILTIN_PREFIXES or _is_continued_below(suite.lines, step.line_no)
                    or (_canon_keyword(step.args[0]) if wrapped and step.args else step.keyword) != "should contain"
                    or len(cells) not in (2, 3) or cells[2:] not in ([], ["ignore_case=True"]) or _names_an_argument(cells[1])):
                continue
            name = _SCALAR_CELL_RE.fullmatch(cells[0])
            # Without a space, and no variable that may hold one, there is nothing to read in another way.
            if name and _canon_variable(name[1]) in texts and re.search(r"\s|\{", cells[1]):
                checks.append((step, (_canon_variable(name[1]), cells[1]), wrapped and not tries.isdisjoint(path)))
        awaited = {what for _, what, ends_a_try in checks if ends_a_try}
        for step, what, _ in checks:
            if what in awaited:
                at = step.arg_idx[-1]
                rewrites[step.line_no] = "".join([*step.parts[:at + 1], step.parts[at - 1], "collapse_spaces=True", *step.parts[at + 1:]]) + step.eol
    return rewrites


def read_loop_texts(robot_code: str) -> str:
    """Let a loop that clicks until a text is shown see it whatever kind of space the page writes.

        ${reached}=    Run Keyword And Return Status    Should Contain    ${month}    December 2027    ignore_case=True    collapse_spaces=True

    A calendar wrote "December&nbsp;2027": 50 clicks, and a red test (30 Dec 2026). `rewrite_text_checks_whole_word` cures
    that where it can follow the test; it cannot follow one with a loop. Robot makes every run of white space one plain
    space on both sides, U+00A0 too, so a text that was found before still is, also as a part of a word.
    The line inside a `FOR … IN RANGE` and each check of the same text of the same variable below it get the cell: two answers
    to one question would click on, or fail after the loop.
    Left alone: a text without a space, a variable that is not only read from the page, a loop over rows, also by its counter
    (its text may stand across a line break of the row: "Qty 2" above "Items" is not "2 items"), any other cell on the line,
    templated tests, user keywords, files with a TRY. Idempotent.
    """
    squashed = _squash(robot_code or "")
    if "runkeywordandreturnstatus" not in squashed or "inrange" not in squashed or "language:" in squashed:
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(robot_code, suite, _loop_text_rewrites(suite), ("Get Text", "Should Contain", "Run Keyword And Return Status"),
                           "Loop text", "check(s)", "read any kind of space (signal: loop-text)")


_BOX_STATES = {"true": True, "checked": True, "false": False}


def read_box_states(robot_code: str, boxes) -> str:
    """`Get Attribute    LOC    checked    ==    true` -> `Get Element States    LOC    contains    checked` on a checkbox or radio.

    The attribute is what the page's source said, a click never changes it, and it is "" or "checked", never "true": the
    check fails on a ticked box, and its `!=` passes on any. Not `Get Checkbox State`: on a box drawn with a role it says
    "unchecked" whatever it shows (Browser 19.12.3), so `unchecked` could never fail.
    `boxes`: the locators of the plan's steps that name such an INPUT (element_identification.box_locators).
    Left alone: every other attribute (`aria-checked`, `disabled`, `selected`), operator and value, a read into a variable,
    a message of its own (it would be read as one more state), a continued line, templated tests, user keywords, files
    with a TRY. Idempotent.
    """
    keys = {_field_key(locator) for locator in boxes or ()}
    suite = _parse_suite(robot_code) if keys else None
    if suite is None:
        return robot_code
    rewrites = {}
    for test in suite.tests:
        if _is_templated(test):
            continue
        all_args = _follow(test, suite.variables) if test.followable else [step.args for step in test.steps]
        for step, args in zip(test.steps, all_args):
            if (step.keyword != "get attribute" or step.prefix not in _BROWSER_PREFIXES or step.assigns or len(args) != 4
                    or not args[0] or step.args[1].lower() != "checked" or step.args[2] not in ("==", "!=")
                    or step.args[3].lower() not in _BOX_STATES or _field_key(args[0]) not in keys
                    or _is_continued_below(suite.lines, step.line_no)):
                continue
            parts = list(step.parts)
            parts[step.arg_idx[3]] = "checked" if _BOX_STATES[step.args[3].lower()] == (step.args[2] == "==") else "unchecked"
            parts[step.arg_idx[2]] = "contains"
            del parts[step.arg_idx[1] - 1:step.arg_idx[1] + 1]  # the attribute's name, with the space before it
            rewrites[step.line_no] = _rebuild(replace(step, parts=parts), "Get Element States")
    return _apply_rewrites(robot_code, suite, rewrites, ("Get Attribute", "Get Element States"), "Box state",
                           "Get Attribute … checked line(s)", "Get Element States (signal: box-state)")


# ---------------------------------------------------------------------------
# Check expressions: a page text in quotes, pasted in as code or read inside a
# generator, and a regex whose backslash Robot eats. `robot --dryrun` sees none
# of them. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

# Keywords (no spaces) whose first argument Robot evaluates as Python.
_EXPRESSION_KEYWORDS = frozenset({
    "shouldbetrue", "shouldnotbetrue", "evaluate", "if", "elseif", "while", "runkeywordif", "runkeywordunless",
    "continueforloopif", "exitforloopif", "skipif", "passexecutionif", "setvariableif",
})
# Keywords whose second argument is a regular expression.
_PATTERN_KEYWORDS = frozenset({
    "shouldmatchregexp", "shouldnotmatchregexp", "getregexpmatches", "getlinesmatchingregexp",
    "replacestringusingregexp", "removestringusingregexp",
})
_CHECK_EXPRESSION_GUARD = ("Get Text", "Get Title", "Get Url", "Should Be True", "Should Not Be True", "Evaluate",
                           "Should Match Regexp", "Should Not Match Regexp", "Get Regexp Matches")
# Reads that always return text -> the arguments of the plain read. Get Attribute returns None for a missing
# attribute and Get Property a real True or number: '${x}' != 'None' means something there.
_TEXT_READS = {"get text": 1, "get title": 0, "get url": 0}
# One backslash before a character that is a regex escape: Robot drops it (`\d` reaches `re` as `d`). `\${x}` is Robot's
# own escape and stays. In an expression that holds for a pattern only (`'\$12' in $x` is right as it is), and a line
# break, a tab or a quote Robot has unescaped breaks every Python string.
_REGEX_ESCAPE_RE = re.compile(r"(?<!\\)\\(?=[dDsSwWbBAZ0-9.()+*?\[\]{}/|^\-]|\$(?!\{))")
_STRING_ESCAPE_RE = re.compile(r"(?<!\\)\\(?=[nt'\"])")
# A string that holds one of these is a pattern, wherever it stands.
_REGEX_CLASS_RE = re.compile(r"(?<!\\)\\[dDsSwW]")
# A Python string that is nothing but one variable: `"$x"`, `'${x}'`.
_QUOTED_VARIABLE_RE = re.compile(r"""('''|\"""|'|")\$(?:\{(\w+)\}|(\w+))\1""")
_BRACED_NAME_RE = re.compile(r"\$\{(\w+)\}")
# Places where only a text makes sense, so a `${x}` there never worked: `${x}.lower()`, `in ${x}`, `len(${x})`, and a
# comparison with a quoted text. `${x} > 5` stays: a page text that is a number works as code.
_TEXT_AFTER_RE = re.compile(r"\.\w+\(|\s*[!=]=\s*['\"]")
_TEXT_BEFORE_RE = re.compile(r"(?:\bin\s+|\blen\(\s*|['\"]\s*[!=]=\s*)$")


def _expression_tokens(expression: str) -> list[tokenize.TokenInfo] | None:
    """The expression's Python tokens; None when it is no readable line of Python or holds an f-string."""
    # Robot halves a doubled backslash before Python reads the text: `'Don\\'t'` is one string, of the same length here.
    text = expression.replace("\\\\", "_\\")
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return None
    clear = all(token.type != tokenize.FSTRING_START and text[token.start[1]:token.end[1]] == token.string
                for token in tokens if token.string)
    return tokens if clear else None


def _replace_spans(text: str, edits: list[tuple[int, int, str]]) -> str:
    for start, end, new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    return text


def _text_variables(suite: _Suite, test: _Test) -> set[str]:
    """The variables that hold a page text wherever the test reads them: every assignment in it is a plain read."""
    texts, others = set(), set()
    for step in test.steps:
        plain = (step.scalar_assign and len(step.assigns) == 1 and step.prefix in _BROWSER_PREFIXES
                 and _TEXT_READS.get(step.keyword) == len(step.args) and not _is_continued_below(suite.lines, step.line_no))
        (texts if plain else others).update(step.assigns)
        others.update(_canon_variable(name) for arg in step.args if arg.endswith("=") or _is_marker(step, "FOR")
                      for name in _VARIABLE_REF_RE.findall(arg))  # a one-line IF sets `${x}=` in its cells
    read = {step.line_no for step in test.steps}
    dropped = [re.sub(r":[^{}]*\}", "}", suite.lines[n]) for n in test.line_nos if n not in read]  # `${x: int}=`
    return {name for name in texts - others if not any(_mentions_variable(line, name) for line in dropped)}


def _read_as_text(expression: str, texts: set[str]) -> str:
    """The expression with every page-text variable written as `$name` where it is quoted, pasted in or a bare name."""
    tokens = _expression_tokens(expression)
    if tokens is None:
        return expression
    strings = [(token.start[1], token.end[1]) for token in tokens if token.type == tokenize.STRING]
    edits = []
    for match in _BRACED_NAME_RE.finditer(expression):
        if (_canon_variable(match.group(1)) in texts and not any(a <= match.start() < b for a, b in strings)
                and (_TEXT_AFTER_RE.match(expression, match.end()) or _TEXT_BEFORE_RE.search(expression[:match.start()]))):
            edits.append((*match.span(), f"${match.group(1)}"))
    bound, binding = set(), None
    for token in tokens:  # `for d in`, `lambda d:`: the expression's own names
        if token.string in ("for", "lambda"):
            binding = {"for": "in", "lambda": ":"}[token.string]
        elif token.string == binding:
            binding = None
        elif binding and token.type == tokenize.NAME:
            bound.add(token.string)
    for before, token, after, then in zip([None, *tokens], tokens, [*tokens[1:], None], [*tokens[2:], None, None]):
        near = {other.type for other in (before, after) if other is not None}
        quoted = _QUOTED_VARIABLE_RE.fullmatch(token.string) if token.type == tokenize.STRING else None
        name = (quoted.group(2) or quoted.group(3)) if quoted else token.string
        if _canon_variable(name) not in texts:
            continue
        if quoted:
            clear = tokenize.STRING not in near
        else:
            # A builtin or a module of that name (`string`, `time`) means the variable only as `name.lower()`.
            other_meaning = hasattr(builtins, name) or name in sys.stdlib_module_names
            clear = (token.type == tokenize.NAME and name not in bound
                     and (before is None or before.string not in (".", "$", "{")) and after.string not in ("=", "(")
                     and (not other_meaning or (after.string == "." and hasattr(str, then.string))))
        if clear:
            edits.append((token.start[1], token.end[1], f"${name}"))
    return _replace_spans(expression, edits)


def _is_number(node: ast.expr) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, ast.Constant) and type(node.value) in (int, float)


def _is_beyond_a_float(node: ast.expr) -> bool:
    """A number from 2**53 on: there `float` makes one number of two neighbours, and a wrong page would pass."""
    return _is_number(node) and abs(ast.literal_eval(node)) >= 2 ** 53


def _texts_as_numbers(expression: str, texts: set[str]) -> str:
    """`$count != 0` with the page text read as a number first: as a text, "0" is not 0, and no text is ever 6.

    Not a bare `float($count)`: it reads "NaN", "Infinity" and "12.999" (12999 in half of Europe), and each can pass a
    check on a wrong page. What is not one clear number stops with an error that names it, as in the prompt's number line.
    Comparisons joined by `and`, `or` and `not` are taken one by one. Left alone: one inside a call, a list or a pair
    (`$x < 9,999` is a pair, and always true once it stops failing), and an `==` in an `or`: on a text it is only false,
    and an error would hide the other half (`$x == 0 or $x == ''`). So is a number too long for `float`: as a text the check
    fails on every page. Only a check that the two differ is taken there too, since as a text it could never fail.
    shortcut: two read values (`$after < $before`) stay a comparison of texts, since names in alphabetical order are a
    right check; the writer's prompt tells it to convert both. Upgrade when a plan says which values are numbers.
    """
    tokens = _expression_tokens(expression)
    if tokens is None:
        return expression
    reads = [(sign.start[1], name.end[1], name.string) for sign, name in pairwise(tokens)
             if sign.string == "$" and _canon_variable(name.string) in texts]
    python = _replace_spans(expression, [(a, b, f"RF_READ_{i}") for i, (a, b, _) in enumerate(reads)] + [
        (token.start[1], token.end[1], "''") for token in tokens if token.type == tokenize.STRING])
    try:
        parts = [(ast.parse(_BRACED_NAME_RE.sub("RF_VAR", python).strip(), mode="eval").body, False, False)]
    except SyntaxError:
        return expression
    beside = set()
    for node, either, negated in parts:  # grows while it is read
        if isinstance(node, ast.BoolOp):
            parts += [(value, either or isinstance(node.op, ast.Or), negated) for value in node.values]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            parts.append((node.operand, either, True))
        elif isinstance(node, ast.Compare):
            differ = ast.Eq if negated else ast.NotEq
            if (any(map(_is_beyond_a_float, (node.left, *node.comparators)))
                    and not all(isinstance(op, differ) for op in node.ops)):
                continue
            for op, *sides in zip(node.ops, [node.left, *node.comparators], node.comparators):
                if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.NotEq)) or (
                        isinstance(op, ast.Eq) and (negated or not either)):
                    beside |= {side.id for side, other in (sides, sides[::-1])
                               if isinstance(side, ast.Name) and _is_number(other)}
    return _replace_spans(expression, [
        (a, b, f"float((re.fullmatch('-?[0-9]+([.][0-9]+)?(?<![.][0-9]{{3}})', ${name}.strip()) "
               f"or {{}}['not one clear number: ' + ${name}])[0])")
        for i, (a, b, name) in enumerate(reads) if f"RF_READ_{i}" in beside])


def _is_arithmetic(node: ast.expr, numbers: set[str]) -> bool:
    """A sum made of numbers, of names in `numbers` and of `float(…)`, `sum(…)` of one name, and nothing else."""
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)) and all(
            _is_arithmetic(side, numbers) for side in (node.left, node.right))
    if isinstance(node, ast.Call):
        return (isinstance(node.func, ast.Name) and node.func.id in ("float", "sum") and not node.keywords
                and len(node.args) == 1 and isinstance(node.args[0], ast.Name))
    return _is_number(node) or (isinstance(node, ast.Name) and node.id in numbers)


def _parse_numbers(expression: str, numbers: set[str]) -> tuple[ast.expr | None, set[str]]:
    """The expression's tree, each `${x}` and `$x` a name of the same length, and those names that stand for a number."""
    names = {f"_{name}__": name for name in _BRACED_NAME_RE.findall(expression)}
    names |= {f"_{name}": name for name in _EXPRESSION_VAR_RE.findall(expression)}
    try:
        tree = ast.parse(_BRACED_NAME_RE.sub(r"_\1__", expression).replace("$", "_"), mode="eval").body
    except (SyntaxError, ValueError):
        return None, set()
    return tree, {shown for shown, name in names.items() if _canon_variable(name) in numbers}


def _sums(steps: list[_Step]) -> tuple[set[str], set[str]]:
    """(the variables that hold a decimal number wherever the test sets them, those of them that an `Evaluate` computed
    from others)."""
    numbers, computed, others = set(), set(), set()
    for step in steps:
        read = step.keyword == "convert to number"
        if step.keyword == "evaluate" and step.args and not step.continued:
            tree, known = _parse_numbers(step.args[0], numbers)
            read = isinstance(tree, ast.Call) and isinstance(tree.func, ast.Name) and tree.func.id == "float"
            if isinstance(tree, ast.BinOp) and _is_arithmetic(tree, known):
                computed.update(step.assigns)
                read = True
        (numbers if read and step.scalar_assign else others).update(step.assigns)
    return numbers - others, computed - others


def _with_rounding(expression: str, numbers: set[str], computed: set[str]) -> str:
    """`${a} == ${b} * 10` on decimals -> `abs(${a} - (${b} * 10)) <= min(1e-5, 1e-9 * abs(${a}))`.

    A page shows rounded numbers, and Python's own sums are off in the 17th digit (0.1 + 0.2 is no 0.3): 62.1371192237 is
    not 10 * 6.2137119224. One part in a billion is less than anybody means by "equal", and the fixed limit keeps whole
    numbers and money exact at any size: 20 and 21, 19.99 and 20.00, 1000000000.01 and 1000000000.02 stay different.
    Only one `==` as the whole expression, with a computed side, every name on both sides a decimal number of this test; a
    `round(…)` has its own rounding, and a part of 0 is 0: `… == 0` stays."""
    tree, known = _parse_numbers(expression, numbers)
    if not (isinstance(tree, ast.Compare) and len(tree.ops) == 1 and isinstance(tree.ops[0], ast.Eq)):
        return expression
    sides = (tree.left, tree.comparators[0])
    if any(_is_number(side) and not ast.literal_eval(side) for side in sides):
        return expression
    summed = {f"_{name}{end}" for name in _VARIABLE_USE_RE.findall(expression) for name, end in ((name[0], "__"), (name[1], ""))
              if name and _canon_variable(name) in computed}
    if not all(_is_arithmetic(side, known) for side in sides) or not any(
            isinstance(side, ast.BinOp) or (isinstance(side, ast.Call) and side.func.id == "sum")
            or (isinstance(side, ast.Name) and side.id in summed) for side in sides):
        return expression
    source = expression.encode()  # ast counts in bytes
    left, right = (source[side.col_offset:side.end_col_offset].decode() for side in sides)
    size = min(left, right, key=len)
    right = f"({right})" if isinstance(sides[1], ast.BinOp) else right
    return f"abs({left} - {right}) <= min(1e-5, 1e-9 * abs({size}))"


def _inner_scope_names(tree: ast.AST) -> set[str]:
    """The names read in a lambda's body or in a comprehension (its first list excepted): there Python sees neither
    Robot's variables nor the modules Robot imports by name."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Lambda):
            parts = [node.body]
        elif generators := getattr(node, "generators", None):
            parts = [getattr(node, field) for field in ("elt", "key", "value") if hasattr(node, field)]
            parts += [generators[0].target, *generators[0].ifs, *generators[1:]]
        else:
            continue
        names |= {name.id for part in parts for name in ast.walk(part) if isinstance(name, ast.Name)}
    return names


def _bind_inner_names(expression: str, modules: str) -> str:
    """`any(d in $x for d in [...])` -> `(lambda x: any(d in x for d in [...]))($x)`; unchanged when Python sees every
    name where it stands. `modules` is the call's own `modules=` cell: Python sees those everywhere."""
    tokens = _expression_tokens(expression)
    if tokens is None:
        return expression
    reads = [(sign.start[1], name.end[1], name.string) for sign, name in pairwise(tokens)
             if sign.string == "$" and name.type == tokenize.NAME]
    python = _replace_spans(expression, [(a, b, f"RF_VAR_{name}") for a, b, name in reads] + [
        (token.start[1], token.end[1], "''") for token in tokens if token.type == tokenize.STRING])
    try:
        tree = ast.parse(_BRACED_NAME_RE.sub("0", python).strip(), mode="eval")
    except SyntaxError:
        return expression
    own = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    own |= {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
    inner = _inner_scope_names(tree) - own
    imported = sys.stdlib_module_names - own - set(re.split(r"\W+", modules))
    if not inner & imported and not any(name.startswith("RF_VAR_") for name in inner):
        return expression
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    imports = sorted(names & imported)
    taken = names | own | set(dir(builtins))
    parameters: dict[str, str] = {}
    for _, _, name in reads:
        if name not in parameters:
            parameter = name
            while parameter in taken or iskeyword(parameter):
                parameter += "_"
            taken.add(parameter)
            parameters[name] = parameter
    body = _replace_spans(expression, [(a, b, parameters[name]) for a, b, name in reads])
    return (f"(lambda {', '.join([*parameters.values(), *imports])}: {body})"
            f"({', '.join([*(f'${name}' for name in parameters), *imports])})")


def _asks_of_each_row(node: ast.expr) -> tuple[str, str, str] | None:
    """(text, list, the row's name) of `all('X' in row for row in L)` and of `not any(row for row in L if 'X' not in row)`."""
    call = node.operand if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) else node
    if not (isinstance(call, ast.Call) and len(call.args) == 1 and isinstance(call.args[0], (ast.GeneratorExp, ast.ListComp))
            and isinstance(call.func, ast.Name) and call.func.id == ("all" if call is node else "any")):
        return None
    rows, *more = call.args[0].generators
    if more or not isinstance(rows.iter, ast.Name) or not isinstance(rows.target, ast.Name):
        return None
    parts = [call.args[0].elt] if call is node else [call.args[0].elt, *rows.ifs]
    for part in parts:  # grows while it is read
        if isinstance(part, ast.BoolOp):
            parts += part.values
        elif (isinstance(part, ast.Compare) and isinstance(part.ops[0], ast.In if call is node else ast.NotIn)
                and isinstance(part.left, ast.Constant) and isinstance(part.left.value, str)
                and [ast.unparse(side) for side in part.comparators] == [rows.target.id]):
            return part.left.value, rows.iter.id, rows.target.id
    return None


def _text_in_a_row(expression: str) -> str:
    """`'X' in $rows and all('X' in row for row in $rows)` -> `any('X' in row for row in $rows) and all(…)`.

    `'X' in $rows` asks for a row that is nothing but X; the check beside it says that X is a part of each row. Alone it
    stays: `'Blue' in $options` asks for a whole option, and a part of one would pass on "Light Blue"."""
    if " for " not in expression or " in $" not in expression:
        return expression
    # Robot's variables as Python names of the same length, so every place in the tree is a place in the expression.
    python = re.sub(r"\$\{(\w+)\}", r"_\1__", expression).replace("$", "_")
    try:
        tree = ast.parse(python, mode="eval")
    except (SyntaxError, ValueError):
        return expression
    source, edits = expression.encode(), []  # ast counts in bytes

    def text_of(node: ast.expr) -> bytes:
        return source[node.col_offset:node.end_col_offset]

    for node in ast.walk(tree):
        if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And)):
            continue
        rows = {asked[:2]: asked[2] for value in node.values if (asked := _asks_of_each_row(value))}
        for value in node.values:
            if (isinstance(value, ast.Compare) and len(value.ops) == 1 and isinstance(value.ops[0], ast.In)
                    and isinstance(value.left, ast.Constant) and isinstance(value.comparators[0], ast.Name)
                    and (row := rows.get((value.left.value, value.comparators[0].id)))):
                edits.append((value.col_offset, value.end_col_offset, b"any(%b in %b for %b in %b)" % (
                    text_of(value.left), row.encode(), row.encode(), text_of(value.comparators[0]))))
    for start, end, new in sorted(edits, reverse=True):
        source = source[:start] + new + source[end:]
    return source.decode()


def _double_escapes(expression: str) -> str:
    """The backslashes Robot would drop doubled, inside the expression's strings."""
    tokens = _expression_tokens(expression) or []
    edits = []
    for i, token in enumerate(tokens):
        if token.type != tokenize.STRING:
            continue
        text = _STRING_ESCAPE_RE.sub(r"\\\\", expression[token.start[1]:token.end[1]])
        call = [before.string for before in tokens[max(i - 4, 0):i]]
        if ("r" in re.match(r"\w*", text).group().lower() or (call[:2] == ["re", "."] and call[-1] == "(")
                or _REGEX_CLASS_RE.search(text)):
            text = _REGEX_ESCAPE_RE.sub(r"\\\\", text)
        edits.append((token.start[1], token.end[1], text))
    return _replace_spans(expression, edits)


def _pattern_index(step: _Step) -> int | None:
    """Which argument of the step is a regular expression: a Should Match Regexp's second, a getter's after `matches`."""
    if _squash(step.keyword) in _PATTERN_KEYWORDS:
        return 1 if len(step.args) > 1 else None
    if step.keyword.startswith("get ") and step.prefix in _BROWSER_PREFIXES and "matches" in step.args[:-1]:
        return step.args.index("matches") + 1
    return None


def _check_expression_rewrites(suite: _Suite) -> dict[int, str]:
    """line number -> rewritten line, for every expression and pattern Robot would read as something else."""
    rewrites = {}
    patterns = []
    for test in suite.tests:
        if _is_templated(test):
            continue
        texts, sums = _text_variables(suite, test), _sums(test.steps)
        for step in test.steps:
            if step.setting or step.continued or _is_continued_below(suite.lines, step.line_no) or not step.args:
                continue
            at, cell = _pattern_index(step), None
            if at is not None:
                cell = _REGEX_ESCAPE_RE.sub(r"\\\\", step.args[at])
                if _SCALAR_CELL_RE.fullmatch(cell):
                    patterns.append(_canon_variable(cell[2:-1]))
            elif _squash(step.keyword) in _EXPRESSION_KEYWORDS and step.prefix in _BUILTIN_PREFIXES:
                at = 0
                modules = next((arg for arg in step.args if arg.startswith("modules=")), "")
                cell = _text_in_a_row(_read_as_text(step.args[0], texts))
                if step.keyword == "should be true":
                    cell = _with_rounding(_texts_as_numbers(cell, texts), *sums)
                cell = _double_escapes(_bind_inner_names(cell, modules))
            if cell is not None and cell != step.args[at]:
                parts = list(step.parts)
                parts[step.arg_idx[at]] = cell
                rewrites[step.line_no] = "".join(parts) + step.eol
    for name in set(patterns):  # a pattern the model put in a variable that is nothing else
        rows = _definition_lines(suite, name)
        uses = sum(_mentions_variable(line, name) for line in suite.lines)
        if rows and uses == patterns.count(name) + len(rows):
            doubled = {row: _REGEX_ESCAPE_RE.sub(r"\\\\", suite.lines[row]) for row in rows}
            rewrites.update({row: line for row, line in doubled.items() if line != suite.lines[row]})
    return rewrites


def rewrite_check_expressions(robot_code: str) -> str:
    """Write a check's Python expression and its regular expression so that Robot hands Python what the test means.

    Six faults `robot --dryrun` cannot see, each only for a variable whose every value in the test is a plain
    `Get Text` / `Get Title` / `Get Url` read (always a text), except where noted:
    - the variable in quotes, pasted in as code or without its sign (`"$x"`, `'${x}'`, `${x}.lower()`, `len(x)`)
      becomes `$x`, the value itself: `'undefined' not in "$x"` compares with the two characters `$x` and always passes;
    - `$x` beside a number in a `Should Be True` is read as a number first: `$x != 0` passes on a page that shows 0;
    - a computed sum of decimals that must be equal to another number may differ by the rounding (`_with_rounding`);
    - any variable or module read inside a generator or a lambda, where Python cannot see it, is handed in through one
      `(lambda x: …)($x)`;
    - a text looked for in a list of whole rows is looked for in each row (`_text_in_a_row`; no page read needed);
    - a single backslash of a regular expression is doubled (`\\d` reaches Python as `d`), also where a
      variable used as a pattern only gets its value.
    Left alone: a Get Attribute / Get Property value (it can be None, a number or a truth value), `${x} > 5`, a variable
    inside a longer string, f-strings, a check inside `Run Keyword …` or a user keyword, a continued line, templated tests,
    and files that hold a `TRY` or define one of the keywords. Idempotent.
    """
    suite = _parse_suite(robot_code or "")
    if suite is None:
        return robot_code
    return _apply_rewrites(
        robot_code, suite, _check_expression_rewrites(suite), _CHECK_EXPRESSION_GUARD,
        "Check expression normalizer", "check(s)", "the value the test means (signal: check-expression)",
    )


# ---------------------------------------------------------------------------
# Empty names: a *** Variables *** row without a value that a check reads. Runs
# on the shared suite reader above.
# ---------------------------------------------------------------------------

def _reads_only(step: _Step, name: str) -> bool:
    """True for a check or a locator keyword whose first argument (both sides of a `Should Not Be Equal …`) reads `name`
    and no other variable."""
    if not step.args or not (step.keyword in _LOCATOR_KEYWORDS or (
            step.keyword.startswith("should ") and not step.keyword.startswith("should be equal"))):
        return False
    read = " ".join(step.args[:2 if step.keyword.startswith("should not be equal") else 1])
    names = [re.split(r"[.\[]", ref, maxsplit=1)[0] for ref in _VARIABLE_REF_RE.findall(read)]
    if _squash(step.keyword) in _EXPRESSION_KEYWORDS:
        names += _bare_variable_names(step.args[0])
    return {_canon_variable(ref) for ref in names} == {name}


def _empty_name_rewrites(suite: _Suite) -> dict[int, str]:
    """line number of each row without a value that only gets in a check's way -> the comment that takes its place."""
    rewrites = {}
    steps = {step.line_no: step for test in suite.tests if not _is_templated(test) for step in test.steps}
    for name in [name for name, value in suite.variables.items() if value == ""]:
        lines = [n for n, line in enumerate(suite.lines) if not line.lstrip().startswith("#")
                 and _mentions_variable(re.sub(r":[^{}]*\}", "}", line), name)]  # `${x: str}=` sets `${x}`
        uses = [steps[n] for n in lines if n in steps]
        rows = [n for n in lines if n not in steps]
        may_set = any(name in step.assigns or step.keyword in ("for", "if", "else if", "else")
                      or any(arg.endswith("=") for arg in step.args) for step in uses)
        if len(rows) == 1 and not may_set and any(_reads_only(step, name) for step in uses):
            row = suite.lines[rows[0]]
            cell = _VARIABLE_REF_RE.search(row).group(0)
            rewrites[rows[0]] = f"# {cell} has no value and nothing sets it" + ("\r" if row.endswith("\r") else "")
    return rewrites


def drop_empty_names(robot_code: str) -> str:
    """Take away a *** Variables *** row without a value (`${xx}` alone) when a check reads it and nothing ever sets it.

    To Robot the row is an empty text, so `Should Not Contain    ${xx}    undefined` passes on any page: the test read
    the page into another name. Without the row Robot stops with "Variable '${xx}' not found", and the plan check
    (`plan_check.unset_names`) asks the writer for the name it meant. A comment line takes the row's place.

    Only when a `Should …` check, or a keyword that takes a locator, reads that name and no other variable as its first
    argument (a `Should Not Be Equal …`: as its first two).
    Left alone: a name any line may set (an assignment, a loop, a one-line IF), `Should Be Equal …` (the page
    may have to show nothing), a check that compares it with another variable, a name typed, logged or joined only, a name
    another row, a setting, a user keyword or a templated test mentions, and files that catch errors. Idempotent.
    """
    suite = _parse_suite(robot_code or "")
    if suite is None:
        return robot_code
    return _apply_rewrites(
        robot_code, suite, _empty_name_rewrites(suite), (),
        "Empty name normalizer", "row(s) without a value", "a comment, so the check that reads the name fails (signal: empty-name)",
    )


# ---------------------------------------------------------------------------
# Empty loops: a FOR over a `Get Elements` list that checks each row's text
# passes when the list is empty. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

# Should Not Be Empty is what it writes; the others are the keywords whose meaning the rule reads.
_EMPTY_LOOP_GUARD = (
    "Should Not Be Empty", "Get Elements", "Get Text", "Should Contain", "Exit For Loop If", "Continue For Loop If",
)
_EMPTY_LOOP_MESSAGE = "No matching element was found, so nothing was checked"
# The one blank-row skip accepted; group 1 is the variable it tests.
_BLANK_ROW_SKIP_RE = re.compile(r"len\(\$(\w+)\.strip\(\)\) == 0")
# `@{rows}=` / `${rows}=` with a plain name (no type, no attribute, no item, nothing nested).
_LIST_ASSIGNMENT_RE = re.compile(r"[$@]\{([^${}@&%.\[\]:]+)\}\s*=?")
_LIST_CELL_RE = re.compile(r"@\{([^{}]+)\}")


def _is_marker(step: _Step, marker: str) -> bool:
    """True when the step is exactly the upper-case Robot marker (`FOR`, `END`): Robot reads no other case."""
    return step.keyword_idx is not None and step.parts[step.keyword_idx].strip() == marker


def _names_an_argument(value: str) -> bool:
    """`item=Oak` in a `Should Contain` line: Robot reads an argument's name, not the text."""
    return "=" in value and value.split("=", 1)[0] in _SHOULD_CONTAIN_ARGUMENTS


def _is_text_check(step: _Step, text_var: str) -> bool:
    """A BuiltIn `Should Contain    ${text}    VALUE [ignore_case=True]` on the variable `text_var`."""
    if (step.setting or step.continued or step.assigns or step.keyword != "should contain"
            or step.prefix not in _BUILTIN_PREFIXES or len(step.args) not in (2, 3)
            or step.args[2:] not in ([], ["ignore_case=True"])):
        return False
    target = _SCALAR_CELL_RE.fullmatch(step.args[0])
    value = step.args[1]
    return (target is not None and _canon_variable(target.group(1)) == text_var
            and not _names_an_argument(value))


def _empty_loop_line(suite: _Suite, test: _Test, i: int) -> str | None:
    """The `Get Elements` line of `test.steps[i]` followed by the guard line, or None unless a loop of the
    accepted shape follows it (see rewrite_empty_loop_checks)."""
    steps = test.steps
    get = steps[i]
    if (get.continued or len(get.assigns) != 1 or get.keyword != "get elements"
            or get.prefix not in _BROWSER_PREFIXES or len(get.args) != 1
            or get.args[0].startswith(("@{", "&{")) or i + 1 >= len(steps)):
        return None
    assigned = _LIST_ASSIGNMENT_RE.fullmatch(get.parts[_content_cells(get.parts)[0]].strip())
    loop = steps[i + 1]
    if assigned is None or loop.continued or loop.assigns or not _is_marker(loop, "FOR") or len(loop.args) != 3:
        return None
    name = assigned.group(1)
    row = _SCALAR_CELL_RE.fullmatch(loop.args[0])
    source = _LIST_CELL_RE.fullmatch(loop.args[2])
    if (row is None or loop.args[1] != "IN" or source is None
            or _canon_variable(source.group(1)) != _canon_variable(name)):
        return None
    end = next((j for j in range(i + 2, len(steps)) if _is_marker(steps[j], "END")), None)
    if end is None or steps[end].args or steps[end].assigns or steps[end].continued:
        return None
    body = steps[i + 2:end]
    if len(body) < 2 or any(step.setting or step.continued for step in body):
        return None
    read, rest = body[0], body[1:]
    if (not read.scalar_assign or len(read.assigns) != 1 or read.keyword != "get text"
            or read.prefix not in _BROWSER_PREFIXES or len(read.args) != 1):
        return None
    read_of = _SCALAR_CELL_RE.fullmatch(read.args[0])
    if read_of is None or _canon_variable(read_of.group(1)) != _canon_variable(row.group(1)):
        return None
    text_var = read.assigns[0]
    if rest[0].keyword in ("exit for loop if", "continue for loop if"):
        skip, rest = rest[0], rest[1:]
        skips = _BLANK_ROW_SKIP_RE.fullmatch(skip.args[0]) if len(skip.args) == 1 else None
        if skip.assigns or skip.prefix not in _BUILTIN_PREFIXES or skips is None or _canon_variable(skips.group(1)) != text_var:
            return None
    if not rest or not all(_is_text_check(step, text_var) for step in rest):
        return None
    canon = _canon_variable(name)
    if any(n not in (get.line_no, loop.line_no) and _mentions_variable(suite.lines[n], canon) for n in test.line_nos):
        return None
    # A line Robot runs that the reader dropped (typed or item assignment, a one-space-indented line, an
    # unindented `...` line) could sit anywhere between the loop's lines: only those lines may be there.
    shown = {loop.line_no, *(step.line_no for step in body)}
    for n in range(get.line_no + 1, steps[end].line_no):
        stripped = suite.lines[n].strip()
        if stripped and not stripped.startswith("#") and n not in shown:
            return None
    guard = f"{get.parts[1]}Should Not Be Empty    ${{{name}}}    msg={_EMPTY_LOOP_MESSAGE}{get.eol}"
    return f"{suite.lines[get.line_no]}\n{guard}"


def _empty_loop_rewrites(suite: _Suite) -> dict[int, str]:
    """line number of each accepted `Get Elements` line -> that line + "\\n" + the guard line."""
    rewrites = {}
    for test in suite.tests:
        # Robot runs every row of a templated test, the guard included, as the template's arguments.
        if any(step.setting and re.sub(_SPACE_UNDERSCORE, "", step.keyword) == "[template]" for step in test.steps):
            continue
        for i, step in enumerate(test.steps):
            line = _empty_loop_line(suite, test, i)
            if line is not None:
                rewrites[step.line_no] = line
    return rewrites


def rewrite_empty_loop_checks(robot_code: str) -> str:
    """Put `Should Not Be Empty    ${rows}    msg=…` after a `Get Elements` line whose list is only checked in a loop.

    A FOR over an empty list runs zero times, and `Get Elements` waits up to the Browser timeout for the first match
    and then returns `[]` without failing: `Fill Text` a search that matches nothing, loop over the rows, and the
    test passes having checked nothing.

    Rewritten, inside one test: `@{rows}=    Get Elements    LOCATOR` (or `${rows}=`, plain name, one argument, no
    library prefix or `Browser.`), the very next step `FOR    ${row}    IN    @{rows}`, and a body, up to the first
    `END`, of exactly: `${text}=    Get Text    ${row}`; optionally one `Exit For Loop If` / `Continue For Loop If`
    whose only argument is `len($text.strip()) == 0`; then one or more BuiltIn `Should Contain    ${text}    VALUE`
    (optionally with `ignore_case=True`; VALUE not a named argument). The new line carries the `Get Elements`
    line's indent and line end. Comment and blank lines may sit anywhere.

    Left alone: any other body (a `Should Not Contain`, a `Log`, an `IF`, a count), a step between the two lines,
    `IN RANGE` / `IN ENUMERATE`, any other skip condition, a read variable that is not the checked one, a list named
    on any other line of the test (a second loop, a `Get Length`, a `Log` after `END`), lower-case `for` / `In` /
    `end` (Robot reads a lower-case `for` / `end` as a keyword call and rejects any other spelling of `IN`), a FOR
    with no `END`, a `...`-continued line, any line between `Get Elements` and `END` that the shared reader drops
    (typed or item assignment, a one-space-indented line, an unindented `...` line), a test with a `[Template]`
    setting line in its body (a template on the test-name line is not seen; Robot then fails the file at dryrun with
    or without the new line), a loop in a user keyword, and whole files that hold `language:`, a `TRY`, their own
    keywords under an error-catching wrapper, or their own `Should Not Be Empty` / `Get Elements` / `Get Text` /
    `Should Contain` / `Exit For Loop If` / `Continue For Loop If`, or that the reader refuses.

    Idempotent: after the rewrite the next step is no longer the FOR. If `rewrite_text_checks_whole_word` ever
    reaches loop bodies, accept `Should Match Regexp` here or run this first.
    """
    if not robot_code:
        return robot_code
    squashed = re.sub(_SPACE_UNDERSCORE, "", robot_code.lower())
    if "getelements" not in squashed or "shouldcontain" not in squashed:
        return robot_code
    if "language:" in robot_code.lower():
        return robot_code  # translated settings (a template among them) are invisible to the reader
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(
        robot_code, suite, _empty_loop_rewrites(suite), _EMPTY_LOOP_GUARD,
        "Empty loop normalizer", "loop(s)", "a Should Not Be Empty guard (signal: empty-loop-guard)",
    )


# ---------------------------------------------------------------------------
# Collected lists: a loop collects the prices, then `$prices == sorted($prices)`
# passes for no price at all. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

_STAYS_EMPTY = frozenset({"sorted", "list", "tuple", "set", "reversed", "zip", "enumerate", "len", "range"})


def _is_empty_without(node: ast.expr, names: set[str]) -> bool:
    """Is this nothing (or 0) when the list called one of `names` holds nothing?"""
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Name) and node.func.id in _STAYS_EMPTY and bool(node.args) and _is_empty_without(node.args[0], names)
    if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
        return _is_empty_without(node.generators[0].iter, names)
    if isinstance(node, ast.BinOp):  # range(len($prices) - 1)
        return _is_empty_without(node.left, names)
    return isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice) and _is_empty_without(node.value, names)


def _holds_for_nothing(node: ast.expr, names: set[str]) -> bool:
    """Does the check compare the list with itself, or ask something of all its rows? Not when it asks that a row is not
    something: there an empty list may be the right answer."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return any(_holds_for_nothing(part, names) for part in node.values)
    if isinstance(node, ast.Compare):
        return (len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
                and _is_empty_without(node.left, names) and _is_empty_without(node.comparators[0], names))
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "all" and len(node.args) == 1
            and isinstance(node.args[0], (ast.GeneratorExp, ast.ListComp)) and _is_empty_without(node.args[0], names)
            and not any(isinstance(n, (ast.Not, ast.NotIn, ast.NotEq)) for n in ast.walk(node.args[0].elt)))


def _collected_list_rewrites(suite: _Suite) -> dict[int, str]:
    """line number of each such check -> the guard line + "\n" + it."""
    rewrites = {}
    for test in suite.tests:
        steps = test.steps
        paths = None if _is_templated(test) else _block_paths(steps)
        if paths is None:
            continue
        for made, create in enumerate(steps):
            if (create.keyword != "create list" or create.args or create.continued or len(create.assigns) != 1
                    or (name := create.assigns[0]) in suite.variables or sum(name in s.assigns for s in steps) != 1):
                continue
            used = [(i, s) for i, s in enumerate(steps) if s.args and (cell := _LIST_ASSIGNMENT_RE.fullmatch(s.args[0]))
                    and _canon_variable(cell.group(1)) == name]
            fills = [i for i, s in used if s.keyword == "append to list"]
            if not fills or any(paths[i] == paths[made] for i in fills) or any(s.keyword == "should not be empty" for _, s in used):
                continue
            if any(s.keyword in _CONDITIONS and not (s.args and _BLANK_ROW_SKIP_RE.fullmatch(s.args[0])) for s in steps[made:fills[-1]]):
                continue  # the loop picks its rows ("those below 0"): none may be the right answer
            for i in range(fills[-1] + 1, len(steps)):
                step = steps[i]
                if (step.keyword != "should be true" or step.prefix not in _BUILTIN_PREFIXES or not step.args or step.assigns
                        or step.continued or paths[i] != paths[made]):
                    continue
                tree, _ = _parse_numbers(step.args[0], set())
                names = {form for ref in _BRACED_NAME_RE.findall(step.args[0]) if _canon_variable(ref) == name for form in [f"_{ref}__"]}
                names |= {f"_{ref}" for ref in _EXPRESSION_VAR_RE.findall(step.args[0]) if _canon_variable(ref) == name}
                if tree is not None and _holds_for_nothing(tree, names):
                    eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
                    cell = "${" + _ASSIGNED_NAME_RE.match(create.parts[_content_cells(create.parts)[0]]).group(1) + "}"
                    rewrites[step.line_no] = (f"{step.parts[1]}Should Not Be Empty    {cell}    msg={_EMPTY_LOOP_MESSAGE}{eol}\n"
                                              + suite.lines[step.line_no])
                    break  # the checks below it are only reached with a row
    return rewrites


def guard_collected_lists(robot_code: str) -> str:
    """Put `Should Not Be Empty    ${prices}    msg=…` above a check that a list without a row passes too.

        @{prices}=    Create List
        FOR … `Append To List    ${prices}    ${number}` … END
        Should Not Be Empty    ${prices}    msg=No matching element was found, so nothing was checked
        Should Be True    $prices == sorted($prices)

    The same hole as the empty loop above, one step later: `Get Elements` returns [] without failing, and [] is sorted.
    For a list that starts empty and is filled in loops only, and a `Should Be True` in the block it was made in that
    compares the list with itself (`$x == sorted($x)`, `len(set($x)) == len($x)`) or asks something of `all(…)` its rows.
    Left alone: a check that fails on an empty list by itself (a count, a sum, `'a' in $x`), one for which an empty list may
    be right (`$x == []`, `not any(…)`, `all(… not in …)`, a loop that picks its rows by a condition other than the blank-row
    skip), templated tests, user keywords, files with a TRY or an own keyword of these names. shortcut: `Lists Should Be Equal` with a sorted copy is not read (in no stored test). Idempotent."""
    if "appendtolist" not in _squash(robot_code or ""):
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(robot_code, suite, _collected_list_rewrites(suite), ("Should Not Be Empty", "Create List", "Append To List", "Should Be True"),
                           "Collected list", "check(s)", "a Should Not Be Empty guard first (signal: empty-list-guard)")


# ---------------------------------------------------------------------------
# One-element reads: `Get Text    ${products}    contains    X` above the loop
# that looks for X in all of them. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

# The loop of a check "X is in the results", its cells joined by a tab: a flag, set when one row holds X, asserted below.
_ANY_ROW_LOOP_RE = re.compile("\n".join((
    r"[$@]\{(?P<rows>\w+)\} ?=?\tGet Elements\t[^\t\n]+",
    r"\$\{(?P<found>\w+)\} ?=?\tSet Variable\t(?:\$\{False\}|False)",
    r"FOR\t\$\{(?P<row>\w+)\}\tIN\t@\{(?P=rows)\}",
    r"\$\{(?P<text>\w+)\} ?=?\tGet Text\t\$\{(?P=row)\}",
    r"(?:Continue For Loop If\tlen\(\$(?P=text)\.strip\(\)\) == 0\n)?"
    r"(?:\$\{(?P<status>\w+)\} ?=?\tRun Keyword And Return Status\t(?:Should Contain\t\$\{(?P=text)\}\t[^\t\n]+(?:\tignore_case=True)?"
    # what check_texts_as_shown makes of it: the message still says the whole text
    r"|Should Match Regexp\t\$\{(?P=text)\}\t[^\t\n]+\tmsg='\$\{(?P=text)\}' does not contain '(?P<planned>[^\t\n]+)' \(whole words, any letter case\)\tvalues=False)\n"
    r"IF\t\$\{(?P=status)\}"
    # `"Combination Pliers".lower() in $text.lower()`
    r"""|IF\t(?P<quote>["'])(?P<said>(?:(?!(?P=quote))[^\\{}\t\n])+)(?P=quote)(?:\.(?P<said_case>lower|upper|casefold)\(\))?"""
    r" in \$(?P=text)(?:\.strip\(\))?(?:\.(?P<row_case>lower|upper|casefold)\(\))?(?:\.strip\(\))?)",
    r"\$\{(?P=found)\} ?=?\tSet Variable\t(?:\$\{True\}|True)",
    r"(?:BREAK\n)?END",
    "END",
    r"Should Be True\t(?:\$\{(?P=found)\}|\$(?P=found))(?:\tmsg=[^\t\n]+)?")))
_ANY_ROW_LOOP_STEPS = range(9, 13)  # without and with the blank-row skip, the status and the BREAK
_ONE_ELEMENT_GUARD = ("Get Text", "Get Elements", "Set Variable", "Should Contain", "Should Be True")
_QUOTED_IN_VALUE_RE = re.compile(r"""(["'])([^"'$\\]+)\1 in value""")
# A locator that names one element by its form: there a read of one element is right.
_ONE_BY_FORM_RE = re.compile(r"id=[^>]*|.*\bnth=-?\d+|.*\)\[\d+\]")
_SIMPLE_SELECTOR = r"\[[^\[\]]*\]|[.#]?[\w-]++"
_ONE_COMPOUND_RE = re.compile(rf"(?:{_SIMPLE_SELECTOR})++")
_PLAIN_CSS_RE = re.compile(r"(?:\[[^\[\]]*\]|[\w.#>+~ -])+")


def _can_be_in_a_row(said: str, said_case: str | None, row_case: str | None) -> bool:
    """Is an IF's text one a row can hold, in the letter case both sides are brought to? `"Pliers" in $text.lower()` is never
    true, and `"Pliers".lower() in $text` looks for another text."""
    return (said == said.strip() and said_case in (None, row_case)
            and (row_case is None or said_case is not None or getattr(said, row_case)() == said))


def _any_row_check(suite: _Suite, test: _Test, i: int, resolved: list[list[str | None]] | None = None) -> tuple[str, str | None] | None:
    """The text as written, and its value in `resolved`, when step `i` is the `Get Elements` of a loop that looks for one text
    in its rows and the test fails unless a row holds it (`_ANY_ROW_LOOP_RE`, no other line between); else None.
    The one reader of such loops: the plan check, the wait and the dropped read all ask it."""
    for count in _ANY_ROW_LOOP_STEPS:
        steps = test.steps[i:i + count]
        loop = _ANY_ROW_LOOP_RE.fullmatch("\n".join("\t".join(_line_cells(suite.lines[step.line_no])) for step in steps))
        if not loop:
            continue
        names = [loop[group] for group in ("rows", "found", "row", "text", "status") if loop[group]]
        if len({_canon_variable(name) for name in names}) < len(names):
            return None  # one name for two things: a row's text in the flag makes the check pass
        # A line Robot runs that the reader dropped, or a `...` line, changes what the loop does.
        first, last = steps[0].line_no, steps[-1].line_no
        shown = {step.line_no for step in steps}
        if (any(line.strip() and not line.strip().startswith("#") and n not in shown
                for n, line in enumerate(suite.lines[first:last], first)) or _is_continued_below(suite.lines, last)):
            return None
        if loop["said"]:
            return (loop["said"],) * 2 if _can_be_in_a_row(loop["said"], loop["said_case"], loop["row_case"]) else None
        if loop["planned"]:
            return (loop["planned"],) * 2
        at = next(n for n in range(i, i + count) if test.steps[n].keyword == "run keyword and return status")
        cell = test.steps[at].args[2]
        return None if _names_an_argument(cell) else (cell, resolved and resolved[at][2])
    return None


def any_row_loops(robot_code: str) -> list[tuple[str, str, str]]:
    """(flag, the loop's own locator, the text it looks for) of each loop _any_row_check accepts: two loops share the names
    `${element}` and `${text}`, not their locators. [] for a file the reader refuses."""
    suite = _parse_suite(robot_code)
    return [(f"${{{test.steps[i + 1].assigns[0]}}}", test.steps[i].args[0], text[0]) for test in (suite.tests if suite else ())
            for i in range(len(test.steps)) if (text := _any_row_check(suite, test, i)) is not None]


def _holds_every_row(wide: str, rows: str) -> bool:
    """True when each element of the locator `rows` is one of `wide`: the same locator, or `wide` is one plain CSS part that
    the last part of `rows` repeats (`.card`, `div > a.card`)."""
    if _canon_locator(wide) == _canon_locator(rows):
        return True
    # Only the quotes around a value go: `[title="O'Reilly"]` is not `[title="OReilly"]`.
    wide, rows = (re.sub(r"""=(["'])([^"']*)\1\]""", r"=\2]", locator.removeprefix("css=")) for locator in (wide, rows))
    if not _ONE_COMPOUND_RE.fullmatch(wide) or not _PLAIN_CSS_RE.fullmatch(rows) or ">>>" in rows:  # another document
        return False
    last = re.split(r"[ >+~]+(?![^\[]*\])", rows)[-1]
    return set(re.findall(_SIMPLE_SELECTOR, wide)) <= set(re.findall(_SIMPLE_SELECTOR, last))


def _set_in_the_body(steps: list[_Step]) -> set[str]:
    """The names the test body sets: each may have another value at each line (a branch, a loop)."""
    return {name for step in steps for name in step.assigns} | {
        _canon_variable(name) for step in steps if step.keyword in ("for", "if", "else if", "else", "except")
        for name in _VARIABLE_REF_RE.findall(" ".join(step.args))}


def _set_for_sure(steps: list[_Step]) -> set[str]:
    """The names the test body sets once, outside every block: their value is known."""
    set_by = Counter(name for step in steps for name in step.assigns)
    set_by.update(_set_in_the_body([step for step in steps if not step.assigns]))  # a loop's, a one-line IF's
    return {name for step, path in zip(steps, _block_paths(steps) or []) if not path for name in step.assigns if set_by[name] == 1}


def _one_element_reads(suite: _Suite) -> dict[int, str]:
    """line number of each read that the loop right below it makes needless -> the mark of a dropped line. Only where
    add_value_waits gives that loop its wait: the read waited for the text."""
    drop = {}
    for test in suite.tests:
        steps = test.steps
        paths = None if _is_templated(test) else _block_paths(steps)
        if paths is None:
            continue
        resolved = _follow(test, suite.variables)
        set_here = _set_in_the_body(steps)
        for i, step in enumerate(steps):
            if (step.keyword != "get text" or step.prefix not in _BROWSER_PREFIXES or step.assigns or len(step.args) != 3
                    or paths[i] or _is_continued_below(suite.lines, step.line_no)
                    or (text := _any_row_check(suite, test, i + 1, resolved)) is None
                    or not _rows_wait_cells(suite, test, i + 1, resolved)):
                continue
            wide, operator, wanted = resolved[i]
            if operator == "validate":
                quoted = _QUOTED_IN_VALUE_RE.fullmatch(wanted or "")
                wanted = quoted and quoted[2]
            elif operator not in _CONTAINS_OPERATORS:
                continue
            rows, looked_for = resolved[i + 1][0], text[1]
            cells = (step.args[0], step.args[2], steps[i + 1].args[0], text[0])
            if (wide and rows and wanted and wanted == looked_for and not _ONE_BY_FORM_RE.fullmatch(_canon_locator(wide))
                    and _holds_every_row(wide, rows) and not any(_mentions_variable(cell, name) for cell in cells for name in set_here)):
                drop[step.line_no] = "\0"
    return drop


def drop_one_element_reads(robot_code: str) -> str:
    """Take away a read of ONE element that stands above the right loop over all of them.

    `Get Text    ${products}    contains    Combination Pliers`, then `@{elements}=    Get Elements    ${products}` and a
    loop that looks for the same text and fails the test when no row holds it. On a list the first line ends the test with a
    strict mode violation. The loop makes the check; `add_value_waits` gives it the wait the line was good for.

    Dropped only: a `Get Text` that keeps nothing, with `contains` / `*=` or `validate    "text" in value` and no message,
    outside every block, right above the `Get Elements` of a loop written as `_ANY_ROW_LOOP_RE` (`ignore_case=True`, the
    blank-row skip and the BREAK may be missing; the comparison may stand in the IF), with the same text and a locator that
    holds every row of the loop's (_holds_every_row). The loop may ignore letter case, as every text check of the chain does.
    Left alone: a locator that names one element by its form (`nth=`, `id=`, `(…)[1]`), a value the test body sets, any
    other line between, a loop that gets no wait (_rows_wait_cells, a Robot timeout), templated tests, user keywords, and
    files that catch errors, define one of `_ONE_ELEMENT_GUARD` or `_VALUE_WAIT_GUARD` or that the reader refuses. Idempotent.
    """
    squashed = _squash(robot_code or "")
    if "getelements" not in squashed or "language:" in squashed:
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None or _sets_a_robot_timeout(suite):
        return robot_code
    done = _apply_rewrites(robot_code, suite, _one_element_reads(suite), (*_ONE_ELEMENT_GUARD, *_VALUE_WAIT_GUARD), "One-element reads",
                           "read(s) of a list", "nothing: the loop below makes the check (signal: one-element-read)")
    return "\n".join(line for line in done.split("\n") if line != "\0")


# ---------------------------------------------------------------------------
# Should Be True messages: a failed check on a bare `$name` shows no value.
# Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

_SHOULD_BE_TRUE_GUARD = ("Should Be True",)
# A file naming a secret never has a value copied into a failure text (`%NLRF_SECRET_X` and `%{NLRF_SECRET_X}` both
# hold `nlrfsecret`); a file that reads the test or keyword message could branch on the new text. Compared without
# spaces or underscores, any case.
_SECRET_FILE_MARKERS = ("{{", "nlrfsecret", "fillsecret", "typesecret", "testmessage", "keywordmessage")


def _bare_variable_names(condition: str) -> list[str]:
    """The `$name` variables of an evaluated expression, deduplicated in first-seen order, the way Robot finds them:
    a `$` token (OP or ERRORTOKEN, by Python version) followed by a NAME token; a string literal holds none. An
    expression the tokenizer refuses has none. Robot reads two spellings as one variable (case, spaces and
    underscores ignored): the first spelling is kept."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(condition).readline))
    except (tokenize.TokenError, SyntaxError):
        return []
    names: dict[str, str] = {}
    for token, following in zip(tokens, tokens[1:]):
        if token.string == "$" and token.type in (tokenize.OP, tokenize.ERRORTOKEN) and following.type == tokenize.NAME:
            names.setdefault(_canon_variable(following.string), following.string)
    return list(names.values())


def _should_be_true_line(step: _Step) -> str | None:
    """The step's line with the `msg=` cell added, or None unless it qualifies (see rewrite_should_be_true_messages)."""
    if (step.setting or step.continued or step.assigns or step.keyword != "should be true"
            or step.prefix not in _BUILTIN_PREFIXES or len(step.args) != 1 or step.args[0].startswith("msg=")):
        return None
    # Robot substitutes `${x}` and removes `\` escapes BEFORE it tokenizes, so a `$name` read here can sit inside a
    # string for Robot (`${q}$x${q}`): naming it in the message would fail a check that passes.
    if _ANY_VARIABLE_RE.search(step.args[0]) or "\\" in step.args[0]:
        return None
    names = _bare_variable_names(step.args[0])
    if not names:
        return None
    first = step.arg_idx[0]
    shown = "; ".join(f"{name}: ${{{name}}}" for name in names)
    parts = list(step.parts)
    parts[first + 1:first + 1] = [parts[first - 1], f"msg='{step.args[0]}' should be true. {shown}"]
    return "".join(parts) + step.eol


def _is_continued_below(lines: list[str], line_no: int) -> bool:
    """True when the next line Robot reads after `line_no` (blank and comment lines skipped) starts with `...`:
    the step has more cells. The reader marks an indented `...` line on the step, an unindented one only on its test."""
    for i in range(line_no + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith("#"):
            return stripped.startswith("...")
    return False


def _should_be_true_rewrites(suite: _Suite) -> dict[int, str]:
    """line number of each accepted `Should Be True` line -> that line with the message cell."""
    rewrites = {}
    for test in suite.tests:
        # Robot runs every row of a templated test as the template's arguments.
        if test.name_row_template or any(
                step.setting and re.sub(_SPACE_UNDERSCORE, "", step.keyword) == "[template]" for step in test.steps):
            continue
        for step in test.steps:
            line = _should_be_true_line(step)
            if line is not None and not _is_continued_below(suite.lines, step.line_no):
                rewrites[step.line_no] = line
    return rewrites


def rewrite_should_be_true_messages(robot_code: str) -> str:
    """Add `msg='<condition>' should be true. name: ${name}` to a `Should Be True` that reads a bare `$name`.

    A bare `$name` is Robot's evaluation-namespace form, and Robot does not put its value in the failure text:
    `Should Be True    'undefined' not in $delivery_text` fails as `''undefined' not in $delivery_text' should be
    true.` and the tester never sees what the page showed. A braced `${x}` is substituted before the expression
    runs, so its failure text already holds the value. The new cell is Robot's own default text (the failure
    classifier reads `'<condition>' should be true`) followed by each bare `$name` (deduplicated the way Robot
    compares names, first seen first, joined by `; `) with its braced value. Robot resolves the message before the
    check runs; the value is shown only when the check fails. Pass or fail never changes, even for a condition that
    can short-circuit (`$ready or $optional`): Robot resolves every bare `$name` before it evaluates, so an undefined
    one already fails.

    Rewritten: a test-body step, not continued, with no assignment, `Should Be True` (any case, spaces or
    underscores; no library prefix or `BuiltIn.`), exactly one argument, holding a `$` followed by a name found by
    Python's `tokenize` (a `$` inside a string literal is no variable; a condition the tokenizer refuses has none).
    The cell is added after the condition with the line's own separator, before any trailing comment; indent
    and line end are kept.

    Left alone: a line continued by a `...` line below it, indented or not (the continuation is more cells, so
    the step already has a message), a condition holding `${`, `@{`, `&{`, `%{` or a backslash (Robot substitutes
    and unescapes those before it reads the expression, so the `$name` found here may not be a variable at all),
    a second argument or `msg=` (which also makes the rewrite idempotent), `Run Keyword If …` and
    `Wait Until Keyword Succeeds … Should Be True`, a step in a user keyword, a test with a `[Template]` line or
    a `[Template]` cell on its name row or on a `...` line continuing it, and whole files that hold `language:`, a
    secret (`{{`, `NLRF_SECRET` in either env form, `Fill Secret`, `Type Secret`), `TEST MESSAGE` or
    `KEYWORD MESSAGE`, a `TRY`, their own keywords under an error-catching wrapper or their own `Should Be True`, or
    that the reader refuses.
    """
    if not robot_code or "$" not in robot_code:
        return robot_code
    # casefold, as Robot matches names: `ſ` (U+017F) survives lower() and is an `s` to Robot.
    squashed = re.sub(_SPACE_UNDERSCORE, "", robot_code.casefold())
    if "shouldbetrue" not in squashed:
        return robot_code
    if "language:" in robot_code.casefold() or any(marker in squashed for marker in _SECRET_FILE_MARKERS):
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(
        robot_code, suite, _should_be_true_rewrites(suite), _SHOULD_BE_TRUE_GUARD,
        "Should Be True message normalizer", "check(s)", "carry the value they checked (signal: should-be-true-message)",
    )


# ---------------------------------------------------------------------------
# Opening: the first page step of a test that has no page yet. `New Context`
# opens none, `Open Browser` is a visible window (the runner has no display),
# and a page without our context has the library's own small size.
# Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

_OPENING_GUARD = ("New Browser", "New Context", "New Page", "Open Browser", "Go To")
_VIEWPORT = "viewport={'width': 1920, 'height': 1080}"
# What a model calls a browser -> Browser's own names; any other name stays as it is written.
_BROWSER_TYPES = {
    "chromium": "chromium", "chrome": "chromium", "googlechrome": "chromium", "headlesschrome": "chromium",
    "firefox": "firefox", "headlessfirefox": "firefox", "webkit": "webkit",
}
# These context options mean a device or a size the user asked for.
_DEVICE_OPTIONS = frozenset({"isMobile", "hasTouch", "screen", "deviceScaleFactor", "defaultBrowserType"})
_FALSE_WORDS = frozenset({"false", "no", "off", "0", "${false}"})
# Steps that open no page. After any other step (a user keyword, a control structure) one may be open.
_OPENS_NO_PAGE = frozenset({
    "log", "log to console", "comment", "no operation", "sleep", "evaluate", "set variable", "create list",
    "create dictionary", "catenate", "get time", "get current date", "convert date", "add time to date",
    "subtract time from date", "generate random string", "set browser timeout", "set strict mode",
    "set retry assertions for", "get device",
})
_ARGUMENT_NAME_RE = re.compile(r"([A-Za-z_]\w*)=(.*)")


@dataclass(frozen=True)
class _Opening:
    """The first page step at a moment no page is open, and the browser / context it runs in: the step that made it,
    True when a setup did, None when there is none."""

    step: _Step
    browser: _Step | bool | None
    context: _Step | bool | None


def _named_arguments(args: list[str], positions: tuple[str, ...]) -> dict[str, str] | None:
    """The call's arguments by name, `positions` naming the positional ones; None when there are more of them."""
    named: dict[str, str] = {}
    for i, arg in enumerate(args):
        match = _ARGUMENT_NAME_RE.fullmatch(arg)
        if match is None and i >= len(positions):
            return None
        named[match.group(1) if match else positions[i]] = match.group(2) if match else arg
    return named


def _browser_type(cell: str, variables: dict[str, str | None]) -> str:
    """`chrome` (or a variable holding it) as Browser's `chromium`; every other cell as it is."""
    value = (_resolve(cell, variables) or "").lower()
    return cell if _BROWSER_TYPES.get(value, value) == value else _BROWSER_TYPES[value]


def _open_browser_arguments(step: _Step, variables: dict[str, str | None]) -> dict[str, str] | None:
    """Open Browser's arguments by name, or None when one of them is not Browser's (`options=`, an alias).
    `Open Browser    chromium` names a browser and no page: then there is no `url`."""
    named = _named_arguments(step.args, ("url", "browser"))
    if named is None or not {"url", "browser", "headless", "pause_on_failure", "bypassCSP"}.issuperset(named):
        return None
    if "browser" not in named and (_resolve(named.get("url", ""), variables) or "").lower() in _BROWSER_TYPES:
        named["browser"] = named.pop("url")
    return named


def _setup_calls(suite: _Suite, test: _Test) -> list[list[str]]:
    """The cells of the Suite Setup and of the test's own setup (or the shared Test Setup)."""
    calls = {}
    for line_no in suite.settings_line_nos:
        cells = _line_cells(suite.lines[line_no])
        if _squash(cells[0]) in ("suitesetup", "testsetup", "tasksetup"):
            calls[_squash(cells[0]) == "suitesetup"] = cells[1:]
    for step in test.steps:
        if step.setting and _squash(step.keyword) == "[setup]":
            calls[False] = step.args
    return list(calls.values())


def _find_openings(suite: _Suite, test: _Test) -> tuple[list[_Opening], bool]:
    """The page steps that run while no page is open, and whether the test has one page and one context only."""
    page = test.name_row_step or any(
        cell.startswith("auto_closing_level=") for n in suite.settings_line_nos for cell in _line_cells(suite.lines[n]))
    browser = context = None
    for call in _setup_calls(suite, test):
        keyword = _canon_keyword(call[0]) if call else ""
        browser = browser or keyword == "new browser" or None
        context = context or keyword == "new context" or None
        page = page or keyword not in ("none", "new browser", "new context") and keyword not in _OPENS_NO_PAGE
    read = {step.line_no for step in test.steps}
    dropped = [n for n in test.line_nos if n not in read and not suite.lines[n].strip().startswith("...")]
    openings, contexts, pages, resized, before = [], 0, 0, False, -1
    for step in test.steps:
        page = page or any(before < n < step.line_no for n in dropped)
        before = step.line_no
        if step.setting:
            continue
        keyword = step.keyword if step.prefix in _BROWSER_PREFIXES else ""
        if keyword == "open browser":
            named = _open_browser_arguments(step, suite.variables)
            if named is not None and "url" not in named:
                keyword = "new browser"
        if keyword == "new context":
            context, contexts, page = step, contexts + 1, False
        elif keyword == "new browser":
            browser = step
        elif keyword in ("go to", "new page", "open browser"):
            if not page:
                openings.append(_Opening(step, browser, context))
            elif keyword != "go to":
                pages += 1
            page = True
        elif step.keyword not in _OPENS_NO_PAGE:
            resized = resized or keyword == "set viewport size"
            pages += keyword == "new persistent context"
            page = True
    return openings, len(openings) == 1 and contexts < 2 and not pages and not resized


def _browser_line(step: _Step, variables: dict[str, str | None]) -> str:
    """The step that makes the browser as a headless New Browser of the model's type."""
    if step.keyword == "open browser":
        kind = (_open_browser_arguments(step, variables) or {}).get("browser", "chromium")
        return _replace_call(step, ["New Browser", _browser_type(kind, variables), "headless=True"])
    cells = [step.parts[step.keyword_idx].strip()]
    for i, arg in enumerate(step.args):
        match = _ARGUMENT_NAME_RE.fullmatch(arg)
        name, value = match.groups() if match else (("browser", "headless")[i] if i < 2 else "", arg)
        if name == "headless" and (_resolve(value, variables) or value).lower() in _FALSE_WORDS:
            value = "True"
        elif name == "browser":
            value = _browser_type(value, variables)
        cells.append(f"{name}={value}" if match else value)
    return _replace_call(step, cells)


def _sized_context_line(step: _Step, variables: dict[str, str | None]) -> str | None:
    """The New Context line with our size, or None when it has one, names a device, or cannot be read."""
    named = _named_arguments(step.args, ())
    if named is None or _DEVICE_OPTIONS & set(named):
        return None
    size = named.get("viewport")
    if size is not None and (_resolve(size, variables) or size).lower() not in ("none", "${none}"):
        return None
    options = [arg for arg in step.args if not arg.startswith("viewport=")]
    return _replace_call(step, [step.parts[step.keyword_idx].strip(), *options, _VIEWPORT])


def _opening_lines(opening: _Opening, simple: bool, variables: dict[str, str | None]) -> str | None:
    """The page step's line as New Page, with the browser and context it lacks above it; None = left alone."""
    step, options, kind = opening.step, [], "chromium"
    if step.keyword == "go to":
        named = _named_arguments(step.args, ("url",))
        if step.assigns or named is None or not {"url", "wait_until"}.issuperset(named) or "url" not in named:
            return None  # New Page takes no timeout and returns no status
        line = _rebuild(step, "New Page")
    elif step.keyword == "open browser":
        named = _open_browser_arguments(step, variables)
        if step.assigns or not simple or named is None:
            return None
        kind = _browser_type(named.get("browser", kind), variables)
        options = [f"bypassCSP={named['bypassCSP']}"] if "bypassCSP" in named else []
        line = _replace_call(step, ["New Page", named["url"]])
    else:
        line = "".join(step.parts) + step.eol
    if opening.context is not None:
        return line
    if not simple:
        return None
    above = [["New Context", _VIEWPORT, *options]]
    if opening.browser is None:
        above.insert(0, ["New Browser", kind, "headless=True"])
    return "\n".join([*(step.parts[1] + "    ".join(cells) + step.eol for cells in above), line])


def _opening_rewrites(suite: _Suite) -> dict[int, str]:
    """line number -> rewritten line(s), for the opening of every test."""
    rewrites = {}
    for test in suite.tests:
        if _is_templated(test):
            continue
        openings, simple = _find_openings(suite, test)
        for opening in openings:
            step = opening.step
            if step.continued or _is_continued_below(suite.lines, step.line_no):
                continue
            line = _opening_lines(opening, simple, suite.variables)
            if line is None:
                continue
            found = {step.line_no: line}
            for made, write in ((opening.browser, _browser_line), (opening.context, _sized_context_line)):
                if simple and isinstance(made, _Step) and not made.continued and not _is_continued_below(
                        suite.lines, made.line_no):
                    found[made.line_no] = write(made, suite.variables)
            rewrites.update({n: text for n, text in found.items() if text is not None and text != suite.lines[n]})
    return rewrites


def rewrite_opening(robot_code: str) -> str:
    """Write the first page step of a test without a page as New Browser headless, New Context 1920x1080, New Page.

    `Go To` needs an open page and a new context holds none, so `New Context`, `Go To` (or only `Go To`) always fails with
    "No page open."; `Open Browser` opens a visible window and the runner has no display; a `New Page` without a
    context runs at the library's own size, where many sites switch to a mobile layout. The `Go To` / `Open Browser`
    becomes `New Page`, the missing `New Browser` / `New Context` lines are written above it, and the ones the model
    wrote keep their browser type and options: only a visible browser becomes headless and a missing size is added.

    A page opened in a Suite Setup, a Test Setup, a [Setup] or a keyword this reader does not know counts as open, so a
    `Go To` after it stays. Left alone: a test with two pages or two contexts (there a `Go To` right after a context
    is still written as `New Page`), a size or device the user asked for, an argument `New Page` or Browser does not take,
    an assigned `Go To`, a continued line, a templated test, a page opened inside a user keyword's body, and files that
    hold a `TRY`, keep pages open between tests (`auto_closing_level=`) or define one of the keywords. Idempotent.
    """
    squashed = re.sub(_SPACE_UNDERSCORE, "", (robot_code or "").lower())
    if not any(name in squashed for name in ("goto", "newpage", "openbrowser")) or "language:" in squashed:
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(
        robot_code, suite, _opening_rewrites(suite), _OPENING_GUARD,
        "Opening normalizer", "line(s)", "New Browser headless, New Context 1920x1080, New Page (signal: first-page)",
    )


# ---------------------------------------------------------------------------
# Row clicks (#222): a FOR over rows whose IF clicks the matching row and then
# breaks passes when no row matches. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

# The three lines it writes are pass_quality's ROW_CLICK_* cells: the pass checker never reads them.
# Before the IF, only these keywords (keyword -> the library prefixes it may carry). Most read, compute, skip or log;
# `Run Keyword And Return Status` may wrap any keyword but a click: harmless, the flag is set only after the IF's Click.
_ROW_CLICK_BEFORE_IF = {
    "get text": _BROWSER_PREFIXES, "get attribute": _BROWSER_PREFIXES,
    **dict.fromkeys(("exit for loop if", "continue for loop if", "evaluate", "run keyword and return status",
                     "set variable", "log", "comment"), _BUILTIN_PREFIXES),
}
# What it writes and every keyword whose meaning the rule reads: a file defining one of them is left alone.
_ROW_CLICK_GUARD = (
    "Click", "Set Variable", "Should Be True", "Exit For Loop", "Get Text", "Get Attribute", "Exit For Loop If",
    "Continue For Loop If", "Evaluate", "Run Keyword And Return Status", "Log", "Comment",
)


def _is_control_marker(step: _Step) -> bool:
    """True when the step is an upper-case Robot control marker (`FOR`, `IF`, `BREAK`, `END`, ...)."""
    return step.keyword_idx is not None and step.parts[step.keyword_idx].strip() in _UNFOLLOWED_MARKERS


def _names_click(step: _Step) -> bool:
    """True when the step is a click of any kind, or names one as an argument (`Run Keyword …    Click`)."""
    return any(name == "click" or name.startswith("click ")
               for name in (step.keyword, *(_canon_keyword(arg) for arg in step.args)))


def _row_click_loop(suite: _Suite, steps: list[_Step], i: int) -> tuple[int, dict[int, str]] | None:
    """(index of the loop's END, line number -> rewritten line) when `steps[i]` opens a loop of the accepted shape
    (see rewrite_row_click_loops), else None."""
    loop = steps[i]
    if (loop.assigns or len(loop.args) != 3 or loop.args[1] != "IN" or not _SCALAR_CELL_RE.fullmatch(loop.args[0])
            or not _LIST_CELL_RE.fullmatch(loop.args[2])):
        return None
    j = i + 1
    while j < len(steps) and not _is_control_marker(steps[j]) and steps[j].prefix in _ROW_CLICK_BEFORE_IF.get(
            steps[j].keyword, ()) and not steps[j].setting and not _names_click(steps[j]):
        j += 1
    if j >= len(steps) or not _is_marker(steps[j], "IF") or steps[j].assigns or len(steps[j].args) != 1:
        return None
    # The IF body runs to its first marker: BREAK then END, or `Exit For Loop` then END.
    first = next((n for n in range(j + 1, len(steps)) if _is_control_marker(steps[n])), None)
    if first is None:
        return None
    if _is_marker(steps[first], "BREAK"):
        stop, if_end = first, first + 1
    else:
        stop, if_end = first - 1, first
        exit_step = steps[stop]
        if exit_step.keyword != "exit for loop" or exit_step.prefix not in _BUILTIN_PREFIXES:
            return None
    end, click = if_end + 1, stop - 1
    if (end >= len(steps) or click <= j or not _is_marker(steps[if_end], "END") or not _is_marker(steps[end], "END")
            or steps[click].keyword != "click" or steps[click].prefix not in _BROWSER_PREFIXES or not steps[click].args):
        return None
    if steps[click].assigns or any(step.assigns or step.args for step in (steps[stop], steps[if_end], steps[end])):
        return None
    if any(step.setting or step.continued for step in steps[i:end + 1]) or any(
            _names_click(step) for step in steps[j:click]):
        return None
    # A line Robot runs that the reader dropped (typed or item assignment, a one-space-indented line, an
    # unindented `...` line) could sit anywhere in the loop, or continue its END: only the steps may be there.
    shown = {step.line_no for step in steps[i:end + 1]}
    for n in range(loop.line_no + 1, steps[end].line_no):
        stripped = suite.lines[n].strip()
        if stripped and not stripped.startswith("#") and n not in shown:
            return None
    if _is_continued_below(suite.lines, steps[end].line_no):
        return None
    off, on, check = ("    ".join(cells) for cells in (ROW_CLICK_FLAG_OFF, ROW_CLICK_FLAG_ON, ROW_CLICK_CHECK))
    # An END on the file's last line has no "\r": in a CRLF file it takes the FOR line's before the new line.
    end_line = suite.lines[steps[end].line_no] + ("" if steps[end].eol else loop.eol)
    return end, {
        loop.line_no: f"{loop.parts[1]}{off}{loop.eol}\n{suite.lines[loop.line_no]}",
        steps[click].line_no: f"{suite.lines[steps[click].line_no]}\n{steps[click].parts[1]}{on}{steps[click].eol}",
        steps[end].line_no: f"{end_line}\n{steps[end].parts[1]}{check}{steps[end].eol}",
    }


def _row_click_rewrites(suite: _Suite) -> tuple[dict[int, str], int, int]:
    """(line number -> rewritten line, loops guarded, tests with a loop and a Click left alone)."""
    rewrites: dict[int, str] = {}
    loops = refused = 0
    flag = _canon_variable(ROW_CLICK_FLAG)
    for test in suite.tests:
        # Robot runs every row of a templated test as the template's arguments.
        if test.name_row_template or any(
                step.setting and re.sub(_SPACE_UNDERSCORE, "", step.keyword) == "[template]" for step in test.steps):
            continue
        # Already guarded (a repair round runs the chain again), or the test uses the name itself.
        if any(_mentions_variable(suite.lines[n], flag) for n in test.line_nos):
            continue
        steps = test.steps
        found: dict[int, str] = {}
        used: set[int] = set()
        for i, step in enumerate(steps):
            if i in used or not _is_marker(step, "FOR"):
                continue
            accepted = _row_click_loop(suite, steps, i)
            if accepted is not None:
                end, lines = accepted
                used.update(range(i, end + 1))
                found.update(lines)
        # Every control marker of the test must belong to a guarded loop: any other may wrap, repeat or skip one.
        if found and all(i in used for i, step in enumerate(steps) if _is_control_marker(step)):
            rewrites.update(found)
            loops += sum(_is_marker(steps[i], "FOR") for i in used)
            continue
        first_for = next((i for i, step in enumerate(steps) if _is_marker(step, "FOR")), None)
        if first_for is not None and any(_names_click(step) for step in steps[first_for:]):
            refused += 1
    return rewrites, loops, refused


def rewrite_row_click_loops(robot_code: str) -> str:
    """Make a loop that should click one matching row fail when no row matched.

    The assembler writes "click the Edit icon in the row for customer X" as a FOR over the rows, an IF on the row's
    text, a Click inside the IF and then BREAK. When no row matches (the table had not loaded, the id is not on the
    page), the loop ends without a click and the test passes having done nothing: 5 of 5 stored runs of this shape.
    Three lines are put in, each with the indent and line end of the line it sits next to:

        ${nlrf_row_clicked}=    Set Variable    ${False}          (before the FOR)
        ${nlrf_row_clicked}=    Set Variable    ${True}           (right after the Click)
        Should Be True    $nlrf_row_clicked    msg=No row matched, so the requested click never ran   (after END)

    Rewritten, inside a test body: `FOR    ${x}    IN    @{list}` (plain upper-case `IN`, one scalar, one list); its
    body up to its `END` is: zero or more steps that are `Get Text` / `Get Attribute` (no prefix or `Browser.`),
    `Exit For Loop If`, `Continue For Loop If`, `Evaluate`, `Run Keyword And Return Status`, `Set Variable`, `Log`,
    `Comment` (no prefix or `BuiltIn.`; `Run Keyword And Return Status` may wrap any keyword but a click, which is
    harmless: the flag is set only after the IF's Click); then one block `IF    <condition>` whose body is any
    steps that are not control markers, then one Browser `Click` (no prefix or `Browser.`, not assigned, with a locator), then `BREAK`
    or a BuiltIn `Exit For Loop` (no arguments), then its `END`; then the FOR's `END`. Comment and blank lines may
    sit anywhere. Several such loops in one test are all guarded; the flag is reset before each.

    Left alone: a click-each loop (IF + Click with no BREAK: zero matches may be a legitimate pass), any step
    between the Click and the BREAK, `ELSE` / `ELSE IF`, a second IF or any step after the IF, a nested FOR or any
    other marker in the IF body, an inline IF, any other step before the IF (`Hover`, `Sleep`, ...), a second Click
    anywhere in the loop (also `Click With Options` or a Click passed to a `Run Keyword …`), another library's
    `Click`, `IN RANGE` / `IN ENUMERATE` / `IN ZIP`, a `${list}` or several list cells, lower-case `for` / `break` /
    `end`, a missing `END`, a `...`-continued line in the loop or below its `END`, a line the shared reader drops
    (typed or item assignment, a one-space-indented line, an unindented `...` line), a test holding ANY control
    marker outside the guarded loops (another loop, a loop inside an IF, a TRY), a test whose lines already name
    `${nlrf_row_clicked}` (which also makes the rewrite idempotent), a test with a `[Template]` line or a
    `[Template]` cell on its name row, a loop in a user keyword, and whole files that hold `language:`, a `TRY`, their
    own keywords under an error-catching wrapper, or their own keyword named like one in `_ROW_CLICK_GUARD`, that the
    reader refuses, or where the rewrite would change what the pass checker reports (one INFO line,
    `signal: row-click-guard-refused`). A test with a loop and a Click after it that is left alone for its shape
    gets one INFO line per file with the count (`signal: row-click-guard-refused`).

    The pass checker never reads the three lines (`pass_quality.ROW_CLICK_*`, matched cell by cell), so it judges a
    rewritten test exactly as its original, for any query. The new `Should Be True` already has two arguments, so
    `rewrite_should_be_true_messages` never gives it a second message. `insert_change_waits` never follows a test
    with a FOR, so no change-wait pair lands inside the loop, and `remove_change_waits` does not touch these lines.
    `remove_row_click_guard` drops exactly these three lines for learning and the repair LLM.
    """
    if not robot_code or "FOR" not in robot_code:
        return robot_code
    if "click" not in re.sub(_SPACE_UNDERSCORE, "", robot_code.casefold()):
        return robot_code
    if "language:" in robot_code.casefold():
        return robot_code  # translated settings (a template among them) are invisible to the reader
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    rewrites, loops, refused = _row_click_rewrites(suite)
    if refused:
        logger.info(
            f"Row click normalizer: left {refused} test(s) with a loop and a Click after it unchanged — not the one "
            "shape it guards (signal: row-click-guard-refused)"
        )
    if rewrites and _pass_checker_would_differ(robot_code, suite, rewrites, "Row click normalizer", "line(s)",
                                               "row-click-guard-refused"):
        return robot_code
    return _apply_rewrites(
        robot_code, suite, rewrites, _ROW_CLICK_GUARD, "Row click normalizer", "line(s)",
        f"guard {loops} loop(s) so the test fails when no row was clicked (signal: row-click-guard)",
    )


# ---------------------------------------------------------------------------
# Shortened numbers: a page that shows "12k" means about 12,000. The number line
# of the prompt (VALIDATION_RULES) read it as 12, and "12k (12k)" not at all.
# Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

# That line, whatever the variable. A test keeps the two texts the same.
_NUMBER_LINE = ("float(''.join((re.fullmatch('[^0-9−-]*([−-]?)[^0-9 −-]{0,3}(?<![^A-Za-z][.])(?<!^[.])([0-9]+(?:(?:,[0-9]{2,3})*"
                ",[0-9]{3})?(?:[.][0-9]+)?)(?<![0-9][.][0-9]{3})[^0-9]*', $NAME) or {}['not one clear number: ' + $NAME])"
                ".groups()).replace(',', ''))")
# Its copy with a space more or less is that line too: nobody writes it any other way, and one space makes it refuse "300".
_NUMBER_LINE_RE = re.compile(re.escape("".join(_NUMBER_LINE.split())).replace(r"\$NAME", r"\$(\w+)", 1).replace(r"\$NAME", r"\$\1"))
# The letters that may follow a k or an M inside one word (`499 Kč`, `12 Käufer`, `5 kΩ`): Latin with its accents, Greek,
# Cyrillic. Not all of Python's: Chinese or Korean puts its word right behind the number (`12k人` is 12,000 people).
_LETTERS = "A-Za-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u052f\u1e00-\u1ffc"
# Right behind the number: a sign that it is a shortened one. `5 km`, `3 kB`, `12MB`, `4 m` are none.
_NO_SHORT_NUMBER = (f"(?![^0-9A-Za-z]?(?:[kKM](?![{_LETTERS}])|(?i:thousand|tsd|million|mio|billion|bn|mrd)))")
# The whole text holds one shortened number, once or several times the same: `Star12k\n(12k)`, `3,4 Mio. Aufrufe`.
_SHORT_NUMBER = ("^[^0-9−-]*(?<![.,])(?P<n>[0-9]{1,3}(?:[.,][0-9]{1,2})?)(?P<s>[kKM]|[^0-9A-Za-z]?(?i:thousand|tsd|million|mio)[.]?)"
                 f"(?![{_LETTERS}])(?:[^0-9−-]+(?P=n)(?P=s)(?![{_LETTERS}]))*[^0-9−-]*(?!(?s:.))")
# A text with several numbers and one amount of money ("6 foot $14.00", "$8.00 x 1"): that amount. Every currency sign must
# stand right before the same amount: `$5.00 $6.00`, `45 USD ($50)`, `12 € 3 pieces` are refused, and so is an amount with a
# number behind it and no word between (`$10-20`, `$14 99`, `$1.299,50`), a shortened one, and one right behind another
# number and a space (`$14.00 $14.00`; on two lines it is read). Each part behind the first `|` finds nothing in its group,
# which refuses the text: a sign without its amount or behind a minus (`- $5.00`, `-US$5.00`, `-US $5.00`; `- Box $5.00` is
# read), and another number with decimals, which may be what was asked for ("rating 3.2 / $14.00").
# shortcut: a whole number beside the amount is not asked about ("rating 4 / $14.00" reads 14). Upgrade when the plan says
# which number it wants.
# A space never stands beside a no-break space: Robot would end the cell there.
# Behind a minus: a run of blanks and three signs at most. A longer one is a word in another script ("2 पीस - कॉटन ₹499") or stars.
_BEHIND_A_MINUS = "[^!-~¡-￮]*[^0-9A-Za-z−-]{0,3}"
_CURRENCY = "[$£¥₠-⃏]|(?<![A-Za-z])(?:Rs|INR|USD|EUR|GBP)(?![A-Za-z])[.]?"
_ONE_AMOUNT = (f"re.fullmatch('([0-9.,]+)', '|'.join(set(re.findall('(?<![0-9])(?<![0-9] )(?<![0-9]\u00a0)(?:{_CURRENCY})(?: |\u00a0)?([0-9]+(?:(?:,[0-9]{{2,3}})*"
               f",[0-9]{{3}})?(?:[.][0-9]+)?)(?<![0-9][.][0-9]{{3}}){_NO_SHORT_NUMBER}(?![^0-9{_LETTERS}$£¥₠-⃏]*[0-9])"
               f"|(?:[−-]{_BEHIND_A_MINUS}|(?<![0-9A-Za-z])[−-](?:{_BEHIND_A_MINUS}[A-Za-z]{{1,3}}|[A-Z]{{2}}(?: |\u00a0)))?(?:{_CURRENCY})|(?<![A-Za-z])[.][0-9]|[0-9],[0-9]{{1,2}}(?![0-9]|,[0-9])', $NAME))))")
_LIMIT_CHECK_RE = re.compile(r"\$\{?(\w+)\}?\s*(<=|>=|<|>)\s*(\d+(?:\.\d+)?)")


_SHORT_BY = {"k": 1000, "m": 1_000_000}
_OWN_SHORT_RE = re.compile(r"\(\s*['\"][kKmM]['\"]\s*[,)]|['\"][kKmM]['\"]\s+in\b")
# All such a condition may be made of: the text, its suffix taken out or asked for, `* 1000`, one limit at the end of a part.
_OWN_SUM_RE = re.compile(
    r"(?:\$\w+|\b(?:float|int|if|else|in)\b|\.(?:strip|lower|upper)\(\)|\.replace\('[kKmM,+ ]',\s*''\)|\.endswith\('[kKmM]'\)|'[kKmM]'"
    r"|[()*\s]|[<>]=?\s*\d+(?:\.\d+)?(?=\s*(?:$|\)|if|else))|\b(?:1|1000|1000000)\b)+")


# Another sum than "the number, times its suffix": the number is cut to a whole one first (5.9k is 5000), or scaled twice.
_CUT_FIRST_RE = re.compile(r"\bint\(\s*float\((?:[^()]|\([^()]*\))*\)\s*\)")


def _scales_twice(text: str) -> bool:
    return any(part.count("*") > 1 for part in re.split(r"\bif\b|\belse\b|[<>]", text))


def _own_short_number(expression: str) -> tuple[str, str] | None:
    """(the variable, `> 5000`) of a condition that takes the k or M out of ONE text, makes a number of the rest and
    compares it with one limit: `float($t.replace('k', '')) * (1000 if 'k' in $t else 1) > 5000`. None for any other.

    The k must be worth 1000 there, or the limit be so large that it can only mean the full number:
    `float($t.replace('k', '')) > 5` counts in thousands and stays."""
    text = expression.replace('"', "'").strip()
    names, limits = set(_EXPRESSION_VAR_RE.findall(text)), re.findall(r"([<>]=?)\s*(\d+(?:\.\d+)?)", text)
    taken = {suffix.lower() for suffix in re.findall(r"replace\('([kKmM])'", text)}
    if len(names) != 1 or len({(order, float(limit)) for order, limit in limits}) != 1 or not taken or not _OWN_SUM_RE.fullmatch(text):
        return None
    if _CUT_FIRST_RE.search(text) or _scales_twice(text):
        return None
    try:
        ast.parse(_EXPRESSION_VAR_RE.sub(r"\1", text), mode="eval")
    except SyntaxError:
        return None
    (order, limit), factors = limits[0], set(re.findall(r"\b\d+\b", re.sub(r"[<>]=?\s*[\d.]+", "", text)))
    if any(str(_SHORT_BY[k]) not in factors and float(limit) < _SHORT_BY[k] for k in taken):
        return None
    wanted = f"{order} {limit}"
    return (names.pop(), wanted) if _LIMIT_CHECK_RE.fullmatch(f"$n {wanted}") else None


def _own_number_rewrites(suite: _Suite) -> dict[int, str]:
    """line number of each `Should Be True` with such a condition -> the prompt's number line, and the check on its number."""
    rewrites, used = {}, set()
    for test in suite.tests:
        texts = _text_variables(suite, test)
        for step in test.steps:
            if (step.keyword != "should be true" or not step.args or step.setting or step.continued
                    or _is_continued_below(suite.lines, step.line_no)):
                continue
            found = _own_short_number(step.args[0])
            if found is None or _canon_variable(found[0]) not in texts:
                continue
            name = f"{found[0]}_number"
            if name in used or any(_mentions_variable(line, _canon_variable(name)) for line in suite.lines):
                continue
            used.add(name)
            eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
            check = [step.parts[step.keyword_idx].strip(), f"${{{name}}} {found[1]}",
                     *(arg for arg in step.args[1:] if step.args[0] not in arg)]  # a message that shows the old condition
            rewrites[step.line_no] = (
                "    ".join([step.parts[1] + f"${{{name}}}=", "Evaluate", _NUMBER_LINE.replace("$NAME", f"${found[0]}")]) + eol
                + "\n" + step.parts[1] + "    ".join(check) + step.eol)
    return rewrites


def _number_line_name(step: _Step) -> str | None:
    """The variable a number line reads: the prompt's own line, one this module has already changed, or a copy of either with
    other spaces."""
    if step.keyword != "evaluate" or not step.args:
        return None
    cell = "".join("".join(step.args).split())
    name = re.search(r"\+\$(\w+)\]\)", cell)
    for added in (f"or {_ONE_AMOUNT} ".replace("$NAME", f"${name[1]}"), _NO_SHORT_NUMBER) if name else ():
        cell = cell.replace("".join(added.split()), "")
    match = _NUMBER_LINE_RE.fullmatch(cell)
    return match[1] if match else None


def _short_number_rewrites(suite: _Suite) -> dict[int, str]:
    """line number of each number line -> that line, refusing a shortened number or reading it for its one comparison, and
    taking the one amount of money of a text with several numbers."""
    rewrites = {}
    for test in suite.tests:
        for step in test.steps:
            text = _number_line_name(step)
            if text is None or step.continued or not step.scalar_assign:
                continue
            number, = step.assigns
            others = [n for n in test.line_nos if n != step.line_no and _mentions_variable(suite.lines[n], number)]
            checks = [other for other in test.steps if other.line_no in others and other.keyword == "should be true"]
            limit = _LIMIT_CHECK_RE.fullmatch(checks[0].args[0].strip()) if len(others) == len(checks) == 1 and checks[0].args else None
            read = f"${text}"
            if limit and _canon_variable(limit[1]) == number:
                # Rounded or cut, the page's number is less than one step of its last digit away. `10k+` may be any larger one.
                proved = f"round(n * s) {limit[2]} {limit[3]}" if limit[2].startswith(">") else "False"
                read = (f"re.sub('{_SHORT_NUMBER}', lambda m: (lambda n, s: str(round(n * s)) if ({proved} if any(m['n'] + m['s'] + p in m[0] for p in ('+', ' +')) "
                        f"else abs(n * s - {limit[3]}) >= s / 10 ** len(m['n'].replace(',', '.').partition('.')[2])) "
                        "else m[0])(float(m['n'].replace(',', '.')), "
                        f"1000000 if 'm' in m['s'].lower() else 1000), {read})")
            line = _NUMBER_LINE.replace("[^0-9]*', $NAME)", f"{_NO_SHORT_NUMBER}[^0-9]*', {read}) or {_ONE_AMOUNT}").replace("$NAME", f"${text}")
            line = _replace_call(step, [step.parts[step.keyword_idx].strip(), line])
            if line != suite.lines[step.line_no]:
                rewrites[step.line_no] = line
    return rewrites


def read_short_numbers(robot_code: str) -> str:
    """Let the prompt's number line read `12k`, `1.2M`, `3,4 Mio.`, `12 thousand` where that is plain, and refuse them elsewhere.

    The line read "12k" as 12: `Should Be True    ${n} < 5000` passed on a page that shows twelve thousand. Now it stops
    there with its own error ("not one clear number: 12k"), and reads the number only when its one use in the test is
    `<`, `<=`, `>` or `>=` with a number it is clearly on one side of: 12k is somewhere around 12,000, so it is more than
    5000 and is refused for more than 12,000, for `==`, `!=`, and for another value read from the page. `10k+` is 10,000 or
    any number above it: read for `>` and `>=` where 10,000 is enough, refused for `<` and `<=`.
    Not shortened numbers: a unit (`5 km`, `3 kB`, `12MB`, `4 m`). Refused as unclear: a letter with a space before it
    (`12 k`, `40 M`), `1,200k`, two different numbers, billions.
    A model's own sum on the text of a `Get Text` (`float($t.replace('k', '')) * 1000 > 5000 if 'k' in $t else …`) stopped
    on "Star12k (12k)" with a ValueError: it becomes the prompt's line and one comparison first (_own_short_number).
    A text with several numbers stopped too: now its one amount of money is read ("6 foot $14.00", "$8.00 x 1", _ONE_AMOUNT).
    Left alone: a number line that is not the prompt's but for its spaces, and any other sum. Idempotent.
    """
    if not robot_code:
        return robot_code
    if _OWN_SHORT_RE.search(robot_code) and (suite := _parse_suite(robot_code)):
        robot_code = _apply_rewrites(
            robot_code, suite, _own_number_rewrites(suite), ("Evaluate", "Should Be True", "Get Text"),
            "Short number reader", "own sum(s)", "the number line of the prompt (signal: own-short-number)")
    if "not one clear number" not in robot_code:
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(robot_code, suite, _short_number_rewrites(suite), ("Evaluate", "Should Be True"),
                           "Short number reader", "number line(s)", "know 12k and 1.2M (signal: short-number)")


# ---------------------------------------------------------------------------
# A plan's own expression meets a text it was not written for. The plan is made
# before anybody saw the page: "1752 kg including Rover of 26 kg" has two
# numbers, "12/25/2026" is no "%B %d, %Y". Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

# "Label: number", with words enough behind the number that no range, size or date goes on there ("5 to 10 EUR",
# "10 x 20", "12 May 2026"), or a remark in brackets that is no part of a number ("+1 (555) 123-4567"), and no second label.
_LABELLED_NUMBER = (r"(?=[^:]*[^\\W\\d_])[^:]*(?:(?<![0-9]):|:(?=\\s))\\s*[^\\w:−-]{0,3}([0-9]+(?:[.,][0-9]+)*)" + _NO_SHORT_NUMBER
                    + r"\\s*(?:(?:[^\\W\\d_]+[^\\w:]+){3}|(?:[^\\W\\d_]+\\s*)?[(](?!\\s*[0-9]+\\s*[)]\\s*[0-9]))[^:]*")
# `c for c in $x if c.isdigit() or c == '.'`, as Python writes it back.
_DIGITS_KEPT_RE = re.compile(
    r"[(\[](\w+) for \1 in \w+ if (?:\1\.is(?:digit|decimal|numeric)\(\)(?: or \1 (?:==|in) '[.,]{1,2}')?|\1 in '0123456789[.,]*')[)\]]")
_NO_DIGITS_RE = re.compile(r"\[\^(?:0-9|\\{1,2}d)\\{0,2}[.,]*\]\+?")
# shortcut: English names only, as the planner's own examples are; upgrade when it names variables in another language.
_MONEY_NAME_RE = re.compile(r"price|total|cost|amount|sum(?!mary)|fee(?!d)|balance", re.IGNORECASE)
# The one amount of money of each text is the same number in the same currency. `nan` is never equal: a text without one clear
# amount says no, and so does one that counts more than one piece ("$8.00 x 2" is no total of $8.00) or has the amount alone in
# brackets: "($8.00)" is how a bill writes -$8.00.
_SAME_AMOUNT = (f"len({{(*sorted(set(re.findall('{_CURRENCY}', t))), float((not re.search('[(][^0-9A-Za-z]?[A-Z]{{0,2}}(?:{_CURRENCY})[^0-9A-Za-z]?[0-9.,]+[^0-9A-Za-z]?[)]|[xX*] ?(?!1(?![0-9]))[0-9]|(?<![0-9])(?!1 ?[xX*])[0-9]+ ?[xX*] ?[^0-9 ]', t) and {_ONE_AMOUNT.replace('$NAME', 't')}"
                " or [0, 'nan'])[1].replace(',', ''))) for t in (PAIR)}) == 1")
# The dates a page writes. No year of two digits: 26/12/25 has three readings.
_DATE_FORMATS = ("%m/%d/%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%m-%d-%Y",
                 "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y")


def _tree_of(expression: str) -> tuple[ast.expr | None, Callable[[ast.AST], str]]:
    """(the expression's tree, None when it is no Python; what the test writes for a node of it)."""
    source = expression.encode()  # ast counts in bytes
    try:
        tree = ast.parse(_BRACED_NAME_RE.sub(r"_\1__", expression).replace("$", "_"), mode="eval").body
    except (SyntaxError, ValueError):
        tree = None
    return tree, lambda node: source[node.col_offset:node.end_col_offset].decode()


def _whole_number(value: int | float) -> str:
    """The pattern for this number as a page writes it (50, 50.00, 1,050), and not a part of 250, 50.5, 50,000 or 50k."""
    text = str(value)
    if isinstance(value, float):
        body = text.replace(".", "[.]") + "0?" + _NUMBER_ENDS
    else:
        body = (f"(?:{text}|{value:,})" if value >= 1000 else text) + _NO_CENTS
    return _whole_word_pattern(text, _NUMBER_STARTS + _NOT_BEHIND_A_GROUP + body + _NOT_BEFORE_A_GROUP + _NO_SHORT_NUMBER)


def _fit_texts(expression: str, texts: set[str]) -> str:
    """The first three rules of fit_plan_expressions on one expression; `texts`: the variables that hold a page text."""
    tree, text_of = _tree_of(expression)
    if tree is None:
        return expression

    def is_read(node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and text_of(node).startswith("$") and _canon_variable(text_of(node)[1:]) in texts

    def is_money_in_money(node: ast.AST) -> bool:
        return (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.In) and all(
            is_read(side) and _MONEY_NAME_RE.search(text_of(side)) for side in (node.left, node.comparators[0])))

    def same_amount(node: ast.Compare) -> str:
        return _SAME_AMOUNT.replace("PAIR", f"{text_of(node.left)}, {text_of(node.comparators[0])}")

    source, edits, done = expression.encode(), [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            # `$a in $b or $b in $a` gets one comparison of the amounts, behind both
            alike = [value for value in node.values if is_money_in_money(value)]
            pairs = {frozenset((text_of(value.left), text_of(value.comparators[0]))): value for value in alike}
            done.update(map(id, alike))
            for value in pairs.values():
                edits.append((node.end_col_offset, node.end_col_offset, f" or {same_amount(value)}"))
        elif is_money_in_money(node) and id(node) not in done:
            edits.append((node.col_offset, node.end_col_offset, f"({text_of(node)} or {same_amount(node)})"))
        elif isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            number, read = node.left, node.comparators[0]
            if (is_read(read) and isinstance(number, ast.Constant) and type(number.value) in (int, float)
                    and re.fullmatch(r"[0-9]+(?:[.][0-9]+)?", str(number.value))):
                found = "is not None" if isinstance(node.ops[0], ast.In) else "is None"
                edits.append((node.col_offset, node.end_col_offset,
                              f"(re.search(r'{_whole_number(number.value)}', {text_of(read)}) {found})"))
        else:
            read = None
            if isinstance(node, (ast.GeneratorExp, ast.ListComp)) and _DIGITS_KEPT_RE.fullmatch(ast.unparse(node)):
                read = node.generators[0].iter
            elif (isinstance(node, ast.Call) and ast.unparse(node.func) == "re.sub" and len(node.args) == 3 and not node.keywords
                    and isinstance(node.args[0], ast.Constant) and _NO_DIGITS_RE.fullmatch(str(node.args[0].value))
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value == ""):
                read = node.args[2]
            if read is not None and is_read(read):
                name = text_of(read)
                edits.append((read.col_offset, read.end_col_offset, f"(re.fullmatch(r'{_LABELLED_NUMBER}', {name}) or [0, {name}])[1]"))
    for start, end, new in sorted(edits, reverse=True):
        source = source[:start] + new.encode() + source[end:]
    return source.decode()


def _fit_dates(expression: str) -> str:
    """The last rule of fit_plan_expressions: the whole expression once for each format that every date in it has."""
    tree, text_of = _tree_of(expression)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr == "strptime" and len(node.args) == 2 and not node.keywords and "$" in text_of(node.args[0])
             ] if tree is not None else []
    # a date nobody computes or compares with (`bool(…)`, `… is not None`): its form is what the test checks
    used = {id(part) for node in (ast.walk(tree) if calls else ()) if isinstance(node, (ast.BinOp, ast.Attribute))
            or isinstance(node, ast.Compare) and not any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops)
            for part in ast.iter_child_nodes(node)}
    if any(id(call) not in used for call in calls):
        return expression
    wanted = {call.args[1].value if isinstance(call.args[1], ast.Constant) else None for call in calls}
    planned = wanted.pop() if len(wanted) == 1 else None
    if not isinstance(planned, str) or not set(re.findall("%(.?)", planned)) <= set("BbdmYy") or re.search(r"\bnlrf_\w+", expression):
        return expression
    own = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    own |= {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
    if any(isinstance(node, ast.Name) and node.id in own for call in calls for node in ast.walk(call.args[0])):
        return expression  # a date of its own loop cannot be read in front of it
    source = expression.encode()
    for at in sorted((call.args[1] for call in calls), key=lambda node: node.col_offset, reverse=True):
        source = source[:at.col_offset] + b"nlrf_form" + source[at.end_col_offset:]
    dates = ", ".join(dict.fromkeys(text_of(call.args[0]) for call in calls))
    first = text_of(calls[0].args[1])
    forms = ", ".join([first, *(repr(form) for form in _DATE_FORMATS if form != planned)])
    return (f"(lambda nlrf_all: nlrf_all[0] if nlrf_all and nlrf_all.count(nlrf_all[0]) == len(nlrf_all) else {{}}[("
            f"'day and month can be read two ways: ' if nlrf_all else 'no date in a known form: ') + ' and '.join([{dates}])])"
            f"([{source.decode()} for nlrf_form in (lambda nlrf_fits: nlrf_fits[:1] if {first} in nlrf_fits else nlrf_fits)"
            f"([nlrf_form for nlrf_form in ({forms}) if all(_strptime.TimeRE().compile(nlrf_form).fullmatch(nlrf_date)"
            f" for nlrf_date in [{dates}])])])")


def _plan_expression_rewrites(suite: _Suite) -> dict[int, str]:
    """line number -> rewritten line, for every expression one of the four rules fits to the page's text."""
    rewrites = {}
    for test in suite.tests:
        if _is_templated(test):
            continue
        texts = _text_variables(suite, test)
        for step in test.steps:
            if (step.setting or step.continued or not step.args or _is_continued_below(suite.lines, step.line_no)
                    or _squash(step.keyword) not in _EXPRESSION_KEYWORDS or step.prefix not in _BUILTIN_PREFIXES):
                continue
            cell = _fit_dates(_fit_texts(step.args[0], texts))
            if cell != step.args[0]:
                modules = next((arg for arg in step.args if arg.startswith("modules=")), "")
                parts = list(step.parts)
                parts[step.arg_idx[0]] = _bind_inner_names(cell, modules)
                note = f"{step.parts[1]}# The check: {step.args[0]}"  # the line below is long: what it says, for the user
                above = "" if suite.lines[step.line_no - 1].rstrip("\r") == note else note + ("\r" if suite.lines[step.line_no].endswith("\r") else "") + "\n"
                rewrites[step.line_no] = above + "".join(parts) + step.eol
    return rewrites


def fit_plan_expressions(robot_code: str) -> str:
    """An expression the planner wrote without having seen the page also reads the form the page has (31 Dec 2026).

    - The digits joined out of a page text (`''.join(c for c in $x if c.isdigit() or c == '.')`) are those of the number
      right behind the label when the text is "Label: number, words, another number": "Lander Module: 1752 kg including Rover
      of 26 kg" was 175226. Any other text is joined as before.
    - A number looked for in a page text (`50 in $result`, a TypeError) is looked for as a whole number: not in 250 or 50.5.
    - `$total_price in $unit_price`, two page texts whose names say money: also true when each holds exactly one amount and
      the two are the same number ("$8.00 x 1", "Total: $8.00").
    - `strptime($x, '%B %d, %Y')` on a date the page writes otherwise takes the format whose form the text has; all dates of
      the expression share it. The plan's own format wins where it fits. Where day and month can be read two ways and the
      answer is not the same in both, the check stops with an error that says so.
    The first three only for a variable that is a plain `Get Text` / `Get Title` / `Get Url` wherever the test sets it.
    After rewrite_should_be_true_messages: a failure shows the plan's own condition and the texts.
    Left alone: a sign in front of the number, a range, a size, a date with a time or a year of two digits, `$name in $text`,
    a check inside `Run Keyword …` or a user keyword, templated tests, files with a TRY. Idempotent.
    """
    if not re.search(r"strptime|\bin\s+\$|re\.sub\(", robot_code or ""):
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    return _apply_rewrites(robot_code, suite, _plan_expression_rewrites(suite), _CHECK_EXPRESSION_GUARD,
                           "Plan expression", "expression(s)", "read the form the page has (signal: plan-expression)")


# ---------------------------------------------------------------------------
# Value waits: `Get Element Count` answers at once, `Get Elements` as soon as
# one element is there, `Get Text` as soon as its element is there. A line that
# waits and can never fail goes above the read, with the test's own comparison.
# Runs on the shared suite reader above; pass_quality.is_value_wait knows the lines.
# ---------------------------------------------------------------------------

_COUNT_KEYWORD = "Get Element Count"
_PAGES_KEYWORD = "Get Page Ids"
# What it writes and every keyword whose meaning the rule reads: a file defining one of them is left alone.
_VALUE_WAIT_GUARD = (
    _COUNT_KEYWORD, _PAGES_KEYWORD, "Get Elements", "Get Length", "Get Text", "Sleep", "Wait For Function", "Run Keywords",
    "Run Keyword And Ignore Error", "Wait Until Keyword Succeeds", "Should Be True", "Should Be Equal",
    "Should Be Equal As Integers", "Should Be Equal As Numbers", "Should Be Equal As Strings", "Should Not Be Equal",
    "Should Not Be Equal As Integers", "Should Not Be Equal As Numbers", "Should Not Be Equal As Strings",
    "Length Should Be", "Should Be Empty", "Should Contain", "Should Not Contain", "Should Match Regexp",
)
_KEPT_COUNT_TIMEOUT = "5s"  # a count kept for later may truly be 0: that costs these seconds, never the test
_COMPARISONS = {
    "==": "==", "equal": "==", "equals": "==", "should be": "==", "!=": "!=", "inequal": "!=", "should not be": "!=",
    "<": "<", "less than": "<", ">": ">", "greater than": ">", "<=": "<=", ">=": ">=",
}
_EQUAL_CHECKS = {f"should{no} be equal{kind}": "!=" if no else "==" for no in ("", " not")
                 for kind in ("", " as integers", " as numbers", " as strings")}
_TEXT_CHECKS = {"should match regexp": "matches", "should contain": "contains", "should not contain": "not contains",
                "should be equal": "==", "should be equal as strings": "=="}
_VARIABLE_USE_RE = re.compile(r"\$\{([^{}]*)\}|\$([A-Za-z_]\w*)")
_PLAIN_COMPARISON_RE = re.compile(r"value (==|!=|<=|>=|<|>) (\d+)")


def _block_paths(steps: list[_Step]) -> list[tuple[int, ...]] | None:
    """For each step the openers of the blocks it stands in (each branch of an IF is a block of its own); None when the
    ENDs do not fit. An IF with more than its condition is a one-line IF and opens nothing."""
    path: list[int] = []
    paths = []
    for i, step in enumerate(steps):
        marker = "" if step.keyword_idx is None else step.parts[step.keyword_idx].strip()
        if marker in ("END", "ELSE", "ELSE IF", "EXCEPT", "FINALLY"):
            if not path:
                return None
            path.pop()
        paths.append(tuple(path))
        if marker in ("FOR", "WHILE", "GROUP", "TRY", "ELSE", "ELSE IF", "EXCEPT", "FINALLY") or (
                marker == "IF" and len(step.args) == 1):
            path.append(i)
    return None if path else paths


def _lists_all_pages(step: _Step) -> bool:
    """`Get Page Ids` for every window: bare, or with its own default `ALL` written out."""
    return (step.keyword == "get page ids" and step.prefix in _BROWSER_PREFIXES and len(step.args) <= 3
            and all(re.fullmatch(r"(?:(?:page|context|browser)=)?(?:all|any)", arg.lower()) for arg in step.args))


def _count_condition(step: _Step, name: str, is_list: bool) -> str | None:
    """What a check line asks of the count in variable `name` (or of that list's length), as Python about `value`;
    None for a check this rule does not read."""
    def is_name(cell: str) -> bool:
        ref = re.fullmatch(r"[$@]\{([^{}]+)\}", cell)
        return ref is not None and _canon_variable(ref.group(1)) == name

    if step.prefix not in _BUILTIN_PREFIXES | {"collections"} or not step.args:
        return None
    if step.keyword == "should be true":
        use = r"\$(?:\{([^{}]*)\}|([A-Za-z_]\w*))"
        condition = re.sub(rf"\blen\(\s*{use}\s*\)" if is_list else use,
                           lambda m: "value" if _canon_variable(m[1] or m[2] or "") == name else m[0], step.args[0])
        return None if _mentions_variable(condition, name) else condition
    if is_list and step.keyword == "should be empty" and is_name(step.args[0]):
        return "value == 0"
    if len(step.args) < 2:
        return None
    if is_list:
        other = step.args[1] if step.keyword == "length should be" and is_name(step.args[0]) else ""
        operator = "=="
    else:
        operator = _EQUAL_CHECKS.get(step.keyword)
        at = next((n for n in (0, 1) if is_name(step.args[n])), None)
        if operator is None or at is None:
            return None
        other = step.args[1 - at]
        if other.isdecimal() and not step.keyword.endswith(("integers", "numbers", "strings")):
            return None  # `Should Be Equal    ${count}    2` compares a number with a text: it can never pass
    number = re.fullmatch(r"(\d+)|\$\{(\d+)\}", other)
    if number:
        return f"value {operator} {int(number[1] or number[2])}"
    return f"value {operator} {other}" if _SCALAR_CELL_RE.fullmatch(other) else None


def _changes_nothing(function: ast.expr) -> bool:
    """An allowlist: `len(…)`, `int(…)`, `re.search(…)`, and a method every text has (`.strip()`, `.replace()`)."""
    if isinstance(function, ast.Attribute):
        return function.attr == "group" or hasattr(str, function.attr) or (isinstance(function.value, ast.Name) and function.value.id == "re")
    return isinstance(function, ast.Name) and function.id in {
        "len", "int", "float", "str", "bool", "abs", "round", "min", "max", "sum", "any", "all", "sorted", "set", "list"}


def _is_about_value(condition: str) -> tuple[bool, bool]:
    """(a Python condition on `value`?, is the first moment it holds good enough?). It is for "at least so many are there":
    more elements cannot undo it. Every other one (`== 0`, `== 2`, `< 5`, one more than before) also holds for a moment on
    a page that is still empty or still filling. `== 1` counts as the first kind: a message that goes away again.
    A condition that calls anything but a plain function or a text's method is none: the wait asks it many times, and
    `$expected.pop()` would empty the list before the test's own check reads it."""
    try:
        tree = ast.parse(_VARIABLE_USE_RE.sub("other", condition).strip(), mode="eval").body
    except (SyntaxError, ValueError):
        return False, False
    if not any(isinstance(node, ast.Name) and node.id == "value" for node in ast.walk(tree)):
        return False, False
    if not all(_changes_nothing(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)):
        return False, False
    match = _PLAIN_COMPARISON_RE.fullmatch(condition)
    operator, number = (match[1], int(match[2])) if match else ("", 0)
    return True, operator == ">" or operator == ">=" and number >= 1 or (operator, number) in (("==", 1), ("!=", 0))


def _count_wait_cells(cell: str, conditions: list[str], timeout: str) -> tuple[str, ...]:
    """The cells of the wait above a count: until all its comparisons hold. One that an empty or a filling page meets on
    the way must still hold a second later, on a loaded page: between two pages the count is 0 for a moment, and rows
    that come one by one are 2 before they are 3."""
    condition = conditions[0] if len(conditions) == 1 else " and ".join(f"({c})" for c in conditions)
    plain = _PLAIN_COMPARISON_RE.fullmatch(condition)
    check = (_COUNT_KEYWORD, cell, *(plain.groups() if plain else ("validate", condition)))
    held = not all(_is_about_value(c)[1] for c in conditions)
    return (_IGNORE_ERROR, _WAIT_KEYWORD, timeout, _WAIT_INTERVAL, *(held_check(check) if held else check))


def _pages_wait_cells(conditions: list[str]) -> tuple[str, ...]:
    """The cells of the wait above a `Get Page Ids`: until its comparisons hold for the open windows. Once is enough: no
    reload makes a window go and come back."""
    condition = " and ".join(f"({c})" for c in conditions) if len(conditions) > 1 else conditions[0]
    return (_IGNORE_ERROR, _WAIT_KEYWORD, _WAIT_TIMEOUT, _WAIT_INTERVAL, _PAGES_KEYWORD, "ALL", "ALL", "ALL", "validate",
            re.sub(rf"{_VARIABLE_USE_RE.pattern}|\bvalue\b", lambda m: "len(value)" if m[0] == "value" else m[0], condition))


def _counts_asked(steps: list[_Step], lines: list[str], paths: list[tuple[int, ...]]) -> tuple[dict[int, list[str]], set[int]]:
    """(index of a count's step -> what the test asks of it, indices of counts kept for another count's check).

    A count is a `Get Element Count`, a `Get Elements` or a `Get Page Ids` (its `Get Length`, `len(…)` or `Length Should
    Be`). Its check must always run when the count did: in the same block, and inside a loop or a branch right below it.
    Another variable in the check must have its value before the count."""
    asked: dict[int, list[str]] = {}
    kept: set[int] = set()
    counts: dict[str, tuple[int, bool]] = {}  # variable -> (index of the step that counts, is it the list itself)
    set_at: dict[str, int] = {}
    for i, step in enumerate(steps):
        if step.setting or step.continued or _is_continued_below(lines, step.line_no):
            for name in step.assigns:
                counts.pop(name, None)
                set_at[name] = i
            continue
        counting = step.keyword in ("get element count", "get elements") and step.prefix in _BROWSER_PREFIXES and step.args
        if counting and step.keyword == "get element count" and len(step.args) >= 3:
            operator = _COMPARISONS.get(step.args[1].lower())
            condition = step.args[2] if step.args[1].lower() == "validate" else operator and f"value {operator} {step.args[2]}"
            if condition and _is_about_value(condition)[0]:
                asked.setdefault(i, []).append(condition)
        elif step.keyword.startswith("should ") or step.keyword == "length should be":
            used = {name: at for name, at in counts.items() if any(_mentions_variable(arg, name) for arg in step.args[:2])}
            name = max(used, key=lambda n: used[n][0], default=None)
            condition = _count_condition(step, name, used[name][1]) if name else None
            if condition and _is_about_value(condition)[0]:
                at = used[name][0]
                others = {_canon_variable(a or b) for a, b in _VARIABLE_USE_RE.findall(condition)}
                if (paths[at] == paths[i] and (not paths[i] or i - at <= 2)
                        and all(set_at.get(other, -1) < at for other in others)):
                    asked.setdefault(at, []).append(condition)
                    kept |= {n for other, (n, is_list) in used.items() if other in others and not is_list and not paths[n]}
        source = None
        if counting and len(step.args) == 1:
            source = (i, step.keyword == "get elements")
        elif _lists_all_pages(step):
            source = (i, True)
        elif step.keyword == "get length" and len(step.args) == 1:
            ref = re.fullmatch(r"[$@]\{([^{}]+)\}", step.args[0])
            at, is_list = counts.get(_canon_variable(ref.group(1)), (0, False)) if ref else (0, False)
            source = (at, False) if is_list else None
        for name in step.assigns:
            counts.pop(name, None)
            set_at[name] = i
            if source and len(step.assigns) == 1:
                counts[name] = source
    return asked, kept - set(asked)


def _rows_wait_cells(suite: _Suite, test: _Test, i: int, resolved: list[list[str | None]]) -> tuple[str, ...] | None:
    """The cells of the wait above a `Get Elements` whose loop checks that every row holds a text, or that one does: until
    no row on the page lacks it, or until one has it, so that the loop does not read the list from before the search. None
    for any other step. The loop is the one the empty-loop guard accepts (_empty_loop_line), read without that guard's own
    line, or the one of _any_row_check."""
    steps, lines = test.steps, suite.lines
    if (looked_for := _any_row_check(suite, test, i, resolved)) is not None:
        cell, text = looked_for
        quote = "'" if '"' in (text or "") else '"'
        if (not text or quote in text or re.search(r"[\\{}]", text)
                or any(_mentions_variable(cell, name) for name in _set_in_the_body(steps) - _set_for_sure(steps))):
            return None
        return (_IGNORE_ERROR, _WAIT_KEYWORD, _WAIT_TIMEOUT, _WAIT_INTERVAL, _COUNT_KEYWORD,
                f"{steps[i].args[0]} >> css=:scope:has-text({quote}{text}{quote})", ">", "0")
    if i + 1 < len(steps) and steps[i + 1].keyword == "should not be empty" and steps[i + 1].args[1:] == [f"msg={_EMPTY_LOOP_MESSAGE}"]:
        guard = steps[i + 1].line_no
        suite = replace(suite, lines=[*lines[:guard], "", *lines[guard + 1:]])
        test = replace(test, steps=steps[:i + 1] + steps[i + 2:], line_nos=[n for n in test.line_nos if n != guard])
        resolved = resolved[:i + 1] + resolved[i + 2:]
    if _empty_loop_line(suite, test, i) is None:
        return None
    check = next(n for n in range(i, len(test.steps)) if test.steps[n].keyword == "should contain")
    text = resolved[check][1]
    if not text or re.search(r'["\\{}]', text):
        return None
    lacking = f'{steps[i].args[0]} >> xpath=self::*[normalize-space()] >> css=:scope:not(:has-text("{text}"))'
    return (_IGNORE_ERROR, _WAIT_KEYWORD, _WAIT_TIMEOUT, _WAIT_INTERVAL, _COUNT_KEYWORD, lacking, "==", "0")


# The spaces _whole_word_pattern writes, in front of a character that is none: the run of spaces can end in one place only.
_OWN_SPACE_RE = re.compile(re.escape(_ANY_SPACE[:-1].replace("\\\\", "\\")) + r"[+*](?=[^\s\\\[\](){}.*+?|^$]|\[[^\\^\s]\])")


# A long number as _whole_word_pattern writes it.
_OWN_NUMBER_RE = re.compile(r"\(\?:[0-9]+\|" + re.escape(_NOT_BEHIND_A_GROUP.replace("\\\\", "\\")) + r"[0-9]+(?:"
                            + re.escape(_ONE_SPACE.replace("\\\\", "\\")) + r"[0-9]{3})+"
                            + re.escape(_NOT_BEFORE_A_GROUP.replace("\\\\", "\\")) + r"\)")


def _is_quick_pattern(pattern: str) -> bool:
    """True for a pattern that cannot run long by its form: single characters, escapes and classes with at most one
    `*`, `+` or `?`, no group, no `|`, no `{…}`; beside them only what _whole_word_pattern writes."""
    pattern = pattern.replace(_HYPHEN.replace("\\\\", "\\"), "-")
    pattern = _OWN_SPACE_RE.sub(" ", _OWN_GAP_RE.sub(" ", _OWN_NUMBER_RE.sub("1", pattern)))
    for ours in ("(?i)", f"(?<!{_WORD_CLASS})", f"(?!{_WORD_CLASS})", _NO_CENTS, _NUMBER_STARTS, _NUMBER_ENDS, _NOT_BEHIND_A_WORD.replace("\\\\", "\\")):
        pattern = pattern.replace(ours, " ")
    pattern = re.sub(r"\(\?:[0-9]{1,2}\)\?", " ", pattern)  # a base number (shown_as)
    bare = re.sub(r"\\\D|\[\^?(?:\\.|[^\\\]])++\]", "x", pattern)
    return not re.search(r"[()|{}\[\\]", bare) and len(re.findall(r"[*+?]", bare)) <= 1


def _holds_for(operator: str, expected: str, value: str) -> bool:
    """Would the test's own text check accept the plan's value? False too for a pattern that may run for ever here."""
    if operator == "matches":
        pattern = expected.replace("\\\\", "\\")
        try:
            return _is_quick_pattern(pattern) and re.search(pattern, value) is not None
        except re.error:
            return False
    return value in expected if operator == "==" else expected.casefold() in value.casefold()


def _needs_a_text(operator: str, expected: str) -> bool:
    """Does this check surely fail on an empty element? One that passes there (`not contains    Error`) is about a text that
    must not be there. What this does not know counts as such a one."""
    operator = _COMPARISONS.get(operator.lower(), operator.lower())
    if operator == "matches":
        return _is_quick_pattern(expected.replace("\\\\", "\\")) and not _holds_for(operator, expected, "")
    return expected != "" if operator in ("==", "contains", "*=") else operator == "!=" and expected == ""


# Options of a check that its copy in `Get Text    <element>    <operator>    <text>` has not: a right page would take the whole wait.
_NOT_IN_THE_WAIT = ("strip_spaces=", "collapse_spaces=", "ignore_case=", "flags=")

_IN_ANY_CASE = {"==": "==", "contains": "in", "not contains": "not in"}


def _is_on(option: str) -> bool | None:
    """Is `ignore_case=…` and the like switched on, as Robot reads its value? None when only the run knows."""
    value = option.partition("=")[2].lower()
    if value in ("false", "no", "off", "0", "none", "", "${false}", "${none}", "${empty}", "${0}"):
        return False
    return None if _ANY_VARIABLE_RE.search(value) and value not in ("${true}", "${1}") else True


def _any_case_check(operator: str, text: str) -> tuple[str, str]:
    """The last two cells of a `Get Text` that asks what a check with `ignore_case=True` asks, in Robot's own way: both sides
    case-folded, a part or the whole. No pattern: "$" also stands before a line break, and (?i) does not know that ß is ss."""
    return "validate", f"{text.casefold()!r} {_IN_ANY_CASE[operator]} value.casefold()".replace("\\", "\\\\")


def _text_check(steps: list[_Step], resolved: list[list[str | None]], paths: list[tuple[int, ...]],
                i: int) -> tuple[str, str, str | None, tuple[str, ...]] | None:
    """What the test asks of the `Get Text` at `i`: (operator, the expected cell, the expected text, the check's options), of
    the line itself or of the first check of its variable in the same block. None when nothing this knows compares it."""
    step = steps[i]
    if step.keyword != "get text" or step.prefix not in _BROWSER_PREFIXES or step.continued or not step.args:
        return None
    if len(step.args) >= 3:
        return step.args[1], step.args[2], resolved[i][2], ()
    if len(step.args) == 1 and step.scalar_assign:
        for j in range(i + 1, len(steps)):
            check, name = steps[j], step.assigns[0]
            target = _SCALAR_CELL_RE.fullmatch(check.args[0]) if check.args else None
            if (target and _canon_variable(target.group(1)) == name and check.keyword in _TEXT_CHECKS
                    and len(check.args) >= 2 and not check.continued and paths[j] == paths[i]):
                return _TEXT_CHECKS[check.keyword], check.args[1], resolved[j][1], tuple(check.args[2:])
            if name in check.assigns:
                break
    return None


def _awaited_text_waits(
    test: _Test, resolved: list[list[str | None]], awaited, paths: list[tuple[int, ...]],
) -> dict[int, tuple[str, ...]]:
    """index of a `Get Text` step -> the cells of the wait above it, for each text the plan waits for (`awaited`): until
    the test's own check of that read holds. Of several checks on the element, the one the plan's value would pass.

    The check stands in the read's own block: one below the loop would hold up every try. A read nobody asked to wait for
    ("refused") waits for a text that must come, never until one is gone: an error message that the page takes away after 4
    seconds was there. Nor does it wait for a check that forgives spaces: the wait forgives none, a right page would take 30
    seconds. One that only forgives the letter case (`ignore_case=`) is waited for by a condition that does too, and for the same
    text: a part of a word stays one (_any_case_check)."""
    steps = test.steps
    in_body = {name for step in steps for name in step.assigns}
    reads = []  # (index, element, operator, the wait's operator and cell, the expected text, the check's options)
    for i in range(len(steps)):
        found = _text_check(steps, resolved, paths, i)
        if found and found[2] is not None and not any(_mentions_variable(found[1], name) for name in in_body):
            operator, cell, text, options = found
            asked, options = (operator, cell), tuple(option for option in options if _is_on(option) is not False)
            case = [_is_on(option) for option in options if option.startswith("ignore_case=")]
            # Not known: the stricter one of the two, which never ends too early.
            if case and (case[0] or operator == "not contains") and operator in _IN_ANY_CASE and text and not re.search(r"[\\{}]", text):
                asked = _any_case_check(operator, text)
                options = tuple(option for option in options if not option.startswith("ignore_case="))
            reads.append((i, _change_wait_key(resolved[i][0]), operator, asked, text, options))
    waits = {}
    for locator, value, timeout, *refused in awaited:
        same = [read for read in reads if read[1] is not None and read[1] == _change_wait_key(locator)]
        fit = [read for read in same if _holds_for(read[2], read[4], value)] or (same if len(same) == 1 else [])
        if refused:
            fit = [read for read in fit if _needs_a_text(read[2], read[4])
                   and not any(option.startswith(_NOT_IN_THE_WAIT) for option in read[5])]
        # One read per step, in order. Without a free one a wait the request asked for takes its read, with its own limit.
        fit = [read for read in fit if read[0] not in waits] or (fit if not refused else [])
        if fit and value:
            i = fit[0][0]
            waits[i] = (_IGNORE_ERROR, _WAIT_KEYWORD, timeout, _WAIT_INTERVAL, "Get Text", steps[i].args[0], *fit[0][3])
    return waits


def _value_wait_rewrites(suite: _Suite, awaited) -> dict[int, str]:
    """line number of each count, list or text read -> its wait line(s) + "\\n" + that line."""
    rewrites = {}
    limits = {_change_wait_key(locator): timeout for locator, _, timeout, *_ in awaited}
    for test in suite.tests:
        steps = test.steps
        paths = None if _is_templated(test) else _block_paths(steps)
        if paths is None:
            continue
        resolved = _follow(test, suite.variables)
        asked, kept = _counts_asked(steps, suite.lines, paths)
        waits: dict[int, list[tuple[str, ...]]] = {
            i: [_pages_wait_cells(conditions) if _lists_all_pages(steps[i]) else
                _count_wait_cells(steps[i].args[0], conditions, limits.get(_change_wait_key(resolved[i][0]), _WAIT_TIMEOUT))]
            for i, conditions in asked.items()}
        for i in kept:
            if _lists_all_pages(steps[i]):
                continue  # the windows open before the click: there at once
            waits[i] = [(_IGNORE_ERROR, _WAIT_KEYWORD, _KEPT_COUNT_TIMEOUT, _WAIT_INTERVAL, _COUNT_KEYWORD, steps[i].args[0], ">", "0")]
        for i, step in enumerate(steps):
            if step.keyword == "get elements" and (cells := _rows_wait_cells(suite, test, i, resolved)):
                waits.setdefault(i, []).append(cells)
        for i, cells in _awaited_text_waits(test, resolved, awaited, paths).items():
            waits.setdefault(i, []).append(cells)
        for i, wanted in waits.items():
            above = [(step.parts[step.keyword_idx].strip(), *step.args) for step in steps[max(0, i - 2):i]
                     if _is_value_wait_step(step)]
            step = steps[i]
            # check_texts_as_shown writes the wait of a loop anew: `:has-text("…"):has-text("…")`
            rows = {cells[:5] for cells in above if any("):has-text(" in cell for cell in cells)}
            new = [step.parts[1] + "    ".join(cells) + step.eol for cells in wanted
                   if cells not in above and not (":scope:has-text(" in cells[5] and cells[:5] in rows)]
            # The file's last line has no "\r" of its own: in a CRLF file the line above it takes one.
            if new and not step.eol and suite.lines[step.line_no - 1].endswith("\r"):
                new = [line + "\r" for line in new]
            if new:
                rewrites[step.line_no] = "\n".join([*new, suite.lines[step.line_no]])
    return rewrites


def add_value_waits(robot_code: str, awaited=()) -> str:
    """Put a never-failing wait above each count the test compares, each list whose rows are checked in a loop, and each
    text the plan waits for (`awaited`, element_identification.awaited_values).

    `Click    ${cart}`, `${n}=    Get Element Count    .item`, `Should Be True    $n == 2` read 0 when the cart was not
    drawn yet: the same test was green once and red twice (28 Dec 2026). The line above the count is

        Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Run Keywords    <check>    AND
        ...    Sleep    1s    AND    Wait For Function    <loaded, or 5 s old>    AND    <check>

    (on one line; <check> is `Get Element Count    .item    ==    2`) and the test's own two lines stay as they are, so a
    comparison that never holds fails with the same words, later.
    What is waited for is always the test's own comparison. `>`, `>=` with a number and `== 1` need to hold once; every
    other one (`== 0`, `== 2`, `<`, `<=`, `!=`, a comparison with another variable, anything longer) twice, one second
    apart and on a loaded page, so neither the moment between two pages nor rows on their way pass. Several checks of
    one count are waited for together. A count kept for a later check (`$after == $before + 1`) waits up to 5s for the
    first element. A window a click opens is not there yet when `Get Page Ids` runs: it is waited for the same way, once.
    The rows of a checked list: until no row lacks the text, or until one has it, as the loop asks.

    Left alone: a count that is only logged, returned or asked in an IF, a count and check in different blocks (or, in a
    loop or a branch, not next to each other), a check that reads a variable set after the count, a check through
    `Evaluate`, a continued line, templated tests, user keywords, and whole files with a Robot timeout (it is not caught
    inside these keywords), a TRY, their own keyword named like one in `_VALUE_WAIT_GUARD`, or that the reader refuses.
    The pass checker and the plan check never read the lines (`pass_quality.is_value_wait`); `remove_row_click_guard`
    drops them for learning and the repair LLM. Idempotent.
    """
    squashed = _squash(robot_code or "")
    if not any(name in squashed for name in ("getelementcount", "getelements", "getpageids")) and not awaited or "language:" in squashed:
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None or _sets_a_robot_timeout(suite):
        return robot_code
    return _apply_rewrites(robot_code, suite, _value_wait_rewrites(suite, tuple(awaited)), _VALUE_WAIT_GUARD,
                           "Value wait", "read(s)", "wait for the compared value first (signal: value-wait)")


def look_for_messages(robot_code: str, messages) -> str:
    """Put one line above the read of a message whose words the plan checks (`messages`, element_identification.messages_to_see):

        Wait For Elements State    ${error_message}    visible
        ${error_text}=    Get Text    ${error_message}

    `Get Text` reads a hidden element too. "Invalid credentials" stood hidden in the page before the click, so the test passed
    whatever the login did. Only outside of a block, and not when the test looks at the element since its last action already.
    Left alone besides: templated tests, user keywords, files with a TRY or an own keyword of these names. Idempotent."""
    suite = _parse_suite(robot_code) if robot_code and messages else None
    if suite is None:
        return robot_code
    wanted = {(_change_wait_key(locator), words) for locator, words in messages}
    rewrites = {}
    for test in suite.tests:
        steps, paths = test.steps, None if _is_templated(test) else _block_paths(test.steps)
        if paths is None:
            continue
        resolved = _follow(test, suite.variables)
        looked: set[str | None] = set()
        for i, step in enumerate(steps):
            key = _change_wait_key(resolved[i][0]) if step.args else None
            if step.keyword == "wait for elements state" and step.args[1:2] in ([], ["visible"]):
                looked.add(key)
            elif not (_ONLY_LOOKS_RE.fullmatch(step.keyword) or _is_value_wait_step(step)):
                looked.clear()
            check = _text_check(steps, resolved, paths, i)
            if (check and check[2] and key not in looked and not paths[i] and _needs_a_text(check[0], check[2])
                    and any(key == locator and _holds_for(check[0], check[2], words) for locator, words in wanted)):
                looked.add(key)
                eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
                rewrites[step.line_no] = f"{step.parts[1]}Wait For Elements State    {step.args[0]}    visible{eol}\n{suite.lines[step.line_no]}"
    return _apply_rewrites(robot_code, suite, rewrites, ("Wait For Elements State", *_TEXT_CHECK_GUARD), "Message", "read(s)",
                           "see the message first (signal: message-seen)")


# ---------------------------------------------------------------------------
# Sent requests: `Click    ${add_to_cart}`, `Click    ${cart}` opens the cart before the shop has stored the product.
# Runs on the shared suite reader above; pass_quality.is_value_wait knows the line.
# ---------------------------------------------------------------------------

_LEAVES_THE_PAGE = frozenset({"click", "go to", "reload", "go back"})
_ONLY_LOOKS_RE = re.compile(r"get .+|should .+|wait for elements state|log|evaluate")


def _request_wait_rewrites(suite: _Suite) -> dict[int, str]:
    """line number of each click whose next action can leave the page, and of that action -> the wait line + "\n" + it."""
    rewrites = {}
    for test in suite.tests:
        if _is_templated(test):
            continue
        clicked = None  # the last click, while only reads and checks follow: the marker of a block ends that too
        for i, step in enumerate(test.steps):
            plain = (step.prefix in _BROWSER_PREFIXES and not step.assigns and not step.continued
                     and not _is_continued_below(suite.lines, step.line_no))
            if clicked is not None and plain and step.keyword in _LEAVES_THE_PAGE:
                for at in (clicked, i):
                    act = test.steps[at]
                    if at == 0 or not _is_request_wait(test.steps[at - 1]):
                        # The file's last line has no "\r" of its own: in a CRLF file the line above it takes one.
                        eol = "\r" if suite.lines[act.line_no - 1].endswith("\r") else ""
                        rewrites[act.line_no] = act.parts[1] + "    ".join(REQUEST_WAIT) + eol + "\n" + suite.lines[act.line_no]
            if plain and step.keyword == "click":
                clicked = i
            elif not (_ONLY_LOOKS_RE.fullmatch(step.keyword) or _is_value_wait_step(step)):
                clicked = None
    return rewrites


def _is_request_wait(step: _Step) -> bool:
    return step.keyword_idx is not None and (step.parts[step.keyword_idx].strip(), *step.args) == REQUEST_WAIT


def wait_for_sent_requests(robot_code: str) -> str:
    """Put one never-failing line above a click and above the next step that can leave its page (`_LEAVES_THE_PAGE`), when
    only reads and checks of the same block stand between them, and the script they name at the end of the file:

        Run Keyword And Ignore Error    Wait For Function    ${ALL_REQUESTS_ANSWERED}    timeout=5s
        Click    ${add_to_cart}
        Run Keyword And Ignore Error    Wait For Function    ${ALL_REQUESTS_ANSWERED}    timeout=5s
        Click    ${cart}

    Robot clicks 0.2 s after a click, a person seconds later: the shop had not stored the product yet and the cart was
    empty, in every second run (30 Dec 2026). The first line starts to follow what the page sends, the second waits until
    it is answered; `Wait For Load State    networkidle` cannot, it is true for good once the page was quiet.
    A page that sends nothing, or only asks (GET, HEAD), costs no wait; one that never stops sending costs 5 s a click.

    shortcut: what the click sends later than at once (a timer), from a frame or by a `fetch` the page kept before the
    first line, is not seen: the click then comes as early as without the line. Upgrade when a real page shows it.

    Left alone: a `Sleep`, another action, page or block between the two, a continued line, templated tests, user keywords,
    and whole files with a Robot timeout, a TRY or an own keyword of these names. Dropped with the value waits for
    learning and the repair LLM (`remove_row_click_guard`). Idempotent.
    """
    squashed = _squash(robot_code or "")
    if "click" not in squashed or "language:" in squashed:
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None or _sets_a_robot_timeout(suite):
        return robot_code
    done = _apply_rewrites(robot_code, suite, _request_wait_rewrites(suite),
                           ("Click", "Go To", "Reload", "Go Back", "Wait For Function", _IGNORE_ERROR),
                           "Request wait", "step(s)", "wait for what the page still sends (signal: request-wait)")
    script = _request_wait_script(done)
    return done if done == robot_code or script in done else done + script


def _request_wait_script(robot_code: str) -> str:
    return REQUEST_WAIT_SCRIPT.replace("\n", "\r\n") if "\r\n" in robot_code else REQUEST_WAIT_SCRIPT


def try_ticks_again(robot_code: str) -> str:
    """Try a forced tick again until it takes, for up to 10 seconds:

        Wait Until Keyword Succeeds    10s    2s    Check Checkbox    ${box}    force=True

    `force=True` waits for nothing: with something on top of the box for a second after the page opened, the one click is
    lost and the test stops ("did not change its state"). The keyword reads the box first and clicks only when it differs,
    so a tick that took is not undone; the same for `Uncheck Checkbox` and a radio button. One line, never a second look after
    the tick took: a to-do list that moves the ticked row away has another box, or none, at that address by then. Learning and
    the repair LLM get the plain tick (`remove_row_click_guard`), every reader reads the tick inside (`pass_quality.is_tried_tick`).

    shortcut: a page that answers each click by turning its own state round, and later than 2 s, gets two clicks and may end
    unticked; upgrade when a real page does it. Without the line such a page stops the test at the first click.

    Left alone: a box that was not found, a tick without `force=True`, a continued line, templated tests, user keywords,
    and whole files with a Robot timeout, a TRY or an own keyword of these names. Idempotent.
    """
    squashed = _squash(robot_code or "")
    if "checkcheckbox" not in squashed or "force=true" not in squashed or "language:" in squashed:
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None or _sets_a_robot_timeout(suite):
        return robot_code
    ticks = {name.lower(): name for name in TICK_KEYWORDS}
    rewrites = {}
    for test in suite.tests:
        if _is_templated(test):
            continue
        for step, resolved in zip(test.steps, _follow(test, suite.variables)):
            if (step.keyword not in ticks or step.prefix not in _BROWSER_PREFIXES or step.assigns or step.continued
                    or [arg.lower() for arg in step.args[1:]] != ["force=true"] or _UNFOUND in (resolved[0] or step.args[0])
                    or _is_continued_below(suite.lines, step.line_no) or step.parts[step.keyword_idx - 2].strip() == TRY_TICK[-1]):
                continue
            rewrites[step.line_no] = _replace_call(step, [*TRY_TICK, ticks[step.keyword], step.args[0], "force=True"])
    return _apply_rewrites(robot_code, suite, rewrites, (*TICK_KEYWORDS, _WAIT_KEYWORD), "Tick", "line(s)",
                           "a tick that is tried again until it takes (signal: tick-again)")


# ---------------------------------------------------------------------------
# Unread texts: "check the success message" names no words, so the test reads the
# text and compares it with nothing. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

_UNREAD_TEXT_GUARD = ("Get Text", "Should Not Be Empty", _SHOULD_MATCH_REGEXP, "Wait For Elements State", "Run Keyword And Ignore Error",
                      "Wait Until Keyword Succeeds")


def _words_check(variable: str, words: str) -> list[str]:
    """The check rewrite_text_checks_whole_word would make of `Should Contain    ${variable}    <words>`."""
    return [_SHOULD_MATCH_REGEXP, variable, _whole_word_pattern(words), _not_shown_message(variable, words), "values=False"]


def _words_by_element(words) -> dict[str, str]:
    """element -> the words its message must hold; nothing for two different texts of one element."""
    found: dict[str | None, set[str]] = {}
    for locator, said, _ in words:
        found.setdefault(_change_wait_key(locator), set()).add(said)
    return {key: said.pop() for key, said in found.items() if key is not None and len(said) == 1}


def _is_variable(cell: str, canonical: str) -> bool:
    """Is the whole cell this one variable, and not a text that holds it?"""
    name = _SCALAR_CELL_RE.fullmatch(cell)
    return name is not None and _canon_variable(name[1]) == canonical


def _empty_check_to_replace(suite: _Suite, test: _Test, i: int, paths: list[tuple[int, ...]]) -> tuple[bool, int | None]:
    """(may the read at step `i` get a check of its words, the index of the test's own `Should Not Be Empty` it replaces):
    no other line than such a check or a `Log` may name the variable."""
    step, variable, at = test.steps[i], test.steps[i].assigns[0], None
    by_line = {other.line_no: j for j, other in enumerate(test.steps)}
    for n in test.line_nos:
        if n <= step.line_no or not _mentions_variable(suite.lines[n], variable):
            continue
        j = by_line.get(n)
        other = test.steps[j] if j is not None else None
        if (other is None or other.assigns or other.continued or _is_continued_below(suite.lines, n) or not other.args
                or other.keyword not in ("should not be empty", "log")
                or other.keyword == "should not be empty" and (other.prefix not in _BUILTIN_PREFIXES or not _is_variable(other.args[0], variable))):
            return False, None
        if other.keyword == "should not be empty" and at is None and not paths[j]:
            at = j
    return True, at


def _unread_text_rewrites(suite: _Suite, checked: set[str | None], words: dict[str, str]) -> dict[int, str]:
    """line number of each text that is read and never used -> its wait line, that line, its check line."""
    rewrites = {}
    followed = [(test, _follow(test, suite.variables)) for test in suite.tests]
    # Two reads or two waits of one element: nobody knows which of them the page's words belong to.
    seen = [(step.keyword, _change_wait_key(known[0])) for test, resolved in followed
            for step, known in zip(test.steps, resolved) if known]
    for test, resolved in followed:
        steps = test.steps
        paths = None if _is_templated(test) else _block_paths(steps)
        if paths is None:
            continue
        # A branch may give a locator another value: then nobody knows whose words these are.
        demands = words if test.followable else {}
        for i, step in enumerate(steps):
            if (step.prefix not in _BROWSER_PREFIXES or paths[i] or not step.args or step.setting or step.continued
                    or _is_continued_below(suite.lines, step.line_no)):
                continue
            key, cell, indent = _change_wait_key(resolved[i][0]), step.args[0], step.parts[1]
            line = suite.lines[step.line_no]
            # The file's last line has no "\r" of its own: in a CRLF file the lines above it take one.
            eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
            if (step.keyword == "wait for elements state" and key in demands and step.args[1:] in ([], ["visible"]) and not step.assigns
                    and seen.count((step.keyword, key)) == 1 and not seen.count(("get text", key))):
                name = _SCALAR_CELL_RE.fullmatch(cell)
                name = f"{name[1]}_text" if name and _PLAIN_NAME_RE.fullmatch(name[1]) else "message_text"
                if not any(_mentions_variable(other, _canon_variable(name)) for other in suite.lines):
                    new = [[*_WAIT_HEAD_CELLS, cell, "matches", _whole_word_pattern(demands[key])],
                           [f"${{{name}}}=", "Get Text", cell], _words_check(f"${{{name}}}", demands[key])]
                    rewrites[step.line_no] = "\n".join(
                        [line.removesuffix("\r") + eol, *(indent + "    ".join(cells) + eol for cells in new[:-1]),
                         indent + "    ".join(new[-1]) + step.eol])
                continue
            if step.keyword != "get text" or not step.scalar_assign or len(step.args) != 1 or key not in checked | demands.keys():
                continue
            variable = step.parts[2].strip().rstrip("=").rstrip()
            demand = demands.get(key) if seen.count(("get text", key)) == 1 else None
            check = _words_check(variable, demand) if demand else ["Should Not Be Empty", variable, UNREAD_TEXT_MESSAGE]
            wait = [*_WAIT_HEAD_CELLS, cell, *(("matches", _whole_word_pattern(demand)) if demand else ("!=", "${EMPTY}"))]
            own = i + 1 < len(steps) and _line_cells(suite.lines[steps[i + 1].line_no]) == check
            after = steps[i + 1].line_no if own else step.line_no
            used = any(n > after and _mentions_variable(suite.lines[n], step.assigns[0]) for n in test.line_nos)
            if used and demand and not own:
                used, empty = _empty_check_to_replace(suite, test, i, paths)
                used = not used
                if not used and empty is not None:
                    old = steps[empty]
                    rewrites[old.line_no] = old.parts[1] + "    ".join(check) + old.eol
                    own = True
            if used or (not demand and key not in checked):
                continue
            waits = any(_line_cells(suite.lines[above.line_no]) == wait for above in steps[max(0, i - 2):i])
            new = ([] if waits else [indent + "    ".join(wait) + eol]) + (
                [line] if own else [line.removesuffix("\r") + eol, indent + "    ".join(check) + step.eol])
            if len(new) > 1:
                rewrites[step.line_no] = "\n".join(new)
    return rewrites


def check_unread_texts(robot_code: str, checked=(), words=()) -> str:
    """Make a text the plan checks without naming its words fail when it is empty, and a message when it is another one than
    the page showed.

    "Check the success message" says no words. The plan has a `Get Text` step without a value, the test reads the text
    into a variable, and nothing ever looks at it: green with an empty message (4 of 6 demo runs, 28 Dec 2026). One line
    after the read, and a never-failing wait above it, because a message box may be there before its text is:

        Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    ${loc}    !=    ${EMPTY}
        ${message}=    Get Text    ${loc}
        Should Not Be Empty    ${message}    msg=…

    `checked` holds the locators of those plan steps (element_identification.checked_without_words). A read the request
    only asks for ("get the name of …") is not among them: its element may rightly be empty.

    `words` holds the messages whose words the page showed and that will be the same tomorrow (words_to_demand):
    `(locator, words, description)`. There the wait ends with `matches    <pattern>` and the check is the whole-word
    `Should Match Regexp` of rewrite_text_checks_whole_word. It takes the place of the test's own `Should Not Be Empty`;
    a test that only waits until the message is visible gets the wait, a read into `${<locator's name>_text}` and the
    check below that line. Not when the test reads the element twice, or waits for it twice, or compares its text itself.

    Left alone: a variable any later line names (a `Log` too, but beside the page's words), a read in a loop or a branch, one
    with an assertion of its
    own, a continued line, templated tests, user keywords, and whole files with a Robot timeout (it is not caught inside
    the wait), a TRY, their own keyword named like one in `_UNREAD_TEXT_GUARD`, or that the reader refuses. The wait is
    one of the framework's lines (`pass_quality.is_value_wait`): learning and the repair LLM never see it. Idempotent.
    """
    keys = {_change_wait_key(locator) for locator in checked} - {None}
    demands = _words_by_element(words)
    if not robot_code or not (keys or demands) or "language:" in robot_code.casefold():
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None or _sets_a_robot_timeout(suite):
        return robot_code
    return _apply_rewrites(robot_code, suite, _unread_text_rewrites(suite, keys, demands), _UNREAD_TEXT_GUARD,
                           "Unread text", "line(s)", "check the message's words, or that it is not empty (signal: unread-text)")


def demanded_words(robot_code: str, words) -> list[dict[str, str]]:
    """Those of `words` (words_to_demand) the finished test really checks, as {"description", "words"} for the user.

    A file the reader refuses (a `VAR` line of a repair) may still hold our check: there its pattern alone tells."""
    suite = _parse_suite(robot_code) if robot_code and words else None
    if suite is None:
        lines = [re.split(r" {2,}|\t", line.strip()) for line in (robot_code or "").splitlines()]
        there = {cells[2] for cells in lines if len(cells) > 2 and _canon_keyword(cells[0]) == _SHOULD_MATCH_REGEXP.lower()}
        return [{"description": description, "words": said} for _, said, description in words if _whole_word_pattern(said) in there]
    held = set()  # (element, pattern): two messages may say the same words, and only one of them be checked
    for test in suite.tests:
        read: dict[str, str | None] = {}
        for step, known in zip(test.steps, _follow(test, suite.variables)):
            if step.keyword == "get text" and step.scalar_assign and known:
                read[step.assigns[0]] = _change_wait_key(known[0])
            elif step.keyword == "set variable" and step.scalar_assign and len(step.args) == 1:
                copied = _SCALAR_CELL_RE.fullmatch(step.args[0])
                read[step.assigns[0]] = read.get(_canon_variable(copied[1])) if copied else None
            elif step.keyword == _SHOULD_MATCH_REGEXP.lower() and len(step.args) > 1 and (name := _SCALAR_CELL_RE.fullmatch(step.args[0])):
                held.add((read.get(_canon_variable(name[1])), step.args[1]))
    return [{"description": description, "words": said} for locator, said, description in words
            if (_change_wait_key(locator), _whole_word_pattern(said)) in held]


# ---------------------------------------------------------------------------
# Planned texts the page shows in another form (shown_as). Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

def _as_shown_rewrites(suite: _Suite, shown) -> dict[int, str]:
    """line number -> the line that asks for a planned text as the page shows it: a check of its element, the loop that looks
    for it in the element's rows, and the never-failing wait above either."""
    rewrites: dict[int, str] = {}
    forms = [(_change_wait_key(locator), value, pattern, parts) for locator, value, pattern, *parts in shown]

    def put(step: _Step, first: int, cells: list[str], keyword: str = "") -> None:
        """`cells` take the place of the arguments from `first` on."""
        at = step.arg_idx[first]
        parts = [*step.parts[:at], step.parts[at - 1].join(cells), *step.parts[step.arg_idx[-1] + 1:]]
        rewrites[step.line_no] = _rebuild(replace(step, parts=parts), keyword) if keyword else "".join(parts) + step.eol

    def put_waits(above: list[tuple[_Step, list[str | None]]], value: str, pattern: str, parts: list[str]) -> None:
        """The waits add_value_waits copied from the check: `Get Text    <element>    contains    <the text>`, `matches    <its
        pattern>`, the text in any letter case (_any_case_check), or in `:has-text(…)`."""
        copied = {cell.casefold() for cell in (value, _whole_word_pattern(value), _any_case_check("contains", value)[1])}
        spelled = re.compile(rf""":has-text\((["']){re.escape(value)}\1\)""", re.IGNORECASE)
        for step, known in above:
            cells = [spelled.sub(lambda whole: "".join(f":has-text({whole[1]}{part}{whole[1]})" for part in parts), cell) for cell in step.args]
            if step.args[-4:-3] == ["Get Text"] and (known[-1] or "").casefold() in copied:
                cells[-2:] = ["matches", pattern]
            if _is_value_wait_step(step) and cells != step.args:
                put(step, 0, cells)

    for test in suite.tests:
        steps = test.steps
        if _is_templated(test) or _block_paths(steps) is None:
            continue
        resolved = _follow(test, suite.variables)
        followed = list(zip(steps, resolved))
        unsure = _set_in_the_body(steps) - _set_for_sure(steps)
        read: dict[str, tuple[int, str | None]] = {}  # a variable -> the read that filled it, its element
        for i, (step, known) in enumerate(followed):
            if step.setting or step.continued or _is_continued_below(suite.lines, step.line_no):
                for name in step.assigns:
                    read.pop(name, None)
                continue
            if step.keyword == "get elements" and (text := _any_row_check(suite, test, i, resolved)):
                row = next(row for row in steps[i:] if row.keyword in ("run keyword and return status", "end"))
                for key, value, pattern, parts in forms:
                    if (key == _change_wait_key(known[0]) and value.casefold() == (text[1] or "").casefold()
                            and row.args and not any(_mentions_variable(text[0], name) for name in unsure)):
                        if _canon_keyword(row.args[0]) == "should contain":
                            put(row, 0, [_SHOULD_MATCH_REGEXP, row.args[1], pattern, _not_shown_message(row.args[1], value), "values=False"])
                        # A repaired test still has our check, and gets its wait anew.
                        put_waits(followed[max(0, i - 2):i], value, pattern, parts)
            elif (step.keyword in ("should contain", _SHOULD_MATCH_REGEXP.lower()) and step.prefix in _BUILTIN_PREFIXES and not step.assigns
                    and len(known) > 1 and known[1] and (name := _SCALAR_CELL_RE.fullmatch(step.args[0]))
                    and not any(_mentions_variable(step.args[1], each) for each in unsure)):
                at, element = read.get(_canon_variable(name[1]), (0, None))
                for key, value, pattern, parts in forms:
                    if key is None or key != element:
                        continue
                    if step.keyword != "should contain" and known[1].casefold() == _whole_word_pattern(value).casefold():
                        put(step, 1, [pattern, *step.args[2:]])
                        put_waits(followed[max(0, at - 2):at], value, pattern, parts)
                    elif step.keyword == "should contain" and known[1].casefold() == value.casefold() and step.args[2:] in ([], ["ignore_case=True"]):
                        put(step, 1, [pattern, _not_shown_message(step.args[0], value), "values=False"], _SHOULD_MATCH_REGEXP)
                        put_waits(followed[max(0, at - 2):at], value, pattern, parts)
            for name in step.assigns:
                read.pop(name, None)
            if step.keyword == "get text" and step.scalar_assign and len(step.assigns) == len(step.args) == 1:
                read[step.assigns[0]] = i, _change_wait_key(known[0])
    return rewrites


def check_texts_as_shown(robot_code: str, shown=()) -> str:
    """Ask for a planned text in the form the page showed it while the test was written.

    The user's sentence is not always the page's text: "The Hound of the Baskervilles by Arthur Conan Doyle" stands there as
    a title above an author, 1101 with a small 2 behind it. `shown` (element_identification.texts_as_shown) holds such texts
    as `(locator, value, pattern, *parts)`: what may differ, and when nothing may, is decided in `shown_as`.

        Should Match Regexp    ${book}    (?i)…Baskervilles[\\\\s,;:|•·]+(?:by[\\\\s,;:|•·]+)?Arthur…    msg=…    values=False

    One pattern, so all parts stand in one element, in a loop over rows in one row, in the value's order; the wait above the
    loop asks for each part (`:has-text("…"):has-text("…")`). It still matches the whole value: nothing that passed fails.
    Changed: a `Should Contain`, or what rewrite_text_checks_whole_word made of it, on a `Get Text` of that very locator, and
    the loop of _any_row_check over it. Left alone: every other line, a loop that asks it of every row, a value the test body
    sets in a block, templated tests, user keywords, files that catch errors or that the reader refuses. After
    add_value_waits, which copies the check. Idempotent, and a repaired test goes the same way.
    """
    if not robot_code or not shown or "language:" in robot_code.casefold():
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    rewrites = _as_shown_rewrites(suite, shown)
    if rewrites and _pass_checker_would_differ(robot_code, suite, rewrites, "Shown text", "line(s)", "shown-text-refused"):
        return robot_code
    return _apply_rewrites(robot_code, suite, rewrites, (*_TEXT_CHECK_GUARD, "Get Elements", "Run Keyword And Return Status"),
                           "Shown text", "line(s)", "ask for the text as the page shows it (signal: shown-text)")


# ---------------------------------------------------------------------------
# Dialog lines: Browser's `Handle Future Dialogs` adds a listener for the rest of
# the page's life. With two of them the next dialog is answered twice, which ends
# the Playwright process and every later test of the suite. Runs on the shared
# suite reader above.
# ---------------------------------------------------------------------------

_HANDLE_DIALOGS = "handle future dialogs"
_DIALOG_GUARD = ("Handle Future Dialogs", "Promise To", "Wait For Alert", "Wait For", "Click")
_DIALOG_PROMISE = "${nlrf_dialog}"
_DIALOG_CLICKS = frozenset({"click", "click with options"})
# Steps that open no dialog, for between two different answers.
_READS_OR_TYPES = re.compile(r"get .+|should .+|wait for elements state|log|evaluate|sleep|fill text|type text|take screenshot|for|end")
# Steps that stay on the page: the first listener still holds after them.
_SAME_PAGE = re.compile(
    rf"{_READS_OR_TYPES.pattern}|go to|go back|reload|keyboard key|keyboard input|wait for .+|if|else if|else"
    r"|(?:continue|exit) for loop(?: if)?|break|continue")


def _waits_for_alert(step: _Step) -> bool:
    """A `Wait For Alert`, also as a promise."""
    return step.keyword == "wait for alert" or (
        step.keyword == "promise to" and bool(step.args) and _canon_keyword(step.args[0]) == "wait for alert")


def _own_answer_rewrites(suite: _Suite, steps: list[_Step], paths: list[tuple[int, ...]], at: int) -> dict[int, str | None] | None:
    """The `Handle Future Dialogs` line at `at` goes below the clicks that have a `Wait For Alert` of their own, which
    becomes a promise: with that line above them it answers first. None when another step in between may open a dialog."""
    rewrites: dict[int, str | None] = {}
    i, last = at + 1, None
    while i < len(steps) and not paths[i] and not steps[i].continued:
        step, after = steps[i], steps[i + 1:i + 3]
        if (step.keyword in _DIALOG_CLICKS and not step.assigns and after and after[0].keyword == "wait for alert"
                and not after[0].continued):
            wait = after[0]
            rewrites[step.line_no] = (
                step.parts[1] + "    ".join([f"{_DIALOG_PROMISE}=", "Promise To", "Wait For Alert", *wait.args])
                + f"{step.eol}\n{suite.lines[step.line_no]}")
            rewrites[wait.line_no] = "".join(wait.parts[:wait.keyword_idx]) + f"Wait For    {_DIALOG_PROMISE}{wait.eol}"
            i, last = i + 2, wait
        elif (_waits_for_alert(step) and len(after) == 2 and after[0].keyword in _DIALOG_CLICKS
                and after[1].keyword == "wait for" and not any(s.continued for s in after)):
            i, last = i + 3, after[1]
        elif _READS_OR_TYPES.fullmatch(step.keyword):
            i += 1
        else:
            break
    if last is None or any(_waits_for_alert(step) for step in steps[i:]):
        return None
    line = rewrites.get(last.line_no, suite.lines[last.line_no]).removesuffix("\r")
    rewrites[last.line_no] = f"{line}{steps[at].eol}\n{suite.lines[steps[at].line_no].removesuffix(chr(13))}{last.eol}"
    rewrites[steps[at].line_no] = None
    return rewrites


def _dialog_rewrites(suite: _Suite, test: _Test) -> dict[int, str | None] | None:
    """What becomes of the test's dialog lines: line number -> its new text, None to drop it. {} for one line (also in a
    loop, where a promise would fail each turn that asks nothing), None when they are more and this rule cannot say it
    in another way."""
    steps, paths = test.steps, _block_paths(test.steps)
    handlers = [i for i, step in enumerate(steps) if step.keyword == _HANDLE_DIALOGS]
    own_answers = len(handlers) == 1 and any(_waits_for_alert(step) for step in steps[handlers[0]:])
    if len(handlers) < 2 and not own_answers:
        return {}
    read = {step.line_no for step in steps}
    if (paths is None or _is_templated(test) or any(step.continued or step.assigns or step.prefix not in _BROWSER_PREFIXES
                                                    for step in (steps[i] for i in handlers))
            or any(n not in read and not suite.lines[n].lstrip().startswith("...") for n in test.line_nos)):
        return None
    first = handlers[0]
    if own_answers:
        return None if paths[first] else _own_answer_rewrites(suite, steps, paths, first)

    def next_in_block(i: int) -> _Step | None:
        return steps[i + 1] if i + 1 < len(steps) and paths[i + 1] == paths[i] else None

    answers = {tuple(re.sub(r"^action\s*=\s*", "", arg).casefold() if n == 0 else arg for n, arg in enumerate(steps[i].args))
               for i in handlers}
    between = [step for i, step in enumerate(steps[first:handlers[-1]], first) if i not in handlers]
    if (len(answers) == 1 and not paths[first] and all(not paths[i] or next_in_block(i) for i in handlers)
            and all(step.keyword in _LOCATOR_KEYWORDS or _SAME_PAGE.fullmatch(step.keyword) for step in between)):
        return dict.fromkeys((steps[i].line_no for i in handlers[1:]), None)

    clicks = [next_in_block(i) for i in handlers]
    if not all(click and click.keyword in _DIALOG_CLICKS and not click.assigns and not click.continued for click in clicks):
        return None
    promised = {id(step) for step in clicks} | {id(steps[i]) for i in handlers}
    if not all(id(step) in promised or _READS_OR_TYPES.fullmatch(step.keyword) for step in steps[first:]):
        return None
    rewrites: dict[int, str | None] = {}
    for i, click in zip(handlers, clicks):
        step, line = steps[i], suite.lines[click.line_no]
        rewrites[step.line_no] = (
            step.parts[1] + "    ".join([f"{_DIALOG_PROMISE}=", "Promise To", "Wait For Alert", *step.args]) + step.eol)
        rewrites[click.line_no] = f"{line.removesuffix(chr(13))}{step.eol}\n{click.parts[1]}Wait For    {_DIALOG_PROMISE}{click.eol}"
    return rewrites


def _answers_of(test: _Test, lines: list[str], *keywords: str) -> list[_Step]:
    """The steps whose result is what one of the `keywords` gives: that keyword itself, and the `Wait For` of its promise."""
    promises = {name for step in test.steps for name in step.assigns if step.keyword.removeprefix("promise to ") in keywords
                or (step.keyword == "promise to" and step.args and _canon_keyword(step.args[0]) in keywords)}

    def gives_it(step: _Step) -> bool:
        waited = _SCALAR_CELL_RE.fullmatch(step.args[0]) if step.keyword == "wait for" and len(step.args) == 1 else None
        return step.keyword in keywords or (waited is not None and _canon_variable(waited[1]) in promises)

    return [step for step in test.steps if gives_it(step) and step.prefix in _BROWSER_PREFIXES and len(step.assigns) < 2
            and not step.continued and not _is_continued_below(lines, step.line_no)]


def _with_check_below(suite: _Suite, step: _Step, call: list[str], fresh: str, check: Callable[[str], list[str]]) -> str:
    """The step's line with `call` as its cells, its result in the name it has or in `fresh`, and `check` of that name below."""
    eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
    if step.assigns:
        variable = step.parts[2].strip().rstrip("= ")
    else:
        variable, call = fresh, [f"{fresh}=", *call]
    return f"{_replace_call(step, call).removesuffix(chr(13))}{eol}\n{step.parts[1]}{'    '.join(check(variable))}{step.eol}"


# The keywords of _NAME_OF_THE_KEYWORD_RUN that let a check in them fail the test.
_LETS_IT_FAIL = frozenset({"run keyword", "run keyword and continue on failure", "run keyword if", "run keyword unless", "if"})


def _is_compared(test: _Test, variables: dict[str, str | None], text: str, answer: str | None = None, check: str = "") -> bool:
    """Does a `Should ...` of the test compare this text, its own or a variable's? What stands in the message of a check is
    none, and a line that sets a variable compares nothing. `answer`: only a check that reads this variable too. `check`: only
    this keyword, one that asks whether both are equal, or any that wants another name."""
    wanted = text.casefold()
    fits = re.compile(rf"should (?:not |be equal|{check.lower().removeprefix('should ')})" if check else "should ")
    names = {name for name, value in variables.items() if wanted in (value or "").casefold()}
    for step, values in zip(test.steps, _follow(test, variables)):
        keyword, at = step.keyword, 0
        if keyword in _LETS_IT_FAIL:
            keyword, at = _keyword_run(step), _NAME_OF_THE_KEYWORD_RUN[keyword] + 1
        if step.assigns or not fits.match(keyword):
            continue
        end = at + (1 if keyword.endswith(("true", "empty")) else 2)
        cells = [(raw, value or raw) for raw, value in zip(step.args[at:end], values[at:end]) if not raw.startswith("msg=")]
        if (any(wanted in value.casefold() or any(_mentions_variable(raw, name) for name in names) for raw, value in cells)
                and (answer is None or any(_mentions_variable(raw, answer) for raw, _ in cells))):
            return True
    return False


def check_dialog_message(robot_code: str, messages) -> str:
    """The words the plan checks in a dialog's message are compared as whole words, in any letter case:

        ${p}=    Promise To    Wait For Alert    action=accept    text=edit
        Click    ${edit}
        Wait For    ${p}
    becomes
        ${p}=    Promise To    Wait For Alert    action=accept
        Click    ${edit}
        ${nlrf_message}=    Wait For    ${p}
        Should Match Regexp    ${nlrf_message}    <edit as a whole word>    msg=...

    `text=` wants the whole message: "edit" fails where the page says "clicked: edit". `Handle Future Dialogs` drops the
    message: that line, a `Click` right below it and nothing but reads after that become the same four lines.
    `messages`: element_identification.dialog_messages. Left alone: several messages, a test with no answer or several of
    them, one that compares the message already, templated tests, user keywords, files with a TRY or an own keyword of
    these names. The plan check then says what is missing. Idempotent.
    """
    messages = set(messages or ())
    suite = _parse_suite(robot_code) if len(messages) == 1 and "language:" not in robot_code.casefold() else None
    if suite is None or len(suite.tests) != 1 or _is_templated(suite.tests[0]):
        return robot_code
    test, message, rewrites = suite.tests[0], messages.pop(), {}
    if _is_compared(test, suite.variables, message):
        return robot_code

    def compared(variable: str) -> list[str]:
        return [_SHOULD_MATCH_REGEXP, variable, _whole_word_pattern(message), _not_shown_message(variable, message), "values=False"]

    steps = test.steps
    waits, answers = [step for step in steps if _waits_for_alert(step)], _answers_of(test, suite.lines, "wait for alert")
    handlers = [i for i, step in enumerate(steps) if step.keyword == _HANDLE_DIALOGS]
    if len(waits) == len(answers) == 1 and not waits[0].continued and not _is_continued_below(suite.lines, waits[0].line_no):
        wait, answer = waits[0], answers[0]
        call = [wait.parts[wait.keyword_idx].strip(), *(arg for arg in wait.args if not arg.casefold().startswith("text="))]
        if wait is not answer:
            rewrites[wait.line_no] = _replace_call(wait, call)
            call = [answer.parts[answer.keyword_idx].strip(), *answer.args]
        rewrites[answer.line_no] = _with_check_below(suite, answer, call, "${nlrf_message}", compared)
    elif not waits and len(handlers) == 1 and handlers[0] + 1 < len(steps):
        handler, click, *after = steps[handlers[0]:]
        paths = _block_paths(steps)
        if (paths is not None and not paths[handlers[0]] and not paths[handlers[0] + 1]
                and click.keyword in _DIALOG_CLICKS and not click.assigns and not handler.assigns
                and not any(step.continued or step.prefix not in _BROWSER_PREFIXES or _is_continued_below(suite.lines, step.line_no)
                            for step in (handler, click))
                and all(_READS_OR_TYPES.fullmatch(step.keyword) or step.keyword == "close browser" for step in after)):
            eol = "\r" if suite.lines[click.line_no - 1].endswith("\r") else ""
            rewrites[handler.line_no] = _replace_call(handler, [f"{_DIALOG_PROMISE}=", "Promise To", "Wait For Alert", *handler.args])
            rewrites[click.line_no] = f"{eol}\n".join((
                suite.lines[click.line_no].removesuffix("\r"), f"{click.parts[1]}${{nlrf_message}}=    Wait For    {_DIALOG_PROMISE}",
                click.parts[1] + "    ".join(compared("${nlrf_message}")))) + click.eol
    return _apply_rewrites(robot_code, suite, rewrites, (*_DIALOG_GUARD, _SHOULD_MATCH_REGEXP), "Dialog message", "line(s)",
                           "a check of the message's words (signal: dialog-message)")


def rewrite_dialog_lines(robot_code: str) -> str:
    """Leave a test at most one `Handle Future Dialogs` line on a page.

    A line that repeats the first answer is dropped: the first one still holds. With different answers (or one line in a
    loop) each line and the `Click` right below it become

        ${nlrf_dialog}=    Promise To    Wait For Alert    <the line's own arguments>
        Click    ${button}
        Wait For    ${nlrf_dialog}

    which answers one dialog and then lets go. It fails when the click opens none, as the request expects one.
    One line, and a click with a `Wait For Alert` of its own below it: the line would answer first. That click gets the
    same three lines, with its own answer, and the `Handle Future Dialogs` line goes below them, for the later clicks.
    Left alone, with one INFO line (`signal: dialog-lines-left`): anything between the lines that may open another page,
    and for different answers a line without its click right below it or a second click with no line of its own (the
    earlier answer would have held for it). Also templated tests, user keywords, and files that catch errors, define one of
    `_DIALOG_GUARD` or that the reader refuses. Idempotent.
    """
    if "handlefuturedialogs" not in _squash(robot_code or "") or "language:" in robot_code.casefold():
        return robot_code
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    found = [_dialog_rewrites(suite, test) for test in suite.tests]
    if None in found:
        logger.info("Dialog lines: left a test with several of them unchanged: its next dialog may end the run "
                    "(signal: dialog-lines-left)")
    rewrites = {n: text for each in found if each for n, text in each.items()}
    # A dropped line is marked, then taken out with its line end.
    done = _apply_rewrites(
        robot_code, suite, {n: "\0" if text is None else text for n, text in rewrites.items()}, _DIALOG_GUARD,
        "Dialog lines", "line(s)", "one answer for each dialog (signal: dialog-lines)")
    return "\n".join(line for line in done.split("\n") if line != "\0")


# ---------------------------------------------------------------------------
# Change waits: a READ whose text browser-service saw change because of an
# earlier action. insert_change_waits puts two never-failing lines around it,
# remove_change_waits is its exact inverse (learning is shown the test without
# them). Both run on the shared suite reader above.
# ---------------------------------------------------------------------------

# The Browser keywords browser-service performs on an element, as _canon_keyword spells them.
_CHANGE_WAIT_ACTIONS = frozenset({
    "click", "fill text", "type text", "select options by", "check checkbox", "uncheck checkbox",
    "press keys", "fill secret", "type secret",
})
# The only action line an element may have first when it has several (then only `Press Keys … Enter` follows).
_TYPING_ACTIONS = frozenset({"fill text", "type text", "fill secret", "type secret"})
# Steps that are neither browser-service actions nor reads and still cannot change what a wait waits for
# (`Wait For Elements State` only waits for an element's state; it never changes the page, nor does going to another tab).
_PROVEN_OUTSIDE = frozenset({"log", "close browser", "evaluate", "wait for elements state", "switch page"})
# The actions browser-service itself performs while it discovers the page. `Press Keys` is NOT among them: a key is at
# most told to the browser AI in words (`then`), so one after the first action line is judged by its own rule.
_PROVEN_ACTIONS = _CHANGE_WAIT_ACTIONS - {"press keys"}
_GET_TEXT_KEYWORDS = frozenset({"get text"})
_IGNORE_ERROR = "Run Keyword And Ignore Error"
_WAIT_KEYWORD = "Wait Until Keyword Succeeds"
_WAIT_TIMEOUT = "30s"
_WAIT_INTERVAL = "250ms"
# The cells of the wait line that come before the read cell.
_WAIT_HEAD_CELLS = [_IGNORE_ERROR, _WAIT_KEYWORD, _WAIT_TIMEOUT, _WAIT_INTERVAL, "Get Text"]
# A variable name that is safe to extend with `_before`: `${x.attr}`, `${x: str}` and the like are not.
_PLAIN_NAME_RE = re.compile(r"\w+")
# The before-read's target cell (`${x}=`) and the wait's last cell (`${x}[1]`).
_BEFORE_TARGET_RE = re.compile(r"\$\{([^{}]+)\}=")
_WAIT_VALUE_RE = re.compile(r"\$\{([^{}]+)\}\[1\]")


def _change_wait_key(value: str | None) -> str | None:
    """A locator in the form two spellings of one element compare equal in: stripped, a leading
    `css=` (any letter case) removed and the rest stripped again, then a plain-identifier `#x`
    (what `_ID_LOCATOR_RE` calls an id) becomes `id=x`. `#a.b` stays `#a.b`: it is id `a` with class
    `b`, never `id=a.b`. None for None or an empty locator."""
    if value is None:
        return None
    text = value.strip()
    if text[:4].lower() == "css=":
        text = text[4:].strip()
    match = _ID_LOCATOR_RE.fullmatch(text) or _ID_LOCATOR_RE.fullmatch(f"css={text}")
    return f"id={match.group(1)}" if match else (text or None)


def _change_wait_before_line(indent: str, name: str, cell: str) -> str:
    return f"{indent}${{{name}}}=    {_IGNORE_ERROR}    Get Text    {cell}"


def _change_wait_wait_line(indent: str, name: str, cell: str) -> str:
    return (
        f"{indent}{_IGNORE_ERROR}    {_WAIT_KEYWORD}    {_WAIT_TIMEOUT}    {_WAIT_INTERVAL}"
        f"    Get Text    {cell}    !=    ${{{name}}}[1]"
    )


def _change_wait_matches(steps: list[_Step], keys: list[str | None], names: frozenset[str],
                         wanted: str | None, start: int = 0) -> list[int]:
    """Indices (from `start`) of the Browser steps named in `names` whose first argument, as it
    stands when the step runs, is the element `wanted`. A step that resolves to None never matches.
    A `[Teardown]` or other setting never matches: its `keyword` is its bracketed name."""
    if wanted is None:
        return []
    return [
        i for i in range(start, len(steps))
        if steps[i].keyword in names
        and steps[i].prefix in _BROWSER_PREFIXES and keys[i] == wanted
    ]


def _change_wait_file_problem(suite: _Suite) -> str | None:
    """Why the whole file is left alone, or None when this insert can read it."""
    if any(
        (header := _section_header_name(line.rstrip("\r"))) is not None and header not in _NON_KEYWORD_SECTIONS
        for line in suite.lines
    ):
        return "it has a section that could define keywords"
    if len(suite.tests) != 1:
        return f"it holds {len(suite.tests)} tests, not one"
    if not suite.tests[0].followable:
        return (
            "its test cannot be followed line by line (a control structure, a template or a line "
            "this reader cannot read as a step)"
        )
    if _sets_a_robot_timeout(suite):
        return (
            "it sets a Robot timeout (Test Timeout, Task Timeout or [Timeout]), which Robot does not "
            "catch inside Run Keyword And Ignore Error or Wait Until Keyword Succeeds"
        )
    return None


def _sets_a_robot_timeout(suite: _Suite) -> bool:
    """True when a test holds a `[Timeout]` setting or the Settings section holds a `Test
    Timeout` / `Task Timeout` line (case, spaces and underscores ignored, the way Robot compares)."""
    if any(
        step.setting and re.sub(_SPACE_UNDERSCORE, "", step.keyword) == "[timeout]" for test in suite.tests for step in test.steps
    ):
        return True
    return any(
        re.sub(_SPACE_UNDERSCORE, "", _CELL_SPLIT_RE.split(suite.lines[line_no].strip())[0].lower())
        in ("testtimeout", "tasktimeout")
        for line_no in suite.settings_line_nos
    )


def _change_wait_suite(robot_code: str) -> _Suite | None:
    """The suite when this insert can read the file, else None after one WARNING naming why."""
    suite = _parse_suite(robot_code)
    if suite is None:
        logger.warning("Change-wait inserter: left the file unchanged — it could not be read as one suite")
        return None
    problem = _change_wait_file_problem(suite)
    if problem:
        logger.warning(f"Change-wait inserter: left the file unchanged — {problem}")
        return None
    return suite


class _SeveralActionLines(Exception):
    """One wait's action element is acted on by several lines this insert cannot place a pair around."""


def _is_type_then_enter(steps: list[_Step], actions: list[int]) -> bool:
    """True when the action lines are exactly one typing line (`Fill Text`, `Type Text`, `Fill Secret`,
    `Type Secret`) first, then only `Press Keys <locator> Enter` lines whose keys are the one cell `Enter`.
    A line continued on a `...` line is never one of those (`Enter` then `...    Tab` presses Tab too).
    A single action line of any kind is not a repeat and is always fine."""
    if len(actions) == 1:
        return True
    if steps[actions[0]].keyword not in _TYPING_ACTIONS or steps[actions[0]].continued:
        return False
    return all(
        steps[i].keyword == "press keys" and steps[i].args[1:] == ["Enter"] and not steps[i].continued
        for i in actions[1:]
    )


def _is_proven_after_first_action(steps: list[_Step], index: int,
                                  forms: list[tuple[tuple[str, str] | None, tuple[str, str] | None]],
                                  keys: list[str | None]) -> bool:
    """True when the step at `index` is a kind that cannot change what a wait waits for (R17): one of
    the actions browser-service performs (`Press Keys` excepted), `Get Text` (R17c: no other `Get …`,
    browser-service compares text and cannot see an attribute or a count come back), `should …`,
    `Log`, `Close Browser`, BuiltIn `Evaluate` (not `Evaluate JavaScript`), `Wait For Elements State`
    (it only waits, it cannot change the page; not wrapped in another keyword), one of the framework's own
    pair lines, a setting such as `[Teardown]` (never a step of the body), `Keyboard Key    press
    Enter` written directly after a typing line, or (R17b) `Press Keys    X    Enter` — exactly one key
    cell `Enter`, not continued — whose most recent action is a typing line on the SAME element or
    another such Enter (`_is_enter_after_typing`; browser-service folds that Enter into the typing
    element; any other `Press Keys` is mapped to a click, so the key is never pressed while it is
    discovering the page). `keys` is each step's element key."""
    step = steps[index]
    if step.setting or forms[index][0] is not None or forms[index][1] is not None or _is_value_wait_step(step):
        return True
    keyword = step.keyword
    if keyword in _PROVEN_ACTIONS or keyword in _GET_TEXT_KEYWORDS or keyword.startswith("should ") \
            or keyword in _PROVEN_OUTSIDE:
        return True
    if keyword == "keyboard key":
        return (
            step.args == ["press", "Enter"] and not step.continued
            and index > 0 and steps[index - 1].keyword in _TYPING_ACTIONS
        )
    if keyword == "press keys":
        return _is_enter_after_typing(steps, index, forms, keys)
    return False


def _is_value_wait_step(step: _Step) -> bool:
    return step.keyword_idx is not None and is_value_wait((step.parts[step.keyword_idx].strip(), *step.args))


def _is_skipped_between(step: _Step, form: tuple[tuple[str, str] | None, tuple[str, str] | None]) -> bool:
    """A step that is not an action for the Enter rule: `Get Text`, a `Should …` check, `Log`, BuiltIn
    `Evaluate`, or one of the framework's own pair lines (another `Get …` is not skipped: it refuses the file)."""
    return (
        form[0] is not None or form[1] is not None or _is_value_wait_step(step)
        or step.keyword in _GET_TEXT_KEYWORDS or step.keyword.startswith("should ")
        or step.keyword in ("log", "evaluate")
    )


def _is_enter_after_typing(steps: list[_Step], index: int,
                           forms: list[tuple[tuple[str, str] | None, tuple[str, str] | None]],
                           keys: list[str | None]) -> bool:
    """R17b: `Press Keys    X    Enter` (exactly one key cell, not continued) whose most recent ACTION step
    before it — reads, checks, `Log`, `Evaluate` and the framework's pair lines are skipped — is a typing
    line on the SAME element, or another such `Press Keys … Enter` on that element."""
    step = steps[index]
    if step.keyword != "press keys" or step.args[1:] != ["Enter"] or step.continued or keys[index] is None:
        return False
    previous = index - 1
    while previous >= 0 and _is_skipped_between(steps[previous], forms[previous]):
        previous -= 1
    if previous < 0 or keys[previous] != keys[index]:
        return False
    if steps[previous].keyword in _TYPING_ACTIONS:
        return True
    return _is_enter_after_typing(steps, previous, forms, keys)


def _change_wait_targets(steps: list[_Step], keys: list[str | None], read_key: str | None,
                         action_key: str | None, number: int) -> tuple[_Step, _Step] | None:
    """The first action line and the read of one wait, or None after one WARNING when the test has no
    such pair, or when the read's variable is assigned between the two (the before-read, placed above the
    first action line, would read another element than the wait). Raises `_SeveralActionLines` when the
    element sits on several action lines other than one typing line followed by `Press Keys … Enter`."""
    actions = _change_wait_matches(steps, keys, _CHANGE_WAIT_ACTIONS, action_key)
    if not actions:
        logger.warning(f"Change-wait inserter: skipped wait {number} — no action line on its element in the test")
        return None
    if not _is_type_then_enter(steps, actions):
        raise _SeveralActionLines(number)
    reads = _change_wait_matches(steps, keys, _GET_TEXT_KEYWORDS, read_key, actions[-1] + 1)
    if not reads:
        logger.warning(
            f"Change-wait inserter: skipped wait {number} — no Get Text of its element after the last action line"
        )
        return None
    scalar = _SCALAR_CELL_RE.fullmatch(steps[reads[0]].args[0])
    if scalar and any(
        _canon_variable(scalar.group(1)) in step.assigns for step in steps[actions[0]:reads[0]]
    ):
        logger.warning(
            f"Change-wait inserter: skipped wait {number} — its read variable is assigned between the first "
            "action line and the read"
        )
        return None
    return steps[actions[0]], steps[reads[0]]


def _change_wait_name(read_cell: str, number: int) -> str:
    """`<var>_before` for a read cell that is exactly one plain `${var}`, else `read_before_<number>`."""
    scalar = _SCALAR_CELL_RE.fullmatch(read_cell)
    if scalar and _PLAIN_NAME_RE.fullmatch(scalar.group(1)):
        return f"{scalar.group(1)}_before"
    return f"read_before_{number}"


def _change_wait_decision(forms: list[tuple[tuple[str, str] | None, tuple[str, str] | None]], cell: str,
                          name: str, assigned: set[str], number: int) -> str:
    """What to do with one wait: `present` (the framework's own two lines for this read cell are
    there, whatever the variable is called), `half` (only one of them is: the whole file stays, one
    WARNING), `taken` (the name this wait would assign is already assigned: skip, one WARNING) or
    `insert`. `forms` holds, per step, the remover's recognition of its line (before-read, wait)."""
    befores = [(i, f[0][0]) for i, f in enumerate(forms) if f[0] is not None and f[0][1] == cell]
    waits = [(i, f[1][0]) for i, f in enumerate(forms) if f[1] is not None and f[1][1] == cell]
    if any(variable == wait_variable and j > i for i, variable in befores for j, wait_variable in waits):
        return "present"
    if befores or waits:
        logger.warning(
            f"Change-wait inserter: left the file unchanged — wait {number} has only one of its two lines"
        )
        return "half"
    if _canon_variable(name) in assigned:
        logger.warning(
            f"Change-wait inserter: skipped wait {number} — the variable name it would assign is already "
            "assigned in the test or defined in the Variables section"
        )
        return "taken"
    return "insert"


def _plan_change_waits(suite: _Suite, waits: list) -> tuple[dict[int, list[str]], list[str]] | None:
    """(line number -> the lines to put directly above it, one INFO text per pair), or None when the whole
    file must stay as it is. Nothing is logged at INFO here: the caller does it once the text is final."""
    test = suite.tests[0]
    steps = test.steps
    keys = [_change_wait_key(args[0]) if args else None for args in _follow(test, suite.variables)]
    # A name the *** Variables *** section defines is taken as well: the before-read would overwrite it.
    assigned = {name for step in steps for name in step.assigns} | set(suite.variables)
    forms = [
        (_change_wait_before_key(cells), _change_wait_wait_key(cells))
        for cells in ((_change_wait_cells(suite.lines[step.line_no]) or []) for step in steps)
    ]
    seen: set[tuple[str | None, str | None]] = set()
    inserts: dict[int, list[str]] = {}
    notes: list[str] = []
    first_lines: list[int] = []  # the line each placed wait's before-read goes above
    for number, wait in enumerate(waits, start=1):
        element = (_change_wait_key(wait["read_locator"]), _change_wait_key(wait["action_locator"]))
        if element in seen:
            continue  # the same read after the same action: one wait
        seen.add(element)
        try:
            targets = _change_wait_targets(steps, keys, element[0], element[1], number)
        except _SeveralActionLines:
            logger.warning(
                f"Change-wait inserter: left the file unchanged — the element of wait {number} is acted on by "
                "several lines other than one Fill/Type line followed by Press Keys Enter (signal: change-wait-refused)"
            )
            return None
        if targets is None:
            continue
        first_action, read = targets
        cell = read.args[0]
        name = _change_wait_name(cell, number)
        decision = _change_wait_decision(forms, cell, name, assigned, number)
        if decision == "half":
            return None
        if decision != "insert":
            continue
        assigned.add(_canon_variable(name))
        first_lines.append(first_action.line_no)
        inserts.setdefault(first_action.line_no, []).append(_change_wait_before_line(first_action.parts[1], name, cell))
        inserts.setdefault(read.line_no, []).append(_change_wait_wait_line(read.parts[1], name, cell))
        notes.append(
            f"Change-wait inserter: wait {number} — read above line {first_action.line_no + 1}, wait above "
            f"line {read.line_no + 1} (signal: change-wait-inserted)"
        )
    if first_lines:
        boundary = min(first_lines)
        for index, step in enumerate(steps):
            if step.line_no >= boundary and not _is_proven_after_first_action(steps, index, forms, keys):
                logger.warning(
                    "Change-wait inserter: left the file unchanged — a step after the first action is one "
                    f"browser-service does not perform ({step.parts[step.keyword_idx].strip()}) "
                    "(signal: change-wait-refused)"
                )
                return None
    return inserts, notes


def _insert_change_waits(robot_code: str, change_waits) -> str:
    waits = list(change_waits) if change_waits else []
    if not robot_code or not waits:
        return robot_code
    suite = _change_wait_suite(robot_code)
    planned = _plan_change_waits(suite, waits) if suite is not None else None
    if planned is None or not planned[0]:
        return robot_code
    inserts, notes = planned
    out = []
    for line_no, line in enumerate(suite.lines):
        if line_no in inserts:
            # An inserted line ends the way the line above it ends (the last line of a CRLF file has no "\r").
            eol = "\r" if suite.lines[line_no - 1].endswith("\r") else ""
            out.extend(text + eol for text in inserts[line_no])
        out.append(line)
    for note in notes:
        logger.info(note)
    return "\n".join(out)


def insert_change_waits(robot_code: str, change_waits) -> str:
    """Put a before-read and a change-wait around each read browser-service marked as changed.

    `change_waits` is an iterable of `{"read_locator": ..., "action_locator": ...}` (browser-service
    locators). For each one, in a test of one body this reader can follow, the two lines are:

        ${<name>_before}=    Run Keyword And Ignore Error    Get Text    <read cell>
        Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    <read cell>    !=    ${<name>_before}[1]

    The first goes directly above the FIRST step that acts on the action's element (Click, Fill Text,
    Type Text, Select Options By, Check/Uncheck Checkbox, Press Keys, Fill/Type Secret), the second
    directly above the first Get Text of the read's element after the LAST of those. An element may sit
    on several action lines ONLY as exactly one `Fill Text` / `Type Text` / `Fill Secret` / `Type Secret`
    line first, followed only by `Press Keys <locator> Enter` lines whose keys are the one cell `Enter`
    (browser-service folds `Fill Text` and `Press Keys` into one element); any other repeat (Click and
    Click, Check and Uncheck, Select and Select, Fill and Fill, a Press Keys first, `Enter    Tab`) is a
    test that can undo itself, where a wait that stops at the first change can stop on an in-between
    value and fail a test that passes today. An element is its
    locator as it stands when the step runs (`_follow`): a leading `css=` (any case) is ignored,
    and `id=x`, `css=#x` and a bare `#x` are one element (`#a.b` is not `id=a.b`). Two waits for
    one element (same read, same action) are one wait. `<read cell>` is the read step's own first
    argument as written; `<name>` is the variable when that cell is exactly one plain `${var}`,
    otherwise `read` and the wait's 1-based position (`${read_before_2}`). Neither line can fail a
    test — the keyword that cannot run is ignored and the wait gives up after 30s — EXCEPT under a
    Robot timeout, which Robot does not catch inside either keyword: such a file is refused.

    The file is left byte-identical, with one WARNING, when the reader refuses it, it has a section
    that could define keywords, it holds other than one test, its test cannot be followed (a control
    structure such as FOR or GROUP, a template, a line the reader cannot read as a step), it sets a
    Robot timeout (`[Timeout]` in the test, `Test Timeout` / `Task Timeout` in Settings), the
    framework's own before-read or wait for a read is there without the other, or the action element of
    ANY wait is acted on by several lines other than one Fill/Type line followed by Press Keys Enter
    (the whole file, never the other waits alone), or, at or after the first action line of ANY wait it
    would place, the test holds a step browser-service does not perform. Allowed there: the actions
    above except `Press Keys`, `Get Text` (R17c: any other `Get …` — Get Attribute, Get Classes, Get
    Property, Get Selected Options, Get Element Count, Get Url, … — refuses the file: browser-service
    compares text, so it cannot see those values come back), `Should …`, `Log`, `Close Browser`, BuiltIn `Evaluate` (not
    `Evaluate JavaScript`), `Wait For Elements State` (a visibility wait cannot change the page; it only waits),
    the framework's own pair lines, a setting such as `[Teardown]`,
    `Keyboard Key    press    Enter` written directly after a Fill/Type Text or Fill/Type Secret line, and
    `Press Keys    X    Enter` (exactly the one key cell `Enter`, not continued on a `...` line) whose
    most recent ACTION step before it is a Fill/Type Text or Fill/Type Secret line on the SAME element X
    (two variables holding one locator are one element) or another such `Press Keys    X    Enter`;
    `Get Text` reads, `Should …`, `Log`, BuiltIn `Evaluate` and the framework's pair lines between are skipped.
    Any other `Press Keys` at or after that line (another key, Enter after a Click, Enter on another
    element, several keys) refuses the file: browser-service itself presses no key of the plan, and
    whether the browser AI was told this one (`then`) and pressed it is not known here. A
    `Press Keys` before the first action line is not checked. Anything else (`Keyboard Key    press
    Escape`, `Go Back`, `Reload`, `Hover`, `Evaluate JavaScript`, a `Sleep`, …) can change the page where the wait would stop on an in-between value, so the whole file
    stays. Both whole-file refusals log `(signal: change-wait-refused)`. A `...`-continued line counts as
    its full argument list (`Press Keys    ${q}    Enter` then `...    Tab` is `Enter    Tab`). A wait is skipped
    with one WARNING when it has no action line or no read after it, when its read variable is
    assigned between the first action line and the read, or when the variable name it would assign is
    already assigned in the test or defined in `*** Variables ***`; the others are still placed. A pair already there (its two own line forms for
    that read cell, whatever the variable is called) is left as it is, with no log. The INFO line
    `signal: change-wait-inserted` is logged once per pair, only for a file returned changed.
    Pure, idempotent, never raises; `remove_change_waits` undoes it exactly.
    """
    try:
        return _insert_change_waits(robot_code, change_waits)
    except Exception:
        logger.warning("Change-wait inserter: left the file unchanged — it raised", exc_info=True)
        return robot_code


def _count_checks(suite: _Suite, locator: str | None) -> list[tuple[_Step, set[int]]]:
    """Each check of how many elements `locator` finds, in order, with the whole numbers it compares: a counting
    keyword's own assertion, or a `Should …` on a variable that a counting keyword filled. Loops and branches are read
    line by line too: only a comment and a sentence depend on it. With no locator: every `Should …`."""
    checks = []
    for test in suite.tests:
        counted: set[str] = set()
        for step, known in zip(test.steps, _follow(test, suite.variables)):
            args = [value if value is not None else cell for value, cell in zip(known, step.args)]
            on_it = any(_mentions_variable(cell, name) for cell in step.args for name in counted)
            if not on_it:
                counted.difference_update(step.assigns)  # filled again with something else
            if step.keyword in _COUNTERS:
                if not on_it and (not args or not locator or _change_wait_key(args[0]) != _change_wait_key(locator)):
                    continue
                counted.update(step.assigns)
                compared = args[1:3]
            elif (on_it or not locator) and "should" in step.keyword.split():
                compared = args[:1] if step.keyword == "should be true" else args[:2]  # never its message
            else:
                continue
            if numbers := _whole_numbers("  ".join(cell for cell in compared if not cell.startswith("msg="))):
                checks.append((step, numbers))
    return checks


def _note_page_counts(robot_code: str, counts: list[dict]) -> str:
    suite = _parse_suite(robot_code) if counts else None
    if suite is None:
        return robot_code
    notes: dict[int, str] = {}

    def check_of(count: dict) -> tuple[_Step, int] | None:
        # A count that cannot be followed (Evaluate, a list filled in a loop): the only check of that number in the test.
        for locator in (count["locator"], None):
            checks = [check for check in _count_checks(suite, locator) if check[0].line_no not in notes]
            for number in (count["shows"], count["said"]):
                steps = [step for step, numbers in checks if number in numbers]
                if steps and (locator or len(steps) == 1):
                    return steps[0], number
        return None

    for count in counts:
        found = check_of(count)
        if found is None:
            continue
        step, count["checks"] = found
        if count["sure"] and count["checks"] == count["shows"]:
            notes[step.line_no] = step.parts[1] + PAGE_COUNT_NOTE.format(**count) + step.eol
    lines = [text for line_no, line in enumerate(suite.lines) for text in (notes.get(line_no), line) if text is not None]
    if notes:
        logger.info(f"Page-count note: {len(notes)} check(s) hold the page's number (signal: page-count-noted)")
    return "\n".join(lines)


def note_page_counts(robot_code: str, page_counts) -> tuple[str, list[dict]]:
    """Write PAGE_COUNT_NOTE above the check of every number that is the page's, and read what the finished test checks.

    `page_counts` are element_identification._page_counts' entries. Each comes back with `checks`: the number the test's
    check of that element's count holds, or None when there is no such check or `_parse_suite` refuses the file. A
    comment is written only for a `sure` number the test really checks. For the finished test: a repair would lose the
    comment. Never raises: a fault costs the comment, never the test.
    """
    counts = [{**count, "checks": None} for count in page_counts or ()]
    try:
        return _note_page_counts(robot_code, counts), counts
    except Exception:
        logger.warning("Page-count note: left the test unchanged — it raised", exc_info=True)
        return robot_code, [{**count, "checks": None} for count in counts]


def missing_option_locators(robot_code: str, option_cells: list[str] | None) -> list[str]:
    """The recorded dropdown option locators (already Robot-escaped) that no content cell of the code holds
    verbatim: a comment (from a cell starting with an unescaped `#` to the line's end) does not count. Still counted
    (a stated limit; the check only warns): a `[Documentation]` row, a `*** Comments ***` section, text before
    the first section."""
    # "\n" joins: a content cell never holds one (the lines are split), nor a recorded cell (robot_cell writes `\n`).
    text = "\n".join(parts[i] for parts in map(_CELL_SPLIT_RE.split, robot_code.splitlines())
                     for i in _content_cells(parts))
    return [cell for cell in option_cells or () if cell and cell not in text]


def warn_missing_option_locators(robot_code: str, option_cells: list[str] | None) -> None:
    """One WARNING per recorded option locator the assembler lost. Never changes the code, never raises."""
    try:
        for cell in missing_option_locators(robot_code, option_cells):
            logger.warning("recorded dropdown option locator missing from the assembled test: %s", cell)
    except Exception:
        logger.warning("Option-locator check: skipped — it raised", exc_info=True)


def _change_wait_cells(raw: str) -> list[str] | None:
    """The stripped content cells of an indented line, or None for any other line or a line with a comment."""
    parts = _CELL_SPLIT_RE.split(raw[:-1] if raw.endswith("\r") else raw)
    if parts[0] or len(parts) < 2:
        return None
    content = _content_cells(parts)
    if len(content) != sum(1 for part in parts if part and not _CELL_SPLIT_RE.fullmatch(part)):
        return None
    return [parts[i].strip() for i in content]


def _change_wait_before_key(cells: list[str]) -> tuple[str, str] | None:
    """(V, X) when the cells are exactly `${V}=  Run Keyword And Ignore Error  Get Text  X`."""
    if len(cells) == 4 and cells[1:3] == [_IGNORE_ERROR, "Get Text"]:
        target = _BEFORE_TARGET_RE.fullmatch(cells[0])
        if target:
            return target.group(1), cells[3]
    return None


def _change_wait_wait_key(cells: list[str]) -> tuple[str, str] | None:
    """(V, X) when the cells are exactly the wait line over `Get Text  X  !=  ${V}[1]`."""
    if len(cells) == 8 and cells[:5] == _WAIT_HEAD_CELLS and cells[6] == "!=":
        value = _WAIT_VALUE_RE.fullmatch(cells[7])
        if value:
            return value.group(1), cells[5]
    return None


def _remove_change_waits(robot_code: str) -> str:
    if not robot_code:
        return robot_code
    lines = robot_code.split("\n")
    open_befores: dict[tuple[str, str], list[int]] = {}
    drop: set[int] = set()
    for line_no, raw in enumerate(lines):
        cells = _change_wait_cells(raw) or []
        before = _change_wait_before_key(cells)
        if before is not None:
            open_befores.setdefault(before, []).append(line_no)
            continue
        wait = _change_wait_wait_key(cells)
        pending = open_befores.get(wait) if wait is not None else None
        if pending:
            drop.update((pending.pop(), line_no))
    if not drop:
        return robot_code
    return "\n".join(line for line_no, line in enumerate(lines) if line_no not in drop)


def remove_change_waits(robot_code: str) -> str:
    """Drop exactly the pairs `insert_change_waits` writes; every other byte stays.

    A pair is an indented `${V}=    Run Keyword And Ignore Error    Get Text    X` and a LATER
    indented `Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text
    X    !=    ${V}[1]` with the same V and the same cell X, compared cell by cell. Both lines go
    with their own line ends. Half a pair, an edited timeout or interval, another X, a wait above its
    before-read, a line with a comment and the assembler's own `Run Keyword And Ignore Error    Click`
    all stay. Returns the input object when there is no pair. Pure, idempotent, never raises.
    """
    try:
        return _remove_change_waits(robot_code)
    except Exception:
        logger.warning("Change-wait remover: left the file unchanged — it raised", exc_info=True)
        return robot_code


def _remove_row_click_guard(robot_code: str) -> str:
    if not robot_code:
        return robot_code
    robot_code = robot_code.replace(_request_wait_script(robot_code), "")
    lines = robot_code.split("\n")
    drop = set()
    for line_no, raw in enumerate(lines):
        parts = _CELL_SPLIT_RE.split(raw[:-1] if raw.endswith("\r") else raw)
        cells = tuple(parts[i].strip() for i in _content_cells(parts))
        if not parts[0] and is_tried_tick(cells):
            lines[line_no] = raw = raw.replace(raw.lstrip()[:raw.lstrip().index(cells[3])], "", 1)
        if not parts[0] and (cells in ROW_CLICK_LINES or is_value_wait(cells)) and not _is_continued_below(lines, line_no):
            drop.add(line_no)
    if not drop:
        return "\n".join(lines)
    kept = [line for line_no, line in enumerate(lines) if line_no not in drop]
    if len(lines) - 1 in drop and not lines[-1].endswith("\r") and kept[-1].endswith("\r"):
        kept[-1] = kept[-1][:-1]  # the rewrite gave the END above a last-line check its "\r": take it back
    return "\n".join(kept)


def remove_row_click_guard(robot_code: str) -> str:
    """Drop exactly the three lines `rewrite_row_click_loops` writes and the lines of `add_value_waits`
    (`pass_quality.is_value_wait`), and give a tick that is tried again back as the plain tick; every other byte stays.

    A line is dropped when it is indented and its cells (up to a comment cell, as the pass checker reads them) equal
    `pass_quality.ROW_CLICK_FLAG_OFF`, `ROW_CLICK_FLAG_ON` or `ROW_CLICK_CHECK`, and no `...` line continues it. A
    line that differs in any cell (another variable, value, message or prefix) stays. Learning and the dryrun repair
    LLM get the test without them, as with the change-wait pair (#128): learning must not score the framework's
    lines, and the chain puts them back on a repaired test. Returns the input object when there is no such line.
    Pure, idempotent, never raises.
    """
    try:
        return _remove_row_click_guard(robot_code)
    except Exception:
        logger.warning("Row click guard remover: left the file unchanged — it raised", exc_info=True)
        return robot_code


# The lines `element_identification._tab_steps` plans.
_TAB_SWITCH_RE = re.compile(r"^[ \t]+\$\{tab_\d+\} ?=?(?: {2,}|\t)Switch Page(?: {2,}|\t)(?:NEW|\$\{tab_\d+\})[ \t]*\r?(?:\n|\Z)", re.MULTILINE)


def remove_tab_switches(robot_code: str) -> str:
    """The test without the framework's own `Switch Page` lines: learning must not take them for steps of the request."""
    return _TAB_SWITCH_RE.sub("", robot_code)


# ---------------------------------------------------------------------------
# Org secrets (#131): the query names `{{NAME}}`, the LLMs only ever see that
# placeholder, and the generated `Fill Text … {{NAME}}` becomes
# `Fill Secret … %NLRF_SECRET_NAME` (the runner injects that env variable).
# restore_secret_placeholders is the inverse, for the dryrun repair LLM.
# ---------------------------------------------------------------------------

_SECRET_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]{0,63})\s*\}\}")
_SECRET_ENV_ARG_RE = re.compile(r"%NLRF_SECRET_([A-Z][A-Z0-9_]{0,63})")
# Shared guard of the mask and the leftover rule (they must agree, or the round trip loses a reference): not after
# `$ @ &` or `%`, nor `{`, where Robot's `${{expr}}` / `${{{x}}}` is inline Python.
_SECRET_SIGIL_GUARD = r"(?<![$@&%{])"
# `%{NLRF_SECRET_NAME}`, what bs's swap hands the LLM
_SECRET_BRACED_RE = re.compile(_SECRET_SIGIL_GUARD + r"%\{" + _SECRET_ENV_ARG_RE.pattern[1:] + r"\}")
_SECRET_ENV_MARK = "%NLRF_SECRET_"
_SECRET_FROM_TEXT = {"fill text": "Fill Secret", "type text": "Type Secret"}
_TEXT_FROM_SECRET = {"fill secret": "Fill Text", "type secret": "Type Text"}


def _secret_step_edits(robot_code: str, keywords: dict[str, str], resolved: bool,
                       value_of: Callable[[str], str | None]) -> str:
    """Rewrite each typing step whose second argument `value_of` accepts (returns the new cell for).

    `resolved`: a followable test resolves a whole-cell `${var}` first; a test the reader cannot follow
    (a control structure) uses the RAW argument, so only a literal placeholder is seen there; a test with a
    `[Template]` is skipped (its rows are data, not calls)."""
    suite = _parse_suite(robot_code)
    if suite is None:
        return robot_code
    lines = list(suite.lines)
    changed = False
    for test in suite.tests:
        if resolved and not test.followable:
            if any(s.setting and re.sub(_SPACE_UNDERSCORE, "", s.keyword) == "[template]" for s in test.steps):
                continue
            all_args = [s.args for s in test.steps]
        else:
            all_args = _follow(test, suite.variables) if resolved else [s.args for s in test.steps]
        for step, args in zip(test.steps, all_args):
            if step.keyword not in keywords or step.prefix not in _BROWSER_PREFIXES or len(args) < 2 or args[1] is None:
                continue
            cell = value_of(args[1])
            if cell is not None:
                lines[step.line_no] = _rebuild(step, keywords[step.keyword], replace_second_arg=cell)
                changed = True
    return "\n".join(lines) if changed else robot_code


def _secret_env_cell(value: str) -> str | None:
    match = _SECRET_PLACEHOLDER_RE.fullmatch(value)
    return f"{_SECRET_ENV_MARK}{match.group(1).upper()}" if match else None


def _secret_placeholder_cell(value: str) -> str | None:
    match = _SECRET_ENV_ARG_RE.fullmatch(value)
    return "{{" + match.group(1) + "}}" if match else None


# #166: when the LLM did not keep `{{NAME}}`, the field the plan typed it into decides.
_SECRET_TYPING = {**_SECRET_FROM_TEXT, "fill secret": "Fill Secret", "type secret": "Type Secret"}
# Every other `{{NAME}}`, under the same guard as the mask above.
_SECRET_LEFTOVER_RE = re.compile(_SECRET_SIGIL_GUARD + _SECRET_PLACEHOLDER_RE.pattern)


def rewrite_secret_fills(robot_code: str) -> str:
    """`Fill Text    LOC    {{NAME}}` -> `Fill Secret    LOC    %NLRF_SECRET_NAME` (`Type Text` -> `Type Secret`),
    then every other `{{NAME}}` -> `%{NLRF_SECRET_NAME}`.

    A typing step's second argument must be, after resolving a whole-cell `${var}` that a *** Variables *** row
    or a `Set Variable` fixed, exactly one placeholder (any letter case, spaces allowed inside the braces) or
    exactly one braced reference `%{NLRF_SECRET_NAME}` (Browser refuses that form in Fill Secret, and Fill Text
    would log the value); the name goes upper-case. A step already typed `Fill Secret` / `Type Secret` is read
    the same way. The library prefix (`Browser.`) is kept. Left alone by the typing pass: a placeholder inside longer text, a `${var}`
    argument in a test the shared reader cannot follow (a control structure: only a literal placeholder is
    rewritten there), a `[Template]` test, and the whole file when the reader refuses it.

    The leftover pass then reads the text as it stands: a placeholder in a check line, a URL, a *** Variables ***
    row, a [Documentation] or inside longer text becomes `%{NLRF_SECRET_NAME}`, which Robot resolves from the
    environment. `${{x}}`, `@{{x}}`, `&{{x}}` and `%{{x}}` are not placeholders. Idempotent.
    """
    if not robot_code or ("{{" not in robot_code and "%{NLRF_SECRET_" not in robot_code):
        return robot_code
    # A braced reference reads as a placeholder for the typing pass (the shared reader resolves a cell or a Variables row
    # holding one only in that form); the leftover pass below puts every one it did not type back.
    masked = _SECRET_BRACED_RE.sub(lambda m: "{{" + m.group(1) + "}}", robot_code)
    out = _secret_step_edits(masked, _SECRET_TYPING, True, _secret_env_cell)
    if out != masked:
        logger.info("Secret fill normalizer: typed placeholder(s) became Fill/Type Secret (signal: secret-fill-rewritten)")
    swapped = _SECRET_LEFTOVER_RE.sub(lambda m: "%{NLRF_SECRET_" + m.group(1).upper() + "}", out)
    if "{{" in robot_code and swapped != out:  # shortcut: also logs when only masked references went back, upgrade if anything counts this signal
        logger.info("Secret fill normalizer: remaining placeholder(s) became NLRF_SECRET_NAME references "
                    "(signal: secret-reference-rewritten)")
    return swapped


def _field_key(locator: str) -> str:
    """A locator in the spelling the pipeline writes, where `id=x`, `css=#x` and `#x` compare equal and a
    leading `css=` is dropped."""
    code = strip_redundant_css_prefix(normalize_robot_code("*** Variables ***\n${x_locator}    " + locator.strip()))
    canon = _canon_locator(code.split("\n")[1].split("    ", 1)[1])
    return canon[4:] if canon.startswith("css=") else canon


def _definition_lines(suite: _Suite, var: str) -> list[int] | None:
    """The lines defining `${var}`: one-value *** Variables *** rows and `${var}=    Set Variable    x` test
    steps. None when any definition has another shape (a `...` line, more values, a list, another keyword)."""
    found: list[int] = []
    section = None
    for line_no, raw in enumerate(suite.lines):
        line = raw[:-1] if raw.endswith("\r") else raw
        header = _section_header_name(line)
        if header is not None:
            section = header
            continue
        if section not in _VARIABLE_SECTIONS:
            continue
        parts = _CELL_SPLIT_RE.split(line)
        cells = _content_cells(parts)
        match = cells and _VARIABLE_ENTRY_RE.fullmatch(parts[cells[0]].strip())
        if match and _canon_variable(match.group(2).split(":", 1)[0]) == var:
            following = next((n.strip() for n in suite.lines[line_no + 1:]
                              if n.strip() and not n.strip().startswith("#")), "")
            if match.group(1) != "$" or len(cells) != 2 or following.startswith("..."):
                return None
            found.append(line_no)
    for test in suite.tests:
        for step in test.steps:
            if var in step.assigns:
                if (step.keyword != "set variable" or step.prefix not in _BUILTIN_PREFIXES
                        or len(step.assigns) != 1 or len(step.args) != 1 or step.continued):
                    return None
                found.append(step.line_no)
    return found


def link_secret_fields(robot_code: str, fields) -> str:
    """The field the plan typed a secret into decides how the test types it (#166).

    `fields`: `(locator, NAME or None)` per plan typing step on a field browser-service found, in plan order
    (`element_identification.secret_fields`; None = the step typed a literal). For each field holding a NAME,
    the test's typing steps on it (`Fill Text` / `Type Text` / `Fill Secret` / `Type Secret`; locators resolved
    by the shared reader, only literal ones in a test it cannot follow) pair with the plan's by order, and only
    when the counts are equal; each secret step becomes `Fill Secret    LOC    %NLRF_SECRET_NAME` (`Type …` ->
    `Type Secret`), whatever the LLM typed. Locators compare in the pipeline's spelling (`id=x` = `css=#x` =
    `#x`, a leading `css=` dropped). The variable a rewritten step typed from: one single-line definition (a
    *** Variables *** row or a `Set Variable` step) that nothing else reads is deleted; one another line reads
    gets `{{NAME}}` as its value (rewrite_secret_fills then types that reader as the secret); several,
    multi-line or other definitions stay. No stored value is read. Left alone: no field with a NAME, a count
    that differs, a typing step inside a user keyword, a file the reader refuses. Idempotent; the input object
    comes back when nothing changes.
    """
    wanted: dict[str, list[str | None]] = {}
    for locator, name in fields or ():
        wanted.setdefault(_field_key(locator), []).append(name)
    wanted = {key: names for key, names in wanted.items() if any(names)}
    suite = _parse_suite(robot_code) if wanted else None
    if suite is None:
        return robot_code
    typed: dict[str, list[_Step]] = {}
    for test in suite.tests:
        all_args = _follow(test, suite.variables) if test.followable else [s.args for s in test.steps]
        for step, args in zip(test.steps, all_args):
            if step.keyword in _SECRET_TYPING and step.prefix in _BROWSER_PREFIXES and len(args) >= 2 and args[0]:
                key = _field_key(args[0])
                if key in wanted:
                    typed.setdefault(key, []).append(step)
    lines = list(suite.lines)
    linked = 0
    typed_from: dict[str, str] = {}
    for key, names in wanted.items():
        steps = typed.get(key, [])
        if len(steps) != len(names):
            continue  # the test types this field a different number of times than the plan: left as today
        for step, name in zip(steps, names):
            if name is None:
                continue
            env = _SECRET_ENV_MARK + name
            if not (step.keyword in _TEXT_FROM_SECRET and step.args[1] == env):
                lines[step.line_no] = _rebuild(step, _SECRET_TYPING[step.keyword], replace_second_arg=env)
                linked += 1
            ref = _SCALAR_CELL_RE.fullmatch(step.args[1]) or (
                step.keyword in _TEXT_FROM_SECRET and _EXPRESSION_VAR_RE.fullmatch(step.args[1]))
            if ref:
                typed_from[_canon_variable(ref.group(1))] = name
    removed: set[int] = set()
    for var, name in typed_from.items():
        defs = _definition_lines(suite, var)
        if not defs or len(defs) != 1:
            continue  # none, several, or a shape this reader cannot rewrite: left as written
        if not any(_mentions_variable(line, var) for i, line in enumerate(lines) if i != defs[0]):
            removed.add(defs[0])  # nothing reads it any more: the LLM's own value goes
            continue
        parts = _CELL_SPLIT_RE.split(lines[defs[0]])
        value_idx = _content_cells(parts)[-1]
        parts[value_idx] = parts[value_idx].replace(parts[value_idx].strip(), "{{" + name + "}}", 1)
        lines[defs[0]] = "".join(parts)
    out = "\n".join(line for i, line in enumerate(lines) if i not in removed)
    if out == robot_code:
        return robot_code
    logger.info(f"Secret field link: {linked} typing step(s) became Fill/Type Secret, {len(removed)} variable "
                "definition(s) removed (signal: secret-field-linked)")
    return out


_TEXT_TYPING = {**_TEXT_FROM_SECRET, "fill text": "Fill Text", "type text": "Type Text"}


def type_planned_texts(robot_code: str, typed, unset_names: Callable[[str], list[str]]) -> str:
    """`Fill Secret    LOC    $name` with a `$name` / `${name}` its own test never sets -> `Fill Text    LOC    <the plan's text>`.

    Browser stops at such a line ("Direct assignment of values ... as 'secret' is not allowed"), and types a `$name` in a
    `Fill Text` as it stands; `robot --dryrun` sees neither. The same for `Type Secret` / `Type Text`.
    `typed`: `(locator, the text as a Robot cell or None)` per typing step of the plan (element_identification.typed_texts);
    fields are found as in link_secret_fields. `unset_names`: plan_check.unset_names, handed in because that module reads
    this one. #229 covers the plan's side of it only (`_type_plan_secrets_as_text`).
    Left alone: a field the plan does not type into, or types a stored secret or two different texts into; a longer cell;
    templated tests, user keywords, files with a TRY or an own typing keyword. Idempotent.
    """
    texts: dict[str, set[str | None]] = {}
    for locator, cell in typed or ():
        texts.setdefault(_field_key(locator), set()).add(cell)
    wanted = {key: cells.pop() for key, cells in texts.items() if len(cells) == 1 and None not in cells}
    suite = _parse_suite(robot_code) if wanted else None
    if suite is None:
        return robot_code
    found: list[tuple[_Test, _Step, str, str]] = []
    probe = list(suite.lines)
    for test in suite.tests:
        if _is_templated(test):
            continue
        all_args = _follow(test, suite.variables) if test.followable else [step.args for step in test.steps]
        for step, args in zip(test.steps, all_args):
            if step.keyword not in _TEXT_TYPING or step.prefix not in _BROWSER_PREFIXES or len(args) < 2 or not args[0]:
                continue
            name = _SCALAR_CELL_RE.fullmatch(step.args[1]) or _EXPRESSION_VAR_RE.fullmatch(step.args[1])
            if name and _field_key(args[0]) in wanted:
                found.append((test, step, name.group(1), wanted[_field_key(args[0])]))
                # a bare `$name` is a variable here, not a text
                probe[step.line_no] = _rebuild(step, _TEXT_TYPING[step.keyword], replace_second_arg=f"${{{name.group(1)}}}")
    def base(name: str) -> str:  # `user.name` and `user['pw']` are one variable
        return _canon_variable(re.split(r"[.\[]", name, maxsplit=1)[0])

    unset = {base(shown.strip("$@&{}")) for shown in unset_names("\n".join(probe))} if found else set()
    # a name another test sets is no value here: only this test's own names count
    rewrites = {step.line_no: _rebuild(step, _TEXT_TYPING[step.keyword], replace_second_arg=cell)
                for test, step, name, cell in found
                if base(name) in unset and base(name) not in {base(own) for other in test.steps for own in other.assigns}}
    return _apply_rewrites(
        robot_code, suite, rewrites, tuple(_TEXT_TYPING.values()), "Planned text", "typing line(s) of a name nothing sets",
        "Fill/Type Text with the plan's text (signal: planned-text)")


_DOWNLOAD_PROMISE = "${nlrf_download}"
_UNFOUND = "PLACEHOLDER_FOR"  # LOCATOR_RULES: the address the writer gives an element that was not found


def click_to_download(robot_code: str, locators) -> str:
    """`${file}=    Download    ${button}` with the address of an element ->

        ${nlrf_download}=    Promise To Wait For Download
        Click    ${button}
        ${file}=    Wait For    ${nlrf_download}

    `Download` takes a web address: it fetched the address "id=server-download", saved 69 bytes of an error page and the
    test passed, the button never pressed. Both forms give the same DownloadInfo, so later lines read `${file.saveAs}` and
    `${file.suggestedFilename}` as before, and both take saveAs, wait_for_finished and download_timeout after it.
    `locators`: the plan's. Only a cell that is one of them, or a placeholder for one, is an element; an address, also one the
    test read into a variable, is left alone. So are one-line IFs, `Run Keyword …`, a continued line, templated tests, user
    keywords, files with a TRY or an own keyword of these names, and in a test with an IF or a loop a variable that is set there
    or more than once: that line may not have run. Idempotent.
    shortcut: a test that clicks the button and then says `Download` of it now presses it twice: two requests, the second file
    is read. Upgrade when that shows on a real page."""
    suite = _parse_suite(robot_code) if robot_code and "download" in robot_code.casefold() else None
    if suite is None:
        return robot_code
    elements = {_field_key(locator) for locator in locators}
    rewrites = {}
    for test in suite.tests:
        unsure = () if test.followable else _set_in_the_body(test.steps) - _set_for_sure(test.steps)
        for step, resolved in () if _is_templated(test) else zip(test.steps, _follow(test, suite.variables)):
            address = resolved[0] if resolved and not any(_mentions_variable(step.args[0], name) for name in unsure) else None
            if (step.keyword != "download" or step.prefix not in _BROWSER_PREFIXES or not address or step.continued
                    or _is_continued_below(suite.lines, step.line_no) or not (_UNFOUND in address or _field_key(address) in elements)):
                continue
            eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
            rewrites[step.line_no] = eol.join((
                step.parts[1] + "    ".join([f"{_DOWNLOAD_PROMISE}=", "Promise To Wait For Download", *step.args[1:]]),
                "\n" + step.parts[1] + f"Click    {step.args[0]}",
                "\n" + _replace_call(step, ["Wait For", _DOWNLOAD_PROMISE])))
    return _apply_rewrites(robot_code, suite, rewrites, ("Download", "Promise To Wait For Download", "Click", "Wait For"),
                           "Download by an element", "line(s)", "a click whose download the test waits for (signal: click-to-download)")


def check_download_name(robot_code: str, names) -> str:
    """Put `Should Be Equal    ${file.suggestedFilename}    <name>    ignore_case=True` below the line that has the download's
    answer, when the request asks for the name of the file and no line of the test compares the two: a `Download` of an element
    with "webdrivermanager.png" as its value became a click, and any file passed. `Should Start With`, `Should End With` or
    `Should Contain` only where the request asks for that part of the name: "report.csv.exe" holds "report.csv" too.

    `names`: element_identification.download_names, each with its keyword. Left alone: several names, a test with no answer or
    several of them, templated tests, user keywords, files with a TRY or an own keyword of these names. Idempotent."""
    names = set(names or ())
    suite = _parse_suite(robot_code) if len(names) == 1 and "language:" not in robot_code.casefold() else None
    if suite is None or len(suite.tests) != 1 or _is_templated(suite.tests[0]):
        return robot_code
    test, (name, check) = suite.tests[0], names.pop()
    answers = _answers_of(test, suite.lines, "wait for download", "download")
    if len(answers) != 1:
        return robot_code
    answer = answers[0]
    if answer.assigns and _is_compared(test, suite.variables, name, answer.assigns[0], "" if check == "Should Contain" else check):
        return robot_code
    line = _with_check_below(suite, answer, [answer.parts[answer.keyword_idx].strip(), *answer.args], "${nlrf_file}",
                             lambda variable: [check, variable[:-1] + ".suggestedFilename}", name, "ignore_case=True"])
    return _apply_rewrites(robot_code, suite, {answer.line_no: line},
                           ("Download", "Promise To Wait For Download", "Wait For", check),
                           "Download name", "line(s)", "a check of the file's name (signal: download-name)")


def use_drag_target(robot_code: str, targets) -> str:
    """`Drag And Drop    ${item}    <placeholder>` -> the address browser-service found for the element to drop on.

    `targets`: `(address of the dragged element, address to drop on as a Robot cell)` per drag of the plan
    (element_identification.drag_targets). Only for a second cell that is a placeholder: any other is the writer's own.
    Left alone: an element dragged to two places, templated tests, user keywords, files with a TRY or an own
    `Drag And Drop`. Idempotent."""
    places: dict[str, set[str]] = {}
    for dragged, cell in targets or ():
        places.setdefault(_field_key(dragged), set()).add(cell)
    suite = _parse_suite(robot_code) if places and _UNFOUND in robot_code else None
    if suite is None:
        return robot_code
    rewrites = {}
    for test in suite.tests:
        for step, resolved in () if _is_templated(test) else zip(test.steps, _follow(test, suite.variables)):
            if (step.keyword == "drag and drop" and step.prefix in _BROWSER_PREFIXES and not step.continued and len(step.args) > 1
                    and resolved[0] and _UNFOUND in (resolved[1] or step.args[1])
                    and len(place := places.get(_field_key(resolved[0]), ())) == 1):
                rewrites[step.line_no] = _rebuild(step, "Drag And Drop", replace_second_arg=min(place))
    return _apply_rewrites(robot_code, suite, rewrites, ("Drag And Drop",), "Drag target", "line(s)",
                           "the address of the element to drop on (signal: drag-target)")


# ---------------------------------------------------------------------------
# `Drag And Drop` moves the mouse from one place of the window to another and scrolls nothing: a target below the window is
# never reached. Runs on the shared suite reader above; pass_quality.is_value_wait knows the lines.
# ---------------------------------------------------------------------------

def bring_drag_into_view(robot_code: str) -> str:
    """Put two lines above each `Drag And Drop    ${item}    ${target}`: the target comes into the window when its middle is
    not there, then the item when that took it out.

    Not `Scroll To Element`: it stops the test on a target that never stands still, and moves a page whose target can be
    dropped on as it is. When both do not fit in one window the item is brought back, and the drag ends outside as before.
    Left alone: a drag by coordinates or relative to its start, one through `Run Keyword …`, a placeholder, templated tests,
    user keywords, files with a TRY or an own keyword of these names. Idempotent."""
    suite = _parse_suite(robot_code) if "draganddrop" in _squash(robot_code or "") else None
    if suite is None:
        return robot_code
    rewrites = {}
    for test in suite.tests:
        for i, step in enumerate(() if _is_templated(test) else test.steps):
            if (step.keyword != "drag and drop" or step.prefix not in _BROWSER_PREFIXES or step.continued or len(step.args) < 2
                    or any(arg.startswith(("selector_from=", "selector_to=")) for arg in step.args)
                    or (i > 1 and _is_value_wait_step(test.steps[i - 1]) and test.steps[i - 1].args[1:] == [ITEM_IN_VIEW])
                    or any(_UNFOUND in (cell or raw) for cell, raw in zip(_follow(test, suite.variables)[i][:2], step.args))):
                continue
            line = suite.lines[step.line_no]
            eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
            rewrites[step.line_no] = "\n".join([
                *(f"{step.parts[1]}Evaluate JavaScript    {cell}    {script}{eol}"
                  for cell, script in ((step.args[1], TARGET_IN_VIEW), (step.args[0], ITEM_IN_VIEW))), line])
    return _apply_rewrites(robot_code, suite, rewrites, ("Drag And Drop", "Evaluate JavaScript"), "Drag in view", "line(s)",
                           "bring both ends of the drag into the window first (signal: drag-in-view)")


# ---------------------------------------------------------------------------
# What the plan names and the test asks for in another way: the number behind a name, the address behind a jump.
# Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

def _is_plain_line(suite: _Suite, step: _Step) -> bool:
    return not step.setting and not step.continued and not _is_continued_below(suite.lines, step.line_no)


def check_lost_numbers(robot_code: str, numbers) -> str:
    """`Should Contain    ${row}    Clark Evans` for "contains Clark Evans, 18" -> a second check of the same text below it, for 18.

    `numbers`: `(address, value, number)` of plan_check.numbers_to_check. Only when the test reads that element once, into a
    name it sets once, and compares it with the value once, none of them in a loop or a condition.
    Left alone: any other form of the check, templated tests, user keywords, files with a TRY. Idempotent: the number then
    stands in the test."""
    suite = _parse_suite(robot_code) if numbers else None
    if suite is None or len(suite.tests) != 1 or _is_templated(suite.tests[0]) or not (paths := _block_paths(suite.tests[0].steps)):
        return robot_code
    test, rewrites = suite.tests[0], {}
    resolved = _follow(test, suite.variables)
    for locator, value, number in numbers:
        reads = [i for i, step in enumerate(test.steps) if step.keyword == "get text" and resolved[i] and resolved[i][0]
                 and _field_key(resolved[i][0]) == _field_key(locator)]
        read = test.steps[reads[0]] if len(reads) == 1 else None
        if (read is None or paths[reads[0]] or read.prefix not in _BROWSER_PREFIXES or not read.scalar_assign or len(read.args) != 1
                or sum(read.assigns[0] in step.assigns for step in test.steps) != 1 or not _is_plain_line(suite, read)):
            continue
        checks = [i for i, step in enumerate(test.steps) if step.keyword == "should contain" and len(step.args) > 1
                  and _is_variable(step.args[0], read.assigns[0])
                  and " ".join((resolved[i][1] or "").split()).casefold() == " ".join(value.split()).casefold()]
        check = test.steps[checks[0]] if len(checks) == 1 and checks[0] > reads[0] and not paths[checks[0]] else None
        if check is None or check.assigns or check.prefix not in _BUILTIN_PREFIXES or not _is_plain_line(suite, check):
            continue
        eol = "\r" if suite.lines[check.line_no - 1].endswith("\r") else ""
        line = suite.lines[check.line_no].removesuffix("\r")
        rewrites[check.line_no] = f"{line}{eol}\n{check.parts[1]}Should Contain    {check.args[0]}    {number}{check.eol}"
    return _apply_rewrites(robot_code, suite, rewrites, ("Get Text", "Should Contain"), "Lost number", "check(s)",
                           "a check of the number behind the words too (signal: lost-number)")


_ENDS_WITH = ("$=", "should end with", "ends")
_JUMP_CHECKS = {"should contain": "Should Contain", "should end with": "Should End With", "should be equal": "Should End With",
                "should be equal as strings": "Should End With"}


def follow_jumps(robot_code: str, jumps) -> str:
    """`Should Contain    ${current_url}    https://x.test/3/library/functions.html#zip` -> `functions.html#zip`.

    The plan made that address itself from the page the test opened and the `#part` a link jumps to, and the site sends the
    page on to another folder. `jumps`: `(the whole address, its last piece)` of element_identification.jumps. "Is equal"
    becomes "ends with". Only for a `Get Url` that compares, or a name that one `Get Url` set.
    Left alone: every other check, templated tests, user keywords, files with a TRY. Idempotent."""
    wanted = dict(jumps or ())
    suite = _parse_suite(robot_code) if wanted else None
    if suite is None:
        return robot_code
    rewrites = {}
    for test in suite.tests:
        if _is_templated(test):
            continue
        set_by = Counter(name for step in test.steps for name in step.assigns)
        urls = {step.assigns[0] for step in test.steps if step.keyword == "get url" and step.prefix in _BROWSER_PREFIXES
                and step.scalar_assign and not step.args and set_by[step.assigns[0]] == 1}
        for step, args in zip(test.steps, _follow(test, suite.variables)):
            if len(args) < 2 or not _is_plain_line(suite, step):
                continue
            parts, (first, second) = list(step.parts), step.arg_idx[:2]
            if step.keyword == "get url" and step.prefix in _BROWSER_PREFIXES and (short := wanted.get(args[1])):
                operator = step.args[0].lower()
                if operator not in (*_ENDS_WITH, "contains", "*=", "==", "equal", "equals", "should be"):
                    continue
                parts[second] = short
                if operator not in (*_ENDS_WITH, "contains", "*="):
                    parts[first] = "$="
                rewrites[step.line_no] = "".join(parts) + step.eol
            elif (step.keyword in _JUMP_CHECKS and step.prefix in _BUILTIN_PREFIXES and not step.assigns
                    and all(arg.startswith(("msg=", "values=", "ignore_case=")) for arg in step.args[2:])):
                at = 1 if any(_is_variable(step.args[0], name) for name in urls) else 0
                if (short := wanted.get(args[at])) and any(_is_variable(step.args[1 - at], name) for name in urls):
                    if at == 0 and not step.keyword.startswith("should be equal"):
                        continue
                    parts[first], parts[second] = step.args[1 - at], short
                    rewrites[step.line_no] = _rebuild(replace(step, parts=parts), _JUMP_CHECKS[step.keyword])
    return _apply_rewrites(robot_code, suite, rewrites, ("Get Url", "Should Contain", "Should End With", "Should Be Equal"),
                           "Jump on the page", "address check(s)", "the last piece of the address (signal: jump-address)")


# ---------------------------------------------------------------------------
# A calculation with a number of the writer's own for a page that has none. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

_NO_NUMBER = "float('the page does not show this number')"


def _stops_without_a_number(expression: str, asked_for: Collection[float] = ()) -> str | None:
    """The expression `<A> if re.search(…) else <number>`, with the same search in `<A>`, with words in the number's place that
    no `float` reads; None for any other. 0 and 1 are no made-up numbers: an empty cart shows no number, and one piece is
    often not counted; nor are those of `asked_for`."""
    tree, text_of = _tree_of(expression)
    if not isinstance(tree, ast.IfExp) or not isinstance(tree.orelse, ast.Constant) or type(tree.orelse.value) not in (int, float):
        return None
    asked = ast.dump(tree.test)
    if (tree.orelse.value in (0, 1, *asked_for) or not isinstance(tree.test, ast.Call) or not ast.unparse(tree.test.func).startswith("re.")
            or not any(ast.dump(node) == asked for node in ast.walk(tree.body))):
        return None
    return expression.rstrip().removesuffix(text_of(tree.orelse)) + _NO_NUMBER


def drop_made_up_numbers(robot_code: str, asked_for: Collection[float] = ()) -> str:
    """`${mars}=    Evaluate    float(re.search(…, $text).group(1)) if re.search(…, $text) else 24.6` -> `else float('the page
    does not show this number')`, which stops the test there with these words.

    On a page without the numbers the test took the writer's own 24.6 and 24.0, `${mars} > ${earth}` held, and it passed.
    `asked_for`: the numbers the request gives for such a page (element_identification.numbers_of_the_request): they stay. Left
    alone: any other form of the calculation (_stops_without_a_number), one in a loop or a condition (the cheapest of many
    cards, 9999 for one without a price), templated tests, user keywords, files with a TRY.
    Idempotent."""
    suite = _parse_suite(robot_code) if " else " in (robot_code or "") else None
    if suite is None:
        return robot_code
    rewrites = {}
    for test in suite.tests:
        paths = None if _is_templated(test) else _block_paths(test.steps)
        for step, path in zip(test.steps, paths or ()):
            if (not path and step.keyword == "evaluate" and step.prefix in _BUILTIN_PREFIXES and step.args and _is_plain_line(suite, step)
                    and (stops := _stops_without_a_number(step.args[0], asked_for))):
                parts = list(step.parts)
                parts[step.arg_idx[0]] = stops
                rewrites[step.line_no] = "".join(parts) + step.eol
    return _apply_rewrites(robot_code, suite, rewrites, ("Evaluate",), "Made-up number", "calculation(s)",
                           "stop on a page without the number (signal: made-up-number)")


_READS_AN_ELEMENT = ("get text", "get attribute", "get property")
_STANDS_BETWEEN = ("sleep", "log", "take screenshot", "wait for load state")


def leave_number_boxes(robot_code: str, messages=()) -> str:
    """Put `Evaluate JavaScript    ${box}    <leave it when it is a number box>` below a `Fill Text    ${box}    20` when the
    next step reads another element: a page hears that the number changed when the box is left. A look for one of the `messages`
    (element_identification.messages_to_see) is the first half of such a read: look_for_messages wrote it, and a repaired test
    still has it, or the writer did.

    browser-service does not tell a number box from another input, so the line itself asks the page; in every other field it
    does nothing. Left alone: anything typed but a plain number, a next step that reads the box itself, clicks, types, presses
    a key or waits for another element (a list of suggestions closes when the box is left), a read in another block, templated
    tests, user keywords, files with a TRY or an own keyword of these names. Idempotent."""
    suite = _parse_suite(robot_code) if re.search(r"(?:fill|type)[ _]?text", robot_code or "", re.IGNORECASE) else None
    if suite is None:
        return robot_code
    rewrites = {}
    looked_for = {_change_wait_key(locator) for locator, _ in messages} - {None}
    for test in suite.tests:
        steps = test.steps
        resolved = _follow(test, suite.variables)
        for i, step in enumerate(() if _is_templated(test) else steps):
            if (step.keyword not in _TEXT_TYPING or step.prefix not in _BROWSER_PREFIXES or not _is_plain_line(suite, step)
                    or len(step.args) < 2 or not re.fullmatch(r"-?[0-9]+(?:[.,][0-9]+)?", resolved[i][1] or "")):
                continue
            then = next((j for j in range(i + 1, len(steps)) if steps[j].keyword not in _STANDS_BETWEEN
                         and not (_is_value_wait_step(steps[j]) and steps[j].args[-1] != LEAVE_NUMBER_BOX)), None)
            if (then is None or not resolved[then]
                    or None in (box := _change_wait_key(resolved[i][0]), read := _change_wait_key(resolved[then][0])) or box == read
                    or not (steps[then].keyword in _READS_AN_ELEMENT
                            or steps[then].keyword == "wait for elements state" and steps[then].args[1:2] in ([], ["visible"]) and read in looked_for)):
                continue
            eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
            line = suite.lines[step.line_no].removesuffix("\r")
            rewrites[step.line_no] = f"{line}{eol}\n{step.parts[1]}Evaluate JavaScript    {step.args[0]}    {LEAVE_NUMBER_BOX}{step.eol}"
    return _apply_rewrites(robot_code, suite, rewrites, ("Fill Text", "Type Text", "Evaluate JavaScript"), "Number box", "typing line(s)",
                           "leave a number box before another element is read (signal: number-box-left)")


# ---------------------------------------------------------------------------
# "Check that Call mum is gone", and the address says "the second entry": the
# next entry moves up and is still seen. Runs on the shared suite reader above.
# ---------------------------------------------------------------------------

_STATE_KEYWORD = "Wait For Elements State"
_ONLY_LOOKS = ("get ", "should ", "wait for ", "log", "sleep", "set ")


def follow_gone_entries(robot_code: str, entries) -> str:
    """`Wait For Elements State    <the second entry>    hidden` -> the entry with its words, wherever it stands in the list.

    `entries`: `(the address by place, the address by the entry's words)` per such step of the plan
    (element_identification.gone_entries). Above the click that takes the entry away goes a line that wants it visible:
    words that stand in no entry would be "gone" from the start, and the check could never fail.
    Left alone, both or none: another click, key or typing between that click and the check, a check in a loop or under a
    condition, `detached`, templated tests, user keywords, files with a TRY. Idempotent."""
    wanted = {_field_key(old): f"css={new}" if new[:1] in (".", "#") else new for old, new in entries or ()}
    suite = _parse_suite(robot_code) if wanted else None
    if suite is None:
        return robot_code
    rewrites: dict[int, str] = {}
    for test in suite.tests:
        paths = None if _is_templated(test) or not test.followable else _block_paths(test.steps)
        for i, args in enumerate(_follow(test, suite.variables) if paths else ()):
            step = test.steps[i]
            if (step.keyword != "wait for elements state" or step.prefix not in _BROWSER_PREFIXES or step.continued or paths[i]
                    or len(args) < 2 or not args[0] or (args[1] or "").lower() != "hidden" or not (new := wanted.get(_field_key(args[0])))
                    or _is_continued_below(suite.lines, step.line_no)):
                continue
            at = next((j for j in range(i - 1, -1, -1) if not _keyword_run(test.steps[j]).startswith(_ONLY_LOOKS)
                       and not _is_value_wait_step(test.steps[j])), None)
            click = test.steps[at] if at is not None else None
            if (click is None or click.keyword != "click" or click.prefix not in _BROWSER_PREFIXES or click.setting
                    or click.line_no in rewrites):
                continue
            parts = list(step.parts)
            parts[step.arg_idx[0]] = new
            rewrites[step.line_no] = "".join(parts) + step.eol
            line = suite.lines[click.line_no]
            eol = "\r" if line.endswith("\r") else ""
            rewrites[click.line_no] = f"{click.parts[1]}{_STATE_KEYWORD}    {new}    visible{eol}\n{line}"
    return _apply_rewrites(robot_code, suite, rewrites, (_STATE_KEYWORD, "Click"), "Gone entry", "line(s)",
                           "the entry with its words, wherever it stands (signal: gone-entry)")


# What the answer of a download has, by the name a writer may give it (Browser's DownloadInfo; `state` is always spelled so).
_DOWNLOAD_ANSWER = {"saveas": "saveAs", "suggestedfilename": "suggestedFilename"}
_ANSWER_CELL_RE = re.compile(r"\$\{(\w+)\.(\w+)\}")
_ANSWER_NAME_RE = re.compile(r"(?<!\\)\$(\w+)\.(\w+)\b(?!\()")


def read_download_answer(robot_code: str) -> str:
    """`${file.size}` of a download's answer -> `${{os.path.getsize($file.saveAs)}}`, the size of the saved file.

    The answer has no size: Robot stops with "AttributeError: size" and a right test is red. `${file.save_as}` and
    `${file.suggested_filename}` get the answer's own spelling. `$file.size` is read in expressions only.
    Only for a name that every line of the test sets from `Download` or from the `Wait For` of a `Promise To Wait For
    Download`. Any other invented name stays: Robot names it. Left alone: templated tests, user keywords, files with a TRY
    or an own keyword of these names. Idempotent."""
    suite = _parse_suite(robot_code) if robot_code and "download" in robot_code.casefold() else None
    if suite is None:
        return robot_code
    rewrites = {}
    for test in suite.tests:
        if _is_templated(test):
            continue
        promises = {name for step in test.steps if step.keyword == "promise to wait for download" for name in step.assigns}
        made, other = set(), set(suite.variables)
        for step in test.steps:
            waited = _SCALAR_CELL_RE.fullmatch(step.args[0]) if step.keyword == "wait for" and len(step.args) == 1 else None
            is_answer = step.prefix in _BROWSER_PREFIXES and (
                step.keyword == "download" or (waited is not None and _canon_variable(waited.group(1)) in promises))
            (made if is_answer else other).update(step.assigns)

        def own(match: re.Match[str], size: str, answers: set[str] = made - other) -> str:
            name, asked = match.groups()
            if _canon_variable(name) not in answers:
                return match.group()
            if _squash(asked) == "size":
                return size.replace("NAME", name)
            text, at = match.group(), match.start(2) - match.start()
            return text[:at] + _DOWNLOAD_ANSWER.get(_squash(asked), asked) + text[at + len(asked):]

        for step in test.steps:
            parts = list(step.parts)
            for at in step.arg_idx:
                parts[at] = _ANSWER_CELL_RE.sub(lambda m: own(m, "${{os.path.getsize($NAME.saveAs)}}"), parts[at])
            if step.arg_idx and _squash(step.keyword) in _EXPRESSION_KEYWORDS:
                at = step.arg_idx[0]
                parts[at] = _ANSWER_NAME_RE.sub(lambda m: own(m, "os.path.getsize($NAME.saveAs)"), parts[at])
            if parts != step.parts:
                rewrites[step.line_no] = "".join(parts) + step.eol
    return _apply_rewrites(robot_code, suite, rewrites, ("Download", "Promise To Wait For Download", "Wait For"),
                           "Download answer", "line(s)", "what the saved file has (signal: download-answer)")


# Keywords that wait for their element and fail without it. The four taken out answer for one that is not there.
_FAIL_WITHOUT_ELEMENT = {*_LOCATOR_KEYWORDS, "get selected options", "get checkbox state"} - {
    "get elements", "get element count", "get element states", "wait for elements state"}
_NEEDS_THE_ELEMENT = re.compile(
    r"(?:state=)?(?:attached|visible|enabled|disabled|editable|readonly|selected|deselected|focused|defocused|checked|unchecked|stable)",
    re.IGNORECASE)
_NEVER_FAIL = ("run keyword and ignore error", "run keyword and return status", "run keyword and warn on failure")
_CONDITIONS = ("if", "else if", "while", "run keyword if", "run keyword unless", "exit for loop if", "continue for loop if")
_CHECKING_KEYWORD_RE = re.compile(r"(?:.*[\s.])?(?:should(?:\s.*)?|fail)", re.IGNORECASE)


def _asserts_itself(step: _Step) -> bool:
    return step.keyword.startswith("get ") and any(arg.lower() in _OPERATORS for arg in step.args[:3])


def _keyword_run(step: _Step) -> str:
    """The keyword a step runs: its own, or the one behind `Run Keyword If    <condition>` and its kin."""
    at = _NAME_OF_THE_KEYWORD_RUN.get(step.keyword)
    return step.keyword if at is None or len(step.args) <= at else _canon_keyword(step.args[at])


def _reaches_a_check(steps: list[_Step], at: int) -> bool:
    """Is what the step at `at` answered compared further down, directly, through other variables or by a loop over it?"""
    paths = _block_paths(steps)

    def may_fail(i: int) -> bool:
        """Does a `Fail` stand on the condition's own line or inside its IF ... END, ELSE included?"""
        end = i + 1
        while end < len(steps) and (len(paths[end]) > len(paths[i])
                                    or (paths[end] == paths[i] and steps[end].keyword in ("else", "else if"))):
            end += 1
        return any(_canon_keyword(cell) == "fail" for step in steps[i:end] for cell in (step.keyword, *step.args))

    names = set(steps[at].assigns)
    for i, step in enumerate(steps[at + 1:], at + 1):
        if step.setting or not any(_mentions_variable(arg, name) for arg in step.args for name in names):
            if paths[at][:len(paths[i])] == paths[i]:
                names -= set(step.assigns)  # set anew from something else, and not in a branch that may not run
            continue
        # a check inside _NEVER_FAIL stops no test: what compares its answer does
        if (step.keyword not in _NEVER_FAIL and _CHECKING_KEYWORD_RE.fullmatch(_keyword_run(step))) or _asserts_itself(step) or (
                step.keyword in _CONDITIONS and may_fail(i)):
            return True
        names.update(step.assigns)
        if step.keyword == "append to list" or _is_marker(step, "FOR"):
            names.update(_canon_variable(name) for arg in step.args[:step.args.index("IN") if "IN" in step.args else 1]
                         for name in _VARIABLE_REF_RE.findall(arg))
    return False


def _passes_without_element(steps: list[_Step], at: int, only_waits: bool) -> bool:
    """Would a check with the step at `at`, on an element that is nowhere, pass or decide by itself? Yes, unless this knows
    better: the keyword waits for the element, the line cannot fail and nothing compares its answer, it stands under a
    condition of its own (a popup that may not come), or it only writes a line into the log."""
    step = steps[at]
    if step.keyword in _FAIL_WITHOUT_ELEMENT or step.keyword in _CONDITIONS or step.keyword in ("log", "log to console"):
        return False
    if step.keyword == "wait for elements state":
        return step.continued or not (only_waits or len(step.args) < 2 or _NEEDS_THE_ELEMENT.fullmatch(step.args[1]))
    if step.keyword in _NEVER_FAIL or (step.keyword.startswith("get ") and not _asserts_itself(step)):
        return step.continued or _reaches_a_check(steps, at)
    return True


def refuse_unfound_checks(robot_code: str, only_waits: bool = False) -> str:
    """A check that an element is hidden, gone or counted 0, on an element that was never found, gets one line above it:

        Should Not Contain    ${todo_item}    PLACEHOLDER_FOR    msg=…

    Its address matches nothing on any page, so `Wait For Elements State    ${todo_item}    hidden` passed whatever the
    page showed. The line stops the test there and says why; with a real address in its place the check works as written.
    `only_waits` (element_identification.waits_until_gone): the plan asks for no such check, it only waits until something is
    gone (a spinner nobody saw): those lines stay as they are, what comes after them is checked.
    `_passes_without_element` refuses by default. Left alone besides: user keywords, templated tests, files with a TRY or an
    own `Should Not Contain`, and that the reader refuses. Idempotent."""
    suite = _parse_suite(robot_code) if robot_code and _UNFOUND in robot_code else None
    if suite is None:
        return robot_code
    rewrites = {}
    for test in suite.tests:
        steps, paths = test.steps, _block_paths(test.steps)
        if paths is None or _is_templated(test):
            continue
        unfound = {name for name, value in suite.variables.items() if _UNFOUND in (value or "")}
        guarded: list[tuple[str, tuple[int, ...], int]] = []
        for i, step in enumerate(steps):
            cell = next((arg for arg in step.args if _UNFOUND in arg or any(_mentions_variable(arg, name) for name in unfound)), None)
            if cell is None or step.setting:
                if not paths[i] and not step.continued:
                    unfound.difference_update(step.assigns)  # set anew from something else, and not in a branch that may not run
                continue
            if step.keyword == "set variable":
                unfound.update(step.assigns)
            elif step.keyword == "should not contain" and step.args[1:2] == [_UNFOUND]:
                guarded.append((cell, paths[i], i))
            elif _passes_without_element(steps, i, only_waits) and not any(
                    cell == other and paths[i][:len(path)] == path
                    # a new value ends the line that was written for the old one
                    and not any(_mentions_variable(cell, name) for earlier in steps[at:i] for name in earlier.assigns)
                    for other, path, at in guarded):
                eol = "\r" if suite.lines[step.line_no - 1].endswith("\r") else ""
                line = "    ".join(["Should Not Contain", cell, _UNFOUND, UNFOUND_MESSAGE])
                rewrites[step.line_no] = f"{step.parts[1]}{line}{eol}\n{suite.lines[step.line_no]}"
                guarded.append((cell, paths[i], i))
    return _apply_rewrites(robot_code, suite, rewrites, ("Should Not Contain",), "Unfound element", "check(s)",
                           "stop the test: the element was never found (signal: unfound-check)")


# The row FILE_UPLOAD_HANDLING lets the writer declare for a file the request does not name; for a text file it writes
# test_data.txt by itself. A test pins it to the prompt.
_UPLOAD_ROW_RE = re.compile(r"(?:#[^\n]*TODO[^\n]*\n)?\$(\{\w+\}) {2,}\$\{CURDIR\}\$\{/\}(test_data\.\w+)[ \t]*(?=\r?\n)")


def make_upload_file(robot_code: str, example: tuple[str, str, str] | None) -> str:
    """`${UPLOAD_FILE}    ${CURDIR}${/}test_data.csv`, a file nobody made -> a small file the test holds itself:

        &{UPLOAD_FILE}    name=test_data.txt    mimeType=text/plain    buffer=Example text

    `Upload File By Selector` takes such a dictionary in place of a path (Browser's FileUploadBuffer): no file is written, so
    none of the user's can be overwritten, and no library is imported. `example`: element_identification.example_upload.
    The made-up name is changed wherever the test repeats it (a check that the page shows it).
    Left alone: a plan that names the file or wants one that is no text, a variable used for anything but an upload.
    Idempotent."""
    match = _UPLOAD_ROW_RE.search(robot_code or "") if example else None
    if match is None:
        return robot_code
    ending, mime, content = example
    rest = robot_code[:match.start()] + robot_code[match.end():]
    suite = _parse_suite(robot_code)
    uploads = [step for test in (suite.tests if suite else ()) for step in test.steps
               if step.keyword == "upload file by selector" and step.args[1:] == [f"${match[1]}"]]
    if not uploads or rest.count(match[1]) != len(uploads):
        return robot_code
    name = f"test_data.{ending}"
    eol = "\r\n" if "\r\n" in robot_code else "\n"
    row = (f"# A small example file that the test makes itself. For a file of your own: ${match[1]}    ${{CURDIR}}${{/}}your_file.{ending}{eol}"
           f"&{match[1]}    name={name}    mimeType={mime}    buffer={content}")
    logger.info("Upload file: the test makes its own example file (signal: upload-example)")
    return (robot_code[:match.start()] + row + robot_code[match.end():]).replace(match[2], name)


def typed_secret_names(robot_code: str) -> set[str]:
    """The NAMEs a test types with `Fill Secret` / `Type Secret` as `%NLRF_SECRET_NAME` (or a resolved `${var}`
    holding it): the only forms Browser types the secret from. Empty when the reader refuses the file."""
    names: set[str] = set()

    def note(value: str) -> None:
        match = _SECRET_ENV_ARG_RE.fullmatch(value)
        if match:
            names.add(match.group(1))

    if robot_code and _SECRET_ENV_MARK in robot_code:
        _secret_step_edits(robot_code, _TEXT_FROM_SECRET, True, note)
    return names


def restore_secret_placeholders(robot_code: str) -> str:
    """The inverse of `rewrite_secret_fills` for our prefix only: `Fill Secret    LOC    %NLRF_SECRET_NAME`
    -> `Fill Text    LOC    {{NAME}}` (`Type Secret` -> `Type Text`), so the repair LLM gets
    typed secrets as `{{NAME}}`. Any other `%{NLRF_SECRET_NAME}` reference reaches it as it is: it carries only the name.

    Touches only a `Fill Secret` / `Type Secret` line (with or without `Browser.`) whose second argument is
    exactly `%NLRF_SECRET_<UPPER-CASE NAME>`; a hand-written `Fill Secret … $x` or `%OTHER_ENV` stays. Returns the
    input object when there is nothing to restore or the reader refuses the file.
    """
    if not robot_code or _SECRET_ENV_MARK not in robot_code:
        return robot_code
    return _secret_step_edits(robot_code, _TEXT_FROM_SECRET, False, _secret_placeholder_cell)


def _keyword_position(parts: list[str], cells: list[int]) -> int:
    """How many assignment cells (`${x}=`) a line starts with: the next cell is its keyword, or a variable's value."""
    first = 0
    while first < len(cells) and _ASSIGN_PREFIX_RE.match(parts[cells[first]]):
        first += 1
    return first


def _takes_text(keyword: str, i: int, before: str) -> bool:
    """Whether argument `i` (after the cell `before`) of the call is a text it cannot do without."""
    return (i < 2 and keyword in _TWO_TEXT_KEYWORDS) or (
        i > 0 and keyword.startswith("get ") and before in _ASSERTION_OPERATORS)


def _can_be_a_value(keyword: str, cells: list[str], i: int) -> bool:
    """Whether the `#…` cell `i` of a call (`cells`: its arguments) can be one of its values, not its comment. True for any
    call but one that runs another keyword: there that keyword must be known to take a value at that place."""
    for n in range(i - 1, -1, -1):
        if cells[n] in ("ELSE", "ELSE IF"):
            return _can_be_a_value("run keyword" if cells[n] == "ELSE" else "run keyword if", cells[n + 1:], i - n - 1)
    ran = False
    while (at := _NAME_OF_THE_KEYWORD_RUN.get(keyword)) is not None:
        if i <= at:
            return False
        ran, keyword, cells, i = True, _canon_keyword(cells[at]), cells[at + 1:], i - at - 1
    return (not ran or i in _LOCATOR_KEYWORDS.get(keyword, ()) or _takes_text(keyword, i, cells[i - 1])
            or (i == 0 and _ONE_VALUE_KEYWORDS.fullmatch(keyword) is not None))


def _variable_uses(robot_code: str) -> tuple[set[str], set[str]]:
    """The variables read where a known keyword takes a locator, and the ones read as a text or in an expression.
    Any other place (a Log, a message, an unknown keyword) says nothing."""
    locators, texts = set(), set()
    for line in robot_code.split("\n"):
        parts = _CELL_SPLIT_RE.split(line)
        cells = _content_cells(parts)
        at = _keyword_position(parts, cells)
        keyword = _canon_keyword(parts[cells[at]]) if at < len(cells) else ""
        for i, cell in enumerate(cells[at + 1:]):
            names = {_canon_variable(name) for name in _VARIABLE_REF_RE.findall(parts[cell])}
            if i in _LOCATOR_KEYWORDS.get(keyword, ()):
                locators |= names
            elif _takes_text(keyword, i, parts[cells[at + i]]) or (i == 0 and _squash(keyword) in _EXPRESSION_KEYWORDS):
                texts |= names
            texts |= {_canon_variable(name) for name in _EXPRESSION_VAR_RE.findall(parts[cell])}
    return locators, texts


def _stored_value(cell: str, name: str, locators: set[str], texts: set[str]) -> str:
    """A variable's value: `css=#x` when the variable is plainly a locator, `\\#x` (right as a text and as a locator)
    when it may be a text; a value that starts with `.` changes only when it is used as a locator."""
    canon = _canon_variable(name)
    plain = _LOCATOR_NAME_RE.search(name) or (canon in locators and canon not in texts)
    if _BARE_CSS_RE.match(cell) and (plain or (cell.startswith(".") and canon in locators)):
        return f"css={cell}"
    return f"\\{cell}" if _HASH_VALUE_RE.match(cell) else cell


def normalize_robot_code(robot_code: str) -> str:
    """
    Prefix bare CSS selectors in Robot Framework code with `css=`, and escape a text that starts with `#`.

    Rewrites only:
      - Locator args of known keywords (per _LOCATOR_KEYWORDS): `#foo` / `.foo` get `css=`
      - Values of variable declarations (`${X}    #foo`, `${x}=    Set Variable    #foo`): see _stored_value
      - `#foo` in another call with an assignment (`${x}=    <unknown-kw>    #foo`): `\\#foo`, unless a value that
        does not start with `#` stands before it in a call of _ONE_VALUE_KEYWORDS, or it stands behind a keyword that
        another one runs and that takes no value there (_can_be_a_value): then it is a comment
      - `#foo` where a keyword cannot do without a text (the text of `Fill Text`, a `Should …` check's two
        texts, the text after a getter's assertion operator): `\\#foo`

    Leaves untouched:
      - Setting marker lines (`[Tags]`, `[Documentation]`, ...)
      - Assertion/log values (`Should Be Equal    ${v}    .NET`)
      - Full-line comments, trailing comments and `...` continuations
      - Custom/unknown keywords (conservative — no rewrite)

    Args:
        robot_code: The Robot Framework source as a string.

    Returns:
        The same string with bare CSS selectors prefixed. Returns the input
        unchanged if it contains no `#` or `.` characters at all (fast path).
    """
    if not robot_code or ("#" not in robot_code and "." not in robot_code):
        return robot_code

    locators, texts = _variable_uses(robot_code)
    prefixed = escaped = 0
    out_lines = []
    for line in robot_code.split("\n"):
        stripped = line.lstrip()

        # Full-line comment or continuation — preserve verbatim.
        if stripped.startswith("#") or stripped.startswith("..."):
            out_lines.append(line)
            continue

        parts = _CELL_SPLIT_RE.split(line)
        # Indices of content cells (non-empty, non-separator).
        cell_positions = [
            i for i, p in enumerate(parts)
            if p and not _CELL_SPLIT_RE.fullmatch(p)
        ]
        # Setting marker lines never contain locators.
        if not cell_positions or parts[cell_positions[0]].lower() in _SETTING_MARKERS:
            out_lines.append(line)
            continue

        # Walk past leading assignment cells to find the keyword cell.
        at = _keyword_position(parts, cell_positions)
        keyword = _canon_keyword(parts[cell_positions[at]]) if at < len(cell_positions) else ""
        args = cell_positions[at + 1:]
        new = {}

        # --- Case A: recognized keyword call ---
        if keyword in _LOCATOR_KEYWORDS:
            new = {args[i]: f"css={parts[args[i]]}" for i in _LOCATOR_KEYWORDS[keyword]
                   if i < len(args) and _BARE_CSS_RE.match(parts[args[i]])}

        # --- Case B: variable declaration (assignment prefix, no known keyword) ---
        # Common in *** Variables *** sections: `${SEARCH}    #searchBox`.
        # Also covers `${x}=    Set Variable    #foo`. A scalar has one value: a later `#…` cell is a comment.
        # So is a `#…` cell after another value of a call (`Set Variable    5    #five`), but not in a list.
        elif at > 0:
            name = _ASSIGNED_NAME_RE.match(parts[cell_positions[at - 1]]).group(1)
            row = not line[:1].isspace()
            values = cell_positions[at:] if row or keyword.startswith("#") else args
            if row and line.startswith("$"):
                values = values[:1]
            elif not line.lstrip().startswith(("@", "&")) and _ONE_VALUE_KEYWORDS.fullmatch(keyword):
                values = values[:next((n for n in range(1, len(values)) if parts[values[n]].startswith("#")
                                       and not parts[values[n - 1]].startswith("#")), None)]
            elif not (row or keyword.startswith("#") or keyword == "set variable"):  # a list takes every value of it
                cells = [parts[i] for i in args]
                end = next((n for n, cell in enumerate(cells) if cell.startswith("#") and not _can_be_a_value(keyword, cells, n)), None)
                values = values[:end]
            stored = row or keyword == "set variable" or keyword.startswith("#")
            new = {i: _stored_value(parts[i], name, locators, texts) if stored
                   else f"\\{parts[i]}" if _HASH_VALUE_RE.match(parts[i]) else parts[i] for i in values}

        # --- Case C: a text the keyword cannot do without: Robot would read `#…` as a comment ---
        # Any other call is left untouched: a custom keyword whose first arg is a
        # locator will miss rewriting here, but that's safer than corrupting
        # legitimate non-locator data.
        for i, arg in enumerate(args):
            cell = new.get(arg, parts[arg])
            if not cell.startswith("#"):
                continue
            if not _takes_text(keyword, i, parts[args[i - 1]]) or not _HASH_VALUE_RE.match(cell):
                break  # a comment, and so is the rest of the line
            new[arg] = f"\\{cell}"

        for i, cell in new.items():
            prefixed += cell.startswith("css=") and cell != parts[i]
            escaped += cell.startswith("\\#") and cell != parts[i]
            parts[i] = cell
        out_lines.append("".join(parts))

    if prefixed:
        logger.info(f"Locator normalizer: prefixed {prefixed} bare CSS selector(s) with `css=`")
    if escaped:
        logger.info(f"Locator normalizer: escaped {escaped} value(s) that start with `#` (signal: hash-value)")
    return "\n".join(out_lines)
