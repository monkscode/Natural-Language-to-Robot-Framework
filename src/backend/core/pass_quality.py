"""Static pass-quality check: does a generated Robot test do what its query asked?

A green run can be hollow: it passes whatever the page shows, or it never checks
what the user asked for. Over the 114 bench gate passes since E2 (2026-09-16),
8 were hollow: q08 cannot-fail select check 5, q05 answer-in-the-locator 2, q05
wrong column 1. The last one is not statically detectable (the right and the
wrong cell are both a positional `td`). 7 more were q10 count-only tests, which
are not hollow (owner, 2026-10-01: the count the query asks to verify is
asserted). This module flags the detectable shapes from two strings, the Robot
source and the user's query. It reads no database, no network and no file.

Shapes. Every shape in HOLLOW_SHAPES makes a pass hollow; FRAGILE_NUMERIC_ID is
reported and never hollow.
- READ_NOT_PERFORMED: the query asks to get / read / extract / retrieve / fetch
  a value, and the test runs no reader keyword. Counting keywords (Get Elements,
  Get Length, Get Element Count) are deliberately NOT readers. A request for a
  whole collection whose count is checked is not reported: a read clause holds
  all / every / each, the query's verify clause names an integer N (q10: "get
  the titles of all books ... verify there are 20 books") and the test asserts
  a count against N. A clause is what follows the read or verify word, up to a
  comma, a semicolon, a sentence end, a line break, "and", "then", a step number
  ("2)"), an arrow or "&". "Get the
  price of the first book and verify there is 1 item in the basket" asks for
  one value and is reported whatever is counted. A count is asserted by a
  counting keyword's own inline assertion (`Get Element Count  L  ==  20`), or
  an assertion that uses a variable a counting keyword filled (`Should Be True
  ${n} == 20`), with N as a whole number ("1920", "20.5" and "20s" hold no 20).
  A number word ("twenty"), another number, or no assertion on the count: still
  reported, unless the test carries the framework's own comment that the page showed
  another number (PAGE_COUNT_NOTE): then a count asserted against that one counts. Words inside a URL ("/get-started") and the words after click /
  press / tap / hover, up to the clause end or a "to get / to verify" purpose
  ("click the Get started button"), are not read as instructions.
- SELECT_CHECK_CANNOT_FAIL: `Select Options By  L  <attr>  V`, then `Get Text`
  on the same <select> checked with `Should Contain  <that text>  V` (or inline
  `contains V`). A whole <select>'s text lists every option, so the check passes
  whatever is selected. Each locator and value is read where it is used, so a
  locator re-pointed between the select and the read is followed; a file with a
  step that may re-point where the checker cannot follow reports none.
- READ_LOCATOR_IS_THE_ANSWER: a read query whose reader finds its element by a
  human-text literal (text=, has-text, aria-label, title, alt, role name) that
  the query does not contain, so the read returns the literal it searched for
  (q05: `text="John" >> nth=0`). A bare `name=` is NOT such a literal. Only the
  value read counts. Only the LAST element part of a `>>` / `>>>` chain is
  searched (earlier parts are ancestors or frames; a trailing `nth=N` refines
  the part before it): `css=table:has-text("Last Name") >> ... >> td >> nth=1`
  reads a `td`, not "Last Name". Get Text / Get Texts count any literal kind;
  Get Attribute / Get Property count only a title, aria-label or alt literal,
  and only when they read that same attribute (`Get Attribute  [title="A Light
  in the Attic"]  title` is flagged; `Get Attribute  text="X"  href` is not).
- VERIFY_WITHOUT_ASSERTION: the query expects something (`expectations`) or says verify / check / confirm / ensure /
  validate / assert / make sure, and the test asserts nothing. A `check` that
  ticks a box ("check checkbox 1": its clause names a checkbox, box or radio and
  holds no that / if / whether / is / are) or means "check out" is an action.
- EMPTY_TEST: the test only starts a browser, opens or navigates pages, logs
  and closes, while the query asks for more than opening a page (or there is
  no query at all). A URL's words are no request ("Open example.com/login" asks
  for nothing more); an action `check` and a click's verb are requests.
- FRAGILE_NUMERIC_ID (reported only): a read query's reader locates its element
  by a numeric id such as `id=880667900` (a repository id). It is right today
  and pinned to one record.

Pasted code (empty query): only the query-free rules run, SELECT_CHECK_CANNOT_FAIL
and EMPTY_TEST.

Referenced by: bench/gate_hollow.py (the bench gate's hollow registry),
api/history_endpoints.py (the History detail's suggestions, via pass_suggestions),
crew_ai/robot_code_normalizer.py (the text-check rewrite, via check_pass_quality and norm_locator; the row-click
rewrite, via the ROW_CLICK_* lines it writes; the value waits, via held_check and is_value_wait),
crew_ai/optimization/feedback_loop.py and services/workflow_service.py (the learning gate and
the hint-attribution gate, via hollow_shapes).
Depends on: bisect, re, dataclasses. Standard library only: importing this module must
never load config, a database driver or an LLM client.
"""

import re
from bisect import bisect_left
from dataclasses import dataclass

READ_NOT_PERFORMED = "READ_NOT_PERFORMED"
SELECT_CHECK_CANNOT_FAIL = "SELECT_CHECK_CANNOT_FAIL"
READ_LOCATOR_IS_THE_ANSWER = "READ_LOCATOR_IS_THE_ANSWER"
VERIFY_WITHOUT_ASSERTION = "VERIFY_WITHOUT_ASSERTION"
EMPTY_TEST = "EMPTY_TEST"
FRAGILE_NUMERIC_ID = "FRAGILE_NUMERIC_ID"

HOLLOW_SHAPES = frozenset({READ_NOT_PERFORMED, SELECT_CHECK_CANNOT_FAIL,
                           READ_LOCATOR_IS_THE_ANSWER, VERIFY_WITHOUT_ASSERTION,
                           EMPTY_TEST})
REPORTED_SHAPES = frozenset({FRAGILE_NUMERIC_ID})
SHAPE_ORDER = (READ_NOT_PERFORMED, SELECT_CHECK_CANNOT_FAIL, READ_LOCATOR_IS_THE_ANSWER,
               VERIFY_WITHOUT_ASSERTION, EMPTY_TEST, FRAGILE_NUMERIC_ID)


@dataclass(frozen=True)
class Finding:
    """One shape found in one test. `detail` names the literal or locator."""

    shape: str
    detail: str = ""

    @property
    def hollow(self) -> bool:
        return self.shape in HOLLOW_SHAPES


# The same read verbs as bench/bench_lib.py:query_requests_read (whole words:
# "target" contains "get" and must not count). Duplicated, not imported: this
# module must not depend on bench/.
_READ_Q = re.compile(r"\b(get|read|extract|retrieve|fetch)\b", re.IGNORECASE)
_VERIFY_Q = re.compile(
    r"\b(verify|verifies|check|checks|confirm|ensure|validate|assert|make sure)\b",
    re.IGNORECASE)
# Anything a query can ask beyond opening a page. Only guards EMPTY_TEST: a query
# that says nothing but "open X" is satisfied by a test that only opens X.
_ACTION_Q = re.compile(
    r"\b(click|clicks|type|types|enter|enters|fill|fills|select|selects|search|searches|"
    r"press|presses|tap|taps|submit|submits|log ?in|login|sign ?in|hover|hovers|scroll|upload|drag|choose|"
    r"add|remove|delete|sort|filter|count)\b", re.IGNORECASE)

# A written test case asks for a check without a verify word: behind "Expected:" or "Expected result:", and in the "Then"
# of a Given / When / Then with the "And" after it. `expectations` is the one place that reads them.
_EXPECTED_Q = re.compile(
    r"\bexpected(?:\s+(?:results?|outcomes?|outputs?|behaviou?rs?)(?:\s+\d{1,3})?)?[*_]*\s*(?::|\s[-–—]\s)"
    r"|(?:^[^\w\n]*expected\s+(?:results?|outcomes?|outputs?|behaviou?rs?)[*_ \t\r]*$)", re.IGNORECASE | re.MULTILINE)
