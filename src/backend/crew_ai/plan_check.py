"""Does the written test hold what the plan asked for? Pure text checks beside the dryrun gate.

`robot --dryrun` cannot see a dropped step, a dropped check or a misspelt variable: the first two pass on any page, the
last one shows only when the test runs. Six questions, each answered from the test, the plan and the request alone:
  - unset_names: does every variable the test reads get a value somewhere?
  - dropped_steps: does the test use the locator of every element that was found?
  - missing_checks: does every value the plan wants checked stand in a check line, its variables resolved?
  - lost_tab_lines: does the test hold every line that moves it to another browser tab?
  - checks_nothing: does the test of a request that says "check" or "Expected:" compare anything at all?
  - unused_texts: does the test of a written test case use every text it reads?
Silence means "nothing to say", never "the test is right": what this module cannot read is no finding, because a finding
costs a model call, and a check nobody asked for breaks a right test. `only_adds` judges the repair a finding led to.

The test is read with the pass checker's reader (`pass_quality._parse`): this module judges, it never edits. A row
without a value counts as set here; `robot_code_normalizer.drop_empty_names` takes away the one a check would read.

Referenced by: src/backend/services/dryrun_service.py (validate_and_repair).
Depends on: src/backend/core/pass_quality.py (the reader), src/backend/crew_ai/element_identification.py (which keyword
clicks, types, selects or reads), src/backend/crew_ai/robot_code_normalizer.py (which keywords take an expression).
"""

import ast
import logging
import re
from collections import Counter
from typing import NamedTuple

from src.backend.core.pass_quality import (
    _ASSIGN,
    _READERS,
    _REPOINTING_KEYWORDS,
    _SHOULD,
    _VERIFY_Q,
    VERIFY_WITHOUT_ASSERTION,
    _cells,
    _is_assertion,
    _keyword_key,
    _parse,
    _resolve,
    _split_calls,
    _squash,
    _Statement,
    _targets,
    _used_variables,
    _var_key,
    UNREAD_TEXT_MESSAGE,
    check_pass_quality,
    expectations,
    norm_locator,
)
from src.backend.crew_ai.element_identification import _NO_TEXT_RE, _STATE_WORDS, action_for_keyword, step_needs_locator
from src.backend.crew_ai.robot_code_normalizer import _EXPRESSION_KEYWORDS, _bare_variable_names, any_row_loops

logger = logging.getLogger(__name__)


class PlanMiss(NamedTuple):
    """One thing the plan asked for that the test does not hold. `kind` is for the log. `text` is for the repair call: it
    quotes the plan's own words (a stored secret only as its `{{NAME}}`), so it is never logged."""

    kind: str
    text: str


# ---------------------------------------------------------------------------
# 1. Every variable that is read has a value
# ---------------------------------------------------------------------------

# Robot Framework's own variables (user guide, "Built-in variables").
_BUILT_IN_NAMES = frozenset(_squash(name) for name in (
    "EMPTY", "SPACE", "CURDIR", "TEMPDIR", "EXECDIR", "True", "False", "None", "null", "OPTIONS", "TEST NAME",
    "TEST TAGS", "TEST DOCUMENTATION", "TEST STATUS", "TEST MESSAGE", "PREV TEST NAME", "PREV TEST STATUS",
    "PREV TEST MESSAGE", "SUITE NAME", "SUITE SOURCE", "SUITE DOCUMENTATION", "SUITE METADATA", "SUITE STATUS",
    "SUITE MESSAGE", "KEYWORD STATUS", "KEYWORD MESSAGE", "LOG LEVEL", "OUTPUT FILE", "LOG FILE", "REPORT FILE",
    "DEBUG FILE", "OUTPUT DIR"))
_READ_NAME_RE = re.compile(r"(?<!\\)[$@&]\{([^{}]+)\}")
_WHOLE_NAME_RE = re.compile(r"\\?[$@&]\{?([^{}]+)\}?\s*=?")


def _base_name(name: str) -> str:
    """The variable behind `x.attr`, `x['k']`, `x + 1` or `x: int`; "" for a number or a sign (`${5}`, `${/}`)."""
    match = re.match(r"\s*([^\W\d][\w ]*)", name)
    return _squash(match.group(1)) if match else ""


def _reads(cell: str, expression: bool) -> list[tuple[str, str]]:
    """(name, as written) of every variable a cell reads; `$x` counts in an expression only."""
    found = [(name, f"${{{name}}}") for name in _READ_NAME_RE.findall(cell)]
    return found + [(name, f"${name}") for name in _bare_variable_names(cell)] if expression else found


