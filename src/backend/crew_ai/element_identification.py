"""Deterministic element→step hand-off (Task 16).

Replaces the element-identifier LLM agent. The pipeline is now:

    Planner (LLM) → build_elements()/extract_plan_url() → ONE
    batch_browser_automation call → merge_locators() → Assembler (LLM)

Every job the old agent did is a mechanical rule, ported here as code:
  - which steps need locators: keyword whitelist (step_needs_locator)
  - the target URL: the Open Browser / New Page step's value (extract_plan_url); one that is
    the request's own address spoilt is put right (_open_the_requests_address)
  - element descriptions: element_description VERBATIM, with the single
    FORM_ELEMENT_HANDLING exception (rewrite_form_description)
  - keyword→action mapping (action_for_keyword)
  - a key press that names no element goes to the field the step before it typed into (_name_the_pressed_element)
  - dedup by identical element_description (build_elements); two checks of one description with different texts stay apart
  - `then`: the steps right after an element that browser-service does not perform, in words (_Following)
  - `shows`: the text a check expects its element to show (_expected_text); when browser-service saw it there in another
    form (a title above its author, 1101 with its base), that form goes beside the steps, into `plan_steps` (_forms_on_the_page)
  - `expects_count`: how many elements a check expects (_count_check); when browser-service proved that the page holds
    another number, that one goes into the merged steps (_page_counts), never into the elements sent
  - `option_label`: the page's own words of the option a select step picked ("Set to 75%" for the plan's "75%"); they go
    into the merged steps, into the select step and the later checks of that dropdown (_use_option_labels)
  - `wants_text`: the step checks a message and the request does not say its words (page_words.py); the words the page
    showed go beside the steps too, into `plan_steps` (_page_words)
  - the `group` mark: may an element's locator match several elements (_is_group)
  - user_query: the user's original query, verbatim (identify_elements)
  - merge: staple the FULL locator_mapping contract onto each step
    (merge_locators) — locator, element_type, dropdown/datepicker framework,
    select_id, observed class/aria evidence, stability, all_locators, and
    the ASTPP flags (visibility_filtered / row_anchored /
    row_anchor_ambiguous, present only when True)
  - F1 marks: bs's `changed_by_action` mark and `came_back` flag are
    deliberately NOT stapled onto the steps or IdentifiedElement (the
    Assembler must never see them); they travel BESIDE the steps as the
    `change_waits` list that identify_elements returns (change_waits_from)
  - new tabs: an element found on a page that a click of the plan opened in a new tab gets a `Switch Page` step with
    the whole `line` for the test, and one more for the way back (_switch_tabs)
  - secret fields (#166): each plan typing step on a found field, with the
    NAME of an exact `{{NAME}}` value, also travels BESIDE the steps as
    `secret_fields` (secret_fields) for robot_code_normalizer.link_secret_fields
  - secret typing keywords: a plan Fill Secret / Type Secret step is typed as Fill Text / Type Text (plain_typing_keyword, #229)

Steps arriving from crew._extract_plan_steps are PlanOutput-validated
(fail-fast, pre-browser); merge_locators additionally filters each step to
PlannedStep fields so raw-dict callers with LLM key drift can never crash
the model construction or leak fabricated locator keys.

FAILURE CONTRACT (Task 16 §F, deliberate): tool error OR found:false → the
step gets NO locator → the Assembler's existing placeholder path
(LOCATOR_RULES, Task 12). NO retry,
NO second tool call, NO reformulation. The old LLM once violated its own
call-ONCE rule and returned a fabricated locator for a non-existent element;
this module makes that impossible.

Referenced by: src/backend/crew_ai/crew.py (between the planner and assembler
kickoffs). Depends on: tasks.py models, tools.browser_use_tool (lazily).
"""

import logging
import ntpath
import re
from itertools import pairwise
from typing import Any, Callable, Collection, Sequence
from urllib.parse import urlsplit

import structlog

from src.backend.core.pass_quality import _VERIFY_Q, _verify_clauses
from src.backend.core.secret_scrub import mask_values
from src.backend.core.url_utils import trim_address
from src.backend.crew_ai.page_words import message_checks, message_line, plain, steady_words
from src.backend.crew_ai.robot_code_normalizer import CHOSEN_OPTION, _canon_locator, shown_as

from .tasks import IdentifiedElement, PlannedStep

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Keyword whitelist (port checklist #1)
# ---------------------------------------------------------------------------

# The browser's own dialog (alert, confirm, prompt) is no element of the page; its answer is the step's value.
# The third is no keyword of the library, but plans write it; the dryrun's repair names the right one.
_DIALOG_KEYWORDS = frozenset({"handle future dialogs", "wait for alert", "handle next dialog"})

# Keywords that never target a page element. Exact matches on the normalized
# (lowercased, whitespace-collapsed) keyword.
_NO_LOCATOR_EXACT = _DIALOG_KEYWORDS | frozenset({
    "open browser", "close browser", "close page", "close context",
    "new browser", "new context", "new page", "go to", "go back",
    "keyboard key", "sleep", "log", "evaluate", "take screenshot", "switch page",
})

# Keyword families that never target a page element (assertions on variables,
# window management).
_NO_LOCATOR_PREFIXES = ("should ", "set ", "maximize ", "log ", "run keyword")

# Exact keyword → batch-tool action. These are the keywords the planner
# actually emits (census over logs/crewai.log*); an exact hit means the step
# needs a locator even when element_description is missing (planner defect →
# found:false placeholder, never silently skipped).
_ACTION_EXACT: dict[str, str] = {
    # typing
    "input text": "input", "fill text": "input", "type text": "input",
    "fill secret": "input", "input password": "input",
    # clicking
    "click": "click", "click element": "click", "click button": "click",
    "click link": "click",
    # a box: browser-service reads its state and clicks only when it differs (a click would untick a ticked box)
    "check checkbox": "check", "uncheck checkbox": "uncheck",
    "select checkbox": "check", "unselect checkbox": "uncheck",
    # keyboard on an element — reuses the sibling element when one exists
    # (dedup); standalone it only needs the element focused, so click.
    "press keys": "click", "press key": "click",
    # reading / locate-only
    "get text": "get_text", "get texts": "get_text", "get element": "get_text",
    "get elements": "get_text", "get element count": "get_text",
    "get classes": "get_text", "get attribute": "get_text",
    "get selected options": "get_text", "get state": "get_text",
    "wait for elements state": "get_text",
    # dropdowns
    "select options by": "select", "select options": "select",
    "select options by value": "select", "select options by label": "select",
    "select from list": "select", "select from list by label": "select",
    "select from list by value": "select", "select from list by index": "select",
    # a file: browser-service puts a placeholder with the file's name into the field; never click/type a file
    # input in the exploration session (a click opens the browser's NATIVE dialog and hangs).
    "upload file by selector": "upload", "choose file": "upload", "set input files": "upload",
    # the mouse is moved there, so what it opens (a submenu, a tooltip) can be found
    "hover": "hover",
}

# Family fallbacks for planner phrasing drift ("Wait Until Element Is
# Visible", "Get Text From Elements", ...). A prefix hit needs a locator only
# when the step actually names an element — legitimately element-free family
# members exist (Get Length, Get Time).
_ACTION_PREFIXES: tuple[tuple[str, str], ...] = (
    ("input", "input"), ("fill", "input"), ("type", "input"),
    # "Check Element ... visible" may name anything: only the exact names above demand a box
    ("click", "click"), ("check ", "click"), ("uncheck", "click"),
    ("press", "click"),
    ("select", "select"),
    ("get ", "get_text"), ("wait ", "get_text"),
    ("hover", "get_text"), ("upload file", "upload"), ("upload", "get_text"),
)

# Keywords that find an element without reading a value from it (#162). Their
# element is flagged `locate_only`, so browser-service's "a read locator must
# not hold the value" rule may keep a locator that names the step's text when
# it lands on the element the agent pointed at. A hover and an upload keep the
# flag beside their own action: they still read nothing. An exact
# allowlist, no prefixes: everything else mapped to get_text — Get Attribute,
# Get Classes, a wait that checks text (Wait Until Element Contains, Wait For
# Condition), "Hover And Get Text", unknown keywords — stays a read, the
# conservative side.
_LOCATE_ONLY_KEYWORDS = frozenset({
    "wait for elements state", "wait until element is visible",
    "wait until element is not visible", "wait until element is enabled",
    "hover", "get element count",
    "upload file by selector", "upload file", "choose file", "set input files",
    # A state check returns only state flags (visible, enabled, checked), never
    # text; the visibility rewrite usually makes it a wait in the final test.
    "get element states",
})

# The `group` mark: may this element's locator match several elements? browser-service ships several matches only for
# a group; without the mark (or the browser AI's own is_collection=true) its search goes on. It only ALLOWS many.
_GROUP_KEYWORDS = frozenset({"get elements", "get element count", "get texts"})
# The head words of a description end at the first of these: "book titles in the grid" -> "book titles". No "and": it
# stands inside names ("Terms and Conditions heading").
_HEAD_END_RE = re.compile(
    r"(?<![\w-])(?:in|of|on|containing|with|for|from|inside|within|under|at|by|that|which|after|below|above|next|near|to"
    r"|showing|displayed|where|matching)(?![\w-])|[(,:;'\"]", re.IGNORECASE)
# One of many ("last row", "2nd items"), or a text that starts with a number ("3 items").
_ONE_OF_MANY_RE = re.compile(
    r"(?:the )?(?:first|last|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|single|\d+(?:st|nd|rd|th)?)\b")
# shortcut: English plurals only ("status", "address", "analysis" are none); elsewhere browser-service's reply
# "it matches 5" asks the browser AI, upgrade when plans come in another language.
_PLURAL_RE = re.compile(r".*[^\ssui]s")

# Dedup precedence: when several steps share one element, the element's action
# is the highest-precedence one and the value comes from that winning step
# (e.g. Input Text + Press Keys on the search box → action=input, value from
# the Input Text step).
_ACTION_PRECEDENCE = {"input": 3, "select": 3, "upload": 3, "click": 2, "check": 2, "uncheck": 2, "hover": 1, "get_text": 0}

# Actions the batch tool needs a value for (text to type / option to select / name of the file).
_VALUE_ACTIONS = frozenset({"input", "select", "upload"})

# Steps whose value is the page URL (port checklist #2).
_NAVIGATION_KEYWORDS = frozenset({"open browser", "new page", "go to"})

# The only schemes that name a page the browser can be told to open. This is an
# allowlist because the blacklist it replaced ("about:", "data:", "javascript:",
# "file:", "chrome:") leaked every scheme outside those five: mailto: qualified
# on the dot rule, tel: on the single-token rule, and blob:/chrome-extension:/
# ws: likewise. about:blank was the measured defect, but nothing about it was
# special — it was just the one the planner happened to emit.
_NAVIGABLE_SCHEMES = frozenset({"http", "https"})

# A leading `<scheme>:` per RFC 3986, and the bare port that has to be told
# apart from one. `urlsplit` reads "localhost:3000" as scheme='localhost' and
# "example.com:443/path" as scheme='example.com', so a scheme allowlist built
# on it would discard exactly the internal destinations this framework is
# pointed at.
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
_PORT_RE = re.compile(r"^\d{1,5}(?:[/?#]|$)")

# The scheme sitting directly in front of an embedded URL. Anchored to the END
# of the text before the match, so it sees the wrapper in both "blob:https://x"
# and "url=blob:https://x" — the leading-scheme test only saw the first.
_PRECEDING_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):$")

# An absolute URL buried inside a longer value. PlannedStep has no browser
# field, so the planner packs browser params into `value` — 21 of the 30 plans
# in the 2026-07-31 baseline do. Usually they ride on their own step and the
# destination stays separate; when the destination is packed in beside them
# ("chromium, headless=True, url=https://...") the token-based passes cannot
# see it. Restricted to the navigable schemes so this cannot readmit
# about:blank or mailto:, which the passes above reject deliberately.
#
# The comma is NOT a terminator: it is legal in an HTTP path or query, and
# excluding it truncated "?tags=python,robot" to "?tags=python" — a valid URL
# for a DIFFERENT page, which navigates and tests the wrong thing instead of
# failing loudly. A genuinely trailing comma is still removed, by the rstrip
# below. The semicolon stays excluded: it separates packed fields
# ("url=https://x;browser=chromium") and has no such rescue.
_EMBEDDED_URL_RE = re.compile(r"https?://[^\s;'\"<>]+", re.IGNORECASE)

# Punctuation the planner leaves glued to a URL when it packs one into a list
# or a sentence. A trailing dot is sentence punctuation here, never a root-zone
# label — the browser service would resolve the mangled host either way.
_VALUE_SEPARATORS = ",;."

# Schemes to reject even when a bare port is what follows the colon. This is
# the one shape the port test cannot resolve on structure: `tel` and
# `localhost` are both valid host labels, so "tel:12345" and "localhost:12345"
# are the same string shape and only the name separates them.
#
# The set is a judgement about which labels could plausibly be a HOST, not a
# complete list of non-navigable schemes — it cannot be one, there are some
# 380 registered schemes and any list would still leak the 381st. It does not
# need to be: the allowlist decides every value whose payload is not a bare
# port, so this only breaks the numeric tie.
#
# Deliberately absent: ftp, ws, wss, chrome-extension, view-source. Their
# real syntax carries an authority ("ftp://host/path"), which the allowlist
# already rejects. Only the authority-less "ftp:12345" reaches here, and that
# is not a valid URI of any of those schemes — while "ftp:21" and "ws:8080"
# are entirely ordinary intranet targets. Listing them would trade an input
# that cannot occur for one that can, and both mistakes cost the same thing:
# a skipped browser call and found:false on every element.
_NUMERIC_PAYLOAD_SCHEMES = frozenset({
    "tel", "sms", "fax", "callto", "mailto", "data", "blob",
})


def _explicit_scheme(candidate: str) -> str | None:
    """The candidate's leading URI scheme, lowercased, or None if it has none.

    `<label>:<port>` is a host, not a scheme, unless the label is a scheme that
    takes a numeric payload. Deciding that on payload LENGTH does not work: it
    rejected "tel:123456" and accepted "tel:12345" on nothing but digit count.
    """
    match = _SCHEME_RE.match(candidate)
    if not match:
        return None
    scheme = match.group(1).lower()
    if _PORT_RE.match(candidate[match.end():]) and scheme not in _NUMERIC_PAYLOAD_SCHEMES:
        return None
    return scheme


def _preceding_scheme(prefix: str) -> str | None:
    """The URI scheme the text ends on, lowercased, or None."""
    match = _PRECEDING_SCHEME_RE.search(prefix)
    return match.group(1).lower() if match else None


def _normalize_keyword(keyword: str | None) -> str:
    return " ".join((keyword or "").split()).lower()


# Browser's Fill/Type Secret takes only a stored secret ($var the test sets, or an env reference), never the plan's
# plain value; stored org secrets enter as `{{NAME}}` and `rewrite_secret_fills` makes their Fill Secret line itself (#229).
_PLAIN_TYPING = {"fill secret": "Fill Text", "type secret": "Type Text"}


def plain_typing_keyword(keyword: str | None) -> str | None:
    """`Fill Text` for a Fill Secret keyword, `Type Text` for Type Secret (any spacing / case), else None."""
    return _PLAIN_TYPING.get(_normalize_keyword(keyword))


def _type_plan_secrets_as_text(dict_steps: list[dict[str, Any]]) -> None:
    """Swap each Fill/Type Secret step's keyword for plain_typing_keyword's answer, in place; nothing else changes."""
    for step in dict_steps:
        if plain := plain_typing_keyword(step.get("keyword")):
            logger.info("Plan step keyword %r typed as %r: a plan value is never a stored secret (#229) "
                        "(signal: plan-secret-keyword-plain)", step["keyword"], plain)
            step["keyword"] = plain


def _as_dict(step: Any) -> dict[str, Any]:
    """Accept plain dicts or pydantic models (PlanOutput.steps)."""
    if hasattr(step, "model_dump"):
        return step.model_dump()
    return dict(step)


def _prefix_action(keyword: str) -> str | None:
    for prefix, action in _ACTION_PREFIXES:
        if keyword.startswith(prefix):
            return action
    return None


def step_needs_locator(step: dict[str, Any]) -> bool:
    """Whitelist decision: does this plan step target a page element?"""
    keyword = _normalize_keyword(step.get("keyword"))
    if keyword in _ACTION_EXACT:  # before the prefixes: "Set Input Files" is no "Set ..." of a variable
        return True
    if keyword in _NO_LOCATOR_EXACT or keyword.startswith(_NO_LOCATOR_PREFIXES):
        return False
    # Prefix families and unknown keywords share the same rule: the step
    # targets an element iff the planner named one.
    return bool((step.get("element_description") or "").strip())


def action_for_keyword(keyword: str) -> str:
    """Map a Robot Framework keyword to a batch-tool action.

    get_text (locate-only) is the default for anything unclassified — never
    click or type into an unknown element during the exploration session.
    """
    normalized = _normalize_keyword(keyword)
    if normalized in _ACTION_EXACT:
        return _ACTION_EXACT[normalized]
    return _prefix_action(normalized) or "get_text"


def _url_candidate(value: Any) -> str | None:
    """The URL hiding in a step's value, or None when there isn't one.

    Only the first whitespace-delimited token is considered: planner values
    sometimes carry trailing prose that strip() cannot reach (one captured
    run: "https://example.org/    commit"). A value carrying an
    explicit scheme qualifies only when that scheme is navigable — the browser
    service completes a *missing* scheme (prompts/workflow.py:106), so
    "about:blank" or "mailto:sales@x.com" would otherwise be handed to it as a
    real navigation target. A bare port is not a scheme (see _SCHEME_RE).

    A scheme-less value qualifies when it carries a dot OR is the whole value
    on its own. Token count is what separates a site name from prose:
    "Flipkart" is one token, "the login page" is three. A dot alone cannot
    tell them apart, and requiring one rejected the planner's own shipped
    exemplar ("Open Browser -> Flipkart", prompts/components.py:699) — which
    returns None and skips the browser call entirely, handing every element a
    found:false placeholder. No bench query is scheme-less, so the 96.7% gate
    cannot see that class of failure; it has to be held here.
    """
    tokens = (value or "").strip().split()
    if not tokens:
        return None
    # A packed value leaves its separator glued to the URL
    # ("https://books.toscrape.com, browser=chromium"), which otherwise rode
    # through into the navigation target as a silent mangle rather than a
    # loud skip.
    candidate = tokens[0].rstrip(_VALUE_SEPARATORS)
    if not candidate:
        return None
    scheme = _explicit_scheme(candidate)
    if scheme:
        return candidate if scheme in _NAVIGABLE_SCHEMES else None
    if "." in candidate:
        return candidate
    return candidate if len(tokens) == 1 else None


def extract_plan_url(steps: list[Any], user_query: str = "") -> str | None:
    """The URL is the first navigation step that carries one.

    Four passes, most trusted first; the plan always outranks the query. Only
    the last pass guesses: it takes the FIRST http(s) URL in the user's own
    words, which is a guess when the query names more than one.

    A navigation step whose value cannot name a page — a non-navigable
    scheme, or prose — is skipped rather than trusted (see _url_candidate for
    exactly what qualifies; a scheme-less single token still does). On 4 of
    897 captured runs the planner emitted
    "New Page -> about:blank" and put the real URL on the next step, so
    first-value-wins discarded it and the agent was told to open
    https://about:blank. It reached the right page anyway — the browser-use
    LLM overrode the instruction and read the URL out of the goal text on 3
    of 3 runs. That repair is undeclared model behaviour, not a contract, and
    it is the only reason the defect never showed. The guard belongs here,
    where it is deterministic.

    Fallback: the planner's keyword vocabulary is a free string, so the URL
    sometimes rides on a non-navigation step (bench 2026-07-11 q03: keyword
    "New Browser", value=<url> — the whitelist miss skipped the browser call
    and every element got a found:false placeholder). If no navigation step
    carries one, the first *literal* URL among the step values is taken;
    non-URL values (browser names, input text) are never eligible.

    Last resort: the user's own query. Every pass above reads the plan, so all
    of them fail together when the planner writes no destination anywhere —
    34 of 1,260 captured runs were one prompt quirk away from exactly that
    (see the user_query pass below).
    """
    dict_steps = [_as_dict(step) for step in steps]
    for find_url in (_url_on_a_navigation_step,
                     _url_led_by_a_step_value,
                     _url_embedded_in_a_step_value):
        url = find_url(dict_steps)
        if url:
            return url
    # Last resort — the user's own words. Every pass above reads the plan, so
    # they fail together when the planner names no destination anywhere, and
    # the run is then already lost: identify_elements skips the browser call
    # and hands every element a found:false placeholder.
    #
    # This is not a new capability, it is an existing one made deliberate.
    # Measured over 1,260 captured runs with parseable plans, 34 reached a URL
    # ONLY because the browser-launch step's `value` carried one; blanking it
    # makes all three passes above return None. Nothing put it there on
    # purpose — PLANNING_OUTPUT_RULES rule 6 demanded `browser`/`headless`
    # keys that PlannedStep does not define, and structured output constrains
    # the reply to the declared properties, so the planner improvised into
    # `value` and the destination sometimes rode along. All 34 of those user
    # queries state the URL in plain text.
    #
    # Runs last on purpose: the plan is the more specific signal, and a
    # multi-site plan must be able to send a URL-bearing query somewhere
    # other than the URL it names.
    return _recover_embedded_url(user_query)