_LINE_START = r"^(?:[^\w\n]|\d)*"  # "  2. "; never over a line break: a page of empty lines would take minutes
_GIVEN_WHEN = re.compile(_LINE_START + r"(?:given|when)\b", re.IGNORECASE | re.MULTILINE)
_PART = re.compile(rf"(?:(?:{_LINE_START})|[,;.]\s+|(?<!and )(?=\bthen\b))(given|when|then|and|but)\b[,:]?", re.IGNORECASE | re.MULTILINE)
# "Then I click Save": an action behind a "Then" is a step, as long as it says nothing about the page.
_TAKES_A_STEP = re.compile(
    r"(?:(?:i|we|you|he|she|they|the (?:user|customer|tester))\s+)?(?:(?:also|finally|again|now)\s+)?(?:" + _ACTION_Q.pattern
    + r"|(?:open|go|navigate|visit|wait|close|log ?out|sign ?out|set|change|pick|switch|refresh|reload|accept|dismiss|clear|leave"
    r"|move|use|tick|untick|check|mark|expand|download|edit|update|put|repeat|continue|return)s?\b)", re.IGNORECASE)
_SAYS_WHAT_IS = re.compile(r"\b(?:is|are|was|were|has|shows|says|appears?|fails?|opens|contains|must|should)\b", re.IGNORECASE)
# "The total must be 56", "The page should open": what must BE, never what the user has to do ("you must log in").
_MUST_Q = re.compile(
    r"\b(?:must|(should)|ha(?:s|ve) to)\s+(?:(?:not|still|now|only|also|already|no longer)\s+)*"
    r"(be(?!\s+(?:filled|entered|typed|clicked|pressed|logged)\b)|have|show|say|come|stay|remain|open|contain|read|appear|equal|match"
    r"|see|display|disappear|become|close|redirect|list|change|fail)\b",
    re.IGNORECASE)
# "You have to close the banner", "the user must be on page 2": with a person as its subject (not in "the page of the user") it
# counts only when it says what he sees, what the page does with him, or how he "should" end up ("should be on the dashboard").
_A_PERSON = re.compile(
    r"(\b(?:of|to|by|for)\s+(?:(?:the|an?)\s+(?:\w+\s+)?(?=user|customer|tester))?)?\b(?:you|i|we|he|she|user|customer|tester)"
    r"(?:['’]ll|\s+(?:will|may|first|then|also|now|still|only))*\s+$", re.IGNORECASE)
_HE_SEES = re.compile(
    r"(?:see|appear|disappear|be\s+(?:able\s+to|shown|displayed|visible|listed|redirected|taken|sent|brought|asked|told|warned|informed"
    r"|notified))\b", re.IGNORECASE)
_ENDS_UP = ("be", "have", "stay", "remain")
_FIRST_LINE = re.compile(r"\s*([^\r\n]{0,500})")  # a bound: one line may hold thousands of "then"

# Reader keywords, matched as a prefix of the normalised keyword name ("get text"
# also covers "get texts", "get attribute" covers "get attribute names").
_READERS = ("get text", "get attribute", "get property", "get selected options",
            "get title", "get url", "get value", "get element states",
            "get checkbox state", "get style", "get classes")
# Counting keywords: they return how many (or the things counted), never a value.
_COUNTERS = ("get element count", "get elements", "get length")
_ASSERTION_PREFIXES = ("wait for elements state", "wait until", "wait for condition",
                       "fail", "run keyword if", "run keyword unless")
# They start with "run keyword if" but test the run's own state, not a value found by
# the test: `[Teardown]  Run Keyword If Test Failed  Take Screenshot` asserts nothing.
_RUN_STATE_KEYWORDS = {"run keyword if test failed", "run keyword if test passed",
                       "run keyword if timeout occurred", "run keyword if all tests passed",
                       "run keyword if any tests failed"}
# "Should Be Equal", "Length Should Be", "Element Should Be Visible", "Page Should
# Contain", "List Should Contain Value": any keyword with the word "should".
_SHOULD = re.compile(r"(?:^|\s)should(?:\s|$)")
# Browser's inline assertion operators on a `Get ...` keyword: the member names of
# its AssertionOperator enum (committed libdoc data/libdocs/browser.json, typedocs)
# except `then` and `evaluate`, which return the evaluated expression and never
# fail. A test pins this set to the libdoc. Checked on the first four arguments:
# `Get Title  ==  X` puts the operator FIRST (no locator).
_OPERATORS = {"==", "equal", "equals", "should be", "!=", "inequal", "should not be",
              "<", "less than", ">", "greater than", "<=", ">=", "*=", "contains",
              "not contains", "^=", "starts", "should start with", "$=", "ends",
              "should end with", "matches", "validate"}
# Keywords that neither interact, read nor assert.
_SETUP_ONLY = {"new browser", "new context", "new page", "go to", "close browser",
               "close context", "close page", "log", "log to console",
               "set browser timeout"}
_TEXT_READERS = ("get text", "get texts")
_LOCATOR_READERS = (*_TEXT_READERS, "get attribute", "get property")
# Where a clause ends, i.e. where the next instruction starts: a comma, a
# semicolon, a sentence end, a line break, "and" / "then", a step number with its
# closing bracket ("2)", "(3)"; "2.5" is none), "->", an arrow or "&". It ends a read
# or verify clause, a control's name and the clause of a `check`.
_CLAUSE_END = re.compile(
    r",\s|;|\.(?:\s|$)|\n|\b(?:and|then)\b|(?<![\w.])\(?\d{1,3}\)|->|→|&", re.IGNORECASE)
# A whitespace-free token that is a URL: it holds "://", starts with "www.", or is a
# dotted host name followed by "/" and a path ("example.com/login"). An opening
# bracket or quote in front of it belongs to the token.
_HOST_AND_PATH = re.compile(r"(?:[\w-]+\.)+[a-z]{2,}/", re.IGNORECASE)
_OPENING_PUNCTUATION = "([\"'<"
_TRAILING_PUNCTUATION = ",;.!?)]}\"'>"
_WHITESPACE_FREE = re.compile(r"\S+")
# The words after these verbs are a control's name ("click the Get started button"),
# up to the clause end or to a stated purpose ("press Enter to verify results appear").
_CONTROL_VERB = re.compile(r"\b(?:click|clicks|press|presses|tap|taps|hover|hovers)\b", re.IGNORECASE)
_PURPOSE = re.compile(
    r"\bto\s+(?:get|read|extract|retrieve|fetch|verify|check|confirm|ensure|validate|assert|make\s+sure)\b",
    re.IGNORECASE)