def _set_beyond_a_body(robot_code: str, statements: list[_Statement]) -> set[str]:
    """The names `Set Test Variable` and its kin, `[Arguments]` and a keyword's own name set."""
    rows = [(raw[:1].isspace(), _cells(raw)) for raw in robot_code.splitlines()]
    named = [" ".join(cells if indented else cells[:1]) for indented, cells in rows
             if cells and (not indented or _squash(cells[0]) == "[arguments]")]
    names = {_base_name(name) for text in named for name in _READ_NAME_RE.findall(text)}
    for statement in statements:
        cells = (statement.keyword, *statement.args)
        names |= {_base_name(match.group(1)) for before, cell in zip(cells, cells[1:])
                  if _squash(before).endswith(_REPOINTING_KEYWORDS) and (match := _WHOLE_NAME_RE.fullmatch(cell))}
    return names


def _set_in(statement: _Statement) -> set[str]:
    """The names one line sets: its own targets, and those inside a one-line IF (`${x}=`, or `${x}` after the
    condition)."""
    inner = [arg for at, arg in enumerate(statement.args)
             if arg.endswith("=") or (at and statement.keyword in ("if", "else if")) or statement.keyword == "else"]
    return {_base_name(match.group(1)) for cell in (*_targets(statement), *inner)
            if (match := _WHOLE_NAME_RE.fullmatch(cell))}


def unset_names(robot_code: str) -> list[str]:
    """The variables a test reads that nothing sets, as written. A name counts as set wherever its test or keyword sets
    it (a loop, a teardown): the order is not judged. [] for a file that imports variables or keywords from another."""
    if any(cells and _squash(cells[0]) in ("resource", "variables") for cells in map(_cells, robot_code.splitlines())):
        return []
    variables, statements = _parse(robot_code)
    known = _BUILT_IN_NAMES | set(variables) | _set_beyond_a_body(robot_code, statements)
    set_in: dict[int, set[str]] = {}
    for statement in statements:
        set_in.setdefault(statement.body, set()).update(_set_in(statement))
    found: dict[str, str] = {}
    for statement in statements:
        for at, cell in enumerate(statement.args):
            for name, shown in _reads(cell, at == 0 and _squash(statement.keyword) in _EXPRESSION_KEYWORDS):
                base = _base_name(name)
                if base and not {base, _squash(name)} & (known | set_in[statement.body]):
                    found.setdefault(base, shown)
    return list(found.values())


# ---------------------------------------------------------------------------
# 2. Every found element is used
# ---------------------------------------------------------------------------

# A key goes to whatever has the focus, so a test may press it without naming the element; a check of a value names none.
_NO_ELEMENT_STEPS = ("press key", "keyboard ", "should ")
# These lines run the keyword that stands in their cells.
_RUNNERS = ("if", "else if", "else", "run keyword", "wait until keyword succeeds")
_OWN_KEYWORDS_RE = re.compile(r"^\*+ *keywords?\b", re.IGNORECASE | re.MULTILINE)


# A test may take a step with its neighbour: a tick with a click, a hover or an upload with a keyword no table here knows
# (`Mouse Move Relative To`, `Promise To Upload File`), which counts as a read.
_KIND_OF = {"check": "click", "uncheck": "click", "hover": "get_text", "upload": "get_text"}


def _kind(keyword: str) -> str:
    """Click, input, select or get_text: what a plan step and the line that takes it have in common."""
    action = "click" if _keyword_key(keyword) == "download" else action_for_keyword(keyword)  # click_to_download writes a Click for it
    return _KIND_OF.get(action, action)


def _step_keyword(step: dict) -> str:
    return _keyword_key(str(step.get("keyword") or ""))


def _locators_for(step: dict, steps: list[dict]) -> set[str]:
    """The locators a line may use for this step: its own, and for a read those of the plan's other reads with the same
    description. Two checks with different texts have an element each (build_elements), their steps read alike, and a test
    that makes both checks on one of them leaves nothing out."""
    name = step.get("element_description")
    if not name or action_for_keyword(_step_keyword(step)) != "get_text":
        return {step["locator"]}
    return {address for other in steps if other.get("locator") and other.get("element_description") == name
            and action_for_keyword(_step_keyword(other)) == "get_text"
            for address in (other["locator"], other.get("gone_address")) if address}


def _locator_text(text: str) -> str:
    """A locator without what a Robot cell or another spelling adds: escapes, quotes, spaces, a `css=` or `xpath=`."""
    return re.sub(r"(?<![\w-])(?:css|xpath)=|\$\{SPACE\}|[\\\s\"']", "", text)


def _holds(statement: _Statement, locator: str, variables: dict[str, str]) -> bool:
    """True when one of the statement's cells holds the locator, alone or in a longer one (a chain, a frame prefix)."""
    forms = {_locator_text(locator)}
    key = norm_locator(locator)
    if key.startswith("id="):
        forms |= {key, f"#{key[3:]}", f"[{key}]", f"@{key}"}
    texts = [_locator_text(_resolve(arg, variables)) for arg in statement.args]
    return any(re.search(rf"(?<![\w-]){re.escape(form)}(?![\w-])", text) for text in texts for form in forms)