def _url_on_a_navigation_step(dict_steps: list[dict[str, Any]]) -> str | None:
    """Pass 1 — the destination where the contract says it lives."""
    for step in dict_steps:
        if _normalize_keyword(step.get("keyword")) in _NAVIGATION_KEYWORDS:
            candidate = _url_candidate(step.get("value"))
            if candidate:
                return candidate
    return None


def _url_led_by_a_step_value(dict_steps: list[dict[str, Any]]) -> str | None:
    """Pass 2 — a value that *starts* with a literal URL, on any keyword.

    The planner's keyword vocabulary is a free string, so the URL sometimes
    rides on a non-navigation step (bench 2026-07-11 q03: keyword "New
    Browser", value=<url> — the whitelist miss skipped the browser call and
    every element got a found:false placeholder).
    """
    for step in dict_steps:
        candidate = _url_candidate(step.get("value"))
        if candidate and _explicit_scheme(candidate) in _NAVIGABLE_SCHEMES:
            return candidate
    return None


def _url_embedded_in_a_step_value(dict_steps: list[dict[str, Any]]) -> str | None:
    """Pass 3 — a URL buried mid-value, e.g. "chromium, url=https://...".

    Steps that TYPE a value are skipped: scanning every token would undo the
    first-token rule _url_candidate exists to enforce, and turn the URL a user
    wants entered in a search box into the page to open. Lossless — across
    1,313 captured runs this pass fires 5 times, all on New Browser steps.
    """
    for step in dict_steps:
        if action_for_keyword(step.get("keyword") or "") in _VALUE_ACTIONS:
            continue
        recovered = _recover_embedded_url(step.get("value"))
        if recovered:
            return recovered
    return None


def _recover_embedded_url(text: Any) -> str | None:
    """The first absolute http(s) URL inside free text, or None.

    Scanned per whitespace token so a wrapper scheme cannot smuggle its payload
    past the allowlist: "blob:https://x/9f8e" and "view-source:https://x" embed
    a real URL inside a scheme the passes above reject on purpose.

    The scheme tested is the one IMMEDIATELY BEFORE the match, not the token's
    leading one. Testing the token's start looked equivalent and was not:
    "url=blob:https://x" has no token-leading scheme at all — `=` is not a
    scheme character, so the match fails and the guard waved it through — and
    packed field labels are precisely the shape this pass exists to read.
    """
    for token in str(text or "").split():
        match = _EMBEDDED_URL_RE.search(token)
        if not match:
            continue
        scheme = _preceding_scheme(token[:match.start()])
        if scheme and scheme not in _NAVIGABLE_SCHEMES:
            continue
        recovered = trim_address(match.group(0))
        if recovered:
            return recovered
    return None


def adopt_recovered_url(steps: list[dict[str, Any]], url: str) -> bool:
    """Write a URL recovered from the user query back onto the plan.

    extract_plan_url feeds the browser call, but that is only half the run: the
    Assembler is built from the merged steps and nothing else
    (tasks.assemble_code_task takes identified_steps_json — no query, no URL
    argument). A URL that reaches the browser call but not the plan locates
    every element and then generates a test that never navigates.

    Measured on the 34 captured runs the query pass exists to serve: with the
    rule-6 improvisation gone, 0 of 34 carry a navigation step with a URL and 0
    carry any http string anywhere — yet 34 of 34 emitted `New Page <url>`
    today, because the Assembler read it out of the launch step's value. So the
    plan is the channel, and this puts the destination back on it.

    A navigation step is the right slot and wins; the launch step is the
    fallback (the shape the Assembler already handled 34 of 34 times). The
    value is overwritten unconditionally, which is safe only because the caller
    reaches here exclusively after every plan pass returned None — so whatever
    is there is prose, about:blank or nothing, never a usable destination.
    Returns False when the plan has no slot at all.
    """
    fallback: dict[str, Any] | None = None
    for step in steps:
        keyword = _normalize_keyword(step.get("keyword"))
        if keyword in _NAVIGATION_KEYWORDS:
            step["value"] = url
            return True
        if fallback is None and keyword == "new browser":
            fallback = step
    if fallback is not None:
        fallback["value"] = url
        return True
    return False


# The request goes on to a page of the site by itself.
_GOES_ELSEWHERE_RE = re.compile(
    r"\b(?:open|go|goto|navigate|visit|browse|head|proceed|switch|return|back|load|access|move|jump|launch|pages?|sections?|path"
    r"|route|url|address|screen|tab|site|website)\b|(?<![\w/])/\w", re.IGNORECASE)

# The words right before an address that the request opens: "go to", "open the page", "using url", "on", "URL:", or none.
_OPENS_RE = re.compile(
    r"(?:(?:^(?:\W*\d+)?(?:\W*(?:url|link|address|(?:web ?)?(?:page|site))\b)?)"
    r"|(?:\b(?:go(?:ing)? ?to|open|visit|(?:navigate|browse|head) to|browse|launch|load|access)(?: up)?(?: the| this)?"
    r"(?: (?:\w+ )?(?:url|link|address|(?:web ?)?(?:page|site)))?)"
    r"|(?:\b(?:using|with)(?: the)? (?:url|link|address))|(?:\b(?<!click )on)|(?:\bat))\W*$", re.IGNORECASE)


def _address_key(url: str) -> str:
    """An address as two spellings of it compare equal: no scheme, no `www.`, no `/index.html`, no slash at the end."""
    parts = urlsplit(url if "://" in url else f"//{url}")
    path = re.sub(r"/(?:index\.html?)?$", "", parts.path)
    return (parts.netloc.lower().removeprefix("www.") + path + (parts.query and f"?{parts.query}")
            + (parts.fragment and f"#{parts.fragment}"))


def _open_the_requests_address(dict_steps: list[dict[str, Any]], user_query: str) -> None:
    """Give the plan's first opening step the request's one address back when the plan spoilt it, in place.

    A planner once wrote `https://demo.example/tableproxy?url=https://demo.example/table` for "Go to
    https://demo.example/table": the test then opens a page nobody asked for, and may even pass there. Spoilt: the
    request's address stands in it a second time, or with letters glued to its path. Every other address stays: another
    page or another site may be meant, and the user's own address may be the wrong one. So does one that holds the request's
    address a second time when the request does not say that it opens it: "Search for https://x.test/a on x.test" types it.
    shortcut: `/products` for a request that says `/product`, and `/login?next=<the address>` for one that names no
    page, are taken back too; upgrade on a real case.
    """
    found = {trim_address(match.group()) for match in _EMBEDDED_URL_RE.finditer(user_query)}
    opening = [(index, url) for index, step in enumerate(dict_steps)
               if _normalize_keyword(step.get("keyword")) in _NAVIGATION_KEYWORDS and (url := _url_candidate(step.get("value")))]
    if len(found) != 1 or "{{" in user_query or not opening:
        return
    address = found.pop()
    try:
        key, plans = _address_key(address), [_address_key(url) for _, url in opening]
        host = urlsplit(f"//{key}").netloc
        glued = "/" in key and plans[0].startswith(key) and re.match(r"\w", plans[0][len(key):])
        again = urlsplit(f"//{plans[0]}").netloc == host and key in plans[0][len(host):]
    except ValueError:  # an address urlsplit cannot read
        return
    before, after = user_query.split(address, 1)
    if (key in plans or not (glued or again) or _GOES_ELSEWHERE_RE.search(after)
            or not (glued or _OPENS_RE.search(" ".join(before.split())))):
        return
    index, url = opening[0]
    step = dict_steps[index]
    step["value"] = address
    if step.get("step_description"):
        step["step_description"] = str(step["step_description"]).replace(url, address)
    logger.info("Plan step %d opened a spoilt address of the request: the request's own is opened (signal: plan-address)", index)


_NO_FILES_NAME = frozenset({"file", "text", "test", "sample", "example", "small", "simple", "upload", "document", "data"})


def _forget_made_up_files(dict_steps: list[dict[str, Any]], user_query: str) -> None:
    """Take the file name out of an upload step when the request names no such file, in place.

    "Upload a small text file" came back with `sample.txt`, `test.txt` or `file.txt`, and the test uploaded a file nobody
    made. Without a name the test makes its own (robot_code_normalizer.make_upload_file). Only a kind of file the test can
    make: a PDF or a picture keeps its name. A name stays when the request holds it, with or without its ending, or says
    "called" / "named", and when another step uses it too.
    """
    said = user_query.casefold()
    for index, step in enumerate(dict_steps):
        value = str(step.get("value") or "").strip()
        if action_for_keyword(step.get("keyword") or "") != "upload" or not value or re.search(r"[{}$%]", value):
            continue
        name = re.split(r"[\\/]", value)[-1]
        stem, _, ending = name.casefold().rpartition(".")
        if (ending not in ("txt", *_TEXT_FILES) or name.casefold() in said or re.search(rf"['\"`]{re.escape(stem)}['\"`]", said) or (stem in said and stem not in _NO_FILES_NAME) or re.search(r"\b(?:called|named)\b", said)
                or any(name in f"{other.get('value')} {other.get('step_description')}" for other in dict_steps if other is not step)):
            continue
        step["value"] = None
        for key in ("step_description", "element_description"):
            if step.get(key):
                step[key] = re.sub(rf"['\"`]?(?:{re.escape(value)}|{re.escape(name)})['\"`]?", f"a {ending} file", str(step[key]))
        logger.info("Plan step %d uploads a file the request does not name: its name is dropped (signal: made-up-file)", index)


def rewrite_form_description(description: str) -> str:
    """Port of FORM_ELEMENT_HANDLING — the ONE description transformation.

    checkbox/radio/toggle descriptions are rewritten to explicitly target the
    <input> control (labels can't be checked/unchecked). The full original
    description is embedded so no spatial context is lost. Idempotent: a
    description already targeting the INPUT element passes through.
    """
    lowered = description.lower()
    if "input element" in lowered:
        return description
    if "checkbox" in lowered:
        kind = "checkbox"
    elif "radio" in lowered:
        kind = "radio button"
    elif "toggle" in lowered:
        kind = "toggle"
    else:
        return description
    return f'the {kind} INPUT element for "{description}"'


# ---------------------------------------------------------------------------
# Element building + dedup (port checklist #3, #4, #5)
# ---------------------------------------------------------------------------

def _apply_action_value(element: dict[str, Any], action: str, value: Any) -> None:
    """Attach the step value only for actions that consume one (fill/select/upload)."""
    if action in _VALUE_ACTIONS and value not in (None, ""):
        element["value"] = value


def _file_name(path: Any) -> str | None:
    """The name of the plan's file without its folder, in either slash direction. None when the plan does not tell it:
    no path, a path that ends in a folder, a name that is a variable or a stored secret."""
    name = ntpath.basename(str(path or "").strip().strip("\"'").replace("${/}", "/"))
    return name if name.strip(". ") and not _VARIABLE_RE.search(name) else None


def _mark_locate_only(element: dict[str, Any] | None, keyword: Any, created: bool = False) -> None:
    """#162: flag an element a locate-only step creates; any step that reads or acts drops the flag for good."""
    if element is None:
        return
    locate_only = _normalize_keyword(keyword) in _LOCATE_ONLY_KEYWORDS
    if created and locate_only:
        element["locate_only"] = True
    elif not locate_only:
        element.pop("locate_only", None)


def _loop_type(step: dict[str, Any]) -> str:
    return str(step.get("loop_type") or "").strip().lower()


def _is_for_step(step: dict[str, Any]) -> bool:
    return _loop_type(step) == "for"


def _is_group(step: dict[str, Any], loop_sources: set[str]) -> bool:
    """Does this step mean several elements: a list or count keyword, what a FOR runs over, or plural head words?"""
    description = (step.get("element_description") or "").strip()
    if (_normalize_keyword(step.get("keyword")) in _GROUP_KEYWORDS or _is_for_step(step)
            or description in loop_sources):
        return True
    end = _HEAD_END_RE.search(description)
    head = (description[:end.start()] if end and end.start() else description).strip().lower()
    return not _ONE_OF_MANY_RE.match(head) and _PLURAL_RE.fullmatch(head) is not None


def _element_name(step: dict[str, Any]) -> str:
    """The description a step's element is known by; "" for a step that needs none or names none."""
    return rewrite_form_description((step.get("element_description") or "").strip()) if step_needs_locator(step) else ""


# ---------------------------------------------------------------------------
# The steps after an element, named to the browser AI (`then`), and the text a check expects (`shows`)
# ---------------------------------------------------------------------------

_KEY_STEPS = frozenset({"press keys", "press key", "keyboard key"})
# Playwright's key names, found by their letters alone ("PAGE_DOWN" and "Page Down" are PageDown).
_KEY_NAMES = {name.lower(): name for name in (
    "Enter", "Tab", "Escape", "Space", "Backspace", "Delete", "Insert", "Home", "End", "PageUp", "PageDown",
    "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", *(f"F{number}" for number in range(1, 13)),
)} | {"return": "Enter", "esc": "Escape"}
_HELD_KEYS = {name.lower(): name for name in ("Control", "Alt", "Shift", "Meta", "ControlOrMeta")} | {"ctrl": "Control"}
# Steps that change nothing on the page, so the next step still follows the same element.
_QUIET_EXACT = _NO_LOCATOR_EXACT - {"go back", "keyboard key", "switch page"} - _DIALOG_KEYWORDS
_QUIET_PREFIXES = ("get ", "wait ", "should ", "set ", "log ", "maximize ")
# A plan value that is no plain text: a stored secret (`{{NAME}}`) or a variable.
_VARIABLE_RE = re.compile(r"\{\{|[$@&%]\{")
# The typing keywords that replace what the field holds, as the browser AI's own typing tool does (browser-use 0.13.7,
# `input`, clear=True). An exact list: "Fill ..." and "Type ..." of any other name may append.
_REPLACING_TEXT = frozenset({"fill text", "type text", "input text", "fill secret", "input password"})
_MAX_WORDS_TEXT = 300  # the longest text browser-service lets through (_RETURN_STEP_RE there)
# Values that say what to read or where to keep it, not what it must show.
_NO_TEXT_RE = re.compile(r"label|value|text|index|visible|hidden|[a-z]+(?:_[a-z\d]+)+")
# The parts of a sentence that says an element shows a text (_says_it_shows): the verb, the words that may stand between
# it and the text ("shows the uploaded file name 'a.txt'"), and those right behind the text.
_SHOWS = (r"(?:(?:show|display|say|read|contain|include|equal)s|is(?: equal to)?"
          r"|(?:say|read)s(?: that)? it (?:was|has been)"  # "says it was clicked"
          r"|should (?:show|display|say|read|contain|include|equal|be))")
_IS_SHOWN = r"(?:(?:currently|indeed|successfully) )?(?:shown|displayed|visible|selected|present|listed)"
_BEFORE_TEXT = r"(?:(?:the|an?|text|message|heading|element|item|file|name|uploaded|newly|created|with|containing):? )*"
_AFTER_TEXT = r"(?: \(?(?:heading|text|message|description|name|title|label)\)?)*"
_QUOTE = "[\"'`“”‘’„«»]?"
_AND = r"(?:,? (?:and|with|for)|,) "  # between two texts of one sentence; the longer choice first (atomic below)
# In front of the verb any words may stand but these: they turn the sentence round, or make the verb no claim of its own.
_TURNS = (r"not|no|never|none|nothing|neither|nor|without|cannot|\w+n['’]t|or|but|except|that|which|who|whose|what|where|when"
          r"|while|if|unless|until|before|after|once|then")
_ANY_WORDS = rf"(?:(?!\b(?:{_TURNS})\b).)*"
# Behind the text only a place ("in the header area") may stand, or how it is shown ("as the selected option").
_TO_THE_END = rf"(?:(?!\b(?:{_TURNS}|and)\b)[^.,;:!?])*"


def _is_quiet(keyword: str) -> bool:
    return action_for_keyword(keyword) == "get_text" and (keyword in _QUIET_EXACT or keyword.startswith(_QUIET_PREFIXES))


def _key_name(text: str) -> str | None:
    """`Enter` for Enter / ENTER / RETURN, `Control+a` for CTRL+a, one character as it is; None for any other text."""
    *held, key = text.split("+") if len(text) > 1 else [text]
    key = key if len(key) == 1 else _KEY_NAMES.get(re.sub(r"[\s_-]", "", key).lower())
    held = [_HELD_KEYS.get(name.lower()) for name in held]
    return "+".join([*held, key]) if key and all(held) else None


def _keys_of(value: Any) -> list[str]:
    """The keys a key step presses, in order; [] when its value is no key: a text to type, a secret, a key held down."""
    words = [word for word in str(value or "").replace(",", " ").split() if word.lower() not in ("press", "key")]
    whole = _key_name(" ".join(words))
    keys = [whole] if whole else [_key_name(word) for word in words]
    return keys if all(keys) else []


def _says_it_shows(said: str, text: str, beside: Collection[str] = ()) -> bool:
    """Does the whole sentence ask for a check, or wait until, something `shows <text>`, or `<text> is shown` / `is in the list`?

    An allowlist: "is greater than 100", "is removed", "100 or more" and every wording nobody thought of are a no.
    With `beside` the sentence may name these texts too: "shows <text> with the file name <another>".
    shortcut: English only, a plan in another language sends no text; upgrade when such plans come.
    """
    said = " ".join(said.split())
    if len(said) > 1000 + sum(map(len, (text, *beside))):
        return False  # the time grows with the cube of the words around the text: 5 s for 10,000 characters
    named, are = rf"{_BEFORE_TEXT}{_QUOTE}{re.escape(text)}{_QUOTE}{_AFTER_TEXT}", "is"
    if beside:
        texts = "|".join(map(re.escape, sorted(beside, key=len, reverse=True)))
        other = rf"{_BEFORE_TEXT}{_QUOTE}(?:{texts}){_QUOTE}{_AFTER_TEXT}"
        # atomic: a text such as "message" can be read in several ways, and their product hung the server
        named, are = rf"(?:both )?(?>{other}{_AND})*{named}(?>{_AND}{other})*", "(?:is|are)"
    return re.fullmatch(
        rf"{_ANY_WORDS}(?:{_VERIFY_Q.pattern}|\buntil\b)(?: that| if| whether)?"
        rf"(?:{_ANY_WORDS}\b{_SHOWS}:? {named}(?: (?:in|on|inside) {_TO_THE_END})?"
        rf"|(?:{_ANY_WORDS} with)? {named} {are} (?:{_IS_SHOWN}(?: (?:in|on|inside|as|by) {_TO_THE_END})?|(?:in|on|inside) {_TO_THE_END}))[.!]?",
        said, re.IGNORECASE) is not None


def _checked_text(step: dict[str, Any]) -> str | None:
    """The plain text a Get Text step names; None for a stored secret or a variable, a state word, and a check that
    depends on a condition."""
    value = " ".join(str(step.get("value") or "").split())
    if (_normalize_keyword(step.get("keyword")) != "get text" or not value or _VARIABLE_RE.search(value)
            or _NO_TEXT_RE.fullmatch(value)
            or step.get("condition_type") or step.get("condition_value") or step.get("condition_expression")):
        return None
    return value


def _expected_text(step: dict[str, Any], beside: Collection[str] = ()) -> str | None:
    """The text a Get Text step wants its element to show; None when it names none this code is sure of (_checked_text),
    or in a sentence that does not say it. `beside`: _texts_beside."""
    text, said = _checked_text(step), str(step.get("step_description") or "")
    return text if text and (_says_it_shows(said, text) or beside and _says_it_shows(said, text, beside)) else None