# `check` / `checks` ticks a box or means "check out" instead of verifying when it is
# followed by "out", or its clause names a box and states nothing ("is", "that" ...).
_CHECK_OUT = re.compile(r"\s+out\b", re.IGNORECASE)
_BOX_WORD = re.compile(r"\b(?:checkbox(?:es)?|box(?:es)?|radios?)\b", re.IGNORECASE)
_STATES_SOMETHING = re.compile(r"\b(?:that|if|whether|is|are)\b", re.IGNORECASE)
# A request for every item of a collection, not for one value: "all books", "each row".
_COLLECTION_WORD = re.compile(r"\b(?:all|every|each)\b", re.IGNORECASE)
# The literal kinds that are an attribute of the element itself. Get Attribute /
# Get Property returns such a literal only when it reads that same attribute.
_ATTRIBUTE_LITERALS = {name: re.compile(p, re.IGNORECASE) for name, p in (
    ("aria-label", r"aria-label\s*[*^$]?=\s*[\"']([^\"']{3,})[\"']"),
    ("title", r"\btitle\s*[*^$]?=\s*[\"']([^\"']{3,})[\"']"),
    ("alt", r"\balt\s*[*^$]?=\s*[\"']([^\"']{3,})[\"']"),
)}
_LITERALS = (
    *(re.compile(p, re.IGNORECASE) for p in (
        r"text\s*=\s*\"([^\"]{3,})\"",
        r"text\s*=\s*'([^']{3,})'",
        r"^text\s*=\s*([^\"'>][^>]{2,}?)\s*(?:>>|$)",
        r"has-text\(\s*[\"']([^\"']{3,})[\"']",
    )),
    *_ATTRIBUTE_LITERALS.values(),
    re.compile(r"^role=\w+\[name\s*=\s*[\"']([^\"']{3,})[\"']", re.IGNORECASE),
)
_CHAIN_SPLIT = re.compile(r">>>?")
_NTH_PART = re.compile(r"nth\s*=\s*-?\d+")
_NUMERIC_ID = re.compile(r"(?:(?:^id=)|#|\[id=[\"']?)(\d{4,})")
_ID_FORMS = tuple(re.compile(p) for p in (
    r"(?:css=)?#([\w-]+)",
    r"(?:css=)?select#([\w-]+)",
    r"id=([\w-]+)",
    r"(?:css=)?\[id=['\"]?([\w-]+)['\"]?\]",
    r"xpath=//select\[@id=['\"]([\w-]+)['\"]\]",
))
_ASSIGN = re.compile(r"^[$@&]\{[^}]+\}\s*=?$")
_VARIABLE = re.compile(r"[$@&%]\{([^{}]+)\}")
# Python's variable syntax inside an expression: `len($books) == 20`.
_PYTHON_VARIABLE = re.compile(r"\$(\w+)")
# A whole number: "== 20", "${20}" and "20." hold 20; "1920", "20.5", "20,000",
# "20s" and "item_20" do not. At most 18 digits: a longer run is no count and
# yields no match at all (int() of 5,000 digits raises).
_WHOLE_NUMBER = re.compile(r"(?<!\w)(?<!\d[.,])\d{1,18}(?![.,]?\d)(?!\w)")
_CELL_SPLIT = re.compile(r"\s{2,}|\t")
_LIBRARY_PREFIX = re.compile(r"^(browser|builtin|collections|string)\.")
_KEYWORD_SETTINGS = ("[setup]", "[teardown]")
_RESOLVE_LIMIT = 10_000  # the most characters one pass of _resolve may substitute before it is abandoned
_RESOLVE_PASSES = 5      # a value may name another: _resolve substitutes in up to this many passes
# A Variables-section name in the inline-Python form: Robot returns its declared value for a later `${{ … }}` of that
# name, so in such a file a `${{` left after resolution may be the name, not an expression. `_parse` records it under
# a key no Robot name can produce (a declared name's key never holds a brace).
_INLINE_PYTHON_DECLARATION = re.compile(r"[$@&%]\{\{.*\}\}\s*=?")
_INLINE_PYTHON_NAME = "{{"
# A name cell Robot accepts (`search_variable(name, parse_type=True)` + `is_assign`, Robot Framework 7.4.2): ONE `$`,
# `@` or `&` reference, nothing around it but optional spaces and `=`. `${a}x`, `%{a}`, `${a}[0]`, `${a} ${b}` and a
# bare word are rejected. Robot 7.3+ reads a type after the name's LAST ": ": `${t: int}` names `${t}`, while
# `${t:int}` is a name of its own.
_NAME_CELL = re.compile(r"([$@&])\{(.+)\}(?:\s*=)?")
# The type names Robot knows (`TYPE_NAMES` in robot/running/arguments/typeinfo.py, 7.4.2; any letter case). A type
# that is neither one of them nor a union of them (`int | None`) is one the checker cannot confirm, `list[int]`
# included: the line declares nothing.
_TYPE_NAMES = frozenset({
    "...", "ellipsis", "any", "object", "str", "string", "unicode", "bool", "boolean", "int", "integer", "long",
    "float", "double", "decimal", "bytes", "bytearray", "datetime", "date", "timedelta", "path", "none", "sequence",
    "list", "tuple", "set", "frozenset", "mapping", "map", "dictionary", "dict", "union", "literal", "secret"})
# A `&{…}` item Robot accepts (`DictVariableResolver`, `split_from_equals`): a dictionary variable, or an `=` outside
# every variable reference that no odd run of backslashes escapes (`=1` and `a\\=1` are accepted, `a\=1` is not).
_DICT_VARIABLE = re.compile(r"&\{[^{}]+\}(?:\[[^\[\]]*\])*")
_REFERENCE = re.compile(r"[$@&%]\{[^{}]*\}(?:\[[^\[\]]*\])*")
_UNESCAPED_EQUALS = re.compile(r"(?<!\\)(?:\\\\)*=")
# The select rule (`_select_check_cannot_fail`) follows `${x}=  Set Variable  <one argument>`; any other assignment
# leaves x a value the checker does not know, written with these private-use marks so it equals nothing else.
_UNKNOWN = chr(0xE000)
_REFERENCE_START = re.compile(r"[$@&%]\{")
# Lines where the order written is not the order run (a branch may be skipped, a loop may run no time).
_BLOCK_KEYWORDS = {"if", "else if", "else", "for", "while", "try", "except", "finally"}
# Deny by default: what can re-point a variable or a selector where the select rule cannot follow it (Robot Framework
# 7.4.2 BuiltIn and Browser). Compared squashed (case, spaces and `_` dropped) by the END of any cell, so a library
# or BDD prefix (`BuiltIn.`, `Given`) and a setter behind any keyword that runs another are caught.
_REPOINTING_KEYWORDS = ("settestvariable", "settaskvariable", "setsuitevariable", "setglobalvariable",
                        "setlocalvariable", "importvariables", "importresource", "setselectorprefix")
# Keywords that run a keyword named in their arguments, which may be a variable (any cell, an inline IF included).
_RUNNING_KEYWORDS = ("repeatkeyword", "waituntilkeywordsucceeds", "registerkeywordtorunonfailure", "promiseto")
# The keywords the select rule reads: a file's own keyword ending with one of these names (or an embedded-argument
# name, which can match any) can change what they do.
_SELECT_RULE_KEYWORDS = ("selectoptionsby", "gettext", "shouldcontain", "setvariable", "runkeywordandignoreerror",
                         "waituntilkeywordsucceeds")
# The three lines robot_code_normalizer.rewrite_row_click_loops writes (#222), cell by cell: a flag before a row loop,
# set after the row's Click, asserted after the loop. The checker never reads them, so a rewritten test is judged
# exactly as its original for any query; a line that differs in any cell is read as usual.
ROW_CLICK_FLAG = "nlrf_row_clicked"
ROW_CLICK_FLAG_OFF = (f"${{{ROW_CLICK_FLAG}}}=", "Set Variable", "${False}")
ROW_CLICK_FLAG_ON = (f"${{{ROW_CLICK_FLAG}}}=", "Set Variable", "${True}")
ROW_CLICK_CHECK = ("Should Be True", f"${ROW_CLICK_FLAG}", "msg=No row matched, so the requested click never ran")
ROW_CLICK_LINES = frozenset({ROW_CLICK_FLAG_OFF, ROW_CLICK_FLAG_ON, ROW_CLICK_CHECK})
# The lines robot_code_normalizer.add_value_waits writes above a count or a text: wait until the test's own comparison
# holds, never fail. The checker never reads them either: the test's own check stands below.
_VALUE_WAIT_HEAD = ("Run Keyword And Ignore Error", "Wait Until Keyword Succeeds")
_SECONDS = re.compile(r"\d+(?:\.\d+)?s")