def _runs_a_keyword(statement: _Statement) -> bool:
    return statement.keyword in _RUNNERS or statement.keyword.startswith("run keyword")


def dropped_steps(robot_code: str, steps: list[dict]) -> list[dict]:
    """The plan steps the test left out: no line uses the step's found locator, and the test has fewer lines of that kind
    (click, type, select, read) than the plan has steps.

    The second half is what keeps a right test right: a writer that saw a wrong locator (one book of 20 for a count, a
    row for the link in it) and wrote another has that line. A row in *** Variables *** that nothing reads is no use, nor
    is a read of the element for a step that acts on it, nor the other way round. A Tom Select step may use the
    `<select>` its box stands for.
    """
    variables, statements = _parse(robot_code)
    prefixed = any(statement.keyword == "set selector prefix" for statement in statements)
    lines = [statement for statement in statements if not statement.keyword.startswith(_NO_ELEMENT_STEPS)]
    own_keywords = _OWN_KEYWORDS_RE.search(robot_code)
    planned = [step for step in steps if step.get("found") and step.get("locator")
               and not _step_keyword(step).startswith(_NO_ELEMENT_STEPS)]
    asked = Counter(_kind(step["keyword"]) for step in planned)
    written = Counter(_kind(line.keyword) for line in lines
                      if line.args and step_needs_locator({"keyword": line.keyword, "element_description": "any"}))
    dropped = []
    for step in planned:
        kind = _kind(step["keyword"])
        locators = [locator.split(">>>")[-1] if prefixed else locator for locator in _locators_for(step, planned)]
        if step.get("select_id"):
            locators.append(f"id={step['select_id']}")
        may_do = [line for line in lines if own_keywords or _runs_a_keyword(line) or (
            _kind(line.keyword) == "get_text" if kind == "get_text"
            else not line.keyword.startswith(("get ", "wait for ")))]
        if written[kind] < asked[kind] and not any(
                _holds(line, locator, variables) for line in may_do for locator in locators):
            dropped.append(step)
    return dropped


# ---------------------------------------------------------------------------
# 3. Every value to check stands in a check line
# ---------------------------------------------------------------------------

# Steps whose value is what the element must show. Not Get Attribute, Get Property or Get Classes: theirs may be the
# attribute's name, or a state word the writer replaces with the class it saw.
_TEXT_STEPS = ("get text", "get texts", "get element count", "get selected options", "get title", "get url")
_STATE_STEPS = ("wait for elements state", "get element states", "get state")
# A state, a loose word for one ("gone", "not visible"), whatever holds a state's name ("ENABLED", "visible (30s)") or a time
# ("10s"): only another value with a capital, a number or a sign is a text.
_STATE_VALUE_RE = re.compile(rf"[a-z ,|]*|(?i:(?:(?:{'|'.join(sorted(_STATE_WORDS))}|not|and|or|state|timeout|true"
                             r"|[\d.]+ *(?:ms|[smh]|sec\w*|min\w*|hours?))\b[ ,|=:()]*)+)",
                             re.ASCII)
_SELECT_PREFIX_RE = re.compile(r"(?:label|value|text|index)(?:\s+|\s*[=:]\s*)")
# They hide a failed check instead of failing the test.
_CATCHERS = ("run keyword and ignore error", "run keyword and return status", "run keyword and warn on failure")
# A run of backslashes is tried from its first one only: from each, 30,000 of them took 2 seconds.
_NOT_A_WORD_RE = re.compile(r"[$@&]\{[^{}]*\}|\$[A-Za-z_]\w*|(?<!\\)\\+[a-zA-Z]")
_WORD_RE = re.compile(r"\d+(?:\.\d+)?|[^\W\d_]+")
_QUOTED_IN_RE = re.compile(r"(['\"])([^'\"]+)\1\s+(?:not\s+)?in\b")


def _words(text: str) -> set[str]:
    """The words and numbers of a text, a pattern or an expression, without its variables: `₹1,299.00` and `== 1299`
    hold the same number, `Order[^\\\\S\\\\r]+placed` the same words as `Order placed`."""
    text = _NOT_A_WORD_RE.sub(" ", text).replace("\\", "").replace("[.]", ".")
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    return {str(float(word)) if word[0].isdecimal() else word for word in _WORD_RE.findall(text.casefold())}


def _compared_words(expression: str) -> set[str]:
    """The words of the texts and numbers a condition compares with. 0 and 1 do not count: `len(x) > 0` has many other
    spellings. A condition that is no Python gives only its `'text' in` / `'text' not in` parts."""
    python = re.sub(r"[$@&]?\{[\w ]*\}|\$[A-Za-z_]\w*", "_", expression)
    try:
        tree = ast.parse(re.sub(r"\$\{(.*?)\}", r"\1", python).strip(), mode="eval")
    except (SyntaxError, ValueError):
        values = [match.group(2) for match in _QUOTED_IN_RE.finditer(python)]
    else:
        sides = [side for node in ast.walk(tree) if isinstance(node, ast.Compare) for side in (node.left, *node.comparators)]
        values = [side.value for side in sides if isinstance(side, ast.Constant) and side.value not in (0, 1, None)]
    return {word for value in values for word in _words(str(value))}