def _texts_beside(steps: list[dict[str, Any]]) -> dict[str, set[str]]:
    """{description: the texts its checks name}, only where each of its Get Text steps says that a text is shown when a
    sentence may name several, and two of these texts differ. Everywhere else a sentence is read alone: a later "no longer
    shows A" would get the element of B, and could never fail. A step in a loop is no clear check either."""
    checks: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for step in steps:
        if _normalize_keyword(step.get("keyword")) == "get text":
            text = "" if _loop_type(step) else _checked_text(step) or ""
            checks.setdefault(_element_name(step), []).append((text, step))
    beside = {name: {text for text, _ in same} - {""} for name, same in checks.items()}
    shown = {name: {(text and _expected_text(step, beside[name]) or "").casefold() for text, step in same}
             for name, same in checks.items()}
    return {name: texts for name, texts in beside.items() if "" not in shown[name] and len(shown[name]) > 1}


def _checked_as_one(steps: list[dict[str, Any]], beside: dict[str, set[str]]) -> set[str]:
    """The descriptions whose checks name two texts or more, while one Get Text step says none that is shown ("no longer
    shows A", "does not show Error", "get the text"). Nobody can tell which of two elements that step means, and on the
    wrong one a check that a text is NOT there can never fail. They keep one element, found by its description alone."""
    told: dict[str, set[str]] = {}
    unsure = set()
    for step in steps:
        if _normalize_keyword(step.get("keyword")) == "get text":
            name = _element_name(step)
            if text := _expected_text(step, beside.get(name, ())):
                told.setdefault(name, set()).add(text.casefold())
            else:
                unsure.add(name)
    return {name for name in unsure if len(told.get(name, ())) > 1}


def _text_gone(step: dict[str, Any], texts: Collection[str]) -> str:
    """The one of `texts` a wait until an element is gone names in its sentence; "" for none, for several, for any other step."""
    if (_normalize_keyword(step.get("keyword")) != "wait until element is not visible"
            and str(step.get("value") or "").strip().lower() not in ("hidden", "detached")):
        return ""
    said = " ".join(str(step.get("step_description") or "").split()).casefold()
    named = [text for text in texts if re.search(rf"(?<![\w.]){re.escape(text)}(?!\.?\w)", said)]
    return named[0] if len(named) == 1 else ""


_COUNT_KEYWORDS = frozenset({"get element count", "get elements"})
# A plain number as the whole of a value, and one variable compared with it as the whole of an expression.
# "1,234", a decimal, 0 and every comparison but `==` are none. Nothing is given back (`*+`): two neighbours that take the
# same signs made 3,000 of them last 2 seconds.
_COUNT_VALUE_RE = re.compile(r"(?:==\s*)?([1-9]\d{0,5})")
_COUNT_EXPRESSION_RE = re.compile(
    r"[${\s]*+(?:len\()?[$@&{\s]*+[A-Za-z_]\w*+[}\s]*+\)?[}\s]*+==\s*+([1-9]\d{0,5})[}\s]*+")


# A compared name that says a number of things: `$count`, `$book_count`, `len($books)`, `$total`, `$n`; not `$product_price`.
# shortcut: `$error_count` or `$cart_total` right after a count of books passes for theirs; upgrade on a real case.
_COUNT_NAME_RE = re.compile(r"len\(|(?<!dis)(?<!ac)count|total|\$\{?n(?:um\w*)?\b", re.IGNORECASE)


def _count_check(steps: list[dict[str, Any]], index: int) -> tuple[int, int, bool] | None:
    """(the last step that holds the number, the number, is it plain that the number is this count's) when step `index`
    counts elements and the plan checks `== N`: in the count step itself, in the `Should Be True` right after it, or in
    both. Not plain: the `Should Be True` compares a name that says no number of things
    (_COUNT_NAME_RE). None for any other step, and in a loop
    or under a condition."""
    def plain(step: dict[str, Any]) -> bool:
        return not (_loop_type(step) or step.get("condition_type") or step.get("condition_value"))

    step, check = steps[index], steps[index + 1] if index + 1 < len(steps) else {}
    if _normalize_keyword(step.get("keyword")) not in _COUNT_KEYWORDS or not plain(step):
        return None
    own = _COUNT_VALUE_RE.fullmatch(str(step.get("value") or "").strip())
    if _normalize_keyword(check.get("keyword")) == "should be true" and plain(check):
        expression = str(check.get("condition_expression") or check.get("value") or "").strip()
        after = _COUNT_EXPRESSION_RE.fullmatch(expression)
        if after and (not own or own[1] == after[1]):
            return index + 1, int(after[1]), _COUNT_NAME_RE.search(expression) is not None
    return (index, int(own[1]), True) if own else None


def _until_words(steps: list[dict[str, Any]], index: int) -> str | None:
    """`click it again until <element> shows "<text>"` for step `index`: the ONE click a loop repeats, with the UNTIL
    step right after it. None for every other step: a loop of several steps (a calculator) has no such sentence."""
    around = [_loop_type(steps[at]) if 0 <= at < len(steps) else "" for at in (index - 1, index, index + 1)]
    if around[0] == "repeat" or around[1:] != ["repeat", "until"]:
        return None
    text, name = _expected_text(steps[index + 1]), " ".join((steps[index + 1].get("element_description") or "").split())
    if not text or not name or _normalize_keyword(steps[index].get("keyword")) not in _PLAIN_CLICKS:
        return None
    return f'click it again until {name} shows "{text}"'


def _then_words(step: dict[str, Any]) -> list[str]:
    """What the browser AI is told for a step right after its element: the whole allowlist of the wire, except the end of
    a loop (_until_words) and a step back to an element (_again_words). [] = the step is not sent; one under a condition
    may not run at all."""
    keyword = _normalize_keyword(step.get("keyword"))
    if step.get("condition_type") or step.get("condition_value"):
        return []
    if keyword in _KEY_STEPS:
        return [f"press {key}" for key in _keys_of(step.get("value"))]
    if keyword == "go back":
        return ["go back"]
    return ["click it again"] if keyword in _PLAIN_CLICKS and step.get("element_description") else []


def _again_words(step: dict[str, Any], element: dict[str, Any], it: bool) -> list[str]:
    """What the browser AI is told for a click, a typing step or a key on an element that has its action already: `type "x"
    into it`, or `click elem_1 again` / `type "x" into elem_1 again` when `it` would be another element. A key goes where
    the focus is, so a click into its field comes first; on a button that click would press it. [] = not sent: a step in a
    loop or under a condition, an element that is no plain button or field, a text the words cannot carry as it is (a stored
    secret's name, a variable, a quote, a line break, spaces that Robot reads as the next argument), and any text over a secret: the browser AI's typing tool logs what a field still holds when it cannot empty it.
    A typing keyword takes exactly one field, so only a click on a group is refused."""
    keyword, text = _normalize_keyword(step.get("keyword")), str(step.get("value") or "")
    if (_loop_type(step) or step.get("condition_type") or step.get("condition_value") or step.get("condition_expression")
            or (element["group"] and keyword in _PLAIN_CLICKS) or element["action"] not in ("click", "input")):
        return []
    if keyword in _PLAIN_CLICKS:
        return [f"click {element['id']} again"]
    if keyword in _KEY_STEPS and element["action"] == "input" and (keys := _then_words(step)):
        return [f"click {element['id']} again", *keys]
    if (keyword not in _REPLACING_TEXT or not text or text != " ".join(text.split()) or '"' in text
            or len(text) > _MAX_WORDS_TEXT or _VARIABLE_RE.search(f"{element.get('value')} {text}")):
        return []
    return [f'type "{text}" into ' + ("it" if it else f"{element['id']} again")]


def _name_the_pressed_element(dict_steps: list[dict[str, Any]]) -> None:
    """Give each Press Keys / Press Key step that names no element the field the step directly before it typed into, in place.

    The planner's own example writes "Press Keys → Enter" after the typing step. Without an element the step would get the
    found:false placeholder, and the test would fail at a key the browser AI did press. A second key goes to the same field.
    Every other step stays as it is: after a click (it may have opened a dialog), a read, a navigation or a Tab nobody knows
    from the plan what holds the focus, and `Press Keys` would take it away from there.
    """
    for index, (before, step) in enumerate(zip(dict_steps, dict_steps[1:]), start=1):
        if (_normalize_keyword(step.get("keyword")) not in ("press keys", "press key")
                or (step.get("element_description") or "").strip() or not _element_name(before)):
            continue
        if _normalize_keyword(before.get("keyword")) in _KEY_STEPS:
            if any(key.endswith("Tab") for key in _keys_of(before.get("value"))):
                continue
        elif action_for_keyword(before.get("keyword")) != "input":
            continue
        step["element_description"] = before["element_description"]
        # never the step's value: it may be a password
        logger.info("Plan step %d (%s) names no element: the key goes to the element of the step before it "
                    "(signal: plan-key-element)", index, step["keyword"])


def _hovered_and_read(steps: list[dict[str, Any]]) -> set[str]:
    """The descriptions a plan hovers over and reads a value from, and does nothing more to. The hover gets an element of
    its own there: browser-service guards only a READ against a locator that holds the value it reads. A click or a fill
    moves the mouse there itself."""
    hovered, read, acted = set(), set(), set()
    for step in steps:
        keyword = _normalize_keyword(step.get("keyword"))
        action = action_for_keyword(keyword)
        if action == "hover":
            hovered.add(_element_name(step))
        elif action != "get_text":
            acted.add(_element_name(step))
        elif keyword not in _LOCATE_ONLY_KEYWORDS:
            read.add(_element_name(step))
    return hovered & read - acted - {""}


class _Following:
    """The steps after an element that browser-service does not perform: it names them to the browser AI (`then`).

    `last` is the element they follow: it carries the words. `on` is the element the step before acted on: `last` itself, or
    an earlier one the words went back to. Reading any other element ends the chain, and so does a step that is not sent:
    what comes after it would act on a page the plan does not mean. From such a step on `behind` is True: the page may not
    show yet what the plan checks later, so no text is promised (`shows`).
    """

    def __init__(self) -> None:
        self.last: dict[str, Any] | None = None
        self.on: dict[str, Any] | None = None
        self.behind = False

    def tell(self, index: int, step: dict[str, Any], words: list[str], on: dict[str, Any] | None = None) -> None:
        if self.last is None or not words:
            self.lose(index, step.get("keyword"))
        else:
            self.last.setdefault("then", []).extend(words)
            self.on = on or self.on

    def lose(self, index: int, what: Any) -> None:
        # never the step's value: it may be a password
        logger.info("Plan step %d (%s) is neither performed by browser-service nor told to it "
                    "(signal: plan-step-not-sent)", index, what)
        self.last = None
        self.behind = True


# The words beside an entry's text that say the element shows what the click does: "Loading Bob", "Deleting user Bob", "spinner for
# Bob". Such a word behind the text says where the entry stands or what it is: "Bob in the Processing column".
# shortcut: English only, as _VERIFY_Q is; in another language it is looked for before the click. Upgrade when such plans come.
_BUSY = (r"\b(?:(?:re|up|down)?loading|saving|updating|deleting|removing|adding|clearing|processing|refreshing|submitting|sending"
         r"|searching|fetching)\b")
_BUSY_RE = re.compile(
    rf"{_BUSY}\W+(?:\w+\W+){{0,2}}\0|{_BUSY} (?:overlay|message|text|screen|mask|state|bar|indicator|animation|icon)\b"
    r"|\b(?:spinner|loader|skeleton|progress (?:bar|indicator|ring|circle))\b", re.IGNORECASE)
# "notice 'Bob was deleted'", "'Bob' successfully deleted": what happened to the entry stands right behind its text.
_HAPPENED = r"['\"’”]?\s+(?:(?:is|are|now|\w+ly)\s+){0,2}(?:was|were|has|have|\w+ed)\b"


def _comes_with_the_click(said: str, texts: list[str]) -> bool:
    """Does this description of an element name an entry (`texts`) only to say what the click does or did to it?"""
    named = rf"(?<!\w)(?:{'|'.join(map(re.escape, sorted(texts, key=len, reverse=True)))})(?!\w)"
    return bool(_BUSY_RE.search(re.sub(named, "\0", said, flags=re.IGNORECASE)) or (
        _A_MESSAGE_RE.search(said) and re.search(named + _HAPPENED, said, re.IGNORECASE)))


def _taken_away(steps: list[dict[str, Any]], index: int) -> tuple[int, list[str]] | None:
    """(the click, the texts) for a step `index` that waits until its element is gone after a click, when an earlier step
    checked these texts, or typed and sent them, and the element's description names them. None for any other step, and for
    an element the click itself brings (_comes_with_the_click)."""
    keywords = [_normalize_keyword(step.get("keyword")) for step in steps[:index + 1]]
    step = steps[index]
    if not _is_plain(step) or not (keywords[index] == "wait until element is not visible" or (
            keywords[index] in _LOCATE_ONLY_KEYWORDS and str(step.get("value") or "").strip().lower() in ("hidden", "detached"))):
        return None
    click = next((at for at in range(index - 1, -1, -1) if keywords[at] in _NAVIGATION_KEYWORDS
                  or not (_is_quiet(keywords[at]) or keywords[at] in _DIALOG_KEYWORDS)), None)
    if click is None or keywords[click] not in _PLAIN_CLICKS or not _is_plain(steps[click]):
        return None
    said = " ".join(str(step.get("element_description") or "").split())
    sent = max((at for at in range(click) if keywords[at] in _KEY_STEPS | _PLAIN_CLICKS), default=0)
    there = [_checked_text(before) if action_for_keyword(before.get("keyword")) != "input"
             else " ".join(str(before.get("value") or "").split()) if at < sent else "" for at, before in enumerate(steps[:click])]
    texts = [text for text in there if text and re.search(r"[^\W\d_]", text) and not _VARIABLE_RE.search(text)
             and re.search(rf"(?<!\w){re.escape(text)}(?!\w)", said, re.IGNORECASE)]
    return (click, texts) if texts and not _comes_with_the_click(said, texts) else None


def _look_order(steps: list[dict[str, Any]]) -> list[int]:
    """The plan's step numbers in the order browser-service looks at their elements: the plan's own, but a wait until an
    element is gone stands before the click that takes it away. After that click there is nothing left to find.

    Only for an element the plan shows to be there before: its description names a text that an earlier step checked, or typed
    and sent with a key or a click, and no step is about it yet. "Loading bar", "Saving Bob" and "notice 'Bob was deleted'"
    come with the click and are looked for after it, as before. Any other words beside the text: the entry itself.
    """
    order = list(range(len(steps)))
    for index, step in enumerate(steps):
        taken = _taken_away(steps, index)
        if taken and _element_name(step) not in map(_element_name, steps[:index]):
            click = taken[0]
            order.remove(index)
            order.insert(order.index(click), index)
            logger.info("Plan step %d waits until its element is gone: looked for before step %d takes it away "
                        "(signal: gone-looked-up-first)", index, click)
    return order


# `accept`, `action=dismiss`, `accept    prompt_input=Ann`, `accept, Ann`
_DIALOG_VALUE_RE = re.compile(
    r"\s*(?:action\s*=\s*)?(accept|dismiss)(?:(?:\s{2,}|\s*[,;|]\s*|\s+(?=prompt_input\s*=))(?:prompt_input\s*=\s*)?(\S.*?))?\s*",
    re.IGNORECASE)


def _dialog_answer(step: dict[str, Any]) -> dict[str, str] | None:
    """What the test answers to a dialog, for browser-service: `{"action": "accept", "text": "Ann"}`, `text` only for a
    prompt. None for a value that does not say it plainly, and for a text that names a stored secret or a variable."""
    match = _DIALOG_VALUE_RE.fullmatch(str(step.get("value") or ""))
    if not match or (match[2] and _VARIABLE_RE.search(match[2])):
        return None
    return {"action": match[1].lower(), **({"text": match[2]} if match[2] else {})}