# The line robot_code_normalizer.wait_for_sent_requests writes above a click, and the script it names, once at the end of the
# file: a person reads the test, not the script. The first call on a page only starts to follow what the page sends (every
# fetch / XMLHttpRequest that is no GET or HEAD: those store nothing); from then on it waits until each has been answered
# or is 5 s old. Leaving the page earlier cancels them, or shows the next page without them.
# It also waits until the page has loaded or is 5 s old: before its script listens, "Add to cart" sends the bare form, and
# the cart opens empty.
REQUEST_WAIT = ("Run Keyword And Ignore Error", "Wait For Function", "${ALL_REQUESTS_ANSWERED}", "timeout=5s")
TICK_KEYWORDS = ("Check Checkbox", "Uncheck Checkbox")
REQUEST_WAIT_SCRIPT = """

*** Variables ***
# Used above: waits until the page has loaded and got its answers, so that no click comes too early or gets lost.
${ALL_REQUESTS_ANSWERED}    () => {
...    if (!window.nlrfSent) {
...    const sent = window.nlrfSent = new Map(), asks = (method) => ['GET', 'HEAD'].includes(String(method || 'GET').toUpperCase());
...    const { open } = XMLHttpRequest.prototype, call = window.fetch;
...    XMLHttpRequest.prototype.open = function (method) {
...    if (!asks(method)) { this.addEventListener('loadstart', () => sent.set(this, Date.now())); this.addEventListener('loadend', () => sent.delete(this)) }
...    return open.apply(this, arguments) };
...    window.fetch = function (to, how) {
...    const answer = call.apply(this, arguments);
...    if (asks((how || {}).method || (to || {}).method)) return answer;
...    sent.set(answer, Date.now());
...    return answer.finally(() => sent.delete(answer)) } }
...    return (document.readyState == 'complete' || performance.now() > 5000) && ![...window.nlrfSent.values()].some((at) => Date.now() - at < 5000) }"""


# The scripts of the two lines robot_code_normalizer.bring_drag_into_view writes above a drag: an element whose middle is not
# what the window shows there comes into it. The target to the middle of the window, the item only as far as it must.
TARGET_IN_VIEW = ("(e) => { const b = e.getBoundingClientRect(), at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2); "
                  "if (self != top || !e.contains(at)) e.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' }) }")
ITEM_IN_VIEW = TARGET_IN_VIEW.replace("'center'", "'nearest'")
# The script of the line robot_code_normalizer.leave_number_boxes writes below a typed number.
LEAVE_NUMBER_BOX = "(e) => { if (e.type == 'number') e.blur() }"
OWN_SCRIPTS = (TARGET_IN_VIEW, ITEM_IN_VIEW, LEAVE_NUMBER_BOX)


def held_check(check: tuple[str, ...]) -> tuple[str, ...]:
    """The cells of a check that must hold twice, one second apart and on a page that has loaded or is 5 s old: one
    picture that never comes must not hold a right test for a minute."""
    return ("Run Keywords", *check, "AND", "Sleep", "1s", "AND", "Wait For Function",
            "document.readyState == 'complete' || performance.now() > 5000", "AND", *check)


TRY_TICK = ("Wait Until Keyword Succeeds", "10s", "2s")


def is_tried_tick(cells: list[str] | tuple[str, ...]) -> bool:
    """True for a forced tick as robot_code_normalizer.try_ticks_again writes it. Every reader reads the tick inside: the cells
    behind TRY_TICK."""
    return tuple(cells[:3]) == TRY_TICK and len(cells) == 6 and cells[3] in TICK_KEYWORDS and cells[5] == "force=True"


def is_value_wait(cells: tuple[str, ...]) -> bool:
    """True for exactly the waits `add_value_waits`, `check_unread_texts` and `wait_for_sent_requests` write, and the lines of
    `bring_drag_into_view` and `leave_number_boxes`. Not for the change-wait pair's (`!=    ${x_before}[1]`)."""
    if cells == REQUEST_WAIT or (len(cells) == 3 and cells[0] == "Evaluate JavaScript" and cells[2] in OWN_SCRIPTS):
        return True
    if len(cells) < 8 or cells[:2] != _VALUE_WAIT_HEAD or not _SECONDS.fullmatch(cells[2]) or cells[3] != "250ms":
        return False
    check = cells[4:8]
    if check[0] == "Run Keywords":
        check = cells[5:9]
        return check[0] == "Get Element Count" and cells[4:] == held_check(check)
    if check == ("Get Page Ids", "ALL", "ALL", "ALL"):
        return len(cells) == 10 and cells[8] == "validate"
    return len(cells) == 8 and (check[0] == "Get Element Count" or (
        check[0] == "Get Text" and not (check[2] == "!=" and check[3].endswith("}[1]"))))


# The last cell of the line robot_code_normalizer.check_unread_texts writes. No check of the test's own: the text may be a
# whole section, which is never empty. Its other line, with the words the page showed, is a check like any other.
UNREAD_TEXT_MESSAGE = "msg=The element shows no text, so there was nothing to check"
# The last cell of the line robot_code_normalizer.refuse_unfound_checks writes: it stops the test, it checks nothing.
# "Error: " is how Playwright's messages begin: with it failure_analyzer knows the placeholder, for the user's sentence and for learning.
UNFOUND_MESSAGE = "msg=Error: this element was not found when the test was written, so nothing can be checked on it"

# The comment robot_code_normalizer.note_page_counts writes above a count check whose number is the page's, not the
# request's. A run of such a test is no pass of its request: the bench gate, the sweep and learning look for it.
PAGE_COUNT_NOTE = "# Your request says {said}, the page showed {shows}"
_PAGE_COUNT_NOTE = re.compile(r"^[ \t]+# Your request says (\d{1,18}), the page showed (\d{1,18})[ \t]*\r?$", re.MULTILINE)


@dataclass(frozen=True)
class _Statement:
    assigned: tuple[str, ...]
    keyword: str
    args: tuple[str, ...]
    body: int = 0                   # the test or keyword body the statement is in, counted from 1
    targets: tuple[str, ...] = ()   # the assigned cells as written (`${x: str}=`)


def _var_key(text: str) -> str:
    """Robot variable names ignore case, spaces and underscores."""
    m = _VARIABLE.search(text)
    inner = m.group(1) if m else text
    return re.sub(r"[\s_]", "", inner.lower())


def _keyword_key(text: str) -> str:
    name = re.sub(r"\s+", " ", text.replace("_", " ").strip().lower())
    return _LIBRARY_PREFIX.sub("", name)


def _squash(text: str) -> str:
    """A name as Robot compares keyword names: case, spaces and underscores dropped."""
    return re.sub(r"[\s_]", "", text.casefold())


def _cells(line: str) -> list[str]:
    """A line's cells; a cell starting with '#' starts a comment (Robot's rule)."""
    cells = [c.strip() for c in _CELL_SPLIT.split(line.strip()) if c.strip()]
    for i, cell in enumerate(cells):
        if cell.startswith("#"):
            return cells[:i]
    return cells


def _declared_name(cell: str, variables: dict[str, str]) -> str:
    """A Variables-section name with the variables inside it resolved from those declared above it, as Robot does:
    with b = x, `${p${b}}` declares `${px}`; a name naming a variable not declared above declares nothing."""
    m = re.fullmatch(r"([$@&%]\{)(.+)(\}\s*=?)", cell)
    return m.group(1) + _resolve(m.group(2), variables) + m.group(3) if m else cell


def _name_key(cell: str, variables: dict[str, str] | None = None) -> str | None:
    """The key of the one name `cell` declares, or None when Robot rejects the cell or the checker cannot key it.

    The type after the name's last ": " is dropped when Robot knows it, and rejects the cell when the checker cannot
    confirm it. With `variables`, the variables inside the name are resolved from them (those declared above it), as
    Robot does: with b = x, `${p${b}}` declares `${px}`. A name that still holds a brace declares nothing.
    """
    m = _NAME_CELL.fullmatch(cell)
    if not m:
        return None
    base = m.group(2)
    if ": " in base:
        base, type_ = base.rsplit(": ", 1)
        if not all(part.strip().lower() in _TYPE_NAMES for part in type_.split("|")):
            return None
    if variables is not None:
        base = _resolve(base, variables)
    if not base or "{" in base or "}" in base:
        return None
    return re.sub(r"[\s_]", "", base.lower())