def _wanted_words(step: dict) -> set[str]:
    """The words a check of this plan step must hold; empty when it checks no text this module can name."""
    if step.get("dialog_message"):  # of a popup (element_identification._named_checks)
        return _words(step["dialog_message"])
    if step.get("jump_address"):  # the test asks for the last piece only (element_identification._jump_addresses)
        return _words(step["jump_address"])
    keyword = _step_keyword(step)
    if keyword == "wait for elements state" and not _STATE_VALUE_RE.fullmatch(str(step.get("value") or "").strip()):
        return _words(str(step["value"]))  # "wait until it reaches 100%": the keyword cannot say it, a text check must
    if keyword not in _TEXT_STEPS and not keyword.startswith("should "):
        return set()
    if step.get("condition_expression"):
        return _compared_words(str(step["condition_expression"]))
    value = _SELECT_PREFIX_RE.sub("", str(step.get("value") or "").strip(), count=1)
    # A read whose description asks for no check names what it reads: "Get the product name", value `Product Name`.
    names_only = keyword in _TEXT_STEPS or re.fullmatch(r"[a-z]+", value)
    if _NO_TEXT_RE.fullmatch(value) or (names_only and not _VERIFY_Q.search(str(step.get("step_description")))):
        return set()
    return _words(value)


def _check_lines(statements: list[_Statement], plan_branches: bool) -> list[_Statement]:
    """The lines that can fail on what the page shows. A condition alone decides, it checks nothing: it counts when it
    runs a check or a `Fail`, or when the plan itself branches (there the value decides which step runs)."""
    statements = [call for statement in statements for call in _split_calls(statement) or [statement]]
    failing = {statement.body for statement in statements if statement.keyword == "fail"}

    def is_check(statement: _Statement) -> bool:
        if statement.keyword in _CATCHERS:
            return False
        if not _runs_a_keyword(statement):
            return _is_assertion(statement) or statement.keyword == "get state"  # no such keyword: the dryrun says so
        return (plan_branches or (statement.body in failing and statement.keyword in ("if", "else if"))
                or any(re.match(r"(?:fail$)|(?:.*\bshould\b)", _keyword_key(arg)) for arg in statement.args))
    return [statement for statement in statements if is_check(statement)]


def _is_page_read(statement: _Statement) -> bool:
    return statement.keyword.startswith((*_READERS, "get element"))


def _checked_words(checks: list[_Statement], statements: list[_Statement], variables: dict[str, str]) -> set[str]:
    """The words of the check lines and of the lines that fill the variables they read (a `Set Variable`, a list, a
    loop's items), up to the read from the page. A locator in a check line counts: `text=Order placed` visible is a check
    of that text. A `msg=` says nothing about it."""
    lines, names = list(checks), set()
    for line in lines:  # grows while it is read
        new = _used_variables(line.args) - names
        names |= new
        lines += [statement for statement in statements if statement not in lines and not _is_page_read(statement)
                  and new & {_var_key(cell) for cell in _targets(statement)}]
    return {word for line in lines for arg in line.args if not arg.startswith("msg=")
            for word in _words(_resolve(arg, variables))}


def _checks_of(locators: set[str], checks: list[_Statement], statements: list[_Statement],
               variables: dict[str, str]) -> list[_Statement]:
    """The check lines that read an element with one of these locators: they name it, or a variable filled from it."""
    def names_it(statement: _Statement) -> bool:
        return any(_holds(statement, locator, variables) for locator in locators)

    filled: set[str] = set()
    before = -1
    while len(filled) > before:
        before = len(filled)
        filled |= {_var_key(cell) for statement in statements for cell in _targets(statement)
                   if filled & _used_variables(statement.args) or names_it(statement)}
    return [check for check in checks if filled & _used_variables(check.args) or names_it(check)]


def _row_loops(robot_code: str) -> list[_Statement]:
    """For each loop that looks for one text in all rows and is asserted below (any_row_loops), its flag as filled by the
    comparison and by the read of the rows: `${found}` is True because of the `Should Contain`, not of the
    `Set Variable    ${True}`. Two lines, because the words of the locator are no checked text. No other flag is followed
    through an IF: which condition decides it takes a run to know."""
    return [_Statement((), keyword, (arg,), targets=(flag,)) for flag, locator, text in any_row_loops(robot_code)
            for keyword, arg in (("should contain", text), ("get elements", locator))]