def build_elements(steps: list[Any], user_query: str = "") -> tuple[list[dict[str, Any]], dict[int, str]]:
    """Build the batch-tool element specs from the plan.

    Every element carries `group` (True | False, see _is_group; True when any step sharing it means several),
    so browser-service can tell a plan without groups from an older NLRF that sends no mark.

    browser-service performs each element ONCE, in order. The steps that directly follow it (a key, a second click,
    going back, a click or a text on an earlier element) are sent as words in `then`, for the browser AI to do; any
    other is only logged (_Following).

    `shows` is the text a check expects its element to show, for finding it. Two checks of one description with different
    texts are two elements: a click between them may have changed the page, and one area often holds both texts apart.
    One element serves both, as before, where a second one would be looked for in vain or badly: a group (both checks mean
    every item), a dropdown (_choice_roles pairs its read with the pick), after a step nobody did (_Following.behind), and
    where a third check could mean either (_checked_as_one). A wait until a text is gone watches the element of that text.
    A later `Get ...` step gets a look of its own, a second element for reading only, when the first look came too early
    (looked_too_early): on another page, or before a click on that very element. An element that a click takes away is
    looked for before that click (_look_order).
    `expects_count` is the number a check expects to count there, sent under the same conditions as `shows`; so is
    `wants_text`, which asks for the words of a message the request (`user_query`) checks without saying them.

    `dialog` is the answer the test gives to the browser's own dialogs from the plan's dialog step on. The element right
    before that step carries it too: a plan may name the answer after the click that opens the dialog. A `Wait For Alert`
    right after a click answers that click's own alert, whatever `Handle Future Dialogs` said; that one holds again after it.

    Returns (elements, step_element_ids) where step_element_ids maps a step's
    index in `steps` to the element id it resolved to. Locator-needing steps
    with no element_description get NO element (and no map entry) — the merge
    marks them found:false (planner defect → placeholder, accommodation (a)).

    ORPHAN NAVIGATION: a navigation step that no element's action triggers is
    stapled to the next element created, as the optional `navigate_before`
    key, so the browser service can render the instruction at its sequence
    position (prompts/workflow.py). Only navigations AFTER the first element
    qualify — one before it is already the workflow's `url` via
    extract_plan_url, and re-rendering it would tell the agent to navigate
    where it is already standing.

    Deliberately NOT per-element URL pinning. An element found on a new page
    because the PREVIOUS element's action changed pages is the documented
    model working (EXAMPLE_WORKFLOW_TEMPLATE: "elem_1's action caused a page
    change, so elem_2 is naturally found on the new page"); pinning it to the
    plan's most recent navigation would force the agent back and destroy the
    state that action created.
    """
    elements: list[dict[str, Any]] = []
    by_description: dict[str, dict[str, Any]] = {}
    to_read: dict[str, dict[str, Any]] = {}  # as by_description, with the later looks: an action never goes to one of these
    looked_at: dict[str, int] = {}  # element id -> the step at whose turn browser-service looks at it
    opened, acted_at, acted_on = -1, -1, None  # the last navigation; the last step that did something, and its element
    step_element_ids: dict[int, str] = {}
    pending_navigation: str | None = None
    dict_steps = [_as_dict(step) for step in steps]
    order = _look_order(dict_steps)
    dict_steps = [dict_steps[index] for index in order]
    loop_sources = {str(s.get("loop_source") or "").strip() for s in dict_steps if _is_for_step(s)} - {""}
    groups = {_element_name(step) for step in dict_steps if _is_group(step, loop_sources)}
    hover_apart = _hovered_and_read(dict_steps)
    beside = _texts_beside(dict_steps)
    as_one = _checked_as_one(dict_steps, beside)
    messages = message_checks(user_query)
    checked: dict[str, dict[str, dict[str, Any]]] = {}  # description -> text a check expects -> its element
    strongest: dict[str, int] = {}  # description -> the action its element ends with, by precedence
    for step in dict_steps:
        name, rank = _element_name(step), _ACTION_PRECEDENCE[action_for_keyword(step.get("keyword"))]
        strongest[name] = max(rank, strongest.get(name, 0))
    following = _Following()
    told_loop_end = -1
    dialog: dict[str, str] | None = None
    lasting = False  # `dialog` came from a step that answers every later dialog

    def is_final(element: dict[str, Any]) -> bool:
        """False when a later step gives the element another action: browser-service performs that one at its first turn."""
        return (element is not by_description.get(element["description"], element)
                or _ACTION_PRECEDENCE[element["action"]] == strongest[element["description"]])

    def looked_too_early(element: dict[str, Any], keyword: str, step: dict[str, Any], shown: bool) -> bool:
        """Was `element` looked at before the page showed what this step reads? After a navigation: the address is one of
        another page. After a click on it, or a key: "Click me" may be "Clicked!" now, elsewhere. `Get Classes` checks the
        classes seen at the look, so any action since then counts.

        Every other step keeps the first look: an action, a wait or a count (what it asks about may be gone, and a look
        would find nothing), a text the element was looked for with (`shown`), the text of a field that was typed into, a
        ticked box, a dropdown, a read after a click on something else (a date field after its calendar), and all that is
        no plain sequence.
        shortcut: a click on another element that redraws this one is not seen; upgrade when a real plan needs it.
        """
        if not keyword.startswith("get ") or keyword in _LOCATE_ONLY_KEYWORDS:
            return False
        if looked_at[element["id"]] < opened:
            return True
        name, actor = element["description"], by_description.get(element["description"], element)
        if (acted_at < looked_at[element["id"]] or following.behind or name in groups or name in as_one
                or actor["action"] == "select" or not _is_plain(step)):
            return False
        return keyword == "get classes" or (acted_on is actor and actor["action"] == "click" and not shown)

    for index, step in enumerate(dict_steps):
        keyword = _normalize_keyword(step.get("keyword"))
        if _loop_type(step) == "until" and index != told_loop_end:
            following.lose(index, "the loop it ends")

        if keyword in _NAVIGATION_KEYWORDS:
            # No elements yet ⇒ nothing has been located ⇒ this is the
            # pre-element navigation extract_plan_url already returns.
            # Consecutive navigations: the LAST is where the agent ends up, so
            # it overwrites — rendering an earlier one would send it back to a
            # page the plan has already left. The URL bar is the same one
            # extract_plan_url applies, so prose and non-navigable schemes
            # ("about:blank") attach nothing rather than becoming a real
            # navigation target.
            if elements:
                candidate = _url_candidate(step.get("value"))
                if candidate:
                    pending_navigation, opened = candidate, index
            following.last = following.on = None
            continue

        if keyword in _DIALOG_KEYWORDS and (answer := _dialog_answer(step)):
            one_alert = keyword == "wait for alert"
            if (one_alert and following.last is not None
                    and _normalize_keyword(dict_steps[index - 1].get("keyword")).startswith("click")):
                if not following.last.get("then"):  # else this click is one of `then`; the answer is the first click's
                    following.last["dialog"] = answer
                if lasting:
                    continue
            dialog, lasting = answer, lasting or not one_alert
            if following.last is not None:
                following.last.setdefault("dialog", dialog)
            continue

        if not _is_quiet(keyword):
            acted_at, acted_on = index, None
        description = _element_name(step)
        if not description:
            if not _is_quiet(keyword):
                following.tell(index, step, _then_words(step))
            continue
        action = action_for_keyword(step.get("keyword"))
        value = step.get("value")
        if action == "upload":
            value = _file_name(value)
            action = "upload" if value else "get_text"  # no name to give: the field is only located
        until = _until_words(dict_steps, index)

        same = f"hover over {description}" if action == "hover" and description in hover_apart else description
        text = None if description in groups else _expected_text(step, beside.get(description, ()))
        texts = checked.setdefault(description, {})
        said = (text or "").casefold() or _text_gone(step, texts)
        reads = action == "get_text" and _is_quiet(keyword)
        element = texts.get(said) or (to_read if reads else by_description).get(same)
        looks_again = False
        if (text and texts and text.casefold() not in texts and not following.behind and description not in as_one
                and element["action"] != "select"):
            element = None  # a second check, of another text
        elif element is not None and looked_too_early(element, keyword, step, said in texts):
            element, looks_again = None, True
        _mark_locate_only(element, step.get("keyword"))
        performed = element is None
        if element is None:
            element = {
                "id": f"elem_{len(elements) + 1}",
                "description": description,
                "action": action,
                "group": description in groups,
            }
            _mark_locate_only(element, step.get("keyword"), created=True)
            if pending_navigation:
                element["navigate_before"] = pending_navigation
                pending_navigation = None
            _apply_action_value(element, action, value)
            elements.append(element)
            looked_at[element["id"]] = index
            to_read[same] = element
            if not looks_again:
                by_description[same] = element
            following.last = element
            if not looks_again:  # a second look moves no focus: a key still goes to the field
                following.on = element
        else:
            stronger = _ACTION_PRECEDENCE[action] > _ACTION_PRECEDENCE[element["action"]]
            if element is not following.last and element is not following.on and (stronger or _is_quiet(keyword)):
                following.last = None
            if pending_navigation and not _is_quiet(keyword):
                # An ACTION on a description of an earlier page. It resolves to an
                # element that already rendered EARLIER in the list, so the
                # navigation cannot be placed at its own sequence position. Keep
                # the first occurrence: no stored plan does this (30 Dec 2026),
                # only reads come back, and those get a look of their own.
                logger.warning(
                    "Plan step %d navigates to %s and then reuses element "
                    "description %r from an earlier page — keeping the first "
                    "occurrence and dropping the navigation",
                    index, pending_navigation, description,
                )
                pending_navigation, opened = None, -1
            if stronger:
                element["action"] = action
                element.pop("value", None)
                element.pop("shows", None)
                element.pop("expects_count", None)
                element.pop("wants_text", None)
                _apply_action_value(element, action, value)
                performed = True
                if element.pop("then", None):
                    # browser-service performs this step at the element's first turn: before them now
                    following.lose(index, "the steps told before it")

        if performed and dialog:
            element["dialog"] = dialog

        # The element is found on the page of its own turn: nothing may have happened between that and this check.
        at_its_turn = (element["action"] == "get_text" and not following.behind
                       and (performed or (following.last is element and "then" not in element)))
        if text:
            texts[text.casefold()] = element
            if at_its_turn and description not in as_one:
                element.setdefault("shows", text)
        if at_its_turn and (count := _count_check(dict_steps, index)):
            element.setdefault("expects_count", count[1])
        if at_its_turn and not element["group"] and _checks_a_message(step, messages):
            element["wants_text"] = True

        if performed and not until:
            # A key gets only the click that focuses its element (Enter as well would press a button twice), and a
            # keyword this module does not know is only located.
            if keyword in _KEY_STEPS or (action == "get_text" and not _is_quiet(keyword)):
                following.lose(index, step.get("keyword"))
        elif not _is_quiet(keyword):
            it = element is following.on is following.last
            words = []
            if it or (element is following.on and keyword in _KEY_STEPS):  # the key goes where the focus is
                words = [until] if until else _then_words(step)
            if (not words and following.last is not None and is_final(element) and is_final(following.last)
                    and not (keyword in _KEY_STEPS and looked_at[element["id"]] < opened)):  # a field of an earlier page
                words = _again_words(step, element, it)
            # a click or a key on a file field opens the browser's NATIVE dialog
            following.tell(index, step, [] if element["action"] == "upload" else words, on=element)
            if until and following.last is not None:
                told_loop_end = index + 1

        if acted_at == index:
            acted_on = element
        step_element_ids[order[index]] = element["id"]

    return elements, dict(sorted(step_element_ids.items()))


# ---------------------------------------------------------------------------
# Merge (port checklist #7, #8)
# ---------------------------------------------------------------------------

def _entry_found(entry: dict[str, Any] | None) -> bool:
    """The single definition of "this element was found": the service said so
    AND handed over a usable locator. merge_locators and the stage summary
    both use it, so the SSE counts can never disagree with the merged steps (identify_elements
    also takes off the check_after_choice elements, whose check step merges as a placeholder).
    """
    return bool(entry and entry.get("found") and entry.get("best_locator"))


def _read_is_placeholder(entry: dict[str, Any]) -> bool:
    """bs sent a read_locator key with no usable value: no locator could be proven for reading
    the value after the pick, so a read after the pick has none. merge_locators and not_found_entries share this."""
    return "read_locator" in entry and not entry["read_locator"]


# What an entry says about the address, and nothing the look measured on the page (classes, a count, the browser AI's own step).
_ADDRESS_KEYS = ("found", "best_locator", "all_locators", "stability", "element_type", "tab", "visibility_filtered",
                 "row_anchored", "row_anchor_ambiguous")
# An address that names a shown text or a label: the click may have changed it, and a read would find what it looks for by itself.
_NAMES_A_TEXT_RE = re.compile(
    r"text(?:-is)?\(|text\s*=|(?<!\[)role=|contains\(|normalize-space|\[\s*\.\s*=|\b(?:aria-label|title|alt|value|placeholder)\s*[*^$~|]?=",
    re.IGNORECASE)
_OPENS_ANOTHER_PAGE = _NAVIGATION_KEYWORDS | {"go back", "go forward", "reload", "switch page"}