def _is_dict_item(item: str) -> bool:
    """True when Robot accepts `item` as one item of a `&{…}` declaration."""
    return bool(_DICT_VARIABLE.fullmatch(item) or _UNESCAPED_EQUALS.search(_REFERENCE.sub("x", item)))


def _declare(cells: list[str], variables: dict[str, str]) -> str | None:
    """Record one Variables-section line as Robot does; return the key its `...` lines continue, or None.

    A line declares a name only when Robot accepts it (`_name_key`; a `&{…}` line also needs every item to be one Robot
    accepts): a line Robot rejects sets nothing, so a later valid line of that name is the one recorded. The FIRST
    declaration of a name wins: a later one is skipped, and so are its `...` lines. A line that records no name
    continues nothing (Robot keeps a `...` line with its own declaration). A `${{ … }}` name is recorded under
    `_INLINE_PYTHON_NAME`.
    """
    key = _name_key(cells[0], variables)
    if key is None:
        if _INLINE_PYTHON_DECLARATION.fullmatch(_declared_name(cells[0], variables)):
            variables[_INLINE_PYTHON_NAME] = ""
        return None
    if key in variables or (cells[0].startswith("&") and not all(_is_dict_item(c) for c in cells[1:])):
        return None
    variables[key] = " ".join(cells[1:])
    return key


def _unfollowable_line(section: str, raw: str, cells: list[str], after_name: bool) -> str | None:
    """The class of a test or keyword section line the select rule cannot follow (Robot Framework 7.4.2), or None."""
    if raw.startswith("|"):
        return "a pipe-separated line"
    if re.match(r" \S", raw):
        return "a line indented by one space"            # Robot starts a new test there
    if raw[:1] not in (" ", "\t"):                       # a name line
        if cells[0] == "...":
            return "a `...` line at column 0"            # it continues the step above
        if len(cells) > 1:
            return "a step on a name line"               # it runs first
        if section.startswith("keyword") and ("${" in cells[0] or _squash(cells[0]).endswith(_SELECT_RULE_KEYWORDS)):
            return "an own keyword named like one the select rule reads"
        return None
    if cells[0] == "..." and after_name:
        return "a step on a name line"                   # a `...` right below the name continues it
    if _squash(cells[0]) == "[template]":
        return "a template"                              # its rows are arguments, not steps
    return None


def _parse(code: str, unread: list[str] | None = None) -> tuple[dict[str, str], list[_Statement]]:
    """(variables, statements of every test case and user keyword body, in order), without the three row-click
    guard lines (`ROW_CLICK_LINES`) and the value waits (`is_value_wait`), matched on all their cells after any `...` continuation.

    `unread`, when given, receives the class of each line the select rule cannot follow (`_unfollowable_line`, and a
    `Test Template` / `Task Template` setting).
    """
    unread = [] if unread is None else unread
    variables: dict[str, str] = {}
    statements: list[tuple[int, list[str]]] = []
    section = ""
    last: list[str] | None = None
    last_var: str | None = None
    body = 0
    after_name = False
    for raw in (code or "").splitlines():
        if raw.startswith("*"):
            section = raw.strip().strip("*").strip().lower()
            last, last_var = None, None
            continue
        cells = _cells(raw)
        if not cells:
            continue
        if section.startswith("variable"):
            if cells[0] != "...":
                last_var = _declare(cells, variables)
            elif last_var is not None:
                variables[last_var] = " ".join([variables[last_var], *cells[1:]]).strip()
            continue
        if section.startswith("setting") and _squash(cells[0]) in ("testtemplate", "tasktemplate"):
            unread.append("a template")
        if not section.startswith(("test case", "task", "keyword")):
            continue
        shape = _unfollowable_line(section, raw, cells, after_name)
        if shape is not None:
            unread.append(shape)
        if raw[:1] not in (" ", "\t"):
            last = None          # a test or keyword NAME line, not a statement
            if cells[0] != "...":
                body, after_name = body + 1, True
            continue
        after_name = False
        if cells[0] == "..." and last is not None:
            last.extend(cells[1:])
            continue
        if cells[0].startswith("["):
            if cells[0].lower() not in _KEYWORD_SETTINGS or len(cells) < 2:
                last = None
                continue
            cells = cells[1:]
        last = list(cells)
        statements.append((body, last))
    parsed = []
    for body, cells in statements:
        if tuple(cells) in ROW_CLICK_LINES or is_value_wait(tuple(cells)) or cells[-1] in (UNREAD_TEXT_MESSAGE, UNFOUND_MESSAGE):
            continue  # the framework's own lines: never the test's step
        if is_tried_tick(cells):
            cells = cells[len(TRY_TICK):]
        assigned: list[str] = []
        i = 0
        while i < len(cells) - 1 and _ASSIGN.match(cells[i]):
            key = _name_key(cells[i])           # a typed name `${x: str}=` assigns `${x}`
            assigned.append(_var_key(cells[i]) if key is None else key)
            i += 1
        parsed.append(_Statement(tuple(assigned), _keyword_key(cells[i]), tuple(cells[i + 1:]), body,
                                 tuple(cells[:i])))
    return variables, parsed


def _resolve_checked(text: str, variables: dict[str, str],
                     spent: list[int] | None = None) -> tuple[str, bool]:
    """What `_resolve` returns, and True when the bound abandoned one of its passes.

    `spent` shares the bound between the texts of one statement, pass by pass, as if they were resolved joined:
    `spent[i]` holds what the texts before this one substituted in their pass i, and this text's pass i adds to it.
    Without `spent` the text has a bound of its own.
    """
    spent = [0] * _RESOLVE_PASSES if spent is None else spent
    for i in range(_RESOLVE_PASSES):
        parts: list[str] = []
        end = 0
        for m in _VARIABLE.finditer(text):
            value = variables.get(_var_key(m.group(0)))
            if value is None:
                continue
            spent[i] += len(value)
            if spent[i] > _RESOLVE_LIMIT:
                return text.strip(), True
            parts += [text[end:m.start()], value]
            end = m.end()
        new = "".join(parts) + text[end:]
        if new == text:
            return new.strip(), False
        text = new
    return text.strip(), False


def _resolve(text: str, variables: dict[str, str]) -> str:
    """`text`, stripped, with its variables replaced by their values in up to five passes (a value may name another).

    A pass is abandoned as soon as the values it substitutes add up to more than `_RESOLVE_LIMIT` characters, and
    the text as it stood before that pass is returned: a variable that names itself k times would grow to k**5
    copies, and the text-check rewrite runs this checker while a test is generated.
    """
    return _resolve_checked(text, variables)[0]


def _not_read(text: str, stopped: bool, variables: dict[str, str]) -> bool:
    """True when a resolved value is not read: the bound stopped it, or it keeps a `${{` in a file that declares a
    `${{ … }}` name (that text may be the declared name, not a Python expression)."""
    return stopped or (_INLINE_PYTHON_NAME in variables and "${{" in text)


def norm_locator(locator: str) -> str:
    """The key under which the spellings of one id compare equal (`_ID_FORMS`): `css=select#x` -> `id=x`."""
    locator = locator.strip()
    for form in _ID_FORMS:
        m = form.fullmatch(locator)
        if m:
            return "id=" + m.group(1)
    return locator


def _split_calls(stmt: _Statement) -> list[_Statement]:
    """The keywords a `Run Keywords` runs, split as Robot does: at each `AND`; without one every cell is a keyword of its own.
    [] for any other line."""
    if stmt.keyword != "run keywords":
        return []
    cuts = [-1, *(i for i, cell in enumerate(stmt.args) if cell == "AND"), len(stmt.args)]
    calls = [stmt.args[start + 1:end] for start, end in zip(cuts, cuts[1:])] if len(cuts) > 2 else [(cell,) for cell in stmt.args]
    return [_Statement((), _keyword_key(call[0]), call[1:], stmt.body) for call in calls if call]