def missing_checks(robot_code: str, steps: list[dict]) -> list[dict]:
    """The plan steps whose check the test left out.

    A text step is a miss when no check line holds its words AND its element has fewer check lines than the plan has
    checks for it (a `Should …` step names no element: the whole test is counted). The second half is what keeps a value
    that only describes the text ("today's date"), or one written another way, from being asked for: there a check
    stands. So a check with a wrong text is not seen here; it fails when the test runs. A visibility step is a miss when
    no line checks a state of its element, counted the same way. Left out: steps on an element that was not found, values
    that name what to read (`product_price`, `label`; any value of a read whose description has no verify word, so a plan
    in another language too), and files with their own keywords (the check may sit in there).
    """
    if _OWN_KEYWORDS_RE.search(robot_code):
        return []
    variables, statements = _parse(robot_code)
    checks = _check_lines(statements, any(step.get("condition_type") or step.get("condition_value") for step in steps))
    states = [check for check in checks if check.keyword in _STATE_STEPS]
    texts = [check for check in checks if check not in states and check.keyword != "should not be empty"]
    statements = statements + _row_loops(robot_code)
    held = _checked_words(checks, statements, variables)
    planned = [(step, words, _step_keyword(step) in _STATE_STEPS and not words) for step in steps if step.get("found") is not False
               for words in [_wanted_words(step)]]
    missing = []
    for step, words, state in planned:
        locator = step.get("locator")
        if not locator if state else not words or words <= held:
            continue
        locators = _locators_for(step, [other for other, _, _ in planned]) if locator else set()
        asked = sum(1 for other, other_words, other_state in planned if (other_words or (state and other_state))
                    and (not locator or other.get("locator") in locators))
        if state and _checks_of(locators, states, statements, variables):
            continue
        candidates = checks if state else texts
        if len(_checks_of(locators, candidates, statements, variables) if locator else candidates) < asked:
            missing.append(step)
    return missing


def _number_behind(step: dict) -> str:
    """The number a check's sentence ends with, right behind the value: "contains Clark Evans, 18", value "Clark Evans". ""
    for any other: only there is it plain that the number is a part of the text. "The first 3 rows", "within 5 seconds",
    "step 2" and "Report 2026" have other words around the number, or no comma."""
    value = " ".join(str(step.get("value") or "").split())
    said = " ".join(str(step.get("step_description") or "").split())
    if (not value or step.get("found") is False or any(step.get(key) for key in ("condition_expression", "condition_type", "loop_type"))
            or _step_keyword(step) not in ("get text", "should contain") or not _VERIFY_Q.search(said) or not _wanted_words(step)):
        return ""
    match = re.search(rf"(?<!\w){re.escape(value)}['\"”’]?(?:,| and|, and) ['\"“‘]?(\d+(?:[.,]\d+)*)['\"”’]?[.!]?$", said, re.IGNORECASE)
    return match[1] if match else ""


def lost_numbers(robot_code: str, steps: list[dict]) -> list[tuple[dict, str]]:
    """The checks whose sentence ends with a number (_number_behind) that stands in no value of the plan and nowhere in the
    test: "Clark Evans" is compared, the 18 is lost. Any 18 in the test, in a locator too, counts as an answer: a finding
    costs a model call."""
    if _OWN_KEYWORDS_RE.search(robot_code):
        return []
    held = _words(robot_code.replace("${", " ").replace("}", " ")).union(*(
        _words(str(step.get(key) or "")) for step in steps for key in ("value", "condition_expression", "condition_value")))
    return [(step, number) for step in steps if (number := _number_behind(step)) and not _words(number) <= held]


# The element types of browser-service that hold the words and the number both. A name alone may stand in any other: there the
# number would be asked of a text that never has it.
_HOLDS_MORE = frozenset({"table-row", "tr", "list-item", "li", "table", "tbody"})


def numbers_to_check(robot_code: str, steps) -> tuple[tuple[str, str, str], ...]:
    """`(address, value, number)` of each lost number of a row, for robot_code_normalizer.check_lost_numbers."""
    return tuple((step["locator"], str(step["value"]), number) for step, number in lost_numbers(robot_code, list(steps))
                 if step.get("locator") and step.get("element_type") in _HOLDS_MORE)


# ---------------------------------------------------------------------------
# 4. Every line that moves the test to another browser tab is there
# ---------------------------------------------------------------------------

def lost_tab_lines(robot_code: str, steps: list[dict]) -> list[dict]:
    """The plan's `Switch Page` steps with a `line` (element_identification._switch_tabs) the test does not hold. Where
    a line stands is not judged."""
    written = [line.call.args for line in _lines(robot_code) if line.call.keyword == "switch page"]
    lost = []
    for step in steps:
        if step.get("line"):
            args = _tab_line_args(step)
            if args in written:
                written.remove(args)
            else:
                lost.append(step)
    return lost


def _tab_line_args(step: dict) -> tuple[str, ...]:
    return _lines(f"    {step['line']}")[0].call.args