def _keep_first_looks(
    steps: list[dict[str, Any]], step_element_ids: dict[int, str], elements: list[dict[str, Any]],
    locator_mapping: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """The mapping, where a later look at an element (build_elements, looked_too_early) that found nothing has the address
    of the nearest look before it that did find it. The slider that got a key is still the same slider.

    Not after a page or a tab came between, not for `Get Classes` (the entry's classes are those before the click), not for
    a check of another text, and not with an address that names a text or only a place: the click may have moved the rows.
    Nor for a `Get Text` whose step names no text: a click that opens another page in the same tab is not seen here, and
    whatever stands at that address there would pass "it changed" or "it is not empty".
    shortcut: every other read there compares or shows what it finds at that address; upgrade when browser-service names the page.
    """
    turns: dict[str, list[int]] = {}
    for index, element_id in step_element_ids.items():
        turns.setdefault(element_id, []).append(index)
    keywords = [_normalize_keyword(step.get("keyword")) for step in steps]
    opened_a_tab = {entry.get("tab_opened_by") for entry in locator_mapping.values()}
    kept = dict(locator_mapping)
    for at, element in enumerate(elements):
        if element["action"] != "get_text" or _entry_found(kept.get(element["id"])):
            continue
        first = next((other for other in reversed(elements[:at]) if other["description"] == element["description"]
                      and other["action"] != "hover" and _entry_found(kept.get(other["id"]))), None)
        if first is None or first["id"] in opened_a_tab or len({first.get("shows"), element.get("shows")} - {None}) > 1:
            continue
        entry, reads = kept[first["id"]], turns[element["id"]]
        if (_NAMES_A_TEXT_RE.search(str(entry["best_locator"])) or entry.get("stability") == "positional" or any(
                keywords[index] == "get classes" or keywords[index] == "get text" and not _checked_text(steps[index]) for index in reads)
                or not _OPENS_ANOTHER_PAGE.isdisjoint(keywords[turns[first["id"]][0]:reads[0]])):
            continue
        kept[element["id"]] = {**(kept.get(element["id"]) or {}), "element_info": {},
                               **{key: entry[key] for key in _ADDRESS_KEYS if key in entry}}
        logger.info("The second look at %s found nothing, %s was the same element: its address is kept "
                    "(signal: first-look-kept)", element["id"], first["id"])
    return kept


def merge_locators(
    steps: list[Any],
    step_element_ids: dict[int, str],
    locator_mapping: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Staple the FULL locator_mapping contract onto each locator step.

    found:false, a missing mapping entry, or a missing element id all land on
    the same place: found=False and NO locator key — the Assembler's
    placeholder path. Non-locator steps pass through untouched (no found key).
    """
    merged: list[dict[str, Any]] = []
    roles = _choice_roles(steps, step_element_ids)
    for index, raw_step in enumerate(steps):
        step = _as_dict(raw_step)
        # Only PlannedStep fields feed the models below. The normal path is
        # already-validated PlannedStep dumps, but the raw-JSON fallback in
        # crew._extract_plan_steps can carry LLM key drift (a hallucinated
        # 'locator'/'element_type'), which would collide with the explicit
        # kwargs — filter, never trust.
        plan_fields = {
            key: step[key] for key in step.keys() & PlannedStep.model_fields.keys()
        }
        if not step_needs_locator(step):
            merged.append(PlannedStep(**plan_fields).model_dump(exclude_none=True))
            continue

        element_id = step_element_ids.get(index)
        entry = locator_mapping.get(element_id) if element_id else None
        if not _entry_found(entry):
            merged.append(
                IdentifiedElement(**plan_fields, found=False).model_dump(exclude_none=True)
            )
            continue

        role = roles.get(index)
        if role == "read" and "read_locator" in entry:
            if _read_is_placeholder(entry):
                merged.append(
                    IdentifiedElement(**plan_fields, found=False).model_dump(exclude_none=True)
                )
                continue
            # all_locators would still hold the opener's old-text candidates: drop them. The entry's own
            # stability describes the opener; an older bs sends no read_stability, so keep it then.
            entry = {**entry, "best_locator": entry["read_locator"], "all_locators": [],
                     "stability": entry.get("read_stability") or entry.get("stability")}
        merged.append(_identified_from_entry(plan_fields, entry, carry_option=role == "choose"))
    return merged


def _page_counts(
    steps: list[dict[str, Any]],
    step_element_ids: dict[int, str],
    elements: list[dict[str, Any]],
    locator_mapping: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """The checks whose number of elements the page does not hold; a proven page number is written into `steps`, in place.

    `steps` are the merged ones, before the assembler reads them: the number changes in the count step and its check
    (value, condition, step_description), as a whole number. browser-service counted at the element's own turn in the
    plan, so a later count of it is changed only when nothing was done, no page opened and nothing was waited for since.
    Each entry: `said` (the request's number), `shows` (the page's), `sure`, the element's `description` and `locator`.
    """
    expected = {element["id"]: element["expects_count"] for element in elements if "expects_count" in element}
    counts: dict[str, dict[str, Any]] = {}
    keywords = [_normalize_keyword(step.get("keyword")) for step in steps]

    def may_differ_since(first: int, index: int) -> bool:
        return any(not _is_quiet(k) or k in _NAVIGATION_KEYWORDS or k == "sleep" or k.startswith("wait ")
                   for k in keywords[first + 1:index])

    first: dict[str, int] = {}
    for index, element_id in step_element_ids.items():
        first.setdefault(element_id, index)
        check, entry = _count_check(steps, index), locator_mapping.get(element_id) or {}
        said, shows = expected.get(element_id), entry.get("page_count")
        if (not check or check[1] != said or not _entry_found(entry) or type(shows) is not int or shows < 1 or shows == said
                or may_differ_since(first[element_id], index)):
            continue
        # one element is what a wrong pick looks like: never a proven number
        sure = entry.get("page_count_sure") is True and shows > 1 and check[2]
        counts.setdefault(element_id, {
            "said": said, "shows": shows, "sure": sure, "locator": entry["best_locator"],
            "description": (steps[index].get("element_description") or "").strip()})
        if sure:
            # Not a part of a longer number, a price, a percentage, a date, a time, a range or an order number.
            number = re.compile(rf"(?<![\w£$€₹¥#/:-])(?<![£$€₹¥#]\s)(?<!\d[.,]){said}(?![.,/:-]?\d)(?!\s?[%£$€₹¥])(?!\w)")
            for at in {index, check[0]}:
                for key in ("value", "condition_expression", "step_description"):
                    if isinstance(steps[at].get(key), str):
                        steps[at][key] = number.sub(str(shows), steps[at][key])
    return list(counts.values())


# What reads the picked option's words, and what compares them. An allowlist: a count, a number and any other attribute
# of the option keep the plan's.
_OPTION_TEXT_READS = frozenset({"get selected options", "get select options", "get text"})
_TEXT_CHECK_RE = re.compile(r"should (?:not )?(?:be equal(?: as strings)?|be true|contain|start with|end with|match)")


def _use_option_labels(
    steps: list[dict[str, Any]],
    step_element_ids: dict[int, str],
    locator_mapping: dict[str, dict[str, Any]],
) -> None:
    """The plan's words of a picked option become the page's (`option_label`) in `steps`, the merged ones, in place: in
    the select step (browser-service matches loosely, the test selects by the exact label) and in the checks of the text
    of the same dropdown up to its next pick; in an expression only where they stand in quotes. A plan that picks by
    `value` or `index`, in the value or in the keyword's name, stays, and so does a label that a Robot cell would change.
    On a page of another address the same locator may be another dropdown: there it must have the same description too.
    shortcut: a page that a click or a tab brought is not told apart; upgrade when browser-service says so."""
    pages = [_address_key(_url_candidate(step.get("value")) or "") if _normalize_keyword(step.get("keyword")) in _NAVIGATION_KEYWORDS
             else None for step in steps]
    for index, role in _choice_roles(steps, step_element_ids).items():
        label = (locator_mapping.get(step_element_ids[index]) or {}).get("option_label")
        planned, own = str(steps[index].get("value") or ""), _canon_locator(steps[index].get("locator"))
        said = _as_typed_by_bs(planned)
        strategy = "" if said == " ".join(planned.split()) else planned.split()[0].lower()
        if (role != "choose" or not own or not said or strategy in ("value", "index") or _VARIABLE_RE.search(planned)
                or _normalize_keyword(steps[index].get("keyword")).endswith((" by value", " by index"))
                or not isinstance(label, str) or label == said or not 0 < len(label) <= 100
                or not label.isprintable() or robot_cell(label, typed=True) != label):
            continue
        words = re.compile(rf"(?<![\w{{]){re.escape(said)}(?!\w)")  # the 3 of ${3} is a number
        quoted = re.compile(rf"(?<=['\"]){re.escape(said)}(?=['\"])")
        other = re.compile(rf"(?!{re.escape(said)})(?:value|index)\b", re.IGNORECASE)
        python = re.compile(rf"(?:(?:label|text)\s+)?(?!{re.escape(said)})(?:validate|then|evaluate)\s", re.IGNORECASE)
        in_it = True
        here = page = next((page for page in reversed(pages[:index]) if page is not None), None)
        for at in range(index, len(steps)):
            step, keyword = steps[at], _normalize_keyword(steps[at].get("keyword"))
            if at > index:
                page = page if pages[at] is None else pages[at]
                locator = str(step.get("locator") or "")
                if locator:  # "#kind option:checked" is read in the dropdown too
                    in_it = own in (_canon_locator(locator), _canon_locator(locator.split(" ")[0])) and (
                        page == here or _element_name(step) == _element_name(steps[index]))
                elif not keyword.startswith("should "):
                    in_it = False  # a `Should ...` checks what the step before it read
                if in_it and action_for_keyword(keyword) == "select":
                    break
                if locator:
                    in_it = in_it and keyword in _OPTION_TEXT_READS and not other.match(str(step.get("value") or ""))
                elif not _TEXT_CHECK_RE.fullmatch(keyword):
                    continue
            for key in ("value", "condition_expression", "step_description") if in_it else ():
                if not isinstance(step.get(key), str) or label in step[key]:
                    continue
                expression = key == "condition_expression" or key == "value" and (
                    keyword.endswith("be true") or bool(python.match(step[key])))
                if not expression:
                    step[key] = words.sub(lambda _: label, step[key])
                elif "'" not in label and '"' not in label:  # a quote would end the string in the expression
                    step[key] = quoted.sub(lambda _: label, step[key])
                if key != "step_description" and said in step[key] and label not in step[key]:
                    break  # the check keeps the plan's number, and so do its words
        logger.info("%s picks the option by its own words on the page (signal: option-label)", step_element_ids[index])


def _choice_roles(steps: list[Any], step_element_ids: dict[int, str]) -> dict[int, str]:
    """{step index: "choose" | "read"} for the steps the dropdown record tier touches.

    "choose" = the FIRST select-action step of an element (bs recorded that step's value);
    "read" = a locate-only step of the same element AFTER it, a hover too. Every other step keeps today's path.
    """
    chosen: set[str] = set()
    roles: dict[int, str] = {}
    for index, raw_step in enumerate(steps):
        element_id = step_element_ids.get(index)
        if element_id is None:
            continue
        action = action_for_keyword(_as_dict(raw_step).get("keyword"))
        if action == "select" and element_id not in chosen:
            chosen.add(element_id)
            roles[index] = "choose"
        elif action in ("get_text", "hover") and element_id in chosen:
            roles[index] = "read"
    return roles


def _identified_from_entry(
    plan_fields: dict[str, Any], entry: dict[str, Any], carry_option: bool = False
) -> dict[str, Any]:
    """Full-contract IdentifiedElement dump for a found mapping entry."""
    info = entry.get("element_info") or {}
    option_locator = (entry.get("option_locator") or None) if carry_option else None
    identified = IdentifiedElement(
        **plan_fields,
        locator=entry.get("best_locator"),
        found=True,
        # The old prompt's extraction rule, now code: element_type when
        # the service classified it, otherwise the observed tagName.
        element_type=entry.get("element_type") or info.get("tagName") or None,
        dropdown_framework=entry.get("dropdown_framework") or "",
        select_id=entry.get("select_id"),
        datepicker_framework=entry.get("datepicker_framework") or "",
        element_classes=info.get("className") or "",
        aria_invalid=str(info.get("ariaInvalid") or ""),
        parent_classes=info.get("parentClassName") or "",
        stability=entry.get("stability") or "stable",
        all_locators=entry.get("all_locators") or [],
        # ASTPP flags: stapled only when True (None → dropped by
        # exclude_none), mirroring the service's emitted-only-when-True
        # payload shape. row_anchor_ambiguous pairs with
        # stability='positional', which already drives the WARNING comment.
        visibility_filtered=entry.get("visibility_filtered") or None,
        row_anchored=entry.get("row_anchored") or None,
        row_anchor_ambiguous=entry.get("row_anchor_ambiguous") or None,
        option_locator=option_locator,
        option_typed=entry.get("option_typed") if option_locator else None,
    )
    return identified.model_dump(exclude_none=True)


_ROBOT_VARIABLE_OPENER = re.compile(r"([$@&%])\{")
_NOT_EXPANDED = ("element_type", "dropdown_framework", "select_id", "option_locator", "option_typed")
# Plain clicks only: a checkbox or key step on the opener does not open its list.
_PLAIN_CLICKS = frozenset({"click", "click element", "click button", "click link"})


def robot_cell(text: str, typed: bool = False) -> str:
    """`text` as one Robot cell, so the assembler copies it and Robot reads it back unchanged (design 4.5).

    Every `\\` is doubled and `${ @{ &{ %{` get a backslash. A locator (typed=False) starting `#` or `.` gets
    `css=` (else Robot reads a comment). A typed value (typed=True) gets, instead, a leading `#` -> `\\#` and its
    first `=` -> `\\=` (`Keyboard Input` has `delay` / `input` arguments: "delay=5" became a named one).
    Robot splits a cell on 2+ spaces or a tab, so a run of spaces keeps one and gets `${SPACE}` per extra one
    (a `[` after it gets `\\`), and a tab / newline / carriage return becomes `\\t` / `\\n` / `\\r`.
    """
    if not typed and text[:1] in ("#", "."):
        text = "css=" + text
    text = _ROBOT_VARIABLE_OPENER.sub(r"\\\1{", text.replace("\\", "\\\\"))
    if typed:
        text = re.sub(r"^#", r"\\#", text).replace("=", "\\=", 1)
    text = re.sub(" {2,}", lambda run: " " + "${SPACE}" * (len(run.group()) - 1), text)
    # `${SPACE}[USD]` is an item access of ${SPACE}.
    text = text.replace("${SPACE}[", "${SPACE}\\[")
    return text.replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


_RF_SELECT_PREFIXES = frozenset({"label", "value", "text", "index"})


def _as_typed_by_bs(value: str) -> str:
    """The value as browser-service typed it: its RF strategy prefix (label/value/text/index) dropped and
    its spaces collapsed (bs `_strip_rf_select_prefix` + `" ".join(value.split())`; keep the two in step)."""
    parts = value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() in _RF_SELECT_PREFIXES:
        value = parts[1]
    return " ".join(value.split())


def expand_recorded_choices(steps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Turn each choose step bs recorded an option for into plain clicks, so no dropdown template fires.

    `Click <opener>`, then `Keyboard Key press ControlOrMeta+A` and `Keyboard Input insertText <value>` when bs
    typed to reveal the option, then `Click <option>`; the option and the value are handed over already escaped
    (robot_cell). Any other step passes through. Returns the steps and the escaped option locators (a later
    check looks for them in the code).
    """
    expanded: list[dict[str, Any]] = []
    option_cells: list[str] = []
    for step in steps:
        option, opener = step.get("option_locator"), step.get("locator")
        if not option or not opener:
            expanded.append(step)
            continue
        cell = robot_cell(option)
        option_cells.append(cell)
        shared = {k: v for k, v in step.items() if k in PlannedStep.model_fields and k not in ("keyword", "value")}
        plain = {**shared, "found": True}
        prev = expanded[-1] if expanded else {}
        # A planned Click on this opener just before: a second one would close a toggling widget again.
        if not (_normalize_keyword(prev.get("keyword")) in _PLAIN_CLICKS and prev.get("found")
                and prev.get("locator") == opener):
            expanded.append({**{k: v for k, v in step.items() if k not in _NOT_EXPANDED and k != "value"}, "keyword": "Click"})
        if step.get("option_typed"):
            # bs selects all before typing so the value replaces the box's text; insertText alone appends
            expanded.append({**plain, "keyword": "Keyboard Key", "value": "press    ControlOrMeta+A"})
            expanded.append({**plain, "keyword": "Keyboard Input",
                             "value": "insertText    " + robot_cell(_as_typed_by_bs(str(step.get("value") or "")), typed=True)})
        expanded.append({**plain, "keyword": "Click", "locator": cell})
    return expanded, option_cells


# ---------------------------------------------------------------------------
# Orchestration: ONE tool call, no retry (port checklist #6, #7)
# ---------------------------------------------------------------------------

_batch_tool = None


def _default_run_tool(
    elements: list[dict[str, Any]], url: str, user_query: str, secrets: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Call the real batch tool (lazy import keeps unit tests network-free)."""
    global _batch_tool
    if _batch_tool is None:
        from tools.browser_use_tool import BatchBrowserUseTool
        _batch_tool = BatchBrowserUseTool()
    return _batch_tool._run(elements=elements, url=url, user_query=user_query, secrets=secrets)


_SECRET_VALUE_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]{0,63})\s*\}\}")


def _secret_values(elements: list[dict[str, Any]]) -> dict[str, str]:
    """{NAME: the org's stored value} for each value that is exactly `{{NAME}}`; `elements` is not
    changed. Nothing to hand over (no such value, no user, no org, name no longer stored) is {}.
    A lost or unset key raises (SecretsUnavailable; an unreadable stored value as a RuntimeError
    sentence) and fails the generation."""
    wanted = {}
    for index, element in enumerate(elements):
        value = element.get("value")
        match = _SECRET_VALUE_RE.fullmatch(value) if isinstance(value, str) else None
        if match:
            wanted[index] = match.group(1).upper()
    if not wanted:
        return {}
    from cryptography.fernet import InvalidToken
    from src.backend.auth import secrets  # lazy: the auth stack stays out of plain element tests

    org_id = secrets.org_of(structlog.contextvars.get_contextvars().get("user_id"))
    if not org_id:
        return {}
    try:
        stored = secrets.get_values(org_id, set(wanted.values()))
    except InvalidToken:  # carries no text: the user would see a blank "An error occurred: "
        raise RuntimeError(
            "This request's secrets cannot be read with this server's SECRETS_ENCRYPTION_KEY. "
            "Add them again on the Secrets page, then try again."
        ) from None
    return dict(stored)


_QUOTED = re.compile(r'"[^"]*"|\'[^\']*\'')


def _swap_text(text: str, kind: str, name_of_value: dict[str, str]) -> str:
    """`text` with each stored value, longest first and in ONE pass, written as `%{NLRF_SECRET_NAME}`.
    kind "locator": the value as a whole word (no letter, digit or `_` beside it, case-sensitive) inside a
    quoted part, or the entire text after `id=` / `text=` / `css=#` / `#`. kind "words": a whole word
    anywhere (a description, never code). kind "token": a whole space-separated token (a class, an id)."""
    alt = "|".join(re.escape(v) for v in sorted(name_of_value, key=len, reverse=True))

    def ref(match: re.Match[str]) -> str:
        return "%{NLRF_SECRET_" + name_of_value[match.group(0)][2:-2] + "}"

    word = re.compile(rf"(?<!\w)(?:{alt})(?!\w)")
    if kind == "token":
        return re.sub(rf"(?<!\S)(?:{alt})(?!\S)", ref, text)
    if kind == "words":
        return word.sub(ref, text)
    whole = re.fullmatch(rf"(id=|text=|css=#|#)({alt})", text)
    if whole:
        return whole.group(1) + ref(re.match(alt, whole.group(2)))
    return _QUOTED.sub(lambda quoted: word.sub(ref, quoted.group(0)), text)


def _swap_entry(entry: dict[str, Any], name_of_value: dict[str, str]) -> dict[str, Any]:
    """A copy of one found entry with the fields browser-service may echo a typed value into swapped
    (`_swap_values_back`); keys and every other field, bs vocabulary included, stay as sent."""
    out = dict(entry)

    def swap(container: dict[str, Any], key: str, kind: str) -> None:
        if isinstance(container.get(key), str):
            container[key] = _swap_text(container[key], kind, name_of_value)

    swap(out, "best_locator", "locator")
    if isinstance(out.get("hover_first"), str):  # the element's address, as best_locator, and the way up to its block
        out["hover_first"] = " >> ".join(_swap_text(part, "locator", name_of_value) for part in out["hover_first"].rsplit(" >> ", 1))
    swap(out, "select_id", "token")
    if isinstance(out.get("element_info"), dict):
        out["element_info"] = dict(out["element_info"])
        swap(out["element_info"], "className", "token")
        swap(out["element_info"], "parentClassName", "token")
    if isinstance(out.get("all_locators"), list):
        out["all_locators"] = [dict(item) if isinstance(item, dict) else item for item in out["all_locators"]]
        for item in out["all_locators"]:
            if isinstance(item, dict):
                swap(item, "locator", "locator")
                swap(item, "strategy", "words")
    return out


# The strings of a found entry that are no text of the page (browser-service's own words, ids of elements), and those that
# _swap_entry or the rule for the recorded locators treats. A new key is a text of the page until it stands here.
_NO_PAGE_TEXT = frozenset({
    "best_locator", "hover_first", "option_locator", "read_locator", "select_id", "element_type", "dropdown_framework",
    "datepicker_framework", "stability", "read_stability", "changed_by_action", "tab_opened_by"})


def _drop_recorded_secrets(entry: dict[str, Any], name_of_value: dict[str, str]) -> dict[str, Any]:
    """`entry` without a text of the page (`option_label`, `page_text`: every string that is not in _NO_PAGE_TEXT) and
    without a recorded option / read locator holding any stored value, the element's own included
    (option_typed goes with option_locator, read_stability with read_locator). A reference inside an option
    locator would be escaped by robot_cell and break, and a read locator that names a stored value reads text
    holding it, so neither is swapped: option_locator is dropped (no expansion); read_locator is set to "", so
    `_read_is_placeholder` reports the read as not found instead of reusing the opener's pre-pick locator.
    Unchanged: the same dict."""
    drop = [key for key in ("option_locator", "read_locator")
            if isinstance(entry.get(key), str) and _swap_text(entry[key], "locator", name_of_value) != entry[key]]
    texts = [key for key, value in entry.items() if key not in _NO_PAGE_TEXT and isinstance(value, str)
             and _swap_text(value, "words", name_of_value) != value]
    if texts:
        logger.info("A text of the page holds a stored value and is not used: %s (signal: page-text-secret)", ", ".join(texts))
        drop += texts
    if "option_locator" in drop:
        drop.append("option_typed")
    if "read_locator" in drop:
        drop.append("read_stability")
    out = {k: v for k, v in entry.items() if k not in drop} if drop else entry
    if "read_locator" in drop:
        out["read_locator"] = ""
    return out


def _swap_values_back(
    response: dict[str, Any], name_of_value: dict[str, str], elements: list[dict[str, Any]],
) -> dict[str, Any]:
    """`response` with the stored values browser-service echoed into a FOUND entry's locators, strategy
    text, classes and select id written as `%{NLRF_SECRET_NAME}` (whole word only; see `_swap_text`).
    Never dict keys, bs vocabulary (status, element_type, ...), not-found entries, or the element that
    types that NAME (plan value exactly `{{NAME}}`; `link_secret_fields` owns its field). A recorded option /
    read locator or a text of the page holding any stored value, that element's own included, is dropped / emptied
    (`_drop_recorded_secrets`).
    Entries that change are copies; every other top-level key stays as sent."""
    mapping = response.get("locator_mapping")
    if not name_of_value or not isinstance(mapping, dict):
        return response
    typed: dict[str, set[str]] = {}
    for element in elements:
        value = element.get("value")
        match = _SECRET_VALUE_RE.fullmatch(value) if isinstance(value, str) else None
        if match:
            typed.setdefault(element.get("id"), set()).add("{{" + match.group(1).upper() + "}}")
    swapped = {}
    for element_id, entry in mapping.items():
        if isinstance(entry, dict) and entry.get("found"):
            entry = _drop_recorded_secrets(entry, name_of_value)
            if isinstance(entry.get("own_step"), dict):  # the button beside the field: the field's own value is swapped there too
                entry = {**entry, "own_step": _swap_entry(entry["own_step"], name_of_value)}
            own = typed.get(element_id, ())
            others = {v: ref for v, ref in name_of_value.items() if ref not in own}
            if others:
                entry = _swap_entry(entry, others)
        swapped[element_id] = entry
    return {**response, "locator_mapping": swapped}


def secret_fields(merged: list[dict[str, Any]]) -> tuple[tuple[str, str | None], ...]:
    """The plan's typing steps on fields browser-service found, as `(locator, NAME or None)` in plan order:
    NAME (upper-cased) when the step's value is exactly `{{NAME}}`, None for any other value; () when no
    step types a secret. Kept beside the steps like not_found (#166: link_secret_fields reads it)."""
    fields = []
    for step in merged:
        if step.get("found") and step.get("locator") and action_for_keyword(step.get("keyword") or "") == "input":
            value = step.get("value")
            match = _SECRET_VALUE_RE.fullmatch(value) if isinstance(value, str) else None
            fields.append((step["locator"], match.group(1).upper() if match else None))
    return tuple(fields) if any(name for _, name in fields) else ()


def typed_texts(merged: Sequence[dict[str, Any]]) -> tuple[tuple[str, str | None], ...]:
    """The plan's typing steps on fields browser-service found, as `(locator, the text as a Robot cell or None)` in plan
    order: None for a stored secret, a variable, no text, and a text in quotes (are they typed too?). For
    robot_code_normalizer.type_planned_texts, as secret_fields is for link_secret_fields."""
    fields = []
    for step in merged:
        if step.get("found") and step.get("locator") and action_for_keyword(step.get("keyword") or "") == "input":
            value = str(step.get("value") or "")
            plain = value.strip() and not _VARIABLE_RE.search(value) and not re.fullmatch(r"\s*(['\"]).*\1\s*", value, re.DOTALL)
            fields.append((step["locator"], robot_cell(value.strip(), typed=True) if plain else None))
    return tuple(fields)


def waits_until_gone(merged: Sequence[dict[str, Any]]) -> bool:
    """Does the plan only wait until its elements that were not found are gone ("wait until the spinner disappears"), and
    check it of none? For robot_code_normalizer.refuse_unfound_checks.
    shortcut: English only, as _VERIFY_Q is; in another language such a wait is stopped too. Upgrade when such plans come."""
    gone = [str(step.get("step_description") or "") for step in merged if step.get("found") is False
            and (_normalize_keyword(step.get("keyword")) == "wait until element is not visible"
                 or str(step.get("value") or "").strip().lower() in ("hidden", "detached"))]
    return bool(gone) and all(_WAITS_RE.search(sentence) and not _VERIFY_Q.search(sentence) for sentence in gone)


_REAL_BOX_RE = re.compile(r"\b(?:checkbox|radio)(?: button)? input\b", re.IGNORECASE)


def box_locators(merged: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    """The locators of the plan's steps that name a checkbox or radio INPUT, for robot_code_normalizer.read_box_states."""
    return tuple(step["locator"] for step in merged if step.get("found") and step.get("locator")
                 and _REAL_BOX_RE.search(step.get("element_description") or "")
                 and str(step.get("element_type") or "input").lower() in ("checkbox", "radio", "input"))


# "input" and "textarea" are the tag of the element browser-service pointed at; "date-picker" is only given to an <input>.
_TEXT_FIELD_TYPES = frozenset({"input", "textarea", "date-picker"})


def text_fields(merged: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    """The locators that every found step of the plan calls a text field, for
    robot_code_normalizer.rewrite_typed_value_reads. Its `value` property is the text it shows; a `<li>`, `<button>` or
    custom element has another one or none. That the locator finds the very element whose tag was read is not proven.
    A checkbox or radio that goes by its tag only is left out by the plan's words for it: its property is "on"."""
    boxes = box_locators(merged)
    proven: dict[str, bool] = {}
    for step in merged:
        if step.get("found") and (locator := step.get("locator")):
            proven[locator] = proven.get(locator, True) and str(step.get("element_type") or "").lower() in _TEXT_FIELD_TYPES
    return tuple(locator for locator, always in proven.items() if always and locator not in boxes)


# What an upload step may ask for and a line of text is not: such a file stays the user's to give.
_NO_TEXT_FILE_RE = re.compile(
    r"\b(?:pictures?|images?|photos?|avatar|logo|icon|screenshot|png|jpe?g|gif|svg|webp|pdf|docx?|word|excel|xlsx?|spreadsheet|"
    r"pptx?|powerpoint|zip|archive|videos?|audio|mp[34]|music|resume|résumé|cv|folder|director(?:y|ies)|files)\b|\w\.[a-z]\w{1,4}\b",
    re.IGNORECASE)
# The kinds of text file a step may name -> the file's ending, its type, a small content as a Robot cell.
_TEXT_FILES = {
    "csv": ("csv", "text/csv", r"id,name\n1,Example"),
    "json": ("json", "application/json", '{"name": "Example"}'),
    "xml": ("xml", "application/xml", "<example/>"),
    "html": ("html", "text/html", "<p>Example</p>"),
}


def example_upload(merged: Sequence[dict[str, Any]]) -> tuple[str, str, str] | None:
    """The ending, type and content of a small file for a plan that uploads one and says no name: a plain text, or the kind
    its step asks for. None when every upload names its file, two steps ask for different kinds, or the step wants a file
    that is no text (a picture, a PDF, a CV) or several. For robot_code_normalizer.make_upload_file."""
    kinds = set()
    for step in merged:
        if action_for_keyword(step.get("keyword") or "") != "upload" or str(step.get("value") or "").strip():
            continue
        sentence = f"{step.get('step_description') or ''} {step.get('element_description') or ''}"
        named = {kind for kind in _TEXT_FILES if re.search(rf"\b{kind}\b", sentence, re.IGNORECASE)}
        if _NO_TEXT_FILE_RE.search(sentence) or len(named) > 1:
            return None
        kinds.add(_TEXT_FILES[named.pop()] if named else ("txt", "text/plain", "Example text"))
    return kinds.pop() if len(kinds) == 1 else None


# The states Browser's `Wait For Elements State` knows, and two words plans use for them.
_STATE_WORDS = frozenset({
    "attached", "detached", "visible", "hidden", "enabled", "disabled", "editable", "readonly", "selected", "deselected",
    "focused", "defocused", "stable", "checked", "unchecked", "clickable", "present"})
_WAITS_RE = re.compile(r"\bwait(?:s|ing)?\b", re.IGNORECASE)
_NUMBER_WORDS = {word: str(n) for n, word in enumerate("one two three four five six seven eight nine ten".split(), 1)}
# "90 seconds", "two minutes" (not the end of "twenty-two"), "1 hour"; the limit may be two of them: "1 minute 30 seconds".
# Not an age ("2 hours ago") and not a bare h ("the 24h volume").
_TIME = rf"(\d+(?:\.\d+)?|(?<!\w)(?<!ty[ -])(?:{'|'.join(_NUMBER_WORDS)}))[ -]*(?:(s|secs?|seconds?)|(hours?)|mins?|minutes?)\b(?! ago)"
_TIME_LIMIT_RE = re.compile(rf"{_TIME}(?:,? (?:and )?{_TIME})?", re.IGNORECASE)
_AWAITED_SECONDS = 60.0         # who asks to wait expects it to take a while; the longest wait of the other lines is 30s
_REFUSED_WAIT_SECONDS = 30.0    # as long as the change-wait it stands for
_LONGEST_WAIT_SECONDS = 1200.0  # a run is stopped after 30 minutes (TEST_EXECUTION_TIMEOUT)


def awaited_values(merged: Sequence[dict[str, Any]]) -> tuple[tuple[str, ...], ...]:
    """The plan's steps that wait until an element shows a text or a number of elements is there, as `(locator, the text,
    "" for a count, time limit)`: the limit the step's sentence names, else 60 seconds. For
    robot_code_normalizer.add_value_waits. A wait for a state (`visible`, `enabled`) is none: its keyword waits by itself;
    nor is the end of a repeated action (loop_type UNTIL), a stored secret or a variable. A read whose change-wait was
    refused, or one behind an action (_late_reads), is one too (`wait_for_value`, identify_elements), with "refused" as a
    fourth part when its sentence does not ask to wait."""
    waits = []
    for step in merged:
        keyword, value = _normalize_keyword(step.get("keyword")), str(step.get("value") or "").strip()
        sentence = str(step.get("step_description") or "")
        asked = keyword.startswith("wait ") or _WAITS_RE.search(sentence)
        if not step.get("found") or not step.get("locator") or _loop_type(step) or not (asked or step.get("wait_for_value")):
            continue
        if keyword in _COUNT_KEYWORDS:
            value = ""
        elif not value or value.lower() in _STATE_WORDS or _VARIABLE_RE.search(value) or "{{" in value:
            continue
        if value:  # "until the clock shows 5 seconds" names no limit; the 3 in "30 seconds" is not the value 3
            sentence = re.sub(rf"(?<![\w.]){re.escape(value)}(?!\w|\.\d)", " ", sentence)
        limit = _TIME_LIMIT_RE.search(sentence)
        seconds = sum(float(_NUMBER_WORDS.get(number.lower(), number)) * (1 if s else 3600 if h else 60)
                      for number, s, h in re.findall(_TIME, limit[0], re.IGNORECASE)) if limit else (
                          _AWAITED_SECONDS if asked else _REFUSED_WAIT_SECONDS)
        locator = step["locator"] + (CHOSEN_OPTION if _asks_the_chosen_number(step) else "")
        waits.append((locator, value, f"{min(max(seconds, 1), _LONGEST_WAIT_SECONDS):g}s", *(() if asked else ("refused",))))
    return tuple(waits)


def _late_reads(steps: list[dict[str, Any]], merged: list[dict[str, Any]], other: Collection[int] = ()) -> list[int]:
    """The `Get Text` steps with a planned text behind an action: a click may open a page whose script writes the text a
    moment later, and the test reads it 20 ms after the page came ("" for a name, "35.0" for "$35.00"). `Go To` and
    `New Page` wait until the page has loaded, so what follows them directly is none. Nor is a step of `other`:
    browser-service saw other words there, the test will be red and need not be so 30 seconds later."""
    late, acted = [], False
    for index, step in enumerate(steps):
        keyword = _normalize_keyword(step.get("keyword"))
        if keyword in _NAVIGATION_KEYWORDS:
            acted = False
        elif not _is_quiet(keyword):
            acted = True
        elif acted and _checked_text(step) and _is_plain(step) and merged[index].get("found") and index not in other:
            late.append(index)
    return late


# What a sentence says that asks what a drop-down offers, not what stands in it.
# shortcut: English only, as _VERIFY_Q is; a plan in another language asks for the chosen one. Upgrade when such plans come.
_OF_ITS_OPTIONS_RE = re.compile(
    r"\b(?:options?|choices?|lists?|listed|entr(?:y|ies)|offer\w*|available|contain\w*|includ\w*|ha(?:s|ve)|between|up to|from)\b", re.IGNORECASE)


def _asks_the_chosen_number(step: dict[str, Any]) -> bool:
    """Does this step check the number that stands in a drop-down ("quantity is 1")? `Get Text` gives every option of it."""
    return (_normalize_keyword(step.get("keyword")) == "get text" and str(step.get("element_type") or "").lower() == "select"
            and not step.get("dropdown_framework") and re.fullmatch(r"\d+", str(step.get("value") or "").strip()) is not None
            and _is_plain(step) and not _OF_ITS_OPTIONS_RE.search(str(step.get("step_description") or "")))


def chosen_numbers(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """`(locator, number)` of the drop-downs whose number the plan checks, for robot_code_normalizer.read_chosen_options."""
    return tuple((step["locator"], str(step["value"]).strip()) for step in plan_steps
                 if step.get("found") and step.get("locator") and _asks_the_chosen_number(step))


# shortcut: English only, as _VERIFY_Q is; in another language the words alone are checked. Upgrade when such plans come.
_A_MESSAGE_RE = re.compile(r"\b(?:message|notification|notice|toast|alert|banner)\b", re.IGNORECASE)


def messages_to_see(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """`(locator, words)` of each message whose words the plan checks right behind an action, for
    robot_code_normalizer.look_for_messages. A step in between may be one the message is gone after."""
    seen = []
    for before, step in pairwise(plan_steps):
        if (not _is_quiet(_normalize_keyword(before.get("keyword"))) and step.get("found") and step.get("locator")
                and (words := _checked_text(step)) and _is_plain(step) and str(step.get("element_type") or "").lower() not in _NOT_SEEN_TYPES
                and _A_MESSAGE_RE.search(str(step.get("element_description") or ""))):
            seen.append((step["locator"], words))
    return tuple(seen)


# An option of a closed list counts as hidden, and a `collection` is several elements.
_NOT_SEEN_TYPES = frozenset({"option", "select", "collection"})
# A class that names the state: "is-disabled", "Button_disabled__x3Fa"; not "disabled:opacity-50", which every button may have.
_DISABLED_CLASS_RE = re.compile(r"(?:^|\s)[^\s:]*disabled[^\s:]*(?=\s|$)", re.IGNORECASE)
# "is no longer disabled", "does not appear to be disabled": the plan's value may still say disabled. "Not selectable and disabled" is.
_NOT_DISABLED_RE = re.compile(
    r"\b(?:not|no longer|never|none|without|\w+n['’]t)\b(?:(?!\b(?:and|but|because|since)\b)[^.,;:()])*\bdisabled\b|\benabled\b", re.IGNORECASE)


def _ask_for_disabled(merged: list[dict[str, Any]]) -> None:
    """A `Get Classes` step whose value is the state "disabled" asks the browser for that state, in place. A disabled box
    seldom has a class of that name: the test then held EXPECTED_STATE_CLASS and could not pass. A link that is only painted so
    has the class, and keeps its step."""
    for step in merged:
        classes = f"{step.get('element_classes') or ''} {step.get('parent_classes') or ''}"
        if (_normalize_keyword(step.get("keyword")) == "get classes" and step.get("found")
                and str(step.get("value") or "").strip().lower() == "disabled" and not _DISABLED_CLASS_RE.search(classes)
                and not _NOT_DISABLED_RE.search(str(step.get("step_description") or ""))):
            step.update(keyword="Wait For Elements State", value="disabled")
            logger.info("A plan step asks for a class where the browser knows the state: it asks for disabled (signal: disabled-state)")


# In such a sentence the text may have to be empty: "the message is gone", "whether an error is shown".
# shortcut: English only, as _VERIFY_Q is; a plan in another language gets no check. Upgrade when such plans come.
_MAY_BE_EMPTY_RE = re.compile(
    r"\b(?:no|not|never|none|nothing|empty|blank|without|clear(?:s|ed)?|resets?|remov\w+|gone|disappear\w*|hidden|if|whether)\b"
    r"|\bcheck[ -]?(?:in|out)\b"  # "Get the check-in date" checks nothing
    r"|n[’']t\b", re.IGNORECASE)


# A name with an ending that holds a letter: "webdrivermanager.png", "My report.7z"; no path, no address, no number.
_FILE_NAME_RE = re.compile(r"[^\\/:*?\"'<>|={}$@&%#\t\n]+(?<! )\.(?=\d*[a-z])[a-z\d]{1,8}", re.IGNORECASE)
# The answers to a dialog and the words for the dialog itself: a value like that is no text of its message.
_NO_MESSAGE_RE = re.compile(
    r"ok(?:ay)?|yes|no|cancel|close|accept\w*|dismiss\w*|confirm\w*|true|false|alert|prompt|dialog|pop-?up|message|text", re.IGNORECASE)
# "type Maria and accept": there the value is what the test types into the prompt.
# shortcut: English only, as _VERIFY_Q is; a plan in another language gets no check. Upgrade when such plans come.
_ANSWERS_RE = re.compile(
    r"\b(?:typ(?:e[sd]?|ing)|enter(?:s|ed|ing)?|input\w*|fill\w*|answer\w*|respon\w*|repl(?:y|ies|ied|ying)|writ\w*|send\w*|put\w*"
    r"|provid\w*|suppl\w*)\b", re.IGNORECASE)
# What a sentence about the dialog's words holds: "Confirm the prompt with Maria" is no such one.
_OF_ITS_WORDS_RE = re.compile(
    r"\b(?:messages?|texts?|words?|says?|saying|reads?|shows?|showing|displays?|contains?|containing|asks?|asking|warns?|about|mentions?"
    r"|appears?|shown|displayed|equals?)\b", re.IGNORECASE)


# "the file name contains report.csv", "it ends with report.csv", "has report.csv in its name": a part of the name.
_PART_OF_A_NAME_RE = re.compile(
    r"\b(?:start|begin|end)(?:s|n?ing)? (?:with|in)\b|name\W+(?:(?!(?:is|and|equals?)\b)\w+\W+){0,6}(?:contain|includ)"
    r"|\bin (?:its|the) (?:file ?)?name\b|\bpart of (?:its|the)\b", re.IGNORECASE)

# Which end of the name: what stands right in front of the text. "Starts with 2026, report.csv behind it" names none for report.csv.
_AT_ONE_END_RE = re.compile(
    r"(?<!\bor )\b(?:(start|begin)|end)(?:s|n?ing)? (?:with|in) (?:the )?(?:(?:(?:file ?)?name|text|words?) )?[^\w\s]*$", re.IGNORECASE)


def _name_check(clauses: list[str], name: re.Pattern[str]) -> str:
    """The keyword that compares a file's name as these clauses ask: the whole name, its start, its end, or a part of it. A
    part when they do not say for sure which end is meant: each of the others holds for no more names than that."""
    if not any(map(_PART_OF_A_NAME_RE.search, clauses)):
        return "Should Be Equal"
    ends = {(end := _AT_ONE_END_RE.search(clause[:at.start()])) and ("Should Start With" if end[1] else "Should End With")
            for clause in clauses for at in name.finditer(clause)}
    return ends.pop() or "Should Contain" if len(ends) == 1 else "Should Contain"


def _named_checks(steps: list[dict[str, Any]], user_query: str) -> dict[int, dict[str, str]]:
    """{step index: what its value asks to compare, though its keyword compares nothing}: `file_name` for the file of a
    download, with the keyword that compares it (`name_check`), `dialog_message` for words of a dialog's message.
    Only words the request holds too; the file's name in what it asks to verify: "download report.pdf" says which link to
    use, not what the file must be called."""
    asked, named = " ".join((user_query or "").split()).casefold(), {}
    for index, step in enumerate(steps):
        keyword, value = _normalize_keyword(step.get("keyword")), " ".join(str(step.get("value") or "").split())
        said = str(step.get("step_description") or "")
        whole = re.compile(rf"(?<!\w){re.escape(value.casefold())}(?!\w)")
        if not value or not whole.search(asked) or not _is_plain(step):
            continue
        if "download" in keyword and _FILE_NAME_RE.fullmatch(value):
            if clauses := [text for clause in _verify_clauses(user_query) if whole.search(text := " ".join(clause.split()).casefold())]:
                named[index] = {"file_name": value, "name_check": _name_check(clauses, whole)}
        elif (keyword in _DIALOG_KEYWORDS and not _dialog_answer(step) and not re.search(r"[\\{}^\[\]=]", value)
              and not _NO_MESSAGE_RE.fullmatch(value) and value.lower() not in _STATE_WORDS
              and _VERIFY_Q.search(said) and _OF_ITS_WORDS_RE.search(said) and not _ANSWERS_RE.search(said)):
            named[index] = {"dialog_message": value}
    return named


def download_names(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """`(name, the keyword that compares it)` of the files the request asks to check (_named_checks), for
    robot_code_normalizer.check_download_name."""
    return tuple((step["file_name"], step["name_check"]) for step in plan_steps if step.get("file_name"))


def dialog_messages(plan_steps: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    """The words the request asks for in a dialog's message (_named_checks), for robot_code_normalizer.check_dialog_message.
    () when another step answers a dialog: "Are you sure?" may come before "Deleted", and nobody knows which one is read."""
    if any(_normalize_keyword(step.get("keyword")) in _DIALOG_KEYWORDS and not step.get("dialog_message") for step in plan_steps):
        return ()
    return tuple(step["dialog_message"] for step in plan_steps if step.get("dialog_message"))


# A drag's value that is no name of an element: an address (these signs, or one word with a mark in it), or a move ("to the
# right", "by 100 pixels", "100, 0", "right").
_ADDRESS_RE = re.compile(r"(?:^[#.\[(/*])|=|>>|//|::| > |:nth-|\[")
_MOVE_RE = re.compile(r"(?:to|by|from|over|until|towards?)\b|(?:[a-z]+$)|.*\d\s*(?:px\b|pixels?\b|%)|.*\d\s*[,;x]\s*-?\d|(?:[\W\d_]*$)")
_DROPS_ON = "drops_on"  # marks the step _name_drag_targets adds


def _is_address(value: str) -> bool:
    return bool(_ADDRESS_RE.search(value)) or (" " not in value and not set(".#:>").isdisjoint(value))


def _name_drag_targets(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The plan with one more step in front of each drag whose value names the element to drop on: it only looks for that
    element, which had no address before. identify_elements takes the step out again and keeps its address beside the drag
    (`target_locator`)."""
    out: list[dict[str, Any]] = []
    for step in steps:
        value = " ".join(str(step.get("value") or "").split())
        if (_normalize_keyword(step.get("keyword")).startswith("drag and drop") and _element_name(step) not in ("", value)
                and not (_is_address(value) or _MOVE_RE.match(value) or _VARIABLE_RE.search(value))):
            out.append({"step_description": step.get("step_description") or "", "element_description": value, "value": "attached",
                        "keyword": "Wait For Elements State", _DROPS_ON: True})
        out.append(step)
    return out


def drag_targets(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """`(address of the dragged element, address to drop on as a Robot cell)` per drag of the plan that has both, for
    robot_code_normalizer.use_drag_target."""
    return tuple((step["locator"], robot_cell(step["target_locator"])) for step in plan_steps
                 if step.get("target_locator") and step.get("locator"))


def checked_without_words(merged: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    """The locators of the plan's `Get Text` steps that check a text without naming its words ("Check the success
    message"), for robot_code_normalizer.check_unread_texts. Not a read the request only asks for ("Get the name of …"), a
    step in a loop or under a condition, and a sentence that may want no text there."""
    return tuple(
        step["locator"] for step in merged
        if _normalize_keyword(step.get("keyword")) == "get text" and step.get("found") and step.get("locator")
        and not step.get("value") and _wants_some_text(step) and _VERIFY_Q.search(str(step.get("step_description") or "")))


def _wants_some_text(step: dict[str, Any]) -> bool:
    return not (any(step.get(key) for key in ("condition_type", "condition_value", "condition_expression"))
                or _loop_type(step) or _MAY_BE_EMPTY_RE.search(str(step.get("step_description") or "")))


def _checks_a_message(step: dict[str, Any], asked: Collection[str]) -> bool:
    """Does this step check a message whose words nobody said? A `Get Text` step without a value says so itself or names
    one the request asks for; a wait until it is visible only the latter: "check the success message" is often planned so,
    and "check that a message is shown" asks for no more than that. `asked`: message_checks of the request."""
    keyword, value = _normalize_keyword(step.get("keyword")), str(step.get("value") or "").strip().lower()
    if (keyword, value) not in (("get text", ""), ("wait for elements state", ""), ("wait for elements state", "visible")):
        return False
    said = str(step.get("step_description") or "")
    named = plain(f"{said} {step.get('element_description') or ''}")
    return _wants_some_text(step) and (any(message in named for message in asked)
                                       or keyword == "get text" and bool(message_checks(said)))


def _page_words(
    steps: list[dict[str, Any]],
    step_element_ids: dict[int, str],
    elements: list[dict[str, Any]],
    locator_mapping: dict[str, dict[str, Any]],
    user_query: str,
) -> dict[int, str]:
    """{step index: the words the page showed} for each check of a message without words, where browser-service read a text
    (`page_text`) and it will be the same tomorrow (page_words.steady_words)."""
    asked = message_checks(user_query)
    typed = [value for step in steps if action_for_keyword(step.get("keyword")) == "input"
             and not _VARIABLE_RE.search(value := str(step.get("value") or ""))]
    wanted = {element["id"] for element in elements if element.get("wants_text")}
    found = {}
    for index, element_id in step_element_ids.items():
        if element_id not in wanted or not _checks_a_message(steps[index], asked):
            continue
        wanted.remove(element_id)  # it was read at its own turn: the first such step
        entry = locator_mapping.get(element_id) or {}
        text = entry.get("page_text")
        said = f"{steps[index].get('step_description')} {steps[index].get('element_description')}"
        if _entry_found(entry) and isinstance(text, str):
            words = steady_words(text, typed, said, user_query)
            logger.info("The words of the message of %s are %s (signal: page-words)", element_id,
                        "checked by the test" if words else "not sure to stay: the text must not be empty")
            if words:
                found[index] = words
    return found


def words_to_demand(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, str, str], ...]:
    """The messages whose words the test takes from the page, as `(locator, words, the element's description)`, for
    robot_code_normalizer.check_unread_texts and the user's lines."""
    return tuple((step["locator"], step["page_words"], (step.get("element_description") or "").strip())
                 for step in plan_steps if step.get("page_words") and step.get("locator"))


# The one place of an entry in its list: `li:nth-child(2)`, `li.item >> nth=1`, `//tr[3]`. Only li and tr hold the words of an
# entry for sure enough; the place of a cell in its row (`td:nth-child(5)`) is no such place.
_PLACE_RE = re.compile(r"(?<![\w.#:-])(?:li|tr)(?:\.[\w-]+|\[[^\[\]]*\])*(:nth-(?:child|of-type)\(\d+\)| >> nth=\d+)(?=$|[ >:.\[])")
_XPATH_PLACE_RE = re.compile(r"(?<=/)(?:li|tr)(\[\d+\])(?=/|$)")


def _address_by_words(locator: str, words: str) -> str | None:
    """An address by an entry's place -> by its words, every visible entry that has them: `li:nth-child(2) label` ->
    `li:has-text("Call mum") label >> visible=true >> nth=0`. None when it is none or has two places."""
    frame, mark, own = locator.rpartition(">>>")
    xpath = re.match(r"\s*(?:xpath=)?\(?/", own) is not None
    places = list((_XPATH_PLACE_RE if xpath else _PLACE_RE).finditer(own))
    if len(places) != 1 or not re.fullmatch(r"[^\"\\$@&%{}#>=|]+", words):
        return None
    named = f'[contains(normalize-space(), "{words}")]' if xpath else f':has-text("{words}")'
    return f"{frame}{mark}{own[:places[0].start(1)]}{named}{own[places[0].end(1):]} >> visible=true >> nth=0"


def _gone_addresses(steps: list[dict[str, Any]], merged: list[dict[str, Any]]) -> dict[int, str]:
    """{step index: the address by the entry's words} for each step that waits until an entry of a list is gone (_taken_away)
    and has an address by place: after the click the next entry stands there. The text the description names, or the longest of several that are parts of it."""
    found = {}
    for index, step in enumerate(steps):
        taken = _taken_away(steps, index) if merged[index].get("found") else None
        words = max(taken[1], key=len) if taken else ""
        if (words and all(text.casefold() in words.casefold() for text in taken[1])  # two texts: which one is the entry's?
                and (address := _address_by_words(merged[index]["locator"], words))):
            found[index] = address
            logger.info("Plan step %d waits until an entry is gone that its address knows by place only: its words are added "
                        "(signal: gone-by-words)", index)
    return found


def gone_entries(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """`(the address by place, the address by the entry's words)` for robot_code_normalizer.follow_gone_entries."""
    return tuple((step["locator"], step["gone_address"]) for step in plan_steps if step.get("gone_address"))


def _jump_addresses(steps: list[dict[str, Any]], user_query: str) -> dict[int, str]:
    """{step index: the last piece of the address} for each `Get Url` step whose value is the page the test opened plus a
    `#part`: `https://x.test/3/library/functions.html#zip` -> `functions.html#zip`. The planner made that address; the site
    may send the page on to another folder. Not when the request names more of it than that piece."""
    asked, opened, found = " ".join((user_query or "").split()).casefold(), set(), {}
    for index, step in enumerate(steps):
        keyword, value = _normalize_keyword(step.get("keyword")), str(step.get("value") or "").strip()
        if keyword in _NAVIGATION_KEYWORDS or keyword == "new browser":
            opened.add(value.rstrip("/"))
        page, _, part = value.partition("#")
        folders = re.fullmatch(r"https?://[^/?]+(/[^?\s\\$%{}]*)", page)
        if (keyword != "get url" or not part or re.search(r"[\s\\$%{}]", part) or page.rstrip("/") not in opened or not _is_plain(step)
                or folders is None or not folders[1].strip("/")):
            continue
        at = page.rstrip("/").rfind("/")
        folder, last = page[:at].rstrip("/"), page[at + 1:]
        if f"{folder.rpartition('/')[2]}{page[len(folder):]}#{part}".casefold() in asked:  # with the folder it stands in
            continue
        found[index] = f"/{last}#{part}"  # with the slash: not all-functions.html
        logger.info("Plan step %d wants the whole address of a jump on the opened page: its last piece is asked for "
                    "(signal: jump-address)", index)
    return found


def jumps(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    """`(the whole address, its last piece)` for robot_code_normalizer.follow_jumps."""
    return tuple((str(step["value"]).strip(), step["jump_address"]) for step in plan_steps if step.get("jump_address"))


# "If the hours are not shown, use 24.6", "otherwise 24.6", "default to 24.6": the sentence, and the number behind its word. A
# "when" alone names no such page ("When checking the hours, use 24.6 as the minimum"): what lacks stands behind it, on the same
# side of the number. Nor does a "default": "the default quantity is 5" says what the page shows. An "if" does ("If the price says
# Free, use 5"), unless the sentence gives the number to another thing ("use 5 as the limit"): not to "it", "its price", "the value" or a word
# the request uses elsewhere too. Nobody can list all the words for a page without a number.
# shortcut: English only, as _VERIFY_Q is; in another language such a test stops on a page without the number. Upgrade when such requests come.
_WITHOUT_IT_RE = re.compile(r"\b(?:otherwise|else|default to|(?:by|as(?: the| a)?) default|fall(?:ing|s)? ?back|assume)\b", re.IGNORECASE)
_IF_RE = re.compile(r"\b(?:if|when|whenever|where)\b|\b(unless)\b", re.IGNORECASE)
_LACKS_RE = re.compile(
    r"\b(?:no|not(?!\s+$)|none|nothing|never|cannot|without|missing|unavailable|absent|empty|blank|hidden|unknown|undefined|n/a|null|lack\w*|fail\w*)\b"
    r"|n['’]t\b", re.IGNORECASE)
_GIVEN_TO_RE = re.compile(r"\W+(?:as|for|of)\s+(?:(its?|th(?:at|is|em|eir|ese|ose)|(?:(?:the|an?)\s+)?(?:value|number|result|answer|missing))\b|(?:(?:the|an?)\s+)?(\w+))", re.IGNORECASE)
_THERE_RE = re.compile(r"\b(?:shown?|shows|display\w*|there|available|visible|listed|present|given|found|has|have|read\w*)\b", re.IGNORECASE)
_TAKE_NUMBER_RE = re.compile(
    r"\b(?:use|take|otherwise|else|default|defaults|back|assume)\b(?:\W+[a-z]+){0,4}\W{1,3}?(-?\d++(?:\.\d++)?+)(?![\w,]*\d)", re.IGNORECASE)


def _of_a_page_without_it(sentence: str, request: str) -> bool:
    """Does the sentence of the request say what holds when the page does not show it?"""
    def for_another(number: re.Match[str]) -> bool:
        to = _GIVEN_TO_RE.match(sentence, number.end())
        return bool(to and to[2]) and len(re.findall(rf"\b{to[2]}\b", request, re.IGNORECASE)) < 2

    if _WITHOUT_IT_RE.search(sentence) or (re.search(r"\bif\b", sentence, re.IGNORECASE)
                                           and not all(map(for_another, _TAKE_NUMBER_RE.finditer(sentence)))):
        return True
    return any((asks := _IF_RE.search(side)) and (_THERE_RE if asks[1] else _LACKS_RE).search(side, asks.end())
               for side in _TAKE_NUMBER_RE.split(sentence))


def _numbers_without_the_page(user_query: str) -> tuple[float, ...]:
    """The numbers the request itself gives for a page that shows none."""
    return tuple(float(number) for sentence in re.split(r"[.;!?]\s|\n", user_query or "") if _of_a_page_without_it(sentence, user_query)
                 for number in _TAKE_NUMBER_RE.findall(sentence))


def numbers_of_the_request(plan_steps: Sequence[dict[str, Any]]) -> tuple[float, ...]:
    """_numbers_without_the_page, for robot_code_normalizer.drop_made_up_numbers."""
    return next((step["request_numbers"] for step in plan_steps if step.get("request_numbers")), ())


def _forms_on_the_page(
    steps: list[dict[str, Any]],
    step_element_ids: dict[int, str],
    elements: list[dict[str, Any]],
    locator_mapping: dict[str, dict[str, Any]],
) -> dict[int, tuple[str, ...]]:
    """{step index: (the pattern, the parts)} for each planned text that browser-service did not see as it is in its element
    (`shown_text`, and `shown_tail` for a number's base) and that surely stands there in another form (shown_as)."""
    asked = {element["id"]: element["shows"] for element in elements if element.get("shows")}
    forms = {}
    for index, element_id in step_element_ids.items():
        entry, value = locator_mapping.get(element_id) or {}, _checked_text(steps[index])
        text, tail = entry.get("shown_text"), entry.get("shown_tail", "")
        if value and value == asked.get(element_id) and _entry_found(entry) and isinstance(text, str) and isinstance(tail, str):
            form = shown_as(value, text, tail)
            logger.info("The planned text of %s stands on the page %s (signal: shown-text)", element_id,
                        f"in {len(form) - 1} part(s)" if form else "in no form that is sure: the test asks for it as it is")
            if form:
                forms[index] = form
    return forms


def texts_as_shown(plan_steps: Sequence[dict[str, Any]]) -> tuple[tuple[str, ...], ...]:
    """The planned texts the page shows in another form, as `(locator, the planned text, the pattern, *the parts)`, for
    robot_code_normalizer.check_texts_as_shown."""
    return tuple((step["locator"], value, *step["shown_as"]) for step in plan_steps
                 if step.get("shown_as") and step.get("locator") and (value := _checked_text(step)))


def _fetch_locator_mapping(
    elements: list[dict[str, Any]],
    url: str,
    user_query: str,
    run_tool: Callable[..., dict[str, Any]] | None,
) -> tuple[dict[str, dict[str, Any]], Any]:
    """ONE batch tool call: the locators and the status the opened page answered. Every failure mode returns {} for
    the locators (placeholder path)."""
    runner = run_tool or _default_run_tool
    # bs types each value itself; the swap-back stays for page text that shows one (D22).
    secrets = _secret_values(elements)
    name_of_value = {secrets[name]: "{{" + name + "}}" for name in sorted(secrets, reverse=True)}
    try:
        response = (runner(elements, url, user_query, secrets=secrets) if secrets
                    else runner(elements, url, user_query)) or {}
    except Exception as exc:
        # CONTRACT: no retry, no reformulation — degrade to placeholders.
        if name_of_value:
            # No traceback, and the text masked: an error that echoes the request could hold a value.
            logger.error(
                "batch_browser_automation raised %s: %s — steps fall back to the "
                "found:false placeholder path (no retry by design)",
                type(exc).__name__, mask_values(str(exc), name_of_value),
            )
        else:
            logger.exception(
                "batch_browser_automation raised — steps fall back to the "
                "found:false placeholder path (no retry by design)"
            )
        response = {}
    response = _swap_values_back(response, name_of_value, elements)
    if response.get("status") != "success":
        # status is not swapped, so a value in it is masked here: a str BEFORE repr (repr escapes a `'` the mask has no form for)
        status = response.get("status")
        shown = repr(mask_values(status, name_of_value)) if isinstance(status, str) else mask_values(repr(status), name_of_value)
        logger.warning(
            "batch_browser_automation returned status=%s — steps fall back "
            "to the found:false placeholder path (no retry by design)",
            shown,
        )
    return response.get("locator_mapping") or {}, response.get("page_status")


# Steps after which the test's page is no longer one browser-service saw as a tab: it stays in the agent's own.
_OPENS_A_PAGE = frozenset({"new page", "open browser", "new browser", "new context", "close page", "close context"})


def _is_plain(step: dict[str, Any]) -> bool:
    return not (_loop_type(step) or step.get("condition_type") or step.get("condition_value"))


def _tab_steps(
    steps: list[dict[str, Any]], step_element_ids: dict[int, str], found: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]] | None:
    """{plan index: the `Switch Page` step to put before it}, or None when one tab has no sure way to it. `found`:
    the entry of every step whose element was found, in plan order."""
    keywords = [_normalize_keyword(step.get("keyword")) for step in steps]
    switches: dict[int, dict[str, Any]] = {}
    here, before, known = 1, -1, set()  # the tab the test is on, its last step there, the tabs a `${tab_N}` holds
    used: set[str] = set()
    for index, entry in found.items():
        tab = entry["tab"]
        if here != tab:
            if step_element_ids[index] in used and "go back" not in keywords[before + 1:index]:
                return None  # looked up before the tab changed: is that one meant, or the same one on this tab?
            at, target, said = index, f"${{tab_{tab}}}", "Go on in the other browser tab"
            if tab not in known:
                # an Enter that browser-service replaced by a click on the field's button counts as that click
                clicks = [i for i, element_id in step_element_ids.items()
                          if element_id == entry.get("tab_opened_by") and (keywords[i] in _PLAIN_CLICKS or (
                              keywords[i] in _KEY_STEPS and isinstance(found[i].get("own_step"), dict)))]
                # `NEW` is the newest tab, so the line stands right behind the one click that opened it
                if clicks != [before] or not _is_plain(steps[before]):
                    return None
                at, target, said = before + 1, "NEW", "Go on in the new browser tab that this click opened"
            elif not (_is_plain(steps[index - 1]) or _is_plain(steps[index])):
                return None  # inside a loop, or between two steps of one condition
            switches[at] = {"step_description": said, "keyword": "Switch Page",
                            "line": f"${{tab_{here}}}=    Switch Page    {target}"}
            known.add(here)
        here, before = tab, index
        used.add(step_element_ids[index])
    return None if any(k in _OPENS_A_PAGE for k in keywords[min(switches):before]) else switches


# "in the new tab", "the new tab's title"; and what says that the step is not on it.
_ON_A_NEW_TAB_RE = re.compile(
    r"\b(?:in|of|on) (?:the|an?) new(?:ly opened)? (?:browser )?(?:tab|window)\b|\bnew (?:browser )?(?:tab|window)(?:['’]s)? (?:url|address|title)\b", re.IGNORECASE)
_NOT_ON_IT_RE = re.compile(r"\b(?:not|no|never|without|instead|nor|clos\w+|back|old|original|first|previous|if|unless)\b|n['’]t\b", re.IGNORECASE)


def _said_tab(steps: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """{plan index: the `Switch Page` step to put before it} for a check of the address or the title "in the new tab", right
    behind a click. browser-service follows a click to its tab only when an element is looked up there, and such a check has
    none: the writer was told nothing, and one test of six read the old tab's address (j07).

    `NEW` waits for a tab, so a page that opens in the same one ends red. Only when no later step needs an element: it was
    looked up on the first tab.
    shortcut: English only, as _VERIFY_Q is; upgrade when plans in another language come."""
    keywords = [_normalize_keyword(step.get("keyword")) for step in steps]
    for at, step in enumerate(steps):
        said = str(step.get("step_description") or "")
        if (at and keywords[at] in ("get url", "get title") and keywords[at - 1] in _PLAIN_CLICKS and _is_plain(step)
                and _is_plain(steps[at - 1]) and _ON_A_NEW_TAB_RE.search(said) and not _NOT_ON_IT_RE.search(said)
                and _OPENS_ANOTHER_PAGE.union(_OPENS_A_PAGE).isdisjoint(keywords[at:]) and not any(map(step_needs_locator, steps[at:]))):
            logger.info("Plan step %d reads the new tab: the test goes there first (signal: tab-switch-said)", at)
            return {at: {"step_description": "Go on in the new browser tab that this click opened", "keyword": "Switch Page",
                         "line": "${tab_1}=    Switch Page    NEW"}}
    return {}


def _switch_tabs(
    steps: list[dict[str, Any]], step_element_ids: dict[int, str], locator_mapping: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
    """(the mapping, _tab_steps) when browser-service found elements on several browser tabs.

    `tab` is the element's tab (1 = where the first one was found), `tab_opened_by` the element whose click opened it.
    An element on a tab the test cannot surely reach (two opened at once, the browser AI opened it, a click in a loop) is
    not found, as it was before browser-service followed the browser AI there. A plan that switches itself gets no line
    here (_name_the_way_back).
    """
    found = {index: locator_mapping[element_id] for index, element_id in sorted(step_element_ids.items())
             if _entry_found(locator_mapping.get(element_id))}
    tabs = [entry.get("tab") for entry in found.values()]
    if any(_normalize_keyword(step.get("keyword")).startswith("switch ") for step in steps):
        return locator_mapping, {}
    if any(type(tab) is not int for tab in tabs) or set(tabs) <= {1}:
        return locator_mapping, _said_tab(steps)
    switches = _tab_steps(steps, step_element_ids, found)
    if switches is not None:
        logger.info("The test goes to another browser tab at %d place(s) (signal: tab-switch-planned)", len(switches))
        return locator_mapping, switches
    logger.warning("Elements on another browser tab are not found: the test has no sure way to it (signal: tab-not-reached)")
    return {element_id: {"found": False} if entry.get("tab", 1) != 1 else entry
            for element_id, entry in locator_mapping.items()}, {}


def _name_the_way_back(
    steps: list[dict[str, Any]], step_element_ids: dict[int, str], locator_mapping: dict[str, dict[str, Any]],
) -> None:
    """The plan's own `Switch Page` back to the first tab becomes one that Robot knows, in `steps`, the merged ones, in place.

    A plan wrote `Switch Page    FIRST`: Browser knows `NEW`, `CURRENT` and page ids only. A click that opens a tab leaves the
    test where it was (Browser 19.14.2, tried), so before any `NEW` the way back is `CURRENT`; after one it is the id that
    `NEW` gives back.
    Only where browser-service found every element up to the next switch on the first tab (`tab` 1) and looked at one of them
    after the switch, never by the word: "LAST" may mean the new one, and the mark of an element used before says where it
    was then. All else stays: two `NEW`, a page id or a variable, a switch of a context, a loop, a plan that opens pages itself.
    """
    first_look: dict[str, int] = {}
    for index, element_id in sorted(step_element_ids.items()):
        first_look.setdefault(element_id, index)
    keywords = [_normalize_keyword(step.get("keyword")) for step in steps]
    switches = [index for index, keyword in enumerate(keywords) if keyword.startswith("switch ")]
    start = min(step_element_ids, default=0)
    if (not switches or not all(keywords[at] == "switch page" and _is_plain(steps[at]) for at in switches)
            or sum(k in ("new page", "open browser") for k in keywords[:start]) > 1 or not _OPENS_A_PAGE.isdisjoint(keywords[start:])):
        return
    changed: dict[int, dict[str, str]] = {}
    away: int | None = None  # the step to the new tab
    for at, following in zip(switches, [*switches[1:], len(steps)]):
        value = str(steps[at].get("value") or "").strip()
        if value.upper() == "NEW":
            if away is not None or any("line" in new for new in changed.values()):
                return
            away = at
            continue
        ids = {step_element_ids.get(index, "") for index in range(at + 1, following)}
        tabs = {element_id: locator_mapping[element_id].get("tab") for element_id in ids if _entry_found(locator_mapping.get(element_id))}
        if (all(first_look[element_id] < at for element_id in tabs) or any(tab != 1 for tab in tabs.values())
                or value.lower().startswith("page=") or _VARIABLE_RE.search(value)):
            return
        if away is None:
            changed[at] = {"value": "CURRENT"}
        else:
            changed[away] = {"line": "${tab_1}=    Switch Page    NEW"}
            changed[at] = {"line": "${tab_2}=    Switch Page    ${tab_1}"}
            away = None
    for at, new in changed.items():
        steps[at].update(new)
    if changed:
        logger.info("The plan's own way back to the first tab is one Robot knows (signal: tab-way-back)")


_ACTIONS_BS_PERFORMS = _ACTION_PRECEDENCE.keys() - {"get_text"}


def _came_back_element(step_element_ids: dict[int, str], locator_mapping: dict[str, dict[str, Any]]) -> str | None:
    """The first element of this plan, in plan order, that bs found and flagged `came_back`, else None."""
    for element_id in dict.fromkeys(step_element_ids.values()):
        entry = locator_mapping.get(element_id)
        if _entry_found(entry) and entry.get("came_back"):
            return element_id
    return None


def _read_again_element(steps: list[Any], step_element_ids: dict[int, str]) -> str | None:
    """The first element that has a Get Text step after a step bs performs only once it has located
    that element, else None.

    `build_elements` folds the steps that share one description into one element, which bs locates
    ONCE, at the element's first step. A later `Get Text` of it, after a navigation or after an
    action on another element first met after that first step, reads a page bs never saw.
    """
    first_step: dict[str, int] = {}
    for index in sorted(step_element_ids):
        first_step.setdefault(step_element_ids[index], index)
    keywords = [_normalize_keyword(_as_dict(raw).get("keyword")) for raw in steps]
    for index in sorted(step_element_ids):
        element_id = step_element_ids[index]
        first = first_step[element_id]
        if index <= first or keywords[index] != "get text":
            continue
        for between in range(first + 1, index):
            if keywords[between] in _NAVIGATION_KEYWORDS:
                return element_id
            other = step_element_ids.get(between)
            if (
                other is not None and first_step[other] > first
                and action_for_keyword(keywords[between]) in _ACTIONS_BS_PERFORMS
            ):
                return element_id
    return None


def change_waits_from(
    steps: list[Any],
    step_element_ids: dict[int, str],
    locator_mapping: dict[str, dict[str, Any]],
) -> list[dict[str, str]]:
    """F1: (read locator, action locator) for each Get Text step bs marked as changed by an earlier action.

    The marks travel BESIDE the merged steps: the assembler never sees them, so it can neither copy nor drop
    them. A mark whose action element was not found, or that names the read itself, gives no wait.

    The WHOLE test gets no waits, with one WARNING, when a wait could stop on an in-between value of a
    test that undoes itself: bs flagged a found element of this plan `came_back` (its value came back to
    an earlier value), or one element is read again after an action bs performed after locating it
    (`_read_again_element`). The WARNING is logged only when this drops at least one wait: a test with
    nothing marked returns `[]` silently, as it always did. The marked reads then wait for their own check
    (identify_elements): no in-between value ends that, unless it is the expected one.
    """
    waits = _marked_waits(steps, step_element_ids, locator_mapping)
    if not waits:
        return []
    came_back = _came_back_element(step_element_ids, locator_mapping)
    if came_back is not None:
        logger.warning(
            "Change-wait: no waits for this test — browser-service saw the value of %s come back to an "
            "earlier value (signal: change-wait-refused)", came_back)
        return []
    read_again = _read_again_element(steps, step_element_ids)
    if read_again is not None:
        logger.warning(
            "Change-wait: no waits for this test — %s is read again after an action browser-service "
            "performed after locating it (signal: change-wait-refused)", read_again)
        return []
    return waits


def _marked_waits(
    steps: list[Any],
    step_element_ids: dict[int, str],
    locator_mapping: dict[str, dict[str, Any]],
) -> list[dict[str, str]]:
    """The deduplicated (read locator, action locator) pairs of the marked Get Text steps, in plan order."""
    waits: list[dict[str, str]] = []
    for wait in _marked_reads(steps, step_element_ids, locator_mapping).values():
        if wait not in waits:
            waits.append(wait)
    return waits


def _marked_reads(
    steps: list[Any],
    step_element_ids: dict[int, str],
    locator_mapping: dict[str, dict[str, Any]],
) -> dict[int, dict[str, str]]:
    """{step index: its wait} for each Get Text step whose value browser-service saw change after an earlier action."""
    waits: dict[int, dict[str, str]] = {}
    for index, raw in enumerate(steps):
        step = _as_dict(raw)
        if _normalize_keyword(step.get("keyword")) != "get text":
            continue
        entry = locator_mapping.get(step_element_ids.get(index, ""))
        if not _entry_found(entry):
            continue
        action_id = entry.get("changed_by_action")
        action_entry = locator_mapping.get(action_id) if action_id else None
        if action_id == step_element_ids.get(index) or not _entry_found(action_entry):
            continue
        waits[index] = {"read_locator": entry["best_locator"], "action_locator": action_entry["best_locator"]}
    return waits


def _stage_summary_message(found: int, total: int) -> str:
    """Honest stage completion: a failed tool call must not read as success."""
    if total == 0:
        return "✅ No page elements needed for this test"
    if found == total:
        return "✅ All page elements identified"
    return f"⚠️ Identified {found} of {total} elements"


def _not_found_cause(entry: dict[str, Any]) -> str:
    """Why bs found nothing: it named no element (evidence "none"), the record tier refused the
    option (missing or disabled), or plainly not found."""
    if entry.get("record_tier"):
        return "option_refused"
    return "nothing_checked" if entry.get("evidence") == "none" else "not_found"


def not_found_entries(
    steps: list[dict[str, Any]],
    step_element_ids: dict[int, str],
    locator_mapping: dict[str, dict[str, Any]],
    url: str | None,
) -> list[dict[str, Any]]:
    """The locator steps that end up without a working locator, and why, in plan order.

    One entry per description (folded steps share one) and one per step that names no
    element. The description is the planner's element_description as written (the
    first step's), never the form rewrite build_elements keys on. A step's value is never recorded: it may
    be a password.
    """
    entries: list[dict[str, Any]] = []
    listed: set[str] = set()
    roles = _choice_roles(steps, step_element_ids)
    for index, raw_step in enumerate(steps):
        step = _as_dict(raw_step)
        if not step_needs_locator(step):
            continue
        element_id = step_element_ids.get(index)
        if element_id is None:
            entries.append({"cause": "no_description", "keyword": step.get("keyword")})
            continue
        if element_id in listed:
            continue
        if not url:  # the same test identify_elements applies before calling the tool
            cause = "no_url"
        elif element_id not in locator_mapping:
            # A tool error, a raise and a crash-shaped "success" all land here; a
            # normal run backfills a record for every element it was given.
            cause = "not_checked"
        elif not _entry_found(locator_mapping[element_id]):
            cause = _not_found_cause(locator_mapping[element_id])
        elif roles.get(index) == "read" and _read_is_placeholder(locator_mapping[element_id]):
            cause = "check_after_choice"  # merge_locators made this read a placeholder
        else:
            continue
        listed.add(element_id)
        entry = {"cause": cause, "description": (step.get("element_description") or "").strip()}
        if entry not in entries:  # one description may have two elements: name it once
            entries.append(entry)
    return entries


def _page_count_line(count: dict[str, Any]) -> str:
    """What the user reads about one number the page does not hold. `checks`: the number the finished test checks
    there, None when no check of it was found (note_page_counts)."""
    line = f"Your request says {count['said']}, " + (
        f"the page shows {count['shows']} (“{count['description']}”). " if count["sure"] else
        f"we counted {count['shows']} (“{count['description']}”) but are not sure these are the right elements. ")
    if count["checks"] is None:
        return line + "We could not find this check in the test: please read which number it expects."
    if count["checks"] == count["said"]:
        return line + f"The test still checks {count['said']}."
    return line + f"The test checks {count['checks']}: please check which one is right."


def _page_error(status: Any) -> int | None:
    """The status of the test's first page when it says that the page is missing or broken: 404, 410 or 5xx. None for
    any other: a login wall (401, 403) or a limit (429) says nothing about the address."""
    return status if type(status) is int and (status in (404, 410) or 500 <= status <= 599) else None


def _unanswered_dialogs(
    steps: list[dict[str, Any]],
    step_element_ids: dict[int, str],
    locator_mapping: dict[str, dict[str, Any]],
) -> list[dict[str, str]]:
    """The questions the page asked while browser-service was at an element and the plan gives no answer, as `{"kind":
    "confirm" | "prompt", "description"}`. The test has no line for them, so the Browser library presses Cancel. An alert
    has only OK, and the library lets the test leave a page that asks (beforeunload): neither is reported. [] for a plan
    with a dialog step whose answer we could not read (_dialog_answer): browser-service was not told, the test may be."""
    if any(_normalize_keyword(step.get("keyword")) in _DIALOG_KEYWORDS and not _dialog_answer(step) for step in steps):
        return []
    asked = []
    for index, element_id in step_element_ids.items():
        told = (locator_mapping.get(element_id) or {}).get("dialogs")
        for kind in ("confirm", "prompt"):
            entry = {"kind": kind, "description": (steps[index].get("element_description") or "").strip()}
            if isinstance(told, list) and kind in told and entry not in asked:
                asked.append(entry)
    return asked


def not_found_lines(entries: list[dict[str, Any]], counts: Sequence[dict[str, Any]] = (),
                    page_error: int | None = None, idle_enters: Sequence[str] = (),
                    dialogs: Sequence[dict[str, str]] = (), texts: Sequence[dict[str, str]] = ()) -> list[str]:
    """The Generation Logs copy: title, one line for a first page that answered an error (_page_error), one per cause
    present, one per number the page does not hold (`counts`, see _page_count_line), one per field in which Enter changed
    nothing (`idle_enters`, own_steps.add_own_steps), one per kind of question the plan does not answer (`dialogs`,
    _unanswered_dialogs), one per message whose words the test took from the page (`texts`, {"description", "words"}),
    footer. [] for none of them."""
    if not entries and not counts and not page_error and not idle_enters and not dialogs and not texts:
        return []
    n = len(entries)
    lines = [
        "Delivered — we counted another number of elements than your request says" if counts and not entries
        else "Delivered — the first page of this test answered with an error" if page_error and not entries
        else "Delivered — the page asked a question your request does not answer" if dialogs and not entries
        else "Delivered — pressing Enter changed nothing on the page" if idle_enters and not entries
        else "Delivered — the test checks words the page showed, not your request" if not entries
        else "Delivered — 1 element was not found while this test was generated" if n == 1
        else f"Delivered — {n} elements were not found while this test was generated"
    ]

    def of(cause: str) -> list[dict[str, Any]]:
        return [e for e in entries if e["cause"] == cause]

    def quoted(group: list[dict[str, Any]]) -> str:
        return ", ".join(f"“{e['description']}”" for e in group)

    if page_error:
        meaning, check = (("the site had an error", "that the site works") if page_error >= 500
                          else ("page not found", "the address"))
        lines.append(
            f"The first web address in this test answered {page_error} ({meaning}) when we opened it. The test opens "
            f"the same address, so its steps may fail there: check {check} and generate again.")
    if group := of("not_found"):
        if len(group) == 1:
            lines.append(
                f"{quoted(group)} — not found on the page, so the test has no working locator for it "
                "and will most likely fail at that step. If the web address is right and the element "
                "is on the page, describe it more specifically and generate again.")
        else:
            lines.append(
                f"{quoted(group)} — not found on the page, so the test has no working locator for them "
                "and will most likely fail at those steps. If the web address is right and the elements "
                "are on the page, describe them more specifically and generate again.")
    if group := of("nothing_checked"):
        if len(group) == 1:
            lines.append(
                f"{quoted(group)} — not found: the browser AI could not point at it on the page, "
                "so nothing was checked and the test has no working locator for it. If the "
                "element is on the page, describe it more specifically and generate again.")
        else:
            lines.append(
                f"{quoted(group)} — not found: the browser AI could not point at them on the page, "
                "so nothing was checked and the test has no working locator for them. If the "
                "elements are on the page, describe them more specifically and generate again.")
    if group := of("option_refused"):
        if len(group) == 1:
            lines.append(
                f"{quoted(group)} — the option you asked for was not shown in the list the "
                "dropdown opened, or it is greyed out and cannot be picked, so the test has no "
                "working step for it and will most likely fail there. Check the option in your "
                "description and generate again.")
        else:
            lines.append(
                f"{quoted(group)} — the options you asked for were not shown in the lists the "
                "dropdowns opened, or they are greyed out and cannot be picked, so the test has no "
                "working step for them and will most likely fail there. Check the options in your "
                "description and generate again.")
    if group := of("check_after_choice"):
        if len(group) == 1:
            lines.append(
                f"{quoted(group)} — the option was picked, but no locator could be proven for reading "
                "the value after the pick, so that check has no working locator and will most likely "
                "fail. Describe where the chosen value is shown and generate again.")
        else:
            lines.append(
                f"{quoted(group)} — the options were picked, but no locator could be proven for reading "
                "the values after the picks, so those checks have no working locator and will most "
                "likely fail. Describe where the chosen values are shown and generate again.")
    if group := of("not_checked"):
        pronoun = "it" if len(group) == 1 else "them"
        lines.append(
            f"{quoted(group)} — the page could not be checked just now, so no locator was found for "
            f"{pronoun}. Generate the test again in a minute.")
    if group := of("no_url"):
        lines.append(
            f"{quoted(group)} — not checked: your description has no web address, so no page was "
            "opened. Add the page's address (for example https://example.com) and generate again.")
    if group := of("no_description"):
        if len(group) == 1:
            lines.append(
                f"A “{group[0]['keyword']}” step does not name an element. Describe the element in "
                "your test description and generate again.")
        else:
            keywords = ", ".join(f"“{k}”" for k in dict.fromkeys(e["keyword"] for e in group))
            lines.append(
                f"{len(group)} steps do not name an element ({keywords}). Describe each element in "
                "your test description and generate again.")
    lines += [_page_count_line(count) for count in counts]
    lines += [f"Pressing Enter in “{field}” changed nothing on the page. If this page needs a click on a button there, "
              "say so in your description and generate again." for field in idle_enters]
    if group := [dialog for dialog in dialogs if dialog["kind"] == "confirm"]:
        lines.append(
            f"{quoted(group)} — the page asked for a confirmation there, and your request does not say what to answer. "
            "We pressed OK to go on, but the test presses Cancel: what OK starts does not happen in it. Say the answer in "
            "your request, for example “accept the confirmation”, and generate again.")
    if group := [dialog for dialog in dialogs if dialog["kind"] == "prompt"]:
        lines.append(
            f"{quoted(group)} — the page asked for a text in a pop-up there, and your request does not say what to type. "
            "The test presses Cancel. Say it in your request, for example “type Ann into the pop-up and accept it”, and "
            "generate again.")
    lines += [message_line(text["description"], text["words"]) for text in texts]
    lines.append("You can still edit the code or run the test.")
    return lines


def not_found_notice(count: int, other_number: bool = False, page_error: int | None = None, idle_enter: bool = False,
                     asked: bool = False, page_words: bool = False) -> str:
    """The Generated Code card's subtitle. `other_number`: the page holds another number of elements than the request.
    `idle_enter`: Enter changed nothing on the page. `asked`: it asked a question the request does not answer.
    `page_words`: the test checks words of a message the request does not say."""
    opened = f"the first page of this test answered {page_error}"
    number = "we counted another number of elements than your request says"
    noun = "1 element was" if count == 1 else f"{count} elements were"
    missing = f"{noun} not found while generating"
    said = " and ".join([opened] * bool(page_error) + [missing] * (count > 0) + [number] * other_number
                        + ["pressing Enter changed nothing on the page"] * idle_enter
                        + ["the page asked a question your request does not answer"] * asked
                        + ["the test checks words the page showed"] * page_words)
    return f"{said[0].upper()}{said[1:]} — details in Generation Logs below"


def identify_elements(
    steps: list[Any],
    user_query: str,
    run_tool: Callable[..., dict[str, Any]] | None = None,
    on_progress: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """The deterministic replacement for identify_elements_task.

    Builds the element specs, calls batch_browser_automation EXACTLY ONCE
    (or not at all when there is nothing to locate / no URL), and merges the
    full contract back onto the steps. Never raises on tool failure — every
    failure mode degrades to the found:false placeholder contract.

    Args:
        steps: plan steps (dicts or PlannedStep models), in plan order.
        user_query: the user's original query, forwarded VERBATIM.
        run_tool: injectable tool runner (tests); defaults to the real tool. Called as
            (elements, url, user_query), plus secrets= when the request names a stored secret.
        on_progress: optional callback(progress, message) for SSE routing;
            its own errors are swallowed — progress must never break the run.
    """
    def notify(progress: int, message: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(progress, message)
        except Exception:
            logger.exception("identify_elements progress callback failed (ignored)")

    dict_steps = [_as_dict(s) for s in steps]
    _type_plan_secrets_as_text(dict_steps)
    _name_the_pressed_element(dict_steps)
    _open_the_requests_address(dict_steps, user_query)
    dict_steps = _name_drag_targets(dict_steps)
    notify(22, "🔍 Scanning webpage for interactive elements...")

    elements, step_element_ids = build_elements(dict_steps, user_query)
    from src.backend.crew_ai.own_steps import add_own_steps, hovers_before_clicks, mark_unasked_enters  # here: that module reads this one
    mark_unasked_enters(dict_steps, step_element_ids, elements, user_query)
    # After it: browser-service still puts a file of that name into the page, which shows what comes next.
    _forget_made_up_files(dict_steps, user_query)
    url = extract_plan_url(dict_steps)
    if url is None:
        # Last resort. The plan named no destination, so fall back to the user's
        # own words — and put the answer back on the plan, because the Assembler
        # reads the destination from there and from nowhere else.
        url = extract_plan_url(dict_steps, user_query)
        if url is not None and not adopt_recovered_url(dict_steps, url):
            logger.warning(
                "Recovered URL %s from the user query but the plan has no "
                "navigation or launch step to carry it — the browser call will "
                "run, the generated test will not navigate", url)
    locator_mapping: dict[str, dict[str, Any]] = {}
    page_status = None

    if elements and url:
        notify(30, "🌐 Navigating to website and detecting elements...")
        locator_mapping, page_status = _fetch_locator_mapping(elements, url, user_query, run_tool)
    elif elements:
        logger.warning(
            "Plan has %d locator-needing elements but no navigation URL — "
            "skipping browser call; all get the found:false placeholder",
            len(elements),
        )

    try:
        locator_mapping = _keep_first_looks(dict_steps, step_element_ids, elements, locator_mapping)
    except Exception:
        logger.warning("the first looks are not used — a later look that found nothing stays without an address", exc_info=True)

    # browser-service's tab marks are external input: a malformed one costs the lines, never the generation.
    tab_steps: dict[int, dict[str, Any]] = {}
    try:
        locator_mapping, tab_steps = _switch_tabs(dict_steps, step_element_ids, locator_mapping)
    except Exception:
        logger.warning("tab marks skipped — the test stays on its first tab", exc_info=True)

    # Kept beside the steps like change_waits: the assembler never sees it. A locator
    # step that names no element has no element, so it is added to the count here.
    not_found = not_found_entries(dict_steps, step_element_ids, locator_mapping, url)
    # Same criterion merge_locators applies (_entry_found) — the reported counts always match
    # what the Assembler will actually see. An element whose check after the pick became a
    # placeholder (check_after_choice) is listed as not found, so it is not counted found.
    found = sum(1 for e in elements if _entry_found(locator_mapping.get(e["id"]))) - sum(
        1 for e in not_found if e["cause"] == "check_after_choice")
    if elements and url:
        notify(55, f"📍 Found {found} of {len(elements)} elements on the page")

    merged = merge_locators(dict_steps, step_element_ids, locator_mapping)
    _ask_for_disabled(merged)
    no_description = sum(1 for e in not_found if e["cause"] == "no_description")
    # Progress still reaches 60 either way (forward-only ladder) — only the
    # completion text differs on partial/failed identification.
    notify(60, _stage_summary_message(found, len(elements) + no_description))

    # F1: browser-service's marks are external input — a malformed one costs
    # the wait, never the generation.
    marked: set[int] = set()
    try:
        change_waits = change_waits_from(dict_steps, step_element_ids, locator_mapping)
        marked = set(_marked_reads(dict_steps, step_element_ids, locator_mapping))
    except Exception:
        logger.warning("change-wait marks skipped — test generated without them", exc_info=True)
        change_waits = []

    # browser-service's numbers are external input too. Every step the assembler reads is merged by now.
    try:
        page_counts = _page_counts(merged, step_element_ids, elements, locator_mapping)
    except Exception:
        logger.warning("page counts skipped — the test keeps the request's numbers", exc_info=True)
        page_counts = []

    try:
        _use_option_labels(merged, step_element_ids, locator_mapping)
    except Exception:
        logger.warning("option labels skipped — the test picks by the plan's words", exc_info=True)

    try:
        _name_the_way_back(merged, step_element_ids, locator_mapping)
    except Exception:
        logger.warning("the plan's own tab switch stays as it is", exc_info=True)

    try:
        words = _page_words(dict_steps, step_element_ids, elements, locator_mapping, user_query)
    except Exception:
        logger.warning("page words skipped — a message without words must only not be empty", exc_info=True)
        words = {}

    try:
        forms = _forms_on_the_page(dict_steps, step_element_ids, elements, locator_mapping)
    except Exception:
        logger.warning("shown texts skipped — the test asks for the planned texts as they are", exc_info=True)
        forms = {}

    # By step, not by plan index: the browser AI's own steps move the later ones.
    tab_before = {id(merged[index]): line for index, line in tab_steps.items()}
    # A marked read whose change-wait was refused, and one behind an action; not where the change-wait stands.
    other = {index for index, element_id in step_element_ids.items()
             if (locator_mapping.get(element_id) or {}).get("shown_text") and index not in forms}
    late = set(_late_reads(dict_steps, merged, other))
    beside = {id(merged[index]): {"wait_for_value": True} for index in sorted(late - marked if change_waits else late | marked)}
    for index, said in words.items():
        beside.setdefault(id(merged[index]), {})["page_words"] = said

    for index, form in forms.items():
        beside.setdefault(id(merged[index]), {})["shown_as"] = form

    for index, named in _named_checks(dict_steps, user_query).items():
        beside.setdefault(id(merged[index]), {}).update(named)

    for index, address in _gone_addresses(dict_steps, merged).items():
        beside.setdefault(id(merged[index]), {})["gone_address"] = address

    for index, address in _jump_addresses(dict_steps, user_query).items():
        beside.setdefault(id(merged[index]), {})["jump_address"] = address

    if merged and (numbers := _numbers_without_the_page(user_query)):  # of the whole request: any step carries them
        beside.setdefault(id(merged[0]), {})["request_numbers"] = numbers

    # A step that only looked for the element to drop on: its address goes to the drag, the step right behind it.
    looked = set()
    for index, step in enumerate(dict_steps):
        if step.get(_DROPS_ON):
            look, drag = merged[index], merged[index + 1]
            looked.add(id(look))
            if look.get("found"):
                drag["target_locator"] = look["locator"]
            if id(look) in tab_before:
                tab_before.setdefault(id(drag), tab_before.pop(id(look)))

    # Before the browser AI's own steps move the later ones.
    try:
        hovers = hovers_before_clicks(dict_steps, step_element_ids, merged, locator_mapping)
    except Exception:
        logger.warning("hovers skipped — the test clicks as the plan says", exc_info=True)
        hovers = {}

    # What the browser AI did by itself and the test needs too, external input as well.
    try:
        merged, idle_enters = add_own_steps(dict_steps, step_element_ids, merged, locator_mapping, user_query)
    except Exception:
        logger.warning("the browser AI's own steps skipped — the test follows the plan", exc_info=True)
        idle_enters = []

    # LAST: everything above pairs steps with plan indices. Task 6 checks `option_cells` in the code.
    secrets = secret_fields(merged)
    expanded, option_cells = expand_recorded_choices(
        [each for step in merged if id(step) not in looked for each in (tab_before.get(id(step)), hovers.get(id(step)), step) if each])

    return {
        "steps": expanded,
        # The same steps for the code after the assembler, which never sees the page's words: they are external text.
        "plan_steps": [{**step, **beside[id(step)]} if id(step) in beside else step for step in expanded],
        "option_cells": option_cells,
        "summary": {
            "total_elements": len(elements),
            "found": found,
            "not_found": len(elements) - found,
        },
        "change_waits": change_waits,
        "not_found": not_found,
        "secret_fields": secrets,
        "page_counts": page_counts,
        "page_error": _page_error(page_status),
        "idle_enters": idle_enters,
        "dialogs": _unanswered_dialogs(dict_steps, step_element_ids, locator_mapping),
    }