def _with_calls(stmts: list[_Statement]) -> list[_Statement]:
    """The lines, with what a `Run Keywords` runs in its place. A `Run Keyword …` in it may catch the failure, or never run
    its keyword: it is no line, and the `Run Keywords` stays, so that a rule that follows every line gives up there."""
    lines: list[_Statement] = []
    for stmt in stmts:
        calls = _split_calls(stmt)
        plain = [call for call in calls if not call.keyword.startswith("run keyword")]
        lines += plain if calls and plain == calls else [stmt, *plain]
    return lines


def _is_assertion(stmt: _Statement) -> bool:
    if stmt.keyword in _RUN_STATE_KEYWORDS:
        return False
    if stmt.keyword.startswith(_ASSERTION_PREFIXES) or _SHOULD.search(stmt.keyword):
        return True
    if stmt.keyword == "if":  # a one-line IF: the keyword of each branch, as in the block form
        starts = [1, *(i + (2 if arg == "ELSE IF" else 1) for i, arg in enumerate(stmt.args) if arg in ("ELSE", "ELSE IF"))]
        ends = [i for i, arg in enumerate(stmt.args) if arg in ("ELSE", "ELSE IF")] + [len(stmt.args)]
        branches = [_Statement((), _keyword_key(stmt.args[i]), stmt.args[i + 1:end]) for i, end in zip(starts, ends) if i < end]
        return any(_is_assertion(line) for line in _with_calls(branches))
    return stmt.keyword.startswith("get ") and any(
        a.strip().lower() in _OPERATORS for a in stmt.args[:4])


def _targets(stmt: _Statement) -> tuple[str, ...]:
    """The cells a statement assigns: its `${x}=` cells, a FOR loop's variables, a VAR's name, an `EXCEPT … AS` name."""
    if stmt.keyword == "for":
        names = []
        for arg in stmt.args:
            if arg.strip().upper().startswith("IN"):
                break
            names.append(arg)
        return tuple(names)
    if stmt.keyword == "var":
        return stmt.args[:1]
    if stmt.keyword == "except":
        return tuple(arg for before, arg in zip(stmt.args, stmt.args[1:]) if before.strip().upper() == "AS")
    return stmt.targets


def _is_change_wait_line(stmt: _Statement) -> bool:
    """True for exactly the two lines `insert_change_waits` writes: they read and wait, and re-point nothing."""
    if stmt.keyword != "run keyword and ignore error":
        return False
    names = [_keyword_key(arg) for arg in stmt.args[:4]]
    return ((len(stmt.args) == 2 and names[0] == "get text")
            or (len(stmt.args) == 7 and names[0] == "wait until keyword succeeds" and names[3] == "get text"
                and stmt.args[5].strip() == "!="))


def _not_followed(stmt: _Statement) -> str | None:
    """The class of a statement that may re-point what the select rule reads where it cannot follow, or None."""
    cells = [_squash(cell) for cell in (stmt.keyword, *stmt.args)]
    if any(cell.endswith(_REPOINTING_KEYWORDS) for cell in cells):
        return "a variable setter, an import or a selector prefix"
    if not _is_change_wait_line(stmt) and any("runkeyword" in cell or cell.endswith(_RUNNING_KEYWORDS)
                                              for cell in cells):
        return "a keyword that runs another keyword"
    if stmt.keyword == "var" and any(arg.strip().lower().startswith("scope=") for arg in stmt.args):
        return "a VAR with a scope"
    keys = [_name_key(cell) for cell in _targets(stmt)]
    if _REFERENCE_START.match(stmt.keyword) or any(key is None or "$" in key for key in keys):
        return "an assignment the reader cannot key"   # a nested or `$` name, an item, an unknown type
    return None


class _BodyValues(dict):
    """The values a cell of one body resolves with: what the body assigned so far, else the Variables-section value as
    Robot holds it, resolved within the section (`${loc}  ${a}` keeps a's declared value when the body re-points
    `${a}`). Each section value is resolved once per file, when a cell first names it."""

    def __init__(self, variables: dict[str, str], start: dict[str, str]):
        super().__init__()
        self._variables, self._start = variables, start

    def get(self, key, default=None):
        if key in self:
            return dict.get(self, key)
        if key not in self._variables:
            return default
        if key not in self._start:
            self._start[key] = _resolve(self._variables[key], self._variables)
        return self._start[key]


def _assigned_value(stmt: _Statement, n: int, j: int, values: dict[str, str], in_order: bool) -> str:
    """What the select rule knows statement n assigns to its target j: the one argument of `Set Variable`, as the
    values stand there, in a body whose lines run in the order written; otherwise a value equal to nothing else."""
    unknown = f"{_UNKNOWN}{n}.{j}{_UNKNOWN}"
    if not (in_order and stmt.keyword == "set variable" and len(stmt.args) == 1 and len(stmt.targets) == 1
            and ": " not in stmt.targets[0] and "\\" not in stmt.args[0]
            and not stmt.args[0].strip().startswith(("@{", "&{"))):
        return unknown
    text, stopped = _resolve_checked(stmt.args[0], values)
    return unknown if stopped or _REFERENCE_START.search(text) else text


def _is_a_selected_value(value: str, selected: set[str], options: tuple[str, ...]) -> bool:
    """True when `Should Contain` checks one of the selected values. With `ignore_case=True` the check ignores letter
    case, so a value in another case still cannot fail."""
    if any(a.strip() == "ignore_case=True" for a in options):
        return value.casefold() in {s.casefold() for s in selected}
    return value in selected


def _select_check_cannot_fail(variables: dict[str, str], stmts: list[_Statement],
                              unread: list[str] | None = None) -> str | None:
    """The <select> locator a cannot-fail check reads, or None.

    Each locator and value is read as it stands where it is used: the select's locator and values at the select, the
    read's locator at the read, the checked value at the check. Every body starts from the Variables section;
    `${x}=    Set Variable    <one argument>` sets x to that argument, in a body without IF / FOR / WHILE / TRY; any
    other assignment of x leaves it a value the checker does not know, equal to nothing else. So a re-point between
    the select and the read, or between the read and the check, stops the report. Deny by default: a file holding a
    step that may re-point where this cannot follow (`_not_followed`, `_parse`'s `unread`) reports nothing.
    """
    if unread or any(_not_followed(stmt) for stmt in stmts):
        return None
    in_order = {stmt.body for stmt in stmts} - {stmt.body for stmt in stmts if stmt.keyword in _BLOCK_KEYWORDS}
    selected: dict[str, set[str]] = {}
    shown: dict[str, str] = {}     # the locator a finding names: the select's own cell when its value is unknown
    start: dict[str, str] = {}
    body, values, read_into = None, _BodyValues(variables, start), {}
    for n, stmt in enumerate(stmts):
        if stmt.body != body:
            body, values, read_into = stmt.body, _BodyValues(variables, start), {}
        read = None
        if stmt.keyword == "select options by" and len(stmt.args) >= 3:
            locator = norm_locator(_resolve(stmt.args[0], values))
            selected[locator] = {_resolve(v, values) for v in stmt.args[2:]}
            shown[locator] = stmt.args[0].strip() if _UNKNOWN in locator else locator
        elif stmt.keyword == "get text" and stmt.args:
            locator = norm_locator(_resolve(stmt.args[0], values))
            if locator in selected:
                read = locator
                if (len(stmt.args) >= 3 and stmt.args[1].strip().lower() in ("contains", "*=")
                        and _resolve(stmt.args[2], values) in selected[locator]):
                    return shown[locator]
        elif stmt.keyword == "should contain" and len(stmt.args) >= 2 and _VARIABLE.fullmatch(stmt.args[0].strip()):
            locator = read_into.get(_var_key(stmt.args[0]))
            if locator is not None and _is_a_selected_value(_resolve(stmt.args[1], values), selected[locator],
                                                            stmt.args[2:]):
                return shown[locator]
        targets = _targets(stmt)
        for j, cell in enumerate(targets):
            key = _name_key(cell)
            values[key] = _assigned_value(stmt, n, j, values, body in in_order)
            read_into.pop(key, None)
        if read is not None and targets:
            read_into[_name_key(targets[-1])] = read
    return None