# ---------------------------------------------------------------------------
# 5. A request that says "check" gets a test that can fail
# ---------------------------------------------------------------------------

def checks_nothing(robot_code: str, steps: list[dict], query: str) -> bool:
    """The pass checker's VERIFY_WITHOUT_ASSERTION, asked before the test is handed over: here it can still be mended. Not
    for a test with an element that was not found, which cannot pass, nor for one that fails on an empty text
    (check_unread_texts) or when what it waits for does not come (a download, a dialog, an answer of the server), nor for one
    that reads nothing: "confirm the order" may be a click, and a check would need an address nobody proved.
    `Wait For All Promises` waits for nothing in a test without a `Promise To`."""
    lines = _parse(robot_code)[1]
    idle = {"wait for load state"}
    if not any(line.keyword.startswith("promise to") for line in lines):
        idle.add("wait for all promises")
    if UNREAD_TEXT_MESSAGE in robot_code or any(step.get("found") is False for step in steps) or any(
            line.keyword.startswith("wait for") and line.keyword not in idle for line in lines) or not any(
            line.keyword.startswith("get ") and line.assigned for line in lines):
        return False
    return any(finding.shape == VERIFY_WITHOUT_ASSERTION for finding in check_pass_quality(robot_code, query))


# ---------------------------------------------------------------------------
# 6. Every text a written test case has the test read is used
# ---------------------------------------------------------------------------

def unused_texts(robot_code: str, query: str) -> list[str]:
    """The variables filled by a `Get Text` that no other line names, in the test of a request that says what it expects
    (`Expected:`): the names of both products were read, and "exactly these two are listed" was never checked. A log line
    counts as a use, and so does our own line that wants a text not to be empty."""
    if not expectations(query) or _OWN_KEYWORDS_RE.search(robot_code):
        return []
    lines = [line for line in _lines(robot_code) if line.section in ("testcases", "testcase", "tasks", "task")]
    reads = [line for line in lines if line.call.keyword == "get text" and len(line.call.args) == 1 and line.call.targets]
    return [read.call.targets[0].rstrip(" =") for read in reads
            if not any(_base_name(read.call.targets[0].strip("$@ ={}")) in line.names for line in lines if line is not read)]


# ---------------------------------------------------------------------------
# All six, in words for the repair call
# ---------------------------------------------------------------------------

# A stored secret in a plan value, as the chain writes it into a test.
_SECRET_RE = re.compile(r"%\{?NLRF_SECRET_(\w+)\}?")


def plan_misses(robot_code: str, steps, query: str = "") -> list[PlanMiss]:
    """What the plan asked for that the test does not hold: names, steps, checks; without a missing check of the plan also
    any check at all, when the request (`query`) wants one. [] without a plan or a test. Never raises: a reader that fails
    says nothing (one WARNING)."""
    steps = list(steps or ())
    if not steps or not (robot_code or "").strip():
        return []

    def shown(step: dict) -> str:  # the step in the plan's words, and where it stands
        at = next(i for i, other in enumerate(steps) if other is step)
        after = f", right after \"{steps[at - 1].get('step_description')}\"" if at else ""
        return f"\"{step.get('step_description')}\" (keyword {step.get('keyword')}{after})"

    try:
        misses = [
            *(PlanMiss("name without a value", f"The test reads {name}, and nothing ever gives it a value. Write the "
                       "variable that was meant, or give it its value.") for name in unset_names(robot_code)),
            *(PlanMiss("dropped step", f"The test leaves out the step {shown(step)}. Its element has the locator "
                       f"{step['locator']}" + (f" and its value is {step['value']}" if step.get("value") else "")
                       + ". Add the step in that place.") for step in dropped_steps(robot_code, steps)),
            *(PlanMiss("missing check", f"The test does not make the check of the step {shown(step)}. What it must check: "
                       f"{step.get('condition_expression') or step.get('value') or 'the element is visible'}. Add the check "
                       + ("on what `Wait For` of a `Promise To    Wait For Alert` returns: the message." if step.get("dialog_message")
                          else "right after the element is read.")) for step in missing_checks(robot_code, steps)),
            *(PlanMiss("missing check", f"The test checks only a part of the step {shown(step)}: the number {number} is not checked. "
                       "Add a check of it right after the other one, on the same text.") for step, number in lost_numbers(robot_code, steps)),
            *(PlanMiss("lost tab line", f"The test leaves out the step {shown(step)}. Its whole line is `{step['line']}`. "
                       "Add this line in that place, as it is.") for step in lost_tab_lines(robot_code, steps)),
        ]
        if not any(miss.kind == "missing check" for miss in misses) and checks_nothing(robot_code, steps, query):
            misses.append(PlanMiss("test without a check", "The test compares nothing, so it passes whatever the page shows. The "
                                   f"request is \"{query.strip()}\". Add the check it asks for, on the values the test reads, "
                                   "right after they are read."))
        elif not any(miss.kind == "missing check" for miss in misses):
            misses += [PlanMiss("unused text", f"The test reads a text into {name} and never uses it. The request expects: "
                                f"\"{' '.join(expectations(query))}\". When that says something about this text, add the check right after "
                                "the last text it needs is read; it may be a comparison with another text of the test. Never guess a value: compare only "
                                "with what the request names or the test reads. When it says nothing "
                                f"about it, or not what it must be, add `Log    {name}` and no check.") for name in unused_texts(robot_code, query)]
        return [miss._replace(text=_SECRET_RE.sub(r"{{\1}}", miss.text)) for miss in misses]
    except Exception:
        logger.warning("Plan check: skipped, it raised (signal: plan-check-failed)", exc_info=True)
        return []


def summary(misses: list[PlanMiss]) -> str:
    """`2 missing check, 1 dropped step`: what a log line may say about them."""
    return ", ".join(f"{count} {kind}" for kind, count in Counter(miss.kind for miss in misses).items())


# ---------------------------------------------------------------------------
# The repair: it adds what was missing and changes nothing else
# ---------------------------------------------------------------------------

_ANY_NAME_RE = re.compile(r"([$@&]\{[^{}]+\}|\$[A-Za-z_]\w*)")

# What a repair may add to a test, beside every `Get ...`, `Should ...` and `Convert To ...`. An allowlist: any other keyword
# may end the test, run another one or move the page, and what stood below it no longer checks what it did.
_HARMLESS = frozenset({
    "set variable", "set variable if", "evaluate", "create list", "create dictionary", "append to list", "catenate",
    "format string", "replace string", "replace string using regexp", "remove string", "remove string using regexp",
    "strip string", "split string", "split to lines", "fetch from left", "fetch from right", "wait for elements state",
    "convert date", "subtract date from date", "add time to date", "subtract time from date",
    "wait for condition", "wait for load state", "scroll to element", "log", "log to console", "sleep", "no operation",
    "take screenshot", "[documentation]"})
_LOOP_ENDS = ("break", "continue", "exit for loop", "exit for loop if", "continue for loop", "continue for loop if")


class _Line(NamedTuple):
    """One line of a test file with its `...` lines; `blocks`: where the blocks it stands in (or ends) begin."""

    text: str
    section: str  # the name of the section it stands in, squashed
    call: _Statement
    blocks: tuple[int, ...]
    names: set[str]  # the names it reads or sets


def _lines(code: str) -> list[_Line]:
    rows: list[tuple[str, list[str]]] = []
    for raw in code.splitlines():
        cells = _cells(raw)
        if cells and cells[0] == "..." and rows:
            rows[-1][1].extend(cells[1:])
        elif cells:
            rows.append((raw[:len(raw) - len(raw.lstrip())], cells))
    lines, section, blocks = [], "", ()
    for at, (indent, cells) in enumerate(rows):
        section = _squash(cells[0].strip("* ")) if cells[0].startswith("*") else section
        first = next((n for n, cell in enumerate(cells) if not _ASSIGN.match(cell)), 0)
        call = _Statement((), _keyword_key(cells[first]), tuple(cells[first + 1:]), 0, tuple(cells[:first]))
        blocks = blocks if indent else ()
        names = {_base_name(name) for cell in cells for name, _ in _reads(cell, True)}
        lines.append(_Line(indent + "    ".join(cells), section, call, blocks, names))
        if call.keyword in ("for", "while", "try", "group") or (call.keyword == "if" and len(call.args) == 1):
            blocks = (*blocks, at)
        elif call.keyword == "end":
            blocks = blocks[:-1]
    return lines


def _named(line: _Line) -> str:
    """The line for a log: its keyword alone, or the name of a Variables row. Any other cell may hold a typed text or a password."""
    return line.call.targets[0] if line.section == "variables" and line.call.targets else line.call.keyword


def _acts(keyword: str) -> bool:
    return keyword.startswith("keyboard ") or action_for_keyword(keyword) != "get_text"


def _takes_an_action(call: _Statement) -> bool:
    wrapped = call.args if call.keyword.startswith(("if", "run keyword", "wait until keyword")) else ()
    return any(map(_acts, (call.keyword, *map(_keyword_key, wrapped))))