def _locator_literals(locator: str, query: str,
                      patterns: tuple[re.Pattern[str], ...] = _LITERALS) -> list[str]:
    lowered = query.lower()
    found = [m.group(1).strip() for rx in patterns for m in rx.finditer(locator)]
    return [lit for lit in found if lit and lit.lower() not in lowered]


def _element_part(locator: str) -> str:
    """The part of a `>>` / `>>>` chain that finds the element read.

    Earlier parts are ancestors or frames. A trailing `nth=N` refines the part
    before it, so it is skipped: `text="John" >> nth=0` -> `text="John"`.
    """
    parts = [p.strip() for p in _CHAIN_SPLIT.split(locator) if p.strip()]
    while len(parts) > 1 and _NTH_PART.fullmatch(parts[-1]):
        parts.pop()
    return parts[-1] if parts else locator


def _answer_literals(stmt: _Statement, locator: str, query: str) -> list[str]:
    """The literals `stmt` reads back as its value, absent from the query.

    Get Text / Get Texts return the element's text, so any literal kind counts.
    Get Attribute / Get Property count only when they read the literal's own
    attribute: `Get Attribute  [title="X"]  title` returns X, `... href` does not.
    """
    part = _element_part(locator)
    if stmt.keyword in _TEXT_READERS:
        return _locator_literals(part, query)
    attribute = stmt.args[1].strip().lower() if len(stmt.args) > 1 else ""
    if attribute not in _ATTRIBUTE_LITERALS:
        return []
    return _locator_literals(part, query, (_ATTRIBUTE_LITERALS[attribute],))


def _clause_end_positions(text: str) -> list[int]:
    return [m.start() for m in _CLAUSE_END.finditer(text)]


def _clause_end(ends: list[int], text: str, after: int) -> int:
    """Where the clause that holds position `after` ends (`ends` from `_clause_end_positions`)."""
    i = bisect_left(ends, after)
    return ends[i] if i < len(ends) else len(text)


def _is_url(token: str) -> bool:
    token = token.lstrip(_OPENING_PUNCTUATION)
    return ("://" in token or (token[:4].lower() == "www." and len(token) > 4)
            or bool(_HOST_AND_PATH.match(token)))


def _without_urls(query: str) -> str:
    """`query` with every URL token removed; the punctuation that ends one stays, so clauses still end."""
    def drop(m: re.Match[str]) -> str:
        token = m.group()
        return token[len(token.rstrip(_TRAILING_PUNCTUATION)):] if _is_url(token) else token
    return _WHITESPACE_FREE.sub(drop, query)


def _without_control_names(text: str) -> str:
    """`text` with the words after click / press / tap / hover removed, up to the clause end or a "to <read or verify word>"; the verb stays."""
    ends = _clause_end_positions(text)
    purposes = [m.start() for m in _PURPOSE.finditer(text)]
    pieces, kept = [], 0
    for m in _CONTROL_VERB.finditer(text):
        if m.start() < kept:      # inside a control name already removed
            continue
        pieces.append(text[kept:m.end()] + " ")
        kept = _clause_end(ends, text, m.end())
        i = bisect_left(purposes, m.end())
        if i < len(purposes) and purposes[i] < kept:
            kept = purposes[i]
    pieces.append(text[kept:])
    return "".join(pieces)


def _request_words(query: str) -> str:
    """The words of a request that can be instructions: no URL, no control's name."""
    return _without_control_names(_without_urls(query))


def _is_action_check(m: re.Match[str], text: str, ends: list[int],
                     boxes: list[int], statements: list[int]) -> bool:
    """True when this `check` ticks a box or means "check out" instead of verifying."""
    if _CHECK_OUT.match(text, m.end()):
        return True
    end = _clause_end(ends, text, m.end())

    def holds(starts: list[int]) -> bool:
        i = bisect_left(starts, m.end())
        return i < len(starts) and starts[i] < end
    return holds(boxes) and not holds(statements)


def _verify_words(text: str) -> list[re.Match[str]]:
    """The verify words of a request: every verify word except a `check` that is an action."""
    found = list(_VERIFY_Q.finditer(text))
    if not any(m.group(1).lower() in ("check", "checks") for m in found):
        return found
    ends = _clause_end_positions(text)
    boxes = [m.start() for m in _BOX_WORD.finditer(text)]
    statements = [m.start() for m in _STATES_SOMETHING.finditer(text)]
    return [m for m in found if m.group(1).lower() not in ("check", "checks")
            or not _is_action_check(m, text, ends, boxes, statements)]


def _clauses_after(matches: list[re.Match[str]], text: str) -> list[str]:
    """The words after a match, up to the end of the clause, lower-cased.

    One clause per stretch between two clause ends: a later match in the same
    stretch would get the tail of this clause, which holds no word or number the
    whole clause does not. The clause ends are found once and each match's end by
    bisect, so a long request takes time in proportion to its length.
    """
    ends = _clause_end_positions(text)
    clauses = []
    previous = -1
    for m in matches:
        i = bisect_left(ends, m.end())
        if i == previous:
            continue
        previous = i
        clauses.append(text[m.end():_clause_end(ends, text, m.end())].lower())
    return clauses


def expectations(request: str) -> list[str]:
    """What a written test case expects, one line each: the words behind an "Expected:", those from a "must be" on, and
    those of each "Then" and the "And" after it. A "Then" only where a line begins with Given or When: elsewhere "then" is the next step ("then click Save")."""
    said = [m.end() for m in _EXPECTED_Q.finditer(request)] + [
        m.start() for m in _MUST_Q.finditer(request)
        if (m[1] and m[2].lower() in _ENDS_UP) or _HE_SEES.match(request, m.start(2))
        or not (who := _A_PERSON.search(request, max(0, m.start() - 40), m.start())) or who[1]]
    thens = []
    if _GIVEN_WHEN.search(request):
        expects = False
        for m in _PART.finditer(request):
            word = m.group(1).lower()
            expects = word == "then" or (expects and word in ("and", "but"))
            if expects:
                thens.append(m.end())

    def lines(starts: list[int]) -> list[str]:
        return [line for start in starts if re.search(r"\w", line := _FIRST_LINE.match(request, start).group(1))]
    # "Expected: Login fails": what stands behind an "Expected:" is no step, whatever its first word.
    return lines(said) + [line for line in lines(thens)
                          if not (step := _TAKES_A_STEP.match(line)) or _SAYS_WHAT_IS.search(line, step.end())]


def _verify_clauses(query: str) -> list[str]:
    """What the query asks to verify: the words after each verify word, and what it expects."""
    return _clauses_after(_verify_words(query), query) + [line.lower() for line in expectations(query)]


def _asks_for_a_whole_collection(query: str) -> bool:
    """True when a read clause holds all / every / each: "get the titles of all books"."""
    return any(_COLLECTION_WORD.search(clause)
               for clause in _clauses_after(list(_READ_Q.finditer(query)), query))


def _whole_numbers(text: str) -> set[int]:
    return {int(n) for n in _WHOLE_NUMBER.findall(text)}


def _used_variables(args: tuple[str, ...]) -> set[str]:
    """The variables a statement's arguments use: `${n}`, `@{items}`, Python's `$items`."""
    text = "  ".join(args)
    return ({_var_key(m.group(0)) for m in _VARIABLE.finditer(text)}
            | {_var_key(name) for name in _PYTHON_VARIABLE.findall(text)})