def _first_harmful(lines: list[_Line], old: set[int], before: str, steps, unset: set[str]) -> str | None:
    """The first added line (its place is not in `old`) that can switch off, skip, repeat or change what an old line does:
    all but an allowlist. None when there is none. An IF or a FOR only as a whole new block; a name of an old line keeps its value; an action only for a step
    that was left out, or while the test takes fewer actions than the plan; Close Browser only behind every old line.
    shortcut: beside a step that was left out a stray action passes too, and an unset name may be filled with the very text
    its check expects; upgrade on a real repair that does it."""
    old_names = set().union(*(lines[at].names for at in old)) - unset
    own_keywords = {_squash(line.text) for line in lines if line.section.startswith("keyword")}
    lost = [step for step in dropped_steps(before, steps) if _kind(_step_keyword(step)) != "get_text"]
    lost_tabs = [step["line"] for step in lost_tab_lines(before, steps)]
    scripts = list(lost)  # each lost tab line and each lost step allows one added line
    may_act = (not steps or bool(lost)
               or sum(line.text[:1].isspace() and _takes_an_action(line.call) for line in lines) <= sum(_acts(_step_keyword(step)) for step in steps))

    def may_be_added(at: int) -> bool:
        text, section, call, blocks, _ = lines[at]
        keyword = call.keyword
        sets = {_base_name(name.lstrip("$@&{")) for name in (call.args[:1] if keyword == "append to list" else _targets(call))}
        if not text[:1].isspace():
            return text.startswith("***") and section in ("variables", "settings") or (
                section == "variables" and bool(call.targets) and not sets & (old_names | _BUILT_IN_NAMES)) or (
                section == "settings" and re.fullmatch(r"library {4}(string|collections|datetime)", text.lower()) is not None)
        inside = [lines[block].call.keyword for block in blocks if block not in old]
        if keyword == "switch page":  # before the names: going there, back and there again sets `${tab_1}` twice
            if section != "testcases" or inside or text.strip() not in lost_tabs:
                return False
            lost_tabs.remove(text.strip())
            return True
        if section != "testcases" or sets & old_names or _squash(keyword) in own_keywords:
            return False
        if keyword in ("else", "else if", "end"):
            return blocks[-1:] != () and blocks[-1] not in old
        if keyword in _LOOP_ENDS:
            return "for" in inside
        if keyword == "evaluate javascript":  # the prompt's way to pick or to type where no keyword can
            meant = next((step for step in scripts if any(
                _holds(call, locator, {}) for locator in (step["locator"], f"id={step.get('select_id')}"))), None)
            if meant:
                scripts.remove(meant)
            return meant is not None
        if _acts(keyword):
            return may_act and "for" not in inside
        return (keyword in _HARMLESS or keyword.startswith(("get ", "convert to ")) or _SHOULD.search(keyword) is not None
                or keyword == "for" or (keyword == "if" and len(call.args) == 1 and not call.targets)
                or (keyword == "fail" and bool(inside)) or (keyword == "close browser" and at > max(old)))

    return next((_named(line) for at, line in enumerate(lines)
                 if not (set(line.blocks) <= old if at in old else may_be_added(at))), None)


def _repeats_an_action(before: str, after: str, steps) -> bool:
    """True when `after` clicks, types into or selects an element of the plan more often than the plan does, and than
    `before` did: a second order. An element the plan does not name is not judged, nor is a `Keyboard Key`: the recipes for
    a drop-down without a `<select>` add a click on the option's text or an Enter for each of them."""
    def key(locator: str) -> str:
        return _locator_text(norm_locator(locator))

    def acts(code: str) -> Counter:
        variables, statements = _parse(code)
        return Counter((_kind(line.keyword), key(_resolve(line.args[0], variables))) for line in statements if line.args)

    planned = Counter((kind, key(step["locator"])) for step in steps
                      if step.get("locator") and (kind := _kind(_step_keyword(step))) != "get_text")
    was, now = acts(before), acts(after)
    return any(now[act] > max(was[act], times) for act, times in planned.items())


def only_adds(before: str, after: str, steps=None) -> bool:
    """True when the repair `after` changed nothing that stood in `before` (what_it_changed)."""
    return not what_it_changed(before, after, steps)


def what_it_changed(before: str, after: str, steps=None) -> str:
    """"" when every line of `before` stands in `after`, in the same order, every added line is a harmless one
    (_first_harmful), and no action of the plan (`steps`) is taken once more than the plan asks. Else what differs first.

    One thing may change: a name nothing sets, where it stands; the rest of its line may not. The spaces between cells,
    comments and blank lines do not count. The indent does.
    """
    steps = steps or ()
    unset = {_base_name(name.lstrip("$@&{")) for name in unset_names(before)}
    lines, old = _lines(after), set()
    unset_rows = {name for name, value in _parse(before)[0].items() if value in ("", "${EMPTY}")}
    left = iter(enumerate(lines))
    for line in _lines(before):
        form = "".join(".+" if at % 2 and _base_name(part.lstrip("$@&{")) in unset else re.escape(part)
                       for at, part in enumerate(_ANY_NAME_RE.split(line.text)))
        place = next((at for at, other in left if other.section == line.section and re.fullmatch(form, other.text)), None)
        if place is None:
            return f"is gone or changed: {_named(line)}"
        old.add(place)
    if (harmful := _first_harmful(lines, old, before, steps, unset | unset_rows)) is not None:
        return f"may not be added: {harmful}"
    return "takes an action of the plan once more" if _repeats_an_action(before, after, steps) else ""