def _resolved_arguments(args: tuple[str, ...], variables: dict[str, str]) -> list[str] | None:
    """Each argument resolved on its own text under ONE bound shared by them all (`_resolve_checked`'s `spent`), or
    None as soon as one is not read: no further argument is resolved."""
    spent = [0] * _RESOLVE_PASSES
    texts = []
    for arg in args:
        text, stopped = _resolve_checked(arg, variables, spent)
        if _not_read(text, stopped, variables):
            return None
        texts.append(text)
    return texts


def page_count_notes(robot_code: str | None) -> list[tuple[int, int]]:
    """(the request's number, the page's) of each PAGE_COUNT_NOTE comment in the test."""
    return [(int(said), int(shows)) for said, shows in _PAGE_COUNT_NOTE.findall(robot_code or "")]


def _count_is_checked(query: str, variables: dict[str, str], stmts: list[_Statement],
                      notes: list[tuple[int, int]]) -> bool:
    """True when the query reads a whole collection, asks to verify a number N and the test asserts a count against N.

    q10 ("get the titles of ALL books ... verify there are 20 books") answered by
    `Get Elements` / `Get Length` / `Should Be True  ${n} == 20`: the one thing the
    query lets pass or fail is checked, so the missing read is not reported. A
    request for one value ("get the price of the first book and verify there is 1
    item in the basket") is not excused: its value is still unread.

    The assertion must be ON the count: a counting keyword's own inline assertion,
    or an assertion that uses a variable a counting keyword filled (directly, or
    through a keyword fed by one). An assertion that merely holds the number
    (`Wait For Elements State  xpath=(//li)[20]  visible`) checks no count. A
    variable assigned in the test body is never replaced by its declared start
    value: `${n}    0` under Variables is not what `${n} < 5` compares. Each
    argument is resolved on its own, the arguments of one statement share one
    bound, and a value the bound stops is not read, nor a `${{` left in a file
    that declares a `${{ … }}` name; the rule reports nothing rather than guess.
    `notes`: a number N the query names is checked by M too when the test's comment says the page showed M.
    """
    if not _asks_for_a_whole_collection(query):
        return False
    wanted = {n for clause in _verify_clauses(query) for n in _whole_numbers(clause)}
    if not wanted:
        return False
    wanted |= {shows for said, shows in notes if said in wanted}
    assigned = {name for stmt in stmts for name in stmt.assigned}
    declared = {name: value for name, value in variables.items() if name not in assigned}
    counts: set[str] = set()
    for stmt in stmts:
        counter = stmt.keyword in _COUNTERS
        # A `msg=` argument is a message, never a comparison: it is no evidence of a count or of a checked count.
        args = tuple(a for a in stmt.args if not a.startswith("msg="))
        if not counter and not counts & _used_variables(args):
            continue
        # A counting keyword's first argument is what it counts, never the number expected.
        if _is_assertion(stmt):
            texts = _resolved_arguments(args[1:] if counter else args, declared)
            if texts is None or wanted & _whole_numbers("  ".join(texts)):
                return True
        counts.update(stmt.assigned)
    return False


def check_pass_quality(robot_code: str, user_query: str | None, inside_calls: bool = True) -> list[Finding]:
    """Every pass-quality shape found in one generated test, one Finding per shape.

    Pure: two strings in, findings out, ordered as SHAPE_ORDER. An empty or None
    query runs only the query-free rules. `inside_calls=False` does not look into `Run Keywords`.
    """
    query = (user_query or "").strip()
    request = _request_words(query)   # the words that can be instructions; `query` keeps the rest
    unread: list[str] = []
    variables, stmts = _parse(robot_code, unread)
    if inside_calls:
        stmts = _with_calls(stmts)
    found: dict[str, str] = {}
    is_read = bool(query) and bool(_READ_Q.search(request))
    expected = expectations(request)
    is_verify = bool(_verify_words(request) or expected)

    if (is_read and not any(s.keyword.startswith(_READERS) for s in stmts)
            and not _count_is_checked(request, variables, stmts, page_count_notes(robot_code))):
        found[READ_NOT_PERFORMED] = ""
    if is_verify and not any(_is_assertion(s) for s in stmts):
        found[VERIFY_WITHOUT_ASSERTION] = ""
    select_locator = _select_check_cannot_fail(variables, stmts, unread)
    if select_locator is not None:
        found[SELECT_CHECK_CANNOT_FAIL] = select_locator
    if is_read:
        # A value the bound stops is not read (nor a `${{` that may be a declared name); the rule reports nothing
        # rather than guess.
        for stmt in stmts:
            if stmt.keyword not in _LOCATOR_READERS or not stmt.args:
                continue
            locator, stopped = _resolve_checked(stmt.args[0], variables)
            if _not_read(locator, stopped, variables):
                continue
            literals = _answer_literals(stmt, locator, query)
            if literals:
                found.setdefault(READ_LOCATOR_IS_THE_ANSWER, literals[0][:40])
            if _NUMERIC_ID.search(locator):
                found.setdefault(FRAGILE_NUMERIC_ID, locator[:80])
    asks_more = not query or bool(expected or _READ_Q.search(request) or _VERIFY_Q.search(request)
                                  or _ACTION_Q.search(request))
    if asks_more and all(s.keyword in _SETUP_ONLY for s in stmts):
        found[EMPTY_TEST] = ""
    return [Finding(shape, found[shape]) for shape in SHAPE_ORDER if shape in found]


def hollow_shapes(robot_code: str, user_query: str | None) -> set[str]:
    """The hollow shapes (never FRAGILE_NUMERIC_ID) of one test. A check or a read that stands only inside `Run Keywords` is no
    evidence: the rewrites that cure a check that cannot fail (an element never found, a hidden message, an empty list) do not
    look in there."""
    return {f.shape for inside in (True, False) for f in check_pass_quality(robot_code, user_query, inside) if f.hollow}


# The user-facing sentences of the History drawer's "Suggestion" block, one per
# hollow shape. FRAGILE_NUMERIC_ID has none: that green is true, so it is never shown.
_SUGGESTION_TEXT_LIMIT = 40  # check_pass_quality already cuts a literal's detail to this
_SUGGESTION_SENTENCES = {
    READ_NOT_PERFORMED: ("The request asks to get a value, and this test does not read one. "
                         "Consider adding a read step."),
    SELECT_CHECK_CANNOT_FAIL: ("The check reads the whole dropdown's text, which lists every option. "
                               "Consider checking the selected option instead."),
    VERIFY_WITHOUT_ASSERTION: ("The request asks to verify something, and this test never compares "
                               "what it finds with the expected value. Consider adding a check."),
    EMPTY_TEST: "This test only opens the page. Consider adding the steps you need.",
}
_LOCATOR_ANSWER_SENTENCE = ('This test finds the element by its text "{text}". '
                            "If that text can change, consider locating it by position instead.")


def pass_suggestions(robot_code: str, user_query: str | None) -> list[str]:
    """The sentences to show a user about one PASSED test, in SHAPE_ORDER.

    One sentence per hollow shape; EMPTY_TEST, when present, is returned alone
    (an empty test also trips the other shapes). The text in the locator sentence
    is the checker's detail, which it cuts at 40 characters: a detail of that
    length is treated as cut and shown with an ellipsis. Pure, like the checker.
    """
    findings = [f for f in check_pass_quality(robot_code, user_query) if f.hollow]
    if any(f.shape == EMPTY_TEST for f in findings):
        return [_SUGGESTION_SENTENCES[EMPTY_TEST]]
    sentences = []
    for finding in findings:
        if finding.shape == READ_LOCATOR_IS_THE_ANSWER:
            text = finding.detail
            if len(text) >= _SUGGESTION_TEXT_LIMIT:
                text = text[:_SUGGESTION_TEXT_LIMIT] + "…"
            sentences.append(_LOCATOR_ANSWER_SENTENCE.format(text=text))
        else:
            sentences.append(_SUGGESTION_SENTENCES[finding.shape])
    return sentences
