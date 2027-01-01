"""
Tests for src.backend.crew_ai.element_identification — the deterministic
element→step hand-off that replaced the element-identifier LLM agent (Task 16).

The module has three jobs, all pure Python:
  1. BUILD:  decide which plan steps need locators (keyword whitelist), extract
     the URL, write element specs (description verbatim + the ported
     FORM_ELEMENT_HANDLING rewrite + keyword→action mapping), dedup by
     description, and produce the ONE batch_browser_automation payload.
  2. CALL:   invoke the tool exactly once. Tool error OR found:false → the step
     gets NO locator → the Assembler's existing placeholder path. NO retry,
     NO second call, NO reformulation (contract — see Task 16 §F: the old LLM
     made a rogue second call and returned a fabricated locator).
  3. MERGE:  staple the FULL locator_mapping entry onto each step that used the
     element: locator, element_type (element_info.tagName fallback),
     dropdown_framework, select_id, datepicker_framework, element_classes,
     aria_invalid, parent_classes, stability, all_locators, and the ASTPP
     flags (visibility_filtered/row_anchored/row_anchor_ambiguous, only when
     True). Steps are filtered to PlannedStep fields first, so raw-fallback
     dicts with LLM key drift can neither crash the merge nor leak fabricated
     locator keys.

No LLM, no network — the tool is injected as a plain callable.
"""

import logging
import time
from unittest.mock import Mock, patch

import pytest
import structlog

from src.backend.crew_ai import element_identification
from src.backend.crew_ai.element_identification import (
    _default_run_tool,
    _fetch_locator_mapping,
    _swap_values_back,
    action_for_keyword,
    build_elements,
    change_waits_from,
    expand_recorded_choices,
    extract_plan_url,
    identify_elements,
    merge_locators,
    not_found_entries,
    not_found_lines,
    not_found_notice,
    plain_typing_keyword,
    rewrite_form_description,
    robot_cell,
    secret_fields,
    step_needs_locator,
)


# ─── step builders ───────────────────────────────────────────────────────────

def _step(keyword, description=None, value=None, **extra):
    s = {"step_description": f"{keyword} step", "keyword": keyword}
    if description is not None:
        s["element_description"] = description
    if value is not None:
        s["value"] = value
    s.update(extra)
    return s


OPEN = _step("Open Browser", value="https://example.com")
CLOSE = _step("Close Browser")


def _mapping_entry(locator="id=x", **extra):
    entry = {
        "best_locator": locator,
        "all_locators": [{"locator": locator, "type": "id"}],
        "validation": {},
        "element_info": {},
        "found": True,
        "element_type": None,
        "dropdown_framework": "",
        "select_id": None,
        "datepicker_framework": "",
        "stability": "stable",
        "visibility_filtered": False,
        "row_anchored": False,
        "row_anchor_ambiguous": False,
    }
    entry.update(extra)
    return entry


# ─── which steps need locators (port checklist #1) ───────────────────────────

class TestStepNeedsLocator:

    @pytest.mark.parametrize("keyword", [
        "Open Browser", "Close Browser", "New Browser", "New Context",
        "New Page", "Go To", "Should Be True", "Should Contain",
        "Maximize Browser Window", "Set Viewport Size",
    ])
    def test_browser_init_and_assertion_keywords_do_not(self, keyword):
        assert step_needs_locator(_step(keyword, description="anything")) is False

    @pytest.mark.parametrize("keyword", [
        "Input Text", "Fill Text", "Type Text", "Click", "Click Element",
        "Get Text", "Get Elements", "Select Options By", "Select From List By Label",
        "Get Classes", "Get Attribute", "Press Keys", "Get Element Count",
        "Get Selected Options", "Wait For Elements State", "Upload File By Selector",
        "Set Input Files",  # "Set ..." otherwise names no element
    ])
    def test_interaction_keywords_do(self, keyword):
        assert step_needs_locator(_step(keyword, description="the search box")) is True

    def test_interaction_keyword_without_description_still_needs_locator(self):
        """Planner defect (missing element_description on an interaction step)
        must surface as a found:false placeholder — NOT be silently skipped."""
        assert step_needs_locator(_step("Click")) is True

    def test_unknown_keyword_with_description_needs_locator(self):
        assert step_needs_locator(_step("Hover Over Thing", description="the menu")) is True

    def test_unknown_keyword_without_description_does_not(self):
        assert step_needs_locator(_step("Get Length")) is False

    def test_keyword_match_is_case_insensitive(self):
        assert step_needs_locator(_step("open browser", description="x")) is False
        assert step_needs_locator(_step("INPUT TEXT", description="x")) is True


# ─── URL extraction (port checklist #2) ──────────────────────────────────────

class TestExtractPlanUrl:

    def test_open_browser_value(self):
        assert extract_plan_url([OPEN, CLOSE]) == "https://example.com"

    def test_new_page_value(self):
        steps = [_step("New Browser"), _step("New Page", value="https://astpp.example.org")]
        assert extract_plan_url(steps) == "https://astpp.example.org"

    def test_first_navigation_step_wins(self):
        steps = [
            _step("Open Browser", value="https://first.com"),
            _step("New Page", value="https://second.com"),
        ]
        assert extract_plan_url(steps) == "https://first.com"

    def test_none_when_no_navigation_step(self):
        assert extract_plan_url([_step("Click", description="x"), CLOSE]) is None

    def test_none_when_navigation_step_has_no_value(self):
        assert extract_plan_url([_step("Open Browser")]) is None

    def test_url_shaped_value_on_non_navigation_keyword(self):
        """Planner keyword variance (2026-07-11 bench, q03 rep2): the plan's
        only URL sat on a 'New Browser' step's value — not a navigation
        keyword, so the browser call was skipped and every element got a
        found:false placeholder. A literal URL anywhere in the plan's values
        must win over that guaranteed failure."""
        steps = [_step("New Browser", value="https://nutronsystems.com/"),
                 _step("Click Element", description="Solutions link")]
        assert extract_plan_url(steps) == "https://nutronsystems.com/"

    def test_navigation_keyword_beats_url_shaped_fallback(self):
        steps = [
            _step("New Browser", value="https://fallback.com"),
            _step("New Page", value="https://explicit-nav.com"),
        ]
        assert extract_plan_url(steps) == "https://explicit-nav.com"

    def test_non_url_values_never_extracted(self):
        """browser-type / input-text values must not be mistaken for the URL."""
        steps = [_step("New Browser", value="chromium"),
                 _step("Input Text", description="search box", value="Cierra")]
        assert extract_plan_url(steps) is None

    def test_about_blank_is_skipped_for_the_real_url(self):
        """Measured on 4 of 897 captured runs (q08/q09/q10): the planner emits
        'New Page -> about:blank' and then 'Go To -> <real url>'. First-match
        wins, so the real URL was discarded and the agent was told to open
        https://about:blank. The browser-use LLM silently repaired it on 3 of 3
        runs by reading the URL out of the goal text — a net that disappears
        once navigation moves to Agent(initial_actions=...)."""
        steps = [
            _step("New Page", value="about:blank"),
            _step("Go To", value="https://books.toscrape.com"),
        ]
        assert extract_plan_url(steps) == "https://books.toscrape.com"

    def test_about_blank_alone_yields_no_url(self):
        """No real URL anywhere is a loud skip (found:false placeholders), not
        a navigation to a blank page."""
        assert extract_plan_url([_step("New Page", value="about:blank")]) is None

    def test_value_with_trailing_junk_is_trimmed_to_the_url(self):
        """Measured once on a real run: value 'https://example.org/    commit'.
        strip() only touches the ends, so the junk rode through into
        NavigateAction."""
        steps = [_step("New Page", value="https://example.org/    commit")]
        assert extract_plan_url(steps) == "https://example.org/"

    def test_bare_hostname_on_a_navigation_step_is_still_returned(self):
        """The planner's own prompt example is 'Open Browser -> Flipkart'.
        A bare hostname is a URL the downstream normalizer can complete;
        only values that cannot be one are rejected."""
        steps = [_step("Open Browser", value="books.toscrape.com")]
        assert extract_plan_url(steps) == "books.toscrape.com"

    def test_dotless_site_name_on_a_navigation_step_is_returned(self):
        """The literal exemplar shipped in the planner prompt
        (prompts/components.py:699, labelled CORRECT) is
        'Open Browser -> Flipkart' — a site name with no dot. Rejecting it
        makes extract_plan_url return None, which skips the browser call
        entirely (element_identification.py:462) and hands every element a
        found:false placeholder. PlannedStep has no browser field, so a
        navigation step's value is always the destination."""
        steps = [_step("Open Browser", value="Flipkart")]
        assert extract_plan_url(steps) == "Flipkart"

    def test_compound_value_packing_params_and_url_still_yields_the_url(self):
        """Measured on the crewai 1.15.10 bench (q01 rep2/rep3): with every
        PlannedStep field forced required and non-null, the planner packed the
        browser params AND the destination into one value and emitted no
        navigation step. The first token is 'chromium,' — no scheme, no dot,
        not alone — so both existing passes returned None, the browser call was
        skipped and every element got a found:false placeholder.

        PlannedStep has no browser field (see the dotless-site-name test), so
        params riding in `value` is a shape the planner has always produced —
        21 of 30 plans in the 2026-07-31 baseline carry them. Only the packed
        variant is unreachable, and it must not cost the whole run."""
        steps = [_step("New Browser",
                       value="chromium, headless=True, url=https://github.com/monkscode"),
                 _step("Get Text", description="the first pinned repository title")]
        assert extract_plan_url(steps) == "https://github.com/monkscode"

    def test_compound_value_led_by_the_url_drops_the_trailing_separator(self):
        """Same bench, q10 rep3: value 'https://books.toscrape.com, browser=
        chromium, headless=True'. The first token carries a navigable scheme,
        so it was returned verbatim — including the comma — and handed to the
        browser service as the navigation target. A silent mangle rather than a
        loud skip, and reachable on crewai 1.8.1 too."""
        steps = [_step("New Browser",
                       value="https://books.toscrape.com, browser=chromium, headless=True")]
        assert extract_plan_url(steps) == "https://books.toscrape.com"

    def test_packed_url_followed_by_sentence_punctuation_is_trimmed(self):
        """Same bench, q09 rep1: the planner narrated inside the value and left
        a full stop glued to the URL. Same silent-mangle class as the comma —
        the browser service would be handed a host that is not the one the
        query named."""
        steps = [_step("New Browser",
                       value="setup chromium then open https://example.org/tryit.asp?x=1. Next step")]
        assert extract_plan_url(steps) == "https://example.org/tryit.asp?x=1"

    def test_compound_params_without_any_url_still_yield_none(self):
        """The fallback must not invent a destination. This is the 21-of-30
        baseline shape once the separate navigation step is removed: browser
        params and nothing else."""
        steps = [_step("New Browser", value="browser=chromium, headless=True"),
                 _step("Input Text", description="search box", value="Cierra")]
        assert extract_plan_url(steps) is None

    def test_embedded_non_navigable_scheme_is_not_resurrected(self):
        """about:blank and mailto: are rejected by the existing passes on
        purpose. Scanning inside a value must not be the hole that lets them
        back in."""
        steps = [_step("New Browser", value="open about:blank then wait"),
                 _step("Click", description="contact mailto:sales@example.com")]
        assert extract_plan_url(steps) is None

    def test_a_url_being_typed_into_a_field_is_not_a_navigation_target(self):
        """The embedded pass must not undo the first-token rule it sits behind.

        _url_candidate reads only the first token precisely so that prose and
        typed text cannot become the destination. The embedded pass scans every
        token, so without a filter the string the user wants TYPED into a search
        box becomes the page to open — here a competitor's site instead of the
        one under test.

        Reachable: pass 1 rejects the documented "New Page -> about:blank"
        shape (4 of 897 captured runs), pass 2 finds no step led by a URL, and
        pass 3 then reaches the Input Text value.

        Provably lossless: across 1,313 captured runs the embedded pass fires 5
        times and all 5 are New Browser steps (action get_text) — never an
        input or select."""
        steps = [_step("New Page", value="about:blank"),
                 _step("Input Text", description="search box",
                       value="find reviews of https://competitor.example.com")]
        assert extract_plan_url(steps) is None

    def test_the_embedded_pass_still_reads_a_launch_step(self):
        """The complement — the 5 real captured hits are all this shape, so the
        input/select filter must not cost them."""
        steps = [_step("New Page", value="about:blank"),
                 _step("New Browser", value="chromium, url=https://github.com/monkscode")]
        assert extract_plan_url(steps) == "https://github.com/monkscode"

    def test_a_comma_inside_the_query_string_is_not_a_terminator(self):
        """A comma is legal in an HTTP path or query. Excluding it from the
        match class truncated `?tags=python,robot` to `?tags=python` — not a
        loud mangle but a VALID URL for a different page, which is the worst
        shape: the run navigates, locates, and tests the wrong thing.

        The comma still terminates in practice where it matters, because
        rstrip(_VALUE_SEPARATORS) removes it when it is genuinely trailing.
        The semicolon stays excluded — it is a real packed-value separator
        ("url=https://x;browser=chromium") with no such rescue."""
        steps = [_step("New Browser",
                       value="chromium, url=https://example.org/s?tags=python,robot")]
        assert extract_plan_url(steps) == "https://example.org/s?tags=python,robot"

    def test_a_semicolon_still_separates_packed_fields(self):
        steps = [_step("New Browser", value="url=https://example.com;browser=chromium")]
        assert extract_plan_url(steps) == "https://example.com"

    def test_a_packed_field_label_cannot_smuggle_a_non_navigable_scheme(self):
        """The scheme guard read only the START of the token, but `url=` breaks
        the scheme match (`=` is not a scheme character), so `_explicit_scheme`
        returned None and the guard passed — then the regex recovered the
        embedded https URL. blob: and view-source: wrap a real URL inside a
        scheme the passes above reject on purpose; the packed form is the shape
        this pass exists to read, so it is exactly where the hole was."""
        assert extract_plan_url(
            [_step("New Browser", value="chromium, url=blob:https://example.com/9f8e")]
        ) is None
        assert extract_plan_url(
            [_step("New Browser", value="chromium, url=view-source:https://example.com")]
        ) is None

    def test_navigation_step_still_beats_a_packed_compound_value(self):
        """Pass order is unchanged: a real navigation keyword outranks anything
        recovered from inside another step's value."""
        steps = [_step("New Browser", value="chromium, url=https://fallback.com"),
                 _step("Go To", value="https://explicit-nav.com")]
        assert extract_plan_url(steps) == "https://explicit-nav.com"

    def test_scheme_less_host_port_is_returned(self):
        """Same class as the exemplar: no dot, still a real destination."""
        steps = [_step("New Page", value="localhost:3000")]
        assert extract_plan_url(steps) == "localhost:3000"

    def test_prose_on_a_navigation_step_is_rejected(self):
        """'the login page' is not a URL. Returning it produces
        https://the login page — a guaranteed navigation failure with no
        agent left to correct it.

        Multi-token is what separates prose from a bare site name: 'Flipkart'
        is one token, 'the login page' is three. A dot alone cannot tell them
        apart, and requiring one rejected the shipped exemplar."""
        steps = [_step("New Page", value="the login page")]
        assert extract_plan_url(steps) is None

    def test_dotless_first_token_of_prose_is_rejected(self):
        """The trailing-junk trim takes tokens[0], so prose must not survive
        it: 'Flipkart homepage' would otherwise navigate to https://Flipkart."""
        steps = [_step("New Page", value="Flipkart homepage")]
        assert extract_plan_url(steps) is None

    @pytest.mark.parametrize("value", [
        "mailto:help@example.com",
        "tel:+1234567890",
        "blob:https://example.com/9f8e",
        "chrome-extension://abcdefg/popup.html",
        "ws://example.com/socket",
        "ftp://files.example.com/pub",
        "view-source:https://example.com",
    ])
    def test_a_non_navigable_scheme_is_rejected(self, value):
        """The old guard blacklisted five schemes by prefix, so every scheme
        outside the list rode through: 'mailto:help@example.com' qualified on
        the dot rule and 'tel:+1234567890' on the single-token rule. A scheme
        the browser cannot open as a page must never win the navigation slot
        and displace a real URL on a later step."""
        steps = [_step("New Page", value=value)]
        assert extract_plan_url(steps) is None

    @pytest.mark.parametrize("value", [
        "tel:12345", "tel:123456", "tel:1", "tel:+1234567890",
        "sms:12345", "fax:99999", "callto:12345",
        "mailto:12345", "data:12345", "blob:12345",
    ])
    def test_a_numeric_payload_does_not_disguise_a_scheme(self, value):
        """The port carve-out reads `<label>:<digits>` as host:port, which is
        exactly the shape `tel:12345` has. Nothing structural separates the
        two — `tel` and `localhost` are both valid host labels — so these
        schemes have to be named.

        Bounding the carve-out by digit count did not hold the line, it just
        moved it: `tel:123456` was rejected and `tel:12345` accepted, on
        nothing but payload length. Rejection must not depend on how many
        digits the planner emitted."""
        steps = [_step("New Page", value=value)]
        assert extract_plan_url(steps) is None

    @pytest.mark.parametrize("value", [
        "localhost:3000",
        "127.0.0.1:8080",
        "example.com:443/path",
        "jenkins:8080",
        "astpp:8080",
    ])
    def test_a_host_port_is_not_read_as_a_scheme(self, value):
        """The regression an allowlist invites. urlsplit('localhost:3000')
        reports scheme='localhost' and urlsplit('example.com:443/path')
        reports scheme='example.com', so a naive scheme allowlist would
        discard exactly the internal destinations this framework is used
        against. A colon followed by a bare port is a port, not a scheme."""
        steps = [_step("New Page", value=value)]
        assert extract_plan_url(steps) == value

    def test_a_non_navigable_scheme_does_not_displace_a_later_url(self):
        """Same shape as the about:blank defect, one scheme further out."""
        steps = [
            _step("New Page", value="mailto:support@example.com"),
            _step("Go To", value="https://books.toscrape.com"),
        ]
        assert extract_plan_url(steps) == "https://books.toscrape.com"

    def test_an_uppercased_scheme_is_still_recognised(self):
        """Schemes are case-insensitive; the value keeps its original case."""
        assert extract_plan_url([_step("New Page", value="HTTPS://Example.com/A")]) == \
            "HTTPS://Example.com/A"
        assert extract_plan_url([_step("New Page", value="MAILTO:a@b.com")]) is None


class TestExtractPlanUrlFromUserQuery:
    """Last-resort pass: the URL the user literally wrote.

    Measured over the whole capture (1,260 runs with parseable plans): 34 got
    their target URL ONLY because the browser-launch step carried one in
    `value`, and blanking that value makes every earlier pass return None.
    Nothing put it there on purpose — PLANNING_OUTPUT_RULES rule 6 told the
    planner to emit `browser`/`headless` keys that PlannedStep does not have.
    The response schema carries no additionalProperties flag (Google's Schema
    type has no such field); what makes the keys unemittable is Gemini's
    controlled generation, which constrains the response to the declared
    properties. So the model improvised into `value`, and the destination
    sometimes rode along. That is
    an accident, not a contract: any prompt, model or provider change removes
    it silently, and the run then hits the documented dead end — no URL, no
    browser call, every element a found:false placeholder.

    All 34 of those user queries contain the URL in plain text. So the plan is
    not the only place the destination is written down, and this pass reads the
    one source the planner cannot corrupt.
    """

    QUERY = "Go to https://books.toscrape.com, get the titles of all books"

    def test_user_query_url_is_used_when_the_plan_carries_none(self):
        steps = [_step("New Browser"), _step("Get Elements", description="books")]
        assert extract_plan_url(steps, self.QUERY) == "https://books.toscrape.com"

    def test_a_navigation_step_still_wins_over_the_query(self):
        """The plan is the more specific signal — the query is the backstop.
        A user query naming one site while the plan navigates to another must
        not be overridden (multi-site plans depend on this ordering)."""
        steps = [_step("New Page", value="https://explicit-nav.com")]
        assert extract_plan_url(steps, self.QUERY) == "https://explicit-nav.com"

    def test_a_url_anywhere_in_the_plan_still_wins_over_the_query(self):
        """Pass 4 runs after the two token passes AND the embedded pass, so
        removing rule 6 cannot change the answer for any run that works today."""
        steps = [_step("New Browser", value="https://packed.example.com")]
        assert extract_plan_url(steps, self.QUERY) == "https://packed.example.com"

    def test_no_query_keeps_the_old_answer(self):
        """Every existing caller and test passes steps only."""
        assert extract_plan_url([_step("New Browser", value="chromium")]) is None

    def test_a_query_without_a_url_guesses_nothing(self):
        steps = [_step("New Browser", value="chromium")]
        assert extract_plan_url(steps, "Search Flipkart for running shoes") is None

    def test_a_non_navigable_scheme_in_the_query_is_not_a_destination(self):
        """Same allowlist the value passes enforce: only http(s) names a page."""
        steps = [_step("New Browser")]
        assert extract_plan_url(steps, "Email mailto:sales@example.com to ask") is None
        assert extract_plan_url(steps, "Open about:blank and wait") is None

    def test_sentence_punctuation_is_stripped_from_the_recovered_url(self):
        """The literal form users write: the URL is mid-sentence, so the comma
        or full stop is glued to it and would be handed to the browser."""
        steps = [_step("New Browser")]
        assert extract_plan_url(steps, self.QUERY) == "https://books.toscrape.com"
        assert extract_plan_url(steps, "Go to https://example.org/a. Then click.") == \
            "https://example.org/a"

    def test_a_wrapper_scheme_in_the_query_is_not_a_destination(self):
        """The query pass searched the whole string with no scheme check, so a
        wrapper scheme recovered its payload and navigated there — the plan
        passes reject exactly that. Same allowlist, both sides."""
        steps = [_step("New Browser")]
        assert extract_plan_url(steps, "Open view-source:https://example.com now") is None
        assert extract_plan_url(steps, "Open blob:https://example.com/9f8e now") is None

    def test_a_wrapper_scheme_does_not_hide_a_later_real_url(self):
        """Rejecting the wrapper token must not abandon the query — a genuine
        URL further along is still the destination."""
        steps = [_step("New Browser")]
        assert extract_plan_url(
            steps, "Ignore blob:https://cdn.example.net/x and go to https://real.example.com"
        ) == "https://real.example.com"

    def test_the_first_url_in_the_query_is_the_destination(self):
        """Queries read left to right; the opening navigation is the target."""
        steps = [_step("New Browser")]
        assert extract_plan_url(steps, "Go to https://first.com then https://second.com") \
            == "https://first.com"


# ─── FORM_ELEMENT_HANDLING port (port checklist #3) ──────────────────────────

class TestRewriteFormDescription:

    def test_checkbox_description_rewritten_to_input_template(self):
        assert rewrite_form_description("remember me checkbox") == \
            'the checkbox INPUT element for "remember me checkbox"'

    def test_radio_description_rewritten(self):
        assert rewrite_form_description("male radio button") == \
            'the radio button INPUT element for "male radio button"'

    def test_toggle_description_rewritten(self):
        assert rewrite_form_description("dark mode toggle") == \
            'the toggle INPUT element for "dark mode toggle"'

    def test_plain_description_unchanged(self):
        assert rewrite_form_description("search box in header") == "search box in header"

    def test_case_insensitive_trigger(self):
        assert rewrite_form_description("Remember Me CHECKBOX") == \
            'the checkbox INPUT element for "Remember Me CHECKBOX"'

    def test_idempotent_when_already_targeting_input_element(self):
        """If the planner already wrote the INPUT-element phrasing, do not
        wrap it a second time."""
        already = 'the checkbox INPUT element for "remember me"'
        assert rewrite_form_description(already) == already


# ─── keyword→action mapping (port checklist #4) ──────────────────────────────

class TestActionForKeyword:

    @pytest.mark.parametrize("keyword,action", [
        ("Input Text", "input"),
        ("Fill Text", "input"),
        ("Type Text", "input"),
        ("Click", "click"),
        ("Click Element", "click"),
        ("Check Checkbox", "check"),
        ("Select Checkbox", "check"),
        ("Uncheck Checkbox", "uncheck"),
        ("Unselect Checkbox", "uncheck"),
        ("Check Element", "click"),  # no keyword of the library: it may name anything, so it stays a click
        ("Upload File By Selector", "upload"),
        ("Upload FileBy Selector", "upload"),  # seen in a stored plan
        ("Choose File", "upload"),
        ("Set Input Files", "upload"),
        ("Upload And Get Text", "get_text"),
        ("Hover", "hover"),
        ("Hover And Get Text", "get_text"),
        ("Get Text", "get_text"),
        ("Get Classes", "get_text"),
        ("Get Attribute", "get_text"),
        ("Get Elements", "get_text"),
        ("Get Element Count", "get_text"),
        ("Select Options By", "select"),
        ("Select From List By Label", "select"),
    ])
    def test_mapping(self, keyword, action):
        assert action_for_keyword(keyword) == action

    def test_unknown_keyword_defaults_to_locate_only(self):
        """get_text is locate-only — the safe default for keywords we can't
        classify (never click an unknown element in the exploration session)."""
        assert action_for_keyword("Frobnicate Widget") == "get_text"


# ─── element building + dedup (port checklist #3, #5) ────────────────────────

class TestBuildElements:

    def test_descriptions_forwarded_verbatim_with_spatial_context(self):
        steps = [OPEN, _step("Get Text", description="first product name in results list, not in sidebar")]
        elements, _ = build_elements(steps)
        assert elements == [{
            "id": "elem_1",
            "description": "first product name in results list, not in sidebar",
            "action": "get_text",
            "group": False,
        }]

    def test_input_value_included(self):
        steps = [OPEN, _step("Input Text", description="search box", value="shoes")]
        elements, _ = build_elements(steps)
        assert elements[0]["action"] == "input"
        assert elements[0]["value"] == "shoes"

    def test_select_value_included(self):
        steps = [OPEN, _step("Select Options By", description="country dropdown", value="label    India")]
        elements, _ = build_elements(steps)
        assert elements[0]["action"] == "select"
        assert elements[0]["value"] == "label    India"

    def test_click_has_no_value_key(self):
        steps = [OPEN, _step("Click", description="login button", value="ignored")]
        elements, _ = build_elements(steps)
        assert "value" not in elements[0]

    def test_dedup_by_identical_description(self):
        """Input Text + Press Keys on the search box → ONE element with
        action=input, the Input Text step's value, and the key named beside it."""
        steps = [
            OPEN,
            _step("Input Text", description="search box", value="shoes"),
            _step("Press Keys", description="search box", value="Enter"),
        ]
        elements, step_element_ids = build_elements(steps)
        assert len(elements) == 1
        assert elements[0] == {
            "id": "elem_1", "description": "search box",
            "action": "input", "group": False, "value": "shoes", "then": ["press Enter"],
        }
        # Both steps map to the same element id.
        assert step_element_ids == {1: "elem_1", 2: "elem_1"}

    def test_dedup_upgrades_action_when_input_step_comes_second(self):
        """Press Keys first, Input Text second — still ONE element with
        action=input and the input step's value (precedence, not order). The key stood before
        the typing, so it is not named: after the typing it would be another test."""
        steps = [
            OPEN,
            _step("Press Keys", description="search box", value="Enter"),
            _step("Input Text", description="search box", value="shoes"),
        ]
        elements, step_element_ids = build_elements(steps)
        assert elements == [{
            "id": "elem_1", "description": "search box",
            "action": "input", "group": False, "value": "shoes",
        }]
        assert step_element_ids == {1: "elem_1", 2: "elem_1"}

    def test_standalone_press_keys_is_click(self):
        """A Press Keys step with no sibling sharing the element focuses the
        element — click is the least-side-effect action for the session."""
        steps = [OPEN, _step("Press Keys", description="search box", value="Enter")]
        elements, _ = build_elements(steps)
        assert elements[0]["action"] == "click"
        assert "value" not in elements[0]

    def test_element_ids_are_sequential_in_first_appearance_order(self):
        steps = [
            OPEN,
            _step("Input Text", description="username field", value="bob"),
            _step("Input Text", description="password field", value="secret"),
            _step("Click", description="login button"),
        ]
        elements, step_element_ids = build_elements(steps)
        assert [e["id"] for e in elements] == ["elem_1", "elem_2", "elem_3"]
        assert step_element_ids == {1: "elem_1", 2: "elem_2", 3: "elem_3"}

    def test_form_element_rewrite_applied_before_dedup(self):
        """Two steps naming the same checkbox must land on the same rewritten
        description — one element, one rewrite."""
        steps = [
            OPEN,
            _step("Click", description="remember me checkbox"),
            _step("Wait For Elements State", description="remember me checkbox", value="checked"),
        ]
        elements, step_element_ids = build_elements(steps)
        assert len(elements) == 1
        assert elements[0]["description"] == 'the checkbox INPUT element for "remember me checkbox"'
        assert step_element_ids == {1: "elem_1", 2: "elem_1"}

    @pytest.mark.parametrize("keyword, action", [("Check Checkbox", "check"), ("Uncheck Checkbox", "uncheck")])
    @pytest.mark.parametrize("read", ["Get Element States", "Get Text", "Wait For Elements State"])
    @pytest.mark.parametrize("read_first", [True, False])
    def test_a_ticked_box_that_is_also_read_is_ticked(self, keyword, action, read, read_first):
        pair = [_step(read, description="terms box", value="checked"), _step(keyword, description="terms box")]
        elements, step_element_ids = build_elements([OPEN, *(pair if read_first else reversed(pair))])
        assert elements == [{"id": "elem_1", "description": "terms box", "action": action, "group": False}]
        assert step_element_ids == {1: "elem_1", 2: "elem_1"}

    @pytest.mark.parametrize("first, second, action", [
        ("Check Checkbox", "Uncheck Checkbox", "check"), ("Uncheck Checkbox", "Check Checkbox", "uncheck"),
        ("Click", "Check Checkbox", "click"),
    ])
    def test_of_two_steps_on_one_box_the_first_is_performed_and_the_second_only_logged(self, first, second, action, caplog):
        steps = [OPEN, _step(first, description="terms box"), _step(second, description="terms box")]
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            elements, step_element_ids = build_elements(steps)
        assert elements == [{"id": "elem_1", "description": "terms box", "action": action, "group": False}]
        assert step_element_ids == {1: "elem_1", 2: "elem_1"}
        assert f"({second})" in caplog.text and "(signal: plan-step-not-sent)" in caplog.text

    def test_a_click_after_a_tick_is_a_second_click(self):
        elements, _ = build_elements([OPEN, _step("Check Checkbox", description="terms box"), _step("Click", description="terms box")])
        assert (elements[0]["action"], elements[0]["then"]) == ("check", ["click it again"])

    # ── a file: its NAME is sent, never the folder it stands in ─────────────

    FILE_FIELD = {"id": "elem_1", "description": "choose file input", "group": False}

    @pytest.mark.parametrize("path, name", [
        ("/usr/share/common-licenses/Apache-2.0", "Apache-2.0"),
        ("C:\\Users\\me\\files\\cv.pdf", "cv.pdf"), ("C:\\\\Users\\\\me\\\\cv.pdf", "cv.pdf"), ("C:cv.pdf", "cv.pdf"),
        ("\\\\server\\share\\my cv.pdf", "my cv.pdf"), ("C:\\files/mixed/cv.pdf", "cv.pdf"),
        ("customers.csv", "customers.csv"), ('"customers.csv"', "customers.csv"),
        ("${CURDIR}${/}customers.csv", "customers.csv"), ("${CURDIR}/files/customers.csv", "customers.csv"),
        ("%{HOME}/customers.csv", "customers.csv"), ("{{FOLDER}}/customers.csv", "customers.csv"),
    ])
    @pytest.mark.parametrize("keyword", ["Upload File By Selector", "Upload File", "Choose File", "Set Input Files"])
    def test_an_upload_sends_the_file_name_alone(self, keyword, path, name):
        elements, step_element_ids = build_elements([OPEN, _step(keyword, description="choose file input", value=path)])
        assert elements == [{**self.FILE_FIELD, "action": "upload", "value": name, "locate_only": True}]
        assert step_element_ids == {1: "elem_1"}

    @pytest.mark.parametrize("path", [
        None, "", "  ", "{{CV_FILE}}", "/files/{{CV_FILE}}", "${UPLOAD_FILE}", "${CURDIR}/${name}.csv", "%{CV}",
        "/usr/share/common-licenses/", "C:\\Users\\me\\", "..", "../..", ".",
    ])
    @pytest.mark.parametrize("keyword", ["Upload File By Selector", "Set Input Files"])
    def test_a_file_whose_name_the_plan_does_not_tell_is_only_located(self, keyword, path, caplog):
        """As before the upload action: browser-service finds the field and chooses no file."""
        steps = [OPEN, _step(keyword, description="choose file input", value=path)]
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert build_elements(steps)[0] == [{**self.FILE_FIELD, "action": "get_text", "locate_only": True}]
        assert f"({keyword})" in caplog.text and "(signal: plan-step-not-sent)" in caplog.text

    @pytest.mark.parametrize("other", ["Click", "Get Text", "Wait For Elements State", "Hover"])
    @pytest.mark.parametrize("upload_first", [True, False])
    def test_the_file_is_chosen_whatever_else_the_plan_does_with_the_field(self, other, upload_first):
        pair = [_step("Upload File By Selector", description="choose file input", value="/a/cv.pdf"),
                _step(other, description="choose file input", value="x")]
        elements, _ = build_elements([OPEN, *(pair if upload_first else reversed(pair))])
        assert [(e["action"], e["value"]) for e in elements] == [("upload", "cv.pdf")]

    @pytest.mark.parametrize("next_step", [_step("Click", description="choose file input"),
                                           _step("Press Keys", description="choose file input", value="Enter")])
    def test_nobody_is_told_to_open_the_browsers_own_file_window(self, next_step):
        """A click or Enter on a file field opens a native window that hangs the session."""
        upload = _step("Upload File By Selector", description="choose file input", value="/a/cv.pdf")
        elements, _ = build_elements([OPEN, upload, next_step])
        assert "then" not in elements[0]

    def test_the_writer_still_gets_the_whole_path(self):
        upload = _step("Upload File By Selector", description="choose file input", value="/a/b/cv.pdf")
        sent = []
        result = identify_elements([OPEN, upload], "Upload /a/b/cv.pdf", run_tool=lambda elements, *_: sent.extend(elements) or {
            "status": "success", "locator_mapping": {"elem_1": _mapping_entry()}})
        assert (sent[0]["value"], result["steps"][1]["value"]) == ("cv.pdf", "/a/b/cv.pdf")

    def test_no_locator_steps_build_no_elements(self):
        elements, step_element_ids = build_elements([OPEN, CLOSE, _step("Should Be True")])
        assert elements == []
        assert step_element_ids == {}

    def test_interaction_step_without_description_gets_no_element(self):
        """Planner defect: an interaction step missing element_description
        cannot be located — no element spec is built for it (the merge marks
        it found:false → Assembler placeholder)."""
        steps = [OPEN, _step("Click")]
        elements, step_element_ids = build_elements(steps)
        assert elements == []
        assert step_element_ids == {}

    # ── #162: a wait / hover / count / upload reads no value ────────────────

    @pytest.mark.parametrize("keyword", [
        "Wait For Elements State", "Wait Until Element Is Visible", "Hover",
        "Get Element Count", "Upload File By Selector", "Upload File",
        "Get Element States",  # a state check returns state flags, never text
    ])
    def test_a_locate_only_step_is_flagged(self, keyword):
        elements, _ = build_elements([OPEN, _step(keyword, description="Dashboard heading")])
        assert elements == [{
            "id": "elem_1",
            "description": "Dashboard heading",
            "action": "hover" if keyword == "Hover" else "get_text",  # an upload here names no file
            "group": keyword == "Get Element Count",
            "locate_only": True,
        }]

    @pytest.mark.parametrize("keyword", [
        "Get Text", "Get Texts", "Get Selected Options", "Get Attribute", "Get Classes",
        "Get Elements", "Some Unknown Keyword",
        "Wait Until Element Contains", "Wait For Condition", "Wait Until Keyword Succeeds",
        "Hover And Get Text", "Upload And Get Text", "Get Element Count And Text",
        "Click", "Fill Text", "Select Options By", "Press Keys",
    ])
    def test_a_step_that_reads_or_acts_is_not_flagged(self, keyword):
        elements, _ = build_elements([OPEN, _step(keyword, description="status message", value="x")])
        assert "locate_only" not in elements[0]

    @pytest.mark.parametrize("other", ["Get Text", "Get Attribute", "Click", "Fill Text"])
    @pytest.mark.parametrize("wait_first", [True, False])
    @pytest.mark.parametrize("wait", ["Wait For Elements State", "Get Element States"])
    def test_the_flag_needs_every_step_of_the_element_to_be_locate_only(self, wait, other, wait_first):
        """"is displayed" + named words plans a wait AND a Get Text on one element: that element is read."""
        pair = [
            _step(wait, description="status message", value="visible"),
            _step(other, description="status message", value="x"),
        ]
        elements, _ = build_elements([OPEN, *(pair if wait_first else reversed(pair))])
        assert len(elements) == 1
        assert "locate_only" not in elements[0]

    def test_two_locate_only_steps_keep_the_flag(self):
        steps = [
            OPEN,
            _step("Hover", description="Products menu"),
            _step("Wait For Elements State", description="Products menu", value="visible"),
        ]
        for pair in (steps[1:], steps[:0:-1]):
            elements, _ = build_elements([OPEN, *pair])
            assert elements == [{"id": "elem_1", "description": "Products menu", "action": "hover", "group": False,
                                 "locate_only": True}]

    # ── hover: the mouse is moved there, so what it opens can be found ──────

    HOVER = _step("Hover", description="Products menu")
    CLICK_MENU = _step("Click", description="Products menu")
    READ_MENU = _step("Get Text", description="Products menu")
    MENU = {"description": "Products menu", "group": False}

    @pytest.mark.parametrize("read", ["Get Text", "Get Attribute"])
    @pytest.mark.parametrize("hover_first", [True, False])
    def test_a_hovered_element_that_is_also_read_is_found_twice(self, read, hover_first):
        """browser-service guards a READ against a locator that holds the value it reads; a hover would lose that guard."""
        pair = [self.HOVER, _step(read, description="Products menu", value="Products")]
        elements, step_element_ids = build_elements([OPEN, *(pair if hover_first else reversed(pair))])
        found = {e["action"]: {k: v for k, v in e.items() if k not in ("id", "action")} for e in elements}
        assert found == {"hover": {**self.MENU, "locate_only": True}, "get_text": self.MENU}
        assert [e["action"] for e in elements] == (["hover", "get_text"] if hover_first else ["get_text", "hover"])
        assert step_element_ids == {1: "elem_1", 2: "elem_2"}

    @pytest.mark.parametrize("steps", [
        [HOVER, CLICK_MENU], [CLICK_MENU, HOVER], [READ_MENU, HOVER, CLICK_MENU]])
    def test_a_click_takes_the_mouse_there_too(self, steps):
        elements, step_element_ids = build_elements([OPEN, *steps])
        assert elements == [{"id": "elem_1", **self.MENU, "action": "click"}]
        assert set(step_element_ids.values()) == {"elem_1"}

    def test_a_hover_that_names_no_element_is_a_placeholder_like_a_click(self):
        plan = [OPEN, _step("Hover")]
        elements, ids = build_elements(plan)
        assert (elements, ids) == ([], {})
        assert merge_locators(plan, ids, {})[1]["found"] is False

    # ── group mark: may this element's locator match several elements? ───────

    @pytest.mark.parametrize("keyword, description", [
        ("Get Elements", "data row in the web table"),
        ("get  element count", "product card"),
        ("Get Texts", "book title"),
        ("Get Text", "all book titles in the main product grid"),
        ("Get Text", "the data rows (excluding the header) of the table"),
        ("Get Text", "Rows"),
        ("Click", "add-on checkboxes"),
        ("Get Text", "sign-in links on the page"),  # the "in" of "sign-in" does not end the head words
        ("Get Text", "book titles and prices"),
    ])
    def test_a_step_that_means_many_elements_is_marked(self, keyword, description):
        elements, _ = build_elements([OPEN, _step(keyword, description=description)])
        assert elements[0]["group"] is True

    @pytest.mark.parametrize("description", [
        "first product name in the search results",  # a plural after the head words
        "first rows in the table", "the last results on the page", "third links in the menu", "the tenth cards",
        "2nd items in the cart", "3 items in the cart",  # one of many, or a text that starts with a number
        "Edit icon in the row for customer 1000000001",
        "order status", "delivery address", "text of the analysis", "search button", "the list of products",
        "'Settings' link",
        "Terms and Conditions heading", "News and updates link",  # "and" stands inside a name
    ])
    def test_a_step_that_means_one_element_is_not_marked(self, description):
        elements, _ = build_elements([OPEN, _step("Get Text", description=description)])
        assert elements[0]["group"] is False

    def test_the_elements_of_a_for_loop_are_marked_and_a_repeat_until_loop_is_not(self):
        rows = _step("Get Text", description="the table body container")
        body = {**_step("Should Contain", value="x"), "loop_type": "FOR", "loop_source": "the table body container "}
        title = {**_step("Get Text", description="title of each book"), "loop_type": "for", "loop_source": "the grid"}
        repeat = {**_step("Click", description="› arrow button"), "loop_type": "REPEAT"}
        until = {**_step("Get Text", description="month label", value="May"), "loop_type": "UNTIL"}
        elements, _ = build_elements([OPEN, rows, body, title, repeat, until])
        assert [e["group"] for e in elements] == [True, True, False, False]

    @pytest.mark.parametrize("many_first", [True, False])
    def test_two_steps_on_one_element_are_a_group_when_one_of_them_is(self, many_first):
        pair = [_step("Get Elements", description="table row"), _step("Get Text", description="table row", value="x")]
        elements, _ = build_elements([OPEN, *(pair if many_first else reversed(pair))])
        assert [e["group"] for e in elements] == [True]

    def test_the_mark_reads_the_planners_words_not_the_form_rewrite(self):
        elements, _ = build_elements([OPEN, _step("Click", description="all checkboxes in the filter list")])
        assert elements[0]["description"].startswith("the checkbox INPUT element for")
        assert elements[0]["group"] is True

    def test_the_mark_reaches_the_http_call(self):
        sent = {}

        def post(url, json=None, **_):
            sent.update(json)
            raise tool.requests.exceptions.ConnectionError("stop here")

        elements, _ = build_elements([OPEN, _step("Get Elements", description="table row"),
                                      _step("Click", description="Save button")])
        from tools import browser_use_tool as tool
        with patch.object(tool.requests, "post", post), \
                patch.object(tool.BatchBrowserUseTool, "_health_check_with_retry", return_value=True), \
                patch.object(tool, "_breaker_allow", return_value=True), \
                patch.object(tool, "_breaker_record_failure"):
            tool.BatchBrowserUseTool()._run(elements=elements, url="https://shop.example.com")
        assert [e["group"] for e in sent["elements"]] == [True, False]


# ─── the steps after an element, named to the browser AI (`then`) ────────────

FILL = _step("Fill Text", description="search box", value="milk")
CLICK = _step("Click", description="add button")
READ = _step("Get Text", description="cart count")
BACK = _step("Go Back")


def _key(name, description=None):
    return _step("Press Keys", description=description, value=name)


def _loop(kind, step):
    return {**step, "loop_type": kind}


def _thens(*steps):
    """`then` of every element, in order; None where the element carries no such key."""
    return [e.get("then") for e in build_elements([OPEN, *steps])[0]]


class TestFollowingSteps:

    @pytest.mark.parametrize("steps, then", [
        ([FILL, _key("Enter", "search box")], ["press Enter"]),
        ([FILL, _step("Press Key", description="search box", value="Tab")], ["press Tab"]),
        ([FILL, _key("Enter")], ["press Enter"]),  # the planner's own example names no element
        ([FILL, _step("Keyboard Key", value="Enter")], ["press Enter"]),
        ([FILL, _step("Keyboard Key", description="search box", value="press    Enter")], ["press Enter"]),
        ([CLICK, CLICK], ["click it again"]),
        ([CLICK, _step("Click Element", description="add button"), CLICK], ["click it again", "click it again"]),
        ([CLICK, BACK], ["go back"]),
        ([READ, BACK], ["go back"]),
        ([CLICK, BACK, CLICK], ["go back", "click it again"]),
        ([FILL, _key("Tab", "search box"), _key("Enter", "search box")], ["press Tab", "press Enter"]),
        ([FILL, _key("Tab    Enter", "search box")], ["press Tab", "press Enter"]),
        ([FILL, _key("Enter", "search box"), BACK], ["press Enter", "go back"]),
        # steps that change nothing on the page do not end the chain
        ([CLICK, _step("Sleep", value="1s"), _step("Should Be True"), _step("Wait For Elements State", description="add button"),
          _step("Get Title"), CLICK], ["click it again"]),
    ])
    def test_a_step_that_directly_follows_is_named(self, steps, then):
        assert _thens(*steps) == [then]

    @pytest.mark.parametrize("value, told", [
        ("ENTER", "press Enter"), ("Return", "press Enter"), ("esc", "press Escape"), ("ARROW_DOWN", "press ArrowDown"),
        ("Page Down", "press PageDown"), ("Enter key", "press Enter"), ("CTRL+a", "press Control+a"),
        ("Shift+Tab", "press Shift+Tab"), ("f5", "press F5"), ("5", "press 5"), ("+", "press +"),
        ("hello world", None), ("hunter2", None), ("{{SHOP_PW}}", None), ("${key}", None), ("", None), (None, None),
        ("down    Shift", None), ("Hyper+a", None), ("Control+", None),
    ])
    def test_only_a_named_key_is_told_never_a_text(self, value, told):
        assert _thens(FILL, _key(value, "search box")) == [[told] if told else None]

    @pytest.mark.parametrize("steps, thens", [
        # an element seen before was read in between
        ([READ, FILL, READ, _key("Enter", "search box")], [None, None]),
        # a navigation in between: the key belongs to the new page, where no element stands yet
        ([FILL, _step("Go To", value="https://example.com/b"), _step("Keyboard Key", value="Enter"), READ], [None, None]),
        # a key before any element
        ([_step("Keyboard Key", value="Escape"), CLICK], [None]),
        # a second fill that is not told, and nothing after it either: the key would act on the first text
        ([FILL, _step("Fill Text", description="search box", value="{{BREAD}}"), _key("Enter", "search box")], [None]),
        # a key on an element of its own: browser-service clicks it, and Enter after a click on a button acts twice
        ([_key("Enter", "Order button")], [None]),
        ([READ, _key("Enter", "cart count"), _key("Tab", "cart count")], [None]),
        # not on the list
        ([CLICK, _step("Double Click Element", description="add button")], [None]),
        ([CLICK, _step("Click With Options", description="add button")], [None]),
        ([CLICK, _step("Reload")], [None]),
        ([CLICK, _step("Click"), CLICK], [None]),  # a click that names no element
        # a step under a condition may not run
        ([FILL, {**_key("Enter", "search box"), "condition_type": "IF"}], [None]),
        ([FILL, {**BACK, "condition_value": "${shown}"}], [None]),
        # the key stood before the click, which browser-service performs on the element's first turn
        ([READ, _step("Keyboard Key", value="Tab"), _step("Click", description="cart count")], [None]),
    ])
    def test_any_other_step_is_not_told(self, steps, thens, caplog):
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert _thens(*steps) == thens
        assert "(signal: plan-step-not-sent)" in caplog.text

    def test_the_log_line_never_holds_a_value(self, caplog):
        with caplog.at_level(logging.DEBUG):
            _thens(FILL, _step("Fill Text", description="search box", value="hunter2"), _key("hunter2", "search box"),
                   _step("Fill Text", description="search box", value="hunter2"))
        assert "Fill Text" in caplog.text and "hunter2" not in caplog.text

    def test_a_plan_whose_steps_all_have_their_own_element_logs_nothing(self, caplog):
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert _thens(_step("New Browser"), _step("New Context"), FILL,
                          _step("Wait For Elements State", description="results list"),
                          CLICK, READ, _step("Should Be True"), CLOSE) == [None] * 4
        assert caplog.text == ""

    MONTH = _loop("UNTIL", _step("Get Text", description="month label", value="September 2026",
                                 step_description="Check if the month label shows September 2026"))
    ARROW = _loop("REPEAT", _step("Click", description="next arrow"))

    def test_a_repeated_click_is_told_with_its_end(self):
        until = 'click it again until month label shows "September 2026"'
        assert _thens(self.ARROW, self.MONTH) == [[until], None]
        assert _thens(_step("Click", description="next arrow"), self.ARROW, self.MONTH) == [[until], None]
        assert _thens(_step("Wait For Elements State", description="next arrow"), self.ARROW, self.MONTH) == [[until], None]

    @pytest.mark.parametrize("steps", [
        [_loop("REPEAT", CLICK), ARROW, MONTH],  # a calculator: several steps repeat
        [ARROW, _loop("REPEAT", CLICK), MONTH],
        [ARROW, READ, MONTH],  # the end does not follow
        [ARROW, READ],
        [ARROW, {**MONTH, "value": "{{MONTH}}", "step_description": "Check if the month label shows {{MONTH}}"}],
        [ARROW, {**MONTH, "value": None}],
        [ARROW, {**MONTH, "element_description": None}],
        [ARROW, _loop("UNTIL", _step("Wait For Elements State", description="month label", value="visible"))],
        [ARROW, {**MONTH, "step_description": "Read the month label until it no longer shows September 2026"}],
        [ARROW, {**MONTH, "step_description": "Read the month label until it is later than September 2026"}],
        [ARROW, {**MONTH, "step_description": "Get the month label"}],
        [_loop("REPEAT", _key("ArrowRight", "slider")), MONTH],
    ])
    def test_a_loop_that_is_not_one_click_with_a_text_at_its_end_is_not_told(self, steps):
        assert not any(_thens(*steps))

    def test_the_words_go_to_the_tool_and_never_to_the_writer(self):
        sent = []
        result = identify_elements(
            [OPEN, FILL, _key("Enter", "search box")], "q",
            run_tool=lambda elements, *_: sent.extend(elements) or {
                "status": "success", "locator_mapping": {"elem_1": _mapping_entry()}})
        assert sent[0]["then"] == ["press Enter"]
        assert not any("then" in step for step in result["steps"])


def _type(value, description="search box", keyword="Fill Text", **extra):
    return _step(keyword, description=description, value=value, **extra)


class TestAReturnToAnElement:
    """A click or a typing step on an element that has its action already: browser-service performs an element once, so
    the browser AI is told (plan 2026-12-24: a to-do list held one entry where the test makes two)."""

    TWO, PLUS, EQUALS = (_step("Click", description=name) for name in ("2 button", "+ button", "= button"))
    NOT_SENT = "(signal: plan-step-not-sent)"

    def test_a_second_text_goes_into_the_same_field_with_its_key(self):
        """Buy milk, Enter, Walk the dog, Enter, then a new element."""
        assert _thens(FILL, _key("Enter", "search box"), _type("Walk the dog"), _key("Enter", "search box"), CLICK) == [
            ["press Enter", 'type "Walk the dog" into it', "press Enter"], None]

    def test_a_button_clicked_again_after_another_is_named_by_its_id(self):
        assert _thens(self.TWO, self.PLUS, self.TWO, self.EQUALS) == [None, ["click elem_1 again"], None]

    @pytest.mark.parametrize("steps, thens", [
        ([FILL, CLICK, _type("bread"), _key("Enter", "search box")],
         [None, ['type "bread" into elem_1 again', "press Enter"]]),
        ([FILL, CLICK, _type("bread"), _step("Keyboard Key", value="Enter"), BACK],
         [None, ['type "bread" into elem_1 again', "press Enter", "go back"]]),
        # "it" is the element of the line and nothing else
        ([FILL, CLICK, _type("bread"), _type("milk"), CLICK, CLICK],
         [None, ['type "bread" into elem_1 again', 'type "milk" into elem_1 again', "click elem_2 again", "click it again"]]),
        ([CLICK, FILL, _step("Click", description="add button"), _type("bread")],
         [None, ["click elem_1 again", 'type "bread" into elem_2 again']]),
        # a click into the field, between two texts
        ([FILL, _step("Click", description="search box"), _type("bread")], [["click it again", 'type "bread" into it']]),
        # a step that changes nothing, on the element the last step was about
        ([FILL, CLICK, _type("bread"), _step("Get Text", description="search box"), _key("Enter", "search box")],
         [None, ['type "bread" into elem_1 again', "press Enter"]]),
        ([FILL, CLICK, _type("bread"), _step("Get Text", description="add button"), _type("milk")],
         [None, ['type "bread" into elem_1 again', 'type "milk" into elem_1 again']]),
        # the chain moves on with the next new element
        ([FILL, CLICK, _type("bread"), READ, CLICK], [None, ['type "bread" into elem_1 again'], ["click elem_2 again"]]),
    ])
    def test_the_chain_goes_on_after_it(self, steps, thens, caplog):
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert _thens(*steps) == thens
        assert self.NOT_SENT not in caplog.text

    @pytest.mark.parametrize("keyword", ["Fill Text", "Type Text", "Input Text", "input  text", "Fill Secret", "Input Password"])
    def test_every_keyword_that_replaces_the_text_is_told(self, keyword):
        assert _thens(FILL, _type("bread", keyword=keyword)) == [['type "bread" into it']]

    @pytest.mark.parametrize("keyword", ["Type Text Slowly", "Fill Form", "Input Text Into Prompt", "Keyboard Input"])
    def test_a_typing_keyword_nobody_checked_is_not(self, keyword):
        """Whether it replaces or appends is not known; the browser AI's own tool replaces."""
        assert _thens(FILL, _type("bread", keyword=keyword)) == [None]

    @pytest.mark.parametrize("value", [
        "{{SHOP_PW}}", "to {{NAME}}", "${name}", "%{HOME}", "", "  ", None, 'say "hi"', "two\nlines", "two\u2028lines", "tab\there",
        "bread    clear=No", " bread", "x" * 301,
    ])
    @pytest.mark.parametrize("between", [[], [CLICK]], ids=["same", "another-between"])
    def test_a_text_the_words_cannot_carry_is_not_sent(self, value, between, caplog):
        with caplog.at_level(logging.DEBUG):
            thens = _thens(FILL, *between, _step("Fill Text", description="search box", value=value), _key("Enter", "search box"))
        assert not any(thens)
        assert self.NOT_SENT in caplog.text and not ((value or "").strip() and value in caplog.text)

    @pytest.mark.parametrize("value", ["it's 5 > 4, then press Enter", "Crème brûlée – 注文", "elem_1 again", "x" * 300, "C:\\new"])
    def test_any_other_text_goes_as_it_is(self, value):
        assert _thens(FILL, _type(value)) == [[f'type "{value}" into it']]

    @pytest.mark.parametrize("extra", [
        {"condition_type": "IF"}, {"condition_value": "${shown}"}, {"condition_expression": "$text == '1'"},
        {"loop_type": "FOR", "loop_source": "rows"}, {"loop_type": "REPEAT"}, {"loop_type": "UNTIL"},
    ], ids=lambda e: "-".join(e.values()))
    @pytest.mark.parametrize("back", [_type("bread"), CLICK], ids=["text", "click"])
    def test_a_step_under_a_condition_or_in_a_loop_is_not_sent(self, back, extra, caplog):
        first, other = (FILL, CLICK) if back is not CLICK else (CLICK, FILL)
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert not any(_thens(first, other, {**back, **extra}, _step("Keyboard Key", value="Enter")))
        assert self.NOT_SENT in caplog.text

    @pytest.mark.parametrize("first, back", [
        (_step("Upload File By Selector", description="x", value="a.csv"), _step("Click", description="x")),
        (_step("Upload File By Selector", description="x", value="a.csv"), _type("bread", "x")),
        (_step("Select Options By", description="x", value="Red"), _step("Click", description="x")),
        (_step("Select Options By", description="x", value="Red"), _type("bread", "x")),
        (_step("Select Options By", description="x", value="Red"), _step("Select Options By", description="x", value="Blue")),
        (_step("Check Checkbox", description="x"), _step("Click", description="x")),
        (_step("Check Checkbox", description="x"), _step("Uncheck Checkbox", description="x")),
        (_step("Click", description="x"), _step("Check Checkbox", description="x")),
        (_step("Click", description="table rows"), _step("Click", description="table rows")),
    ])
    def test_a_file_a_dropdown_a_box_and_a_group_are_not_sent(self, first, back, caplog):
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert not any(_thens(first, READ, back))
        assert self.NOT_SENT in caplog.text

    def test_a_second_text_for_a_dropdown_is_not_sent_right_after_the_first_either(self):
        assert _thens(_step("Select Options By", description="x", value="Red"), _type("bread", "x")) == [None]

    def test_a_second_text_is_sent_when_the_description_reads_as_several(self):
        """A typing keyword takes exactly one field, whatever its description looks like (a stored d19 plan)."""
        field = "What needs to be done? input box in the main todo container"
        assert build_elements([OPEN, _type("Buy milk", field)])[0][0]["group"] is True
        assert _thens(_type("Buy milk", field), _type("Walk the dog", field)) == [['type "Walk the dog" into it']]

    @pytest.mark.parametrize("held", ["{{SHOP_PW}}", "${password}"])
    @pytest.mark.parametrize("between", [[], [CLICK]], ids=["same", "another-between"])
    def test_a_text_that_replaces_a_secret_is_not_sent(self, held, between, caplog):
        """The browser AI's typing tool logs what a field still holds when it cannot empty it."""
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert not any(_thens(_type(held), *between, _type("wrong"), _key("Enter", "search box")))
        assert self.NOT_SENT in caplog.text

    @pytest.mark.parametrize("steps", [
        [FILL, _step("Reload"), _type("bread"), _key("Enter", "search box")],
        [FILL, CLICK, _step("Reload"), _type("bread")],
        # a page of its own: no element stands there yet
        [FILL, _step("Go To", value="https://example.com/b"), _type("bread")],
        # an element seen before was read in between: as before, the chain ends there
        [READ, FILL, CLICK, READ, _type("bread")],
        # the key names another element than the one the last step was about
        [FILL, CLICK, _type("bread"), _key("Enter", "add button")],
    ])
    def test_a_lost_chain_stays_lost(self, steps, caplog):
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            thens = _thens(*steps)
        assert not any("press" in word for then in thens for word in then or [])
        assert self.NOT_SENT in caplog.text

    @pytest.mark.parametrize("stronger", [_type("x", "date field"), _step("Select Options By", description="date field", value="May"),
                                          _step("Upload File By Selector", description="date field", value="a.csv")])
    def test_an_element_that_gets_a_stronger_action_later_is_not_named(self, stronger, caplog):
        """browser-service performs that action at the element's first turn: before the click the words would ask for (and a
        click on a file field opens a window nobody can close). Not sent, as before."""
        date = _step("Click", description="date field")
        with caplog.at_level(logging.INFO, logger=element_identification.logger.name):
            assert not any(_thens(date, CLICK, date, stronger))
            # nor does such an element carry the words: they would be dropped with its first action, after a text was promised
            assert not any(_thens(CLICK, date, CLICK, READ, stronger))
            assert _shown(CLICK, date, CLICK, _verify("2 items"), stronger)[2] == (AREA, "get_text", None)
        assert self.NOT_SENT in caplog.text

    def test_the_log_never_holds_the_text(self, caplog):
        sent = []
        with caplog.at_level(logging.DEBUG):
            identify_elements(
                [OPEN, FILL, CLICK, _type("hunter2"), _step("Reload"), _type("hunter2")], "q", on_progress=lambda *said: sent.append(said),
                run_tool=lambda *_: {"status": "success", "locator_mapping": {}})
        assert "hunter2" not in caplog.text and "hunter2" not in str(sent)

    def test_a_check_after_a_return_is_told_what_it_shows(self):
        """The counter after two entries: browser-service looks for it on a page where both were made."""
        steps = [CLICK, _verify("1 item"), CLICK, _verify("2 items")]
        elements, ids = build_elements([OPEN, *steps])
        assert [(e["id"], e.get("then"), e.get("shows")) for e in elements] == [
            ("elem_1", None, None), ("elem_2", ["click elem_1 again"], "1 item"), ("elem_3", None, "2 items")]
        assert ids == {1: "elem_1", 2: "elem_2", 3: "elem_1", 4: "elem_3"}

    def test_a_text_that_shows_only_after_the_return_is_not_promised(self):
        elements, _ = build_elements([OPEN, CLICK, _step("Get Text", description=AREA), CLICK, _verify("2 items")])
        assert [(e.get("then"), e.get("shows")) for e in elements] == [(None, None), (["click elem_1 again"], None)]

    def test_a_click_after_two_checks_of_one_description_names_the_second(self):
        steps = [_verify("On", "switch"), _verify("Off", "switch"), _step("Click", description="switch"), CLICK, _step("Click", description="switch")]
        elements, ids = build_elements([OPEN, *steps])
        assert [(e["action"], e.get("then")) for e in elements] == [("get_text", None), ("click", None), ("click", ["click elem_2 again"])]
        assert ids == {1: "elem_1", 2: "elem_2", 3: "elem_2", 4: "elem_3", 5: "elem_2"}

    def test_a_return_on_a_later_page_goes_to_the_element_found_there(self):
        """After a navigation the first new element carries it; the return itself keeps the words."""
        elements, _ = build_elements([OPEN, CLICK, _step("Go To", value="https://example.com/b"), READ, CLICK])
        assert [(e.get("navigate_before"), e.get("then")) for e in elements] == [
            (None, None), ("https://example.com/b", ["click elem_1 again"])]

    def test_after_a_told_loop_the_next_click_is_told_too(self):
        arrow, month = TestFollowingSteps.ARROW, TestFollowingSteps.MONTH
        until = 'click it again until month label shows "September 2026"'
        assert _thens(arrow, month, _step("Click", description="next arrow")) == [[until], ["click elem_1 again"]]
        # the loop's own button is the one the last step was about, but not the one the words stand on
        assert _thens(_step("Click", description="next arrow"), CLICK, arrow, month) == [None, None, None]

    def test_a_hovered_and_read_element_is_never_named(self):
        tip = "help icon"
        assert _thens(_step("Hover", description=tip), _step("Get Text", description=tip), CLICK, _step("Hover", description=tip)) == [None] * 3

    def test_every_step_keeps_its_element_when_the_first_was_not_found(self):
        steps = [OPEN, FILL, CLICK, _type("bread"), CLOSE]
        result = identify_elements(steps, "q", run_tool=lambda *_: {
            "status": "success", "locator_mapping": {"elem_1": {"found": False}, "elem_2": _mapping_entry()}})
        assert [s.get("found") for s in result["steps"]] == [None, False, True, False, None]


# ─── the text a check expects (`shows`), and two checks of one description ───

AREA = "upload result area"


def _verify(text, description=AREA, said=None, **extra):
    return {**_step("Get Text", description=description, value=text, **extra),
            "step_description": said or f"Verify the page shows '{text}'"}


def _shown(*steps):
    """(description, action, shows) of every element, in order."""
    return [(e["description"], e["action"], e.get("shows")) for e in build_elements([OPEN, *steps])[0]]


class TestExpectedText:

    @pytest.mark.parametrize("steps", [
        [_verify("Apache-2.0")],
        [_verify("Apache-2.0"), _verify("  Apache-2.0 ")],
        [_step("Wait For Elements State", description=AREA, value="visible"), _verify("Apache-2.0")],
        [_verify("Apache-2.0"), _step("Wait For Elements State", description=AREA, value="visible")],
        [_step("Get Text", description=AREA), _verify("Apache-2.0")],
    ])
    def test_the_text_a_check_expects_is_sent(self, steps):
        assert _shown(*steps) == [(AREA, "get_text", "Apache-2.0")]

    @pytest.mark.parametrize("step", [
        # the text must NOT be there
        _verify("Error", said="Verify the page does not show 'Error'"), _verify("Error", said="Check that Error is gone"),
        _verify("Error", said="Verify the result area shows no Error"), _verify("Error", said="Verify it doesn't say Error"),
        # a stored secret, a variable
        _verify("{{USER}}"), _verify("Welcome {{USER}}"), _verify("${name}"),
        # a state, a count, an attribute, a class
        _verify("visible"), _step("Wait For Elements State", description=AREA, value="visible"),
        _step("Get Element Count", description=AREA, value="3"), _step("Get Attribute", description=AREA, value="title"),
        _step("Get Classes", description=AREA, value="invalid"),
        # the name of what is read, not a text the page must show
        _verify("product_price"), _verify("Product Name", said="Get the product name"),
        # a check that depends on something
        _verify("Sold out", condition_type="IF"), _verify("5", condition_expression="'5' not in $text"),
        _verify(None, said="Verify the result area"), _verify("", said="Verify the result area"),
    ])
    def test_no_text_is_sent_for_any_other_step(self, step):
        assert [shows for _, _, shows in _shown(step)] == [None]

    @pytest.mark.parametrize("text, said", [
        # the text is gone, or was never there
        ("Backpack", "Verify Backpack is removed from the cart"), ("Backpack", "Verify that Backpack was deleted"),
        ("Backpack", "Verify Backpack is missing"), ("Backpack", "Verify the cart excludes Backpack"),
        ("Backpack", "Verify the page no longer shows Backpack"), ("Backpack", "Verify the page should not show Backpack"),
        ("Backpack", "Verify neither list contains Backpack"), ("Backpack", "Verify Backpack is no longer displayed"),
        ("Backpack", "Verify the page shows Backpack is removed"), ("Backpack", "Verify the page fails to show Backpack"),
        ("Backpack", "Verify the page shows everything except Backpack"),
        # another text, or only a bound
        ("$10.00", "Verify the price is different from $10.00"), ("Pending", "Verify the status has changed from Pending"),
        ("100", "Verify the total is greater than 100"), ("100", "Verify that the total is at least 100"),
        ("5", "Check that the count is less than 5"), ("100", "Verify the total is 100 or more"),
        ("5", "Verify the count is 5 at most"), ("5", "Verify the count is 5 as a minimum"), ("5", "Verify the count isn’t 5"),
        ("5", "Verify the count is less than or equal to 5"), ("Order #", "Verify the text starts with Order #"),
        ("== Danke", "Verify the text"), ("== Danke", "Verify the text is Danke"), ("contains Danke", "Verify the text contains Danke"),
        (r"Order \d+", r"Verify the text matches Order \d+"),
        ("clicked", "Check that the button says it was not clicked"), ("clicked", "Check that the button says it was never clicked"),
        ("saved", "Check that the row says it was saved or skipped"),
        # part of a longer text
        ("5", "Verify the count is 15"), ("5", "Verify the count is 50"), ("5", "Verify the price is 5.50"),
        ("5", "Verify the discount is 5%"), ("5", "Verify the count is -5"),
        # the text names WHICH element: what is asked of it stands elsewhere
        ("Sale", "Verify the banner that says Sale is removed"), ("Sale", "Verify the removal of the banner that says Sale"),
        ("Sale", "Verify the removal of the banner whose title is Sale"), ("Sale", "Verify the removal of the banner with the text Sale"),
        ("Sale", "Verify the banner with the text Sale is removed"),
        # only for a while
        ("Sale", "Verify the page shows Sale until the login"), ("Sale", "Verify the page shows Sale in the banner and hides it later"),
        ("Sale", "Verify the page shows Sale in the banner. It goes away later"),
        # the sentence does not hold the text, asks for no check, or is no English
        ("Danke", "Verify the heading shows the expected text"), ("Danke", "Verify the Danke heading text"),
        ("the price", "Get the text of the row that contains the price"), ("Danke", "Prüfe, dass Danke angezeigt wird"),
    ])
    def test_a_sentence_that_does_not_say_the_page_shows_the_text_sends_none(self, text, said):
        assert _shown(_verify(text, said=said)) == [(AREA, "get_text", None)]
        # and two checks stay one element
        assert _shown(_verify("Total"), _verify(text, said=said)) == [(AREA, "get_text", "Total")]
        assert _shown(_verify(text, said=said), _verify("Total")) == [(AREA, "get_text", "Total")]

    @pytest.mark.parametrize("text, said", [
        ("Danke", "Verify the notification shows Danke"), ("Danke", "Check that the notification displays 'Danke'"),
        ("Danke", "Ensure the notification says “Danke”."), ("Danke", 'verify the notification reads "Danke"'),
        ("Danke", "Confirm the notification contains Danke"), ("Danke", "Check if the list includes Danke"),
        ("Danke", "Verify the text is Danke"), ("Danke", "Verify the text equals Danke"), ("Danke", "Verify the text is equal to Danke"),
        ("Danke", "Verify the title should be Danke"), ("Danke", "Verify the page should show Danke"),
        ("Danke", "Verify the page shows the text Danke"), ("Danke", "Verify the page shows the message: Danke"),
        ("Danke", "Verify the page shows: Danke"), ("Danke", "Verify the page shows a message with the text 'Danke'"),
        ("Danke", "Verify the page loads and shows Danke"), ("Danke", "Get the notification and verify it says Danke"),
        ("Danke", "Verify the page shows the Danke heading in the header area"), ("Danke", "Verify the Danke message is displayed"),
        ("Danke", "Verify that 'Danke' is shown on the page"), ("Danke", "Verify the toast with the text Danke is visible"),
        ("Not found", "Verify that Not found is shown"), ("Blue", "Verify Blue is currently selected in the dropdown"),
        ("Blue", "Verify Blue is displayed as the selected option"),
        # what an element says of itself
        ("clicked", "Check that the button says it was clicked"), ("saved", "Verify the row says that it has been 'saved'"),
        # the text also stands earlier in the sentence
        ("Products", "Verify the Products heading displays the text 'Products'"),
        ("Products", "Verify the products page shows the Products heading"),
        # signs and other languages in the text itself
        ('Say "Hi"', """Verify the page shows 'Say "Hi"'"""), ("Don't panic", "Verify the page shows Don't panic"),
        ("Total (net): $5.00 [a+b]*", "Verify the page shows Total (net): $5.00 [a+b]*"), (r"C:\new", r"Verify the path is C:\new"),
        ("Prüfung bestanden – 100 %", "Verify the page shows 'Prüfung bestanden – 100 %'"),
        ("注文が完了しました", "Verify the page shows 注文が完了しました"),
        ("File Uploaded!", "Verify the page shows the File Uploaded! message"), ("2  items", "Verify the cart shows 2 items"),
    ])
    def test_a_sentence_that_says_the_page_shows_the_text_sends_it(self, text, said):
        assert _shown(_verify(text, said=said)) == [(AREA, "get_text", " ".join(text.split()))]
        assert len(_shown(_verify("Total"), _verify(text, said=said))) == 2

    def test_a_no_inside_the_text_itself_is_no_must_not(self):
        assert _shown(_verify("No results found")) == [(AREA, "get_text", "No results found")]

    def test_a_group_gets_no_text(self):
        """Every row is meant; a text would send the browser AI to the one that shows it."""
        assert _shown(_verify("Cierra", description="table rows")) == [("table rows", "get_text", None)]

    def test_an_element_that_is_clicked_or_filled_gets_no_text(self):
        click, fill = _step("Click", description=AREA), _step("Fill Text", description=AREA, value="x")
        for pair in ([_verify("On"), click], [fill, _verify("On")], [_verify("On"), fill]):
            acted = click if click in pair else fill
            assert _shown(*pair) == [(AREA, action_for_keyword(acted["keyword"]), None)]
        # after the click it is looked for anew, and that look only reads
        assert _shown(click, _verify("On")) == [(AREA, "click", None), (AREA, "get_text", "On")]

    def test_the_end_of_a_loop_shows_its_text_only_when_the_loop_is_told(self):
        arrow = _loop("REPEAT", CLICK)
        five = _loop("UNTIL", _step("Get Text", description="screen", value="5", step_description="Get text of the screen until it shows 5"))
        assert _shown(arrow, five)[-1] == ("screen", "get_text", "5")
        assert _shown(_loop("REPEAT", FILL), arrow, five)[-1] == ("screen", "get_text", None)  # one round: it shows another number

    @pytest.mark.parametrize("lost", [
        [FILL, _step("Fill Text", description="search box", value="{{BREAD}}")], [_step("Reload")], [_step("Click")],
        [_key("Enter", "Order button")],
    ])
    def test_after_a_step_nobody_does_no_text_is_promised(self, lost):
        assert _shown(*lost, _verify("2 items"))[-1] == (AREA, "get_text", None)


    def test_a_text_that_shows_only_after_a_told_step_is_not_promised(self):
        """The element is found at its own turn, before the browser goes back."""
        elements, _ = build_elements([OPEN, _step("Get Text", description="page title"), _step("Go Back"), _verify("Home", "page title")])
        assert [(e["then"], e.get("shows")) for e in elements] == [(["go back"], None)]


class TestTwoChecksOfOneDescription:

    def test_different_texts_are_two_elements_and_every_step_keeps_one(self):
        steps = [OPEN, _step("Wait For Elements State", description=AREA, value="visible"), _verify("File Uploaded!"),
                 _verify("Apache-2.0"), _verify("File Uploaded!"), _verify("16")]
        elements, step_element_ids = build_elements(steps)
        assert elements == [
            {"id": f"elem_{n}", "description": AREA, "action": "get_text", "group": False, "shows": text}
            for n, text in enumerate(["File Uploaded!", "Apache-2.0", "16"], 1)]
        assert step_element_ids == {1: "elem_1", 2: "elem_1", 3: "elem_2", 4: "elem_1", 5: "elem_3"}

    @pytest.mark.parametrize("second", [_verify("apache-2.0"), _verify("Apache-2.0", said="Get the file name"), _verify(None),
                                        _verify("Error", said="Verify there is no Error")])
    def test_the_same_text_or_none_stays_one_element(self, second):
        assert _shown(_verify("Apache-2.0"), second) == [(AREA, "get_text", "Apache-2.0")]

    @pytest.mark.parametrize("said", ["Verify the page no longer shows 'File Uploaded!'", "Verify 'FILE UPLOADED!' is gone",
                                      "Verify the area is not File Uploaded! any more"])
    @pytest.mark.parametrize("text", ["File Uploaded!", "file  uploaded!", "Apache-2.0"])
    def test_a_check_that_a_text_is_gone_reads_the_area_both_stood_in(self, said, text):
        """On the element of the other text it is always true, and its own may be gone with the text. The one area is found
        by its description: with `shows` it would be the element of the first text."""
        steps = [OPEN, _verify("File Uploaded!"), _verify("Apache-2.0"), CLICK, _verify(text, said=said)]
        elements, ids = build_elements(steps)
        assert [e.get("shows") for e in elements] == [None, None]
        assert ids == {1: "elem_1", 2: "elem_1", 3: "elem_2", 4: "elem_1"}

    def test_one_text_and_a_check_that_it_is_gone_are_told_as_before(self):
        elements, ids = build_elements([OPEN, _verify("Saved"), CLICK, _verify("Saved", said="Verify it no longer shows Saved")])
        assert elements[0]["shows"] == "Saved" and ids == {1: "elem_1", 2: "elem_2", 3: "elem_1"}

    @pytest.mark.parametrize("last", [
        _verify("Error", said="Verify the page does not show Error"), _verify("5", said="Verify the page shows at least 5"),
        _verify(None, said="Get the text of the area"), _verify("${old}", said="Verify the page no longer shows the old text"),
    ])
    def test_a_check_of_no_known_text_keeps_one_element_for_all(self, last):
        both = [_verify("File Uploaded!"), _verify("Apache-2.0")]
        for steps in ([*both, CLICK, last], [last, *both, CLICK]):
            elements, ids = build_elements([OPEN, *steps])
            assert len(elements) == 2 and len(set(ids.values())) == 2
            assert not any("shows" in element for element in elements)
        # another description of the same plan is not touched
        elements, _ = build_elements([OPEN, *both, {**last, "element_description": "cart label"}])
        assert [e["description"] for e in elements] == [AREA, AREA, "cart label"]

    @pytest.mark.parametrize("step, element", [
        (_step("Wait For Elements State", description=AREA, value="hidden", step_description="Verify 'File Uploaded!' is gone"), "elem_1"),
        (_step("Wait For Elements State", description=AREA, value="detached", step_description="Verify Apache-2.0 is gone"), "elem_2"),
        (_step("Wait Until Element Is Not Visible", description=AREA, step_description="Wait until File Uploaded! is gone"), "elem_1"),
        # no text named, or both: the last one, as before; so for a check that it is there
        (_step("Wait For Elements State", description=AREA, value="hidden", step_description="Verify the message is gone"), "elem_2"),
        (_step("Wait For Elements State", description=AREA, value="hidden",
               step_description="Verify File Uploaded! and Apache-2.0 are gone"), "elem_2"),
        (_step("Wait For Elements State", description=AREA, value="hidden", step_description="Verify Apache-2.0.1 is gone"), "elem_2"),
        (_step("Wait For Elements State", description=AREA, value="visible", step_description="Verify File Uploaded! is there"), "elem_2"),
    ])
    def test_a_wait_until_a_text_is_gone_watches_the_element_of_that_text(self, step, element):
        elements, ids = build_elements([OPEN, _verify("File Uploaded!"), _verify("Apache-2.0"), CLICK, step])
        assert len(elements) == 3 and ids[4] == element

    def test_a_text_that_changes_with_a_click_is_found_after_the_click(self):
        toggle, on, off = _step("Click", description="mode switch"), _verify("On", "mode switch"), _verify("Off", "mode switch")
        steps = [OPEN, off, toggle, on, toggle, off]
        elements, step_element_ids = build_elements(steps)
        assert [(e["action"], e.get("shows")) for e in elements] == [("click", None), ("click", None)]
        assert step_element_ids == {1: "elem_1", 2: "elem_1", 3: "elem_2", 4: "elem_2", 5: "elem_1"}
        assert [(e["action"], e.get("shows")) for e in build_elements(steps[:4])[0]] == [("click", None), ("get_text", "On")]

    @pytest.mark.parametrize("steps, count", [
        # all rows are meant by both checks
        ([_verify("Cierra", "table rows"), _verify("39", "table rows")], 1),
        ([_verify("Cierra", "table row"), _verify("39", "table row"), _step("Get Elements", description="table row")], 1),
        # the second click on the button is not performed (it may not run): the page still shows 1 item
        ([CLICK, _verify("1 item"), {**CLICK, "condition_type": "IF"}, _verify("2 items")], 2),
        # a dropdown: the check after the pick reads by the pick's own locator
        ([_verify("Choose"), _step("Select Options By", description=AREA, value="Red"), _verify("Red")], 1),
        ([_step("Select Options By", description=AREA, value="Red"), _verify("Red"), _verify("#f00")], 1),
    ])
    def test_where_one_element_serves_both_checks_as_before(self, steps, count):
        assert len(build_elements([OPEN, *steps])[0]) == count

    def test_a_check_on_the_next_page_is_found_there(self):
        elements, _ = build_elements([OPEN, _verify("A", "page title"), _step("Go To", value="https://example.com/b"),
                                      _verify("B", "page title")])
        assert [(e["shows"], e.get("navigate_before")) for e in elements] == [("A", None), ("B", "https://example.com/b")]

    def test_every_step_gets_the_locator_of_its_own_element(self):
        plan = [OPEN, _verify("File Uploaded!"), _verify("Apache-2.0")]
        mapping = {"elem_1": _mapping_entry(locator="css=h3"), "elem_2": _mapping_entry(locator="css=#uploaded-files")}
        result = identify_elements(plan, "q", run_tool=lambda *_: {"status": "success", "locator_mapping": mapping})
        assert [s.get("locator") for s in result["steps"]] == [None, "css=h3", "css=#uploaded-files"]
        assert not any("shows" in step for step in result["steps"])
        assert result["summary"] == {"total_elements": 2, "found": 2, "not_found": 0}
        mapping["elem_2"] = {"found": False}
        result = identify_elements(plan, "q", run_tool=lambda *_: {"status": "success", "locator_mapping": mapping})
        assert [s.get("found") for s in result["steps"]] == [None, True, False]
        assert result["not_found"] == [{"cause": "not_found", "description": AREA}]

    def test_a_change_wait_pairs_each_read_with_its_own_mark(self):
        plan = [OPEN, _verify("0 items", "cart label"), CLICK, _verify("1 item", "cart label")]
        _, ids = build_elements(plan)
        mapping = {"elem_1": _entry("id=empty"), "elem_2": _entry("id=add"), "elem_3": _entry("id=cart", changed_by_action="elem_2")}
        assert ids == {1: "elem_1", 2: "elem_2", 3: "elem_3"}
        assert change_waits_from(plan, ids, mapping) == [{"read_locator": "id=cart", "action_locator": "id=add"}]


class TestTwoTextsInOneSentence:
    """A check whose sentence names the text of another check of the same element beside its own (NLRF 2.0, 1b)."""

    BOTH = _verify("File Uploaded!", said="Verify the page shows File Uploaded! with the file name Apache-2.0")
    NAME = _verify("Apache-2.0", said="Verify the result shows the file name Apache-2.0")
    TWO = [(AREA, "get_text", "File Uploaded!"), (AREA, "get_text", "Apache-2.0")]

    def test_each_check_gets_an_element_with_its_own_text(self):
        elements, ids = build_elements([OPEN, CLICK, self.BOTH, self.NAME])
        assert [e.get("shows") for e in elements] == [None, "File Uploaded!", "Apache-2.0"]
        assert ids == {1: "elem_1", 2: "elem_2", 3: "elem_3"}

    @pytest.mark.parametrize("said", [
        "Verify the page shows 'File Uploaded!' and 'Apache-2.0'", "Verify the page shows both File Uploaded! and Apache-2.0.",
        "Verify the page displays the message “File Uploaded!”, and the file name “Apache-2.0” in the result area",
        "Check that the area contains the text FILE UPLOADED! for the file apache-2.0",
        "Verify the message File Uploaded! with the file name Apache-2.0 is displayed", "Verify File Uploaded! and Apache-2.0 are shown",
    ])
    def test_one_sentence_for_both_checks(self, said):
        both = [_verify("File Uploaded!", said=said), _verify("Apache-2.0", said=said)]
        assert _shown(*both) == self.TWO and _shown(*both[::-1]) == self.TWO[::-1]
        # beside a sentence that names only its own text, in both orders
        assert _shown(both[0], self.NAME) == self.TWO and _shown(self.NAME, both[0]) == self.TWO[::-1]

    def test_three_texts_and_the_same_text_again(self):
        said = "Verify the page shows Saved 2, Saved and 16 MB"
        steps = [_verify(text, said=said) for text in ("Saved", "Saved 2", "16 MB", "saved")]
        elements, ids = build_elements([OPEN, *steps])
        assert [e.get("shows") for e in elements] == ["Saved", "Saved 2", "16 MB"]
        assert ids == {1: "elem_1", 2: "elem_2", 3: "elem_3", 4: "elem_1"}

    @pytest.mark.parametrize("one, two", [
        ('Say "Hi"', "Don't panic"), ("Total (net): $5.00 [a+b]*", r"C:\new|x"), ("Not found", "No items"), ("50", "5"),
        ("注文が完了しました", "Prüfung bestanden – 100 %"),
    ])
    def test_signs_and_turning_words_in_the_texts_themselves(self, one, two):
        said = f"Verify the page shows '{one}' and '{two}'"
        assert [shows for *_, shows in _shown(_verify(one, said=said), _verify(two, said=said))] == [one, two]

    @pytest.mark.parametrize("said", [
        # the other text must not be there, or this one must not
        "Verify the page no longer shows File Uploaded! with the file name Apache-2.0",
        "Verify the page does not show File Uploaded! and Apache-2.0", "Verify File Uploaded! with Apache-2.0 is not shown",
        "Verify File Uploaded! and Apache-2.0 are removed", "Verify the page shows File Uploaded! and Apache-2.0 is gone",
        "Verify the page shows File Uploaded! but no Apache-2.0", "Verify the page shows File Uploaded! instead of Apache-2.0",
        "Verify the page shows File Uploaded! and hides Apache-2.0", "Verify the page shows File Uploaded! without Apache-2.0",
        # another comparison, or part of a longer text
        "Verify the page shows more than File Uploaded! and Apache-2.0", "Verify the page starts with File Uploaded! and Apache-2.0",
        "Verify the page matches File Uploaded! with Apache-2.0", "Verify the page shows File Uploaded! and Apache-2.0.1",
        # a text no check of this element names, and a sentence that is no English or asks for no check
        "Verify the page shows File Uploaded! with the file name MIT", "Get the File Uploaded! text with Apache-2.0",
        "Prüfe, dass die Seite File Uploaded! und Apache-2.0 anzeigt",
    ])
    def test_any_other_sentence_stays_with_one_element(self, said):
        loose = _verify("File Uploaded!", said=said)
        assert _shown(loose, self.NAME) == [(AREA, "get_text", "Apache-2.0")]
        assert _shown(self.NAME, loose) == [(AREA, "get_text", "Apache-2.0")]

    def test_a_negative_check_after_it_changes_nothing(self):
        gone = _verify("Apache-2.0", said="Verify the page no longer contains Apache-2.0")
        assert _shown(self.BOTH, gone) == [(AREA, "get_text", None)]

    @pytest.mark.parametrize("last", [
        _verify("File Uploaded!", said="Verify the page no longer shows File Uploaded!"),
        _verify("5", said="Verify the page shows at least 5"), _verify("", said="Get the result message"),
    ])
    def test_an_unclear_check_of_the_same_element_keeps_one(self, last):
        """With two elements it would get the one of Apache-2.0, where "no longer shows File Uploaded!" is always true."""
        said = "Verify the page shows File Uploaded! and Apache-2.0"
        both = [_verify("File Uploaded!", said=said), _verify("Apache-2.0", said=said)]
        assert len(_shown(*both)) == 2
        elements, ids = build_elements([OPEN, *both, CLICK, last])
        assert ids[1] == ids[2] == ids[4] != ids[3] and len(elements) == 2

    @pytest.mark.parametrize("texts", [("message", "name"), ("message", "name", "file"), ("1", "1 and 1")])
    def test_a_sentence_of_filler_words_takes_no_time(self, texts):
        """20 repeats took 10 seconds, with the whole server waiting."""
        for joined in (" with ", " and ", ", "):
            said = "Verify the page shows " + joined.join([texts[0]] * 40) + " zzz"
            start = time.perf_counter()
            assert _shown(*(_verify(text, said=said) for text in texts))
            assert time.perf_counter() - start < 2

    def test_one_text_is_read_as_before(self):
        """The sentence names a second text, but no other check asks for it here."""
        assert _shown(self.BOTH) == _shown(self.BOTH, self.BOTH) == [(AREA, "get_text", None)]
        assert _shown(self.BOTH, {**self.NAME, "element_description": "file name"}) == [
            (AREA, "get_text", None), ("file name", "get_text", "Apache-2.0")]

    @pytest.mark.parametrize("steps, count", [
        ([{**BOTH, "element_description": "table rows"}, {**NAME, "element_description": "table rows"}], 1),  # a group
        ([BOTH, NAME, _step("Get Element Count", description=AREA, value="2")], 1),  # counted: a group too
        ([_step("Select Options By", description=AREA, value="Red"), BOTH, NAME], 1),  # a dropdown
        ([_step("Reload"), BOTH, NAME], 1),  # a step nobody did
        ([{**BOTH, "loop_type": "REPEAT"}, NAME], 1), ([{**BOTH, "condition_type": "IF"}, NAME], 1),
        ([{**BOTH, "condition_expression": "$n > 1"}, NAME], 1),
        ([{**BOTH, "value": "{{USER}}"}, NAME], 1), ([{**BOTH, "value": "${name}"}, NAME], 1),
    ])
    def test_where_one_element_serves_both_checks(self, steps, count):
        assert len(build_elements([OPEN, *steps])[0]) == count

    def test_a_click_or_a_page_between_them(self):
        elements, _ = build_elements([OPEN, self.BOTH, CLICK, self.NAME])
        assert [e.get("shows") for e in elements] == ["File Uploaded!", None, "Apache-2.0"]
        elements, _ = build_elements([OPEN, self.BOTH, _step("Go To", value="https://example.com/b"), self.NAME])
        assert [(e["shows"], e.get("navigate_before")) for e in elements] == [
            ("File Uploaded!", None), ("Apache-2.0", "https://example.com/b")]

    def test_a_count_of_another_element_keeps_its_number(self):
        rows = _step("Get Element Count", description="table rows", value="3")
        elements, _ = build_elements([OPEN, self.BOTH, rows, self.NAME])
        assert [(e.get("shows"), e.get("expects_count")) for e in elements] == [
            ("File Uploaded!", None), (None, 3), ("Apache-2.0", None)]


# ─── merge: stapling the full contract (port checklist #8) ───────────────────

class TestMergeLocators:

    def test_full_contract_stapled_onto_step(self):
        steps = [OPEN, _step("Input Text", description="email field", value="a@b.c"), CLOSE]
        entry = _mapping_entry(
            locator="id=email",
            element_type="input",
            dropdown_framework="",
            select_id=None,
            datepicker_framework="",
            element_info={
                "tagName": "input",
                "className": "form-control invalid",
                "ariaInvalid": "true",
                "parentClassName": "form-group has-error",
            },
            stability="stable",
            all_locators=[{"locator": "id=email", "type": "id"}],
        )
        merged = merge_locators(steps, {1: "elem_1"}, {"elem_1": entry})

        step = merged[1]
        assert step["locator"] == "id=email"
        assert step["found"] is True
        assert step["element_type"] == "input"
        assert step["dropdown_framework"] == ""
        assert step["datepicker_framework"] == ""
        assert step["element_classes"] == "form-control invalid"
        assert step["aria_invalid"] == "true"
        assert step["parent_classes"] == "form-group has-error"
        assert step["stability"] == "stable"
        assert step["all_locators"] == [{"locator": "id=email", "type": "id"}]

    def test_element_type_falls_back_to_tag_name(self):
        """element_type null → element_info.tagName (the old prompt's rule,
        now code)."""
        steps = [OPEN, _step("Click", description="save button")]
        entry = _mapping_entry(element_type=None, element_info={"tagName": "button"})
        merged = merge_locators(steps, {1: "elem_1"}, {"elem_1": entry})
        assert merged[1]["element_type"] == "button"

    def test_explicit_element_type_wins_over_tag_name(self):
        steps = [OPEN, _step("Click", description="date field")]
        entry = _mapping_entry(element_type="date-picker", element_info={"tagName": "input"})
        merged = merge_locators(steps, {1: "elem_1"}, {"elem_1": entry})
        assert merged[1]["element_type"] == "date-picker"

    def test_tom_select_fields_stapled(self):
        steps = [OPEN, _step("Select Options By", description="rate group dropdown", value="label    default")]
        entry = _mapping_entry(
            locator="css=#pricelist_id-ts-control",
            dropdown_framework="tom-select",
            select_id="pricelist_id",
        )
        merged = merge_locators(steps, {1: "elem_1"}, {"elem_1": entry})
        assert merged[1]["dropdown_framework"] == "tom-select"
        assert merged[1]["select_id"] == "pricelist_id"

    def test_datepicker_framework_stapled(self):
        steps = [OPEN, _step("Fill Text", description="from date field", value="2026-07-01")]
        entry = _mapping_entry(element_type="date-picker", datepicker_framework="flatpickr")
        merged = merge_locators(steps, {1: "elem_1"}, {"elem_1": entry})
        assert merged[1]["datepicker_framework"] == "flatpickr"

    def test_volatile_stability_stapled(self):
        steps = [OPEN, _step("Click", description="submit button")]
        entry = _mapping_entry(locator="xpath=//div[4]/input", stability="volatile")
        merged = merge_locators(steps, {1: "elem_1"}, {"elem_1": entry})
        assert merged[1]["stability"] == "volatile"

    def test_shared_element_staples_same_contract_on_both_steps(self):
        steps = [
            OPEN,
            _step("Input Text", description="search box", value="shoes"),
            _step("Press Keys", description="search box", value="Enter"),
        ]
        entry = _mapping_entry(locator="name=q", element_info={"tagName": "input"})
        merged = merge_locators(steps, {1: "elem_1", 2: "elem_1"}, {"elem_1": entry})
        assert merged[1]["locator"] == "name=q"
        assert merged[2]["locator"] == "name=q"
        # Original per-step fields survive.
        assert merged[1]["value"] == "shoes"
        assert merged[2]["value"] == "Enter"

    def test_not_found_step_gets_no_locator(self):
        """found:false → NO locator key, found False — the Assembler's
        placeholder path (Task 12 contract)."""
        steps = [OPEN, _step("Get Text", description="phantom element")]
        merged = merge_locators(
            steps, {1: "elem_1"},
            {"elem_1": {"found": False, "error": "Element not found"}},
        )
        assert merged[1]["found"] is False
        assert "locator" not in merged[1]
        assert "stability" not in merged[1]

    def test_missing_mapping_entry_gets_no_locator(self):
        """Tool returned no entry for the element at all (error path) —
        same placeholder contract."""
        steps = [OPEN, _step("Get Text", description="phantom element")]
        merged = merge_locators(steps, {1: "elem_1"}, {})
        assert merged[1]["found"] is False
        assert "locator" not in merged[1]

    def test_interaction_step_without_description_marked_not_found(self):
        """Planner defect surfaces as found:false — never smoothed over."""
        steps = [OPEN, _step("Click")]
        merged = merge_locators(steps, {}, {})
        assert merged[1]["found"] is False
        assert "locator" not in merged[1]

    def test_non_locator_steps_pass_through_without_found_key(self):
        merged = merge_locators([OPEN, CLOSE], {}, {})
        assert merged[0]["keyword"] == "Open Browser"
        assert merged[0]["value"] == "https://example.com"
        assert "found" not in merged[0]
        assert "locator" not in merged[0]

    def test_condition_and_loop_keys_survive(self):
        steps = [
            OPEN,
            _step("Input Text", description="discount field", value="SAVE10",
                  condition_type="IF", condition_value="${total} > 100"),
            _step("Should Be True", condition_expression="${price} < 9999"),
        ]
        merged = merge_locators(steps, {1: "elem_1"}, {"elem_1": _mapping_entry()})
        assert merged[1]["condition_type"] == "IF"
        assert merged[1]["condition_value"] == "${total} > 100"
        assert merged[2]["condition_expression"] == "${price} < 9999"


# ─── identify_elements: the one-call orchestration (port checklist #6, #7) ───

class TestIdentifyElements:

    def _tool_recorder(self, response):
        calls = []

        def run_tool(elements, url, user_query):
            calls.append({"elements": elements, "url": url, "user_query": user_query})
            return response

        return run_tool, calls

    def _success_response(self, mapping, total=None):
        return {
            "status": "success",
            "success": True,
            "locator_mapping": mapping,
            "summary": {"total_elements": total if total is not None else len(mapping)},
        }

    def test_tool_called_once_with_all_elements_url_and_verbatim_query(self):
        steps = [
            OPEN,
            _step("Input Text", description="search box", value="shoes"),
            _step("Get Text", description="first product name"),
        ]
        run_tool, calls = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="name=q"),
            "elem_2": _mapping_entry(locator="css=.product"),
        }))
        result = identify_elements(steps, "search for shoes on flipkart.com and get the first product name", run_tool=run_tool)

        assert len(calls) == 1
        assert calls[0]["url"] == "https://example.com"
        assert calls[0]["user_query"] == "search for shoes on flipkart.com and get the first product name"
        assert [e["id"] for e in calls[0]["elements"]] == ["elem_1", "elem_2"]
        assert result["steps"][1]["locator"] == "name=q"
        assert result["steps"][2]["locator"] == "css=.product"

    def test_query_url_reaches_the_browser_call_when_the_plan_has_none(self):
        """The wiring, not the function. extract_plan_url's query pass is unit
        tested and was replayed over 1,260 captured plans, but both exercise it
        directly — neither proves identify_elements forwards user_query to it,
        nor that the browser call then happens at all.

        The 2026-08-02 bench could not close this: every one of its 30 plans
        carried its own navigation step, so the pass never executed. Without
        the forward, this plan reaches the documented dead end instead — no
        URL, no browser call, every element a found:false placeholder."""
        steps = [
            _step("New Browser"),
            _step("Get Elements", description="all book titles"),
        ]
        run_tool, calls = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="ol > li"),
        }))
        result = identify_elements(
            steps, "Go to https://books.toscrape.com, get the titles of all books",
            run_tool=run_tool)

        assert len(calls) == 1, "the browser call must happen, not be skipped"
        assert calls[0]["url"] == "https://books.toscrape.com"
        assert result["steps"][1]["locator"] == "ol > li"
        assert result["steps"][1]["found"] is True

    def test_a_query_recovered_url_is_written_back_onto_the_plan(self):
        """The browser call is only half the run. The Assembler is built from
        these steps alone (assemble_code_task takes identified_steps_json and
        nothing else — no query, no URL argument), so a URL recovered from the
        query would locate elements and then generate a test that never
        navigates.

        Measured on the 34 captured runs this fallback exists to serve: after
        the rule-6 improvisation is gone, 0 of 34 still carry a navigation step
        with a URL and 0 carry any http string anywhere — yet 34 of 34 emitted a
        New Page with a URL today, because the Assembler read it out of the
        launch step's value. Blanking that value without writing the recovered
        URL back reproduces the captured vacuous artifact: New Browser →
        New Context → Close Browser, a browser opened and closed."""
        steps = [
            _step("New Browser"),
            _step("Get Elements", description="all book titles"),
        ]
        run_tool, _ = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="ol > li"),
        }))
        result = identify_elements(
            steps, "Go to https://books.toscrape.com, get the titles of all books",
            run_tool=run_tool)

        values = [s.get("value") for s in result["steps"]]
        assert "https://books.toscrape.com" in values, (
            "the Assembler sees only these steps — a URL that reaches the "
            f"browser call but not the plan generates a test that never "
            f"navigates; got {values!r}")

    def test_a_url_already_in_the_plan_is_never_rewritten(self):
        """Write-back is for the recovered case only. When the plan names the
        destination itself, the steps must come back untouched — the query is
        the backstop, never an override (but for its own address spoilt:
        TestTheRequestsAddressIsOpened)."""
        steps = [
            _step("New Page", value="https://explicit-nav.com"),
            _step("Get Elements", description="all book titles"),
        ]
        run_tool, calls = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="ol > li"),
        }))
        result = identify_elements(
            steps, "Go to https://books.toscrape.com, get all titles",
            run_tool=run_tool)

        assert calls[0]["url"] == "https://explicit-nav.com"
        assert [s.get("value") for s in result["steps"]][0] == "https://explicit-nav.com"
        assert "https://books.toscrape.com" not in str(result["steps"])

    def test_a_plan_without_any_url_and_a_query_without_one_still_skips(self):
        """The complement — the pass must not invent a destination. No URL
        anywhere means the browser call is skipped, exactly as before."""
        steps = [_step("New Browser"), _step("Click", description="login button")]
        run_tool, calls = self._tool_recorder(self._success_response({}))
        result = identify_elements(steps, "click the login button", run_tool=run_tool)

        assert calls == [], "no URL anywhere → no browser call"
        assert result["steps"][1]["found"] is False

    def test_tool_error_means_no_retry_and_placeholder_path(self):
        """CONTRACT: tool error → one call only, every locator step
        found:false. The old LLM's rogue second call is the failure mode
        this codifies away."""
        steps = [OPEN, _step("Click", description="login button")]
        run_tool, calls = self._tool_recorder({
            "status": "error", "success": False,
            "message": "Service is busy", "results": [],
        })
        result = identify_elements(steps, "login", run_tool=run_tool)

        assert len(calls) == 1
        assert result["steps"][1]["found"] is False
        assert "locator" not in result["steps"][1]

    def test_tool_exception_is_caught_no_retry(self):
        steps = [OPEN, _step("Click", description="login button")]
        calls = []

        def run_tool(elements, url, user_query):
            calls.append(1)
            raise RuntimeError("connection reset")

        result = identify_elements(steps, "login", run_tool=run_tool)
        assert len(calls) == 1
        assert result["steps"][1]["found"] is False

    def test_partial_failure_keeps_found_elements(self):
        steps = [
            OPEN,
            _step("Input Text", description="username field", value="bob"),
            _step("Get Text", description="phantom banner"),
        ]
        run_tool, _ = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="id=username"),
            "elem_2": {"found": False, "error": "Element not found"},
        }))
        result = identify_elements(steps, "q", run_tool=run_tool)
        assert result["steps"][1]["locator"] == "id=username"
        assert result["steps"][2]["found"] is False

    def test_no_url_skips_tool_and_marks_placeholders(self):
        steps = [_step("Click", description="login button")]
        run_tool, calls = self._tool_recorder(self._success_response({}))
        result = identify_elements(steps, "login", run_tool=run_tool)
        assert calls == []
        assert result["steps"][0]["found"] is False

    def test_no_locator_steps_skips_tool(self):
        run_tool, calls = self._tool_recorder(self._success_response({}))
        result = identify_elements([OPEN, CLOSE], "open the page", run_tool=run_tool)
        assert calls == []
        assert [s["keyword"] for s in result["steps"]] == ["Open Browser", "Close Browser"]

    def test_result_is_json_serializable_steps_dict(self):
        import json
        steps = [OPEN, _step("Input Text", description="search box", value="shoes")]
        run_tool, _ = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="name=q"),
        }))
        result = identify_elements(steps, "q", run_tool=run_tool)
        json.dumps(result["steps"])  # must not raise

    def test_accepts_pydantic_planned_steps(self):
        """crew.py hands over PlanOutput.steps (PlannedStep models), not dicts."""
        from src.backend.crew_ai.tasks import PlannedStep
        steps = [
            PlannedStep(step_description="open", keyword="Open Browser", value="https://example.com"),
            PlannedStep(step_description="type", keyword="Input Text",
                        element_description="search box", value="shoes"),
        ]
        run_tool, calls = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="name=q"),
        }))
        result = identify_elements(steps, "q", run_tool=run_tool)
        assert calls[0]["elements"][0]["description"] == "search box"
        assert result["steps"][1]["locator"] == "name=q"

    def test_progress_callback_receives_stage_events(self):
        steps = [OPEN, _step("Input Text", description="search box", value="shoes")]
        run_tool, _ = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="name=q"),
        }, total=1))
        events = []
        identify_elements(steps, "q", run_tool=run_tool,
                          on_progress=lambda progress, message: events.append((progress, message)))
        progresses = [p for p, _ in events]
        assert progresses == sorted(progresses), "progress must move forward"
        assert 22 in progresses   # stage start
        assert 30 in progresses   # navigating / tool call
        assert 55 in progresses   # tool finished (element count)
        assert 60 in progresses   # stage complete
        count_msg = [m for p, m in events if p == 55][0]
        assert "1" in count_msg

    def test_progress_callback_errors_never_break_identification(self):
        steps = [OPEN, _step("Input Text", description="search box", value="shoes")]
        run_tool, _ = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="name=q"),
        }))

        def broken(progress, message):
            raise ValueError("SSE queue gone")

        result = identify_elements(steps, "q", run_tool=run_tool, on_progress=broken)
        assert result["steps"][1]["locator"] == "name=q"

    def test_summary_reports_counts(self):
        steps = [
            OPEN,
            _step("Input Text", description="username field", value="bob"),
            _step("Get Text", description="phantom banner"),
        ]
        run_tool, _ = self._tool_recorder(self._success_response({
            "elem_1": _mapping_entry(locator="id=username"),
            "elem_2": {"found": False, "error": "Element not found"},
        }))
        result = identify_elements(steps, "q", run_tool=run_tool)
        assert result["summary"]["total_elements"] == 2
        assert result["summary"]["found"] == 1
        assert result["summary"]["not_found"] == 1


# ─── merge robustness: raw-fallback steps with LLM key drift ─────────────────

class TestMergeRobustnessAgainstKeyDrift:
    """crew._extract_plan_steps' raw-JSON fallback can hand over dicts exactly
    as the LLM emitted them. Hallucinated locator-contract keys must never
    crash the merge (TypeError: multiple values for keyword argument) or leak
    into the output over the service's values."""

    def test_hallucinated_contract_keys_do_not_crash_found_path(self):
        steps = [
            OPEN,
            _step("Input Text", description="search box", value="shoes",
                  locator="id=WRONG", found=True, element_type="hallucinated",
                  stability="volatile", unexpected_key="junk"),
        ]
        merged = merge_locators(steps, {1: "elem_1"},
                                {"elem_1": _mapping_entry(locator="name=q")})
        # The service's contract wins; the LLM's fabrications are dropped.
        assert merged[1]["locator"] == "name=q"
        assert merged[1]["stability"] == "stable"
        assert "unexpected_key" not in merged[1]

    def test_hallucinated_contract_keys_do_not_crash_placeholder_path(self):
        steps = [OPEN, _step("Get Text", description="phantom",
                             locator="id=WRONG", found=True)]
        merged = merge_locators(steps, {1: "elem_1"},
                                {"elem_1": {"found": False}})
        assert merged[1]["found"] is False
        assert "locator" not in merged[1]

    def test_hallucinated_keys_on_non_locator_step_are_dropped(self):
        steps = [_step("Open Browser", value="https://example.com",
                       locator="id=WRONG", extra="junk")]
        merged = merge_locators(steps, {}, {})
        assert "locator" not in merged[0]
        assert "extra" not in merged[0]

    def test_found_without_best_locator_is_placeholder(self):
        """found:true with an empty best_locator is unusable — the single
        _entry_found criterion sends it down the placeholder path."""
        steps = [OPEN, _step("Get Text", description="banner")]
        merged = merge_locators(steps, {1: "elem_1"},
                                {"elem_1": {"found": True, "best_locator": ""}})
        assert merged[1]["found"] is False
        assert "locator" not in merged[1]


# ─── ASTPP flags: stapled only when True (Task 16 boundary, completed) ───────

class TestAstppFlagStapling:

    def _merge_one(self, entry):
        steps = [OPEN, _step("Click", description="edit link in first row")]
        return merge_locators(steps, {1: "elem_1"}, {"elem_1": entry})[1]

    def test_flags_stapled_when_true(self):
        step = self._merge_one(_mapping_entry(
            visibility_filtered=True, row_anchored=True, row_anchor_ambiguous=True,
        ))
        assert step["visibility_filtered"] is True
        assert step["row_anchored"] is True
        assert step["row_anchor_ambiguous"] is True

    def test_flags_absent_when_false(self):
        step = self._merge_one(_mapping_entry())  # all three default False
        assert "visibility_filtered" not in step
        assert "row_anchored" not in step
        assert "row_anchor_ambiguous" not in step

    def test_flags_absent_when_service_omits_them(self):
        entry = _mapping_entry()
        for key in ("visibility_filtered", "row_anchored", "row_anchor_ambiguous"):
            entry.pop(key)
        step = self._merge_one(entry)
        assert "row_anchored" not in step


# ─── honest stage telemetry ──────────────────────────────────────────────────

class TestStageCompletionMessages:

    def _events_for(self, steps, response):
        events = []

        def run_tool(elements, url, user_query):
            if isinstance(response, Exception):
                raise response
            return response

        identify_elements(steps, "q", run_tool=run_tool,
                          on_progress=lambda p, m: events.append((p, m)))
        return events

    def _final_message(self, events):
        return [m for p, m in events if p == 60][0]

    def test_all_found_reads_as_success(self):
        events = self._events_for(
            [OPEN, _step("Input Text", description="search box", value="x")],
            {"status": "success",
             "locator_mapping": {"elem_1": _mapping_entry(locator="name=q")},
             "summary": {}},
        )
        assert "All page elements identified" in self._final_message(events)

    def test_tool_failure_does_not_read_as_success(self):
        events = self._events_for(
            [OPEN, _step("Input Text", description="search box", value="x")],
            RuntimeError("service down"),
        )
        final = self._final_message(events)
        assert "0 of 1" in final
        assert "All page elements identified" not in final

    def test_partial_failure_reports_the_ratio(self):
        events = self._events_for(
            [OPEN,
             _step("Input Text", description="search box", value="x"),
             _step("Get Text", description="phantom banner")],
            {"status": "success",
             "locator_mapping": {"elem_1": _mapping_entry(locator="name=q"),
                                 "elem_2": {"found": False}},
             "summary": {}},
        )
        final = self._final_message(events)
        assert "1 of 2" in final
        assert "placeholders" not in final

    def test_no_elements_needed_message(self):
        events = self._events_for([OPEN, CLOSE], {"status": "success"})
        assert "No page elements needed" in self._final_message(events)


# ─── the not-found list (warn at generation) ─────────────────────────────────

class TestNotFound:

    @staticmethod
    def _run(steps, response, query="q"):
        calls = []

        def run_tool(elements, url, user_query):
            calls.append(elements)
            if isinstance(response, Exception):
                raise response
            return response

        events = []
        result = identify_elements(steps, query, run_tool=run_tool,
                                   on_progress=lambda p, m: events.append((p, m)))
        return result, calls, events

    @staticmethod
    def _ok(mapping):
        return {"status": "success", "locator_mapping": mapping, "summary": {}}

    SEARCH = _step("Input Text", description="search box", value="x")

    def test_all_found_gives_empty_list(self):
        result, _, _ = self._run(
            [OPEN, self.SEARCH], self._ok({"elem_1": _mapping_entry(locator="name=q")}))
        assert result["not_found"] == []

    def test_record_not_found_is_not_found(self):
        result, _, _ = self._run([OPEN, self.SEARCH], self._ok({"elem_1": {"found": False}}))
        assert result["not_found"] == [{"cause": "not_found", "description": "search box"}]

    def test_record_without_locator_is_not_found(self):
        result, _, _ = self._run(
            [OPEN, self.SEARCH], self._ok({"elem_1": {"found": True, "best_locator": ""}}))
        assert result["not_found"] == [{"cause": "not_found", "description": "search box"}]

    def test_evidence_none_is_nothing_checked(self):
        result, _, _ = self._run(
            [OPEN, self.SEARCH],
            self._ok({"elem_1": {"found": False, "evidence": "none"}}))
        assert result["not_found"] == [{"cause": "nothing_checked", "description": "search box"}]

    def test_not_found_without_the_marker_stays_not_found(self):
        result, _, _ = self._run(
            [OPEN, self.SEARCH],
            self._ok({"elem_1": {"found": False, "error": "Element not found"}}))
        assert result["not_found"] == [{"cause": "not_found", "description": "search box"}]

    def test_crash_shaped_answer_is_not_checked(self):
        result, _, _ = self._run(
            [OPEN, self.SEARCH], {"status": "success", "locator_mapping": {}})
        assert result["not_found"] == [{"cause": "not_checked", "description": "search box"}]

    def test_tool_error_and_raise_are_not_checked(self):
        for response in ({"status": "error"}, RuntimeError("down")):
            result, _, _ = self._run([OPEN, self.SEARCH], response)
            assert result["not_found"] == [
                {"cause": "not_checked", "description": "search box"}]

    def test_no_url_is_no_url_and_tool_not_called(self):
        result, calls, _ = self._run(
            [_step("Click", description="login button")], self._ok({}), query="login")
        assert calls == []
        assert result["not_found"] == [{"cause": "no_url", "description": "login button"}]

    def test_no_description_step_is_named_and_counted(self):
        result, _, events = self._run(
            [OPEN, _step("Click", description="")], self._ok({}))
        assert result["not_found"] == [{"cause": "no_description", "keyword": "Click"}]
        assert [m for p, m in events if p == 60] == ["⚠️ Identified 0 of 1 elements"]

    def test_folded_steps_give_one_entry(self):
        result, _, _ = self._run(
            [OPEN, self.SEARCH, _step("Press Keys", description="search box", value="Enter")],
            self._ok({"elem_1": {"found": False}}))
        assert result["not_found"] == [{"cause": "not_found", "description": "search box"}]

    def test_two_elements_of_one_description_are_named_once(self):
        plan = [OPEN, _step("Hover", description="Products menu"), _step("Get Text", description="Products menu")]
        result, calls, _ = self._run(plan, self._ok({"elem_1": {"found": False}, "elem_2": {"found": False}}))
        assert len(calls[0]) == 2
        assert result["not_found"] == [{"cause": "not_found", "description": "Products menu"}]

    def test_step_without_locator_gives_no_entry(self):
        result, _, _ = self._run([OPEN, CLOSE], self._ok({}))
        assert result["not_found"] == []

    def test_not_found_never_enters_the_steps(self):
        import json
        result, _, _ = self._run([OPEN, self.SEARCH], self._ok({"elem_1": {"found": False}}))
        assert result["not_found"]
        assert "cause" not in json.dumps({"steps": result["steps"]})
        plan = [OPEN, self.SEARCH]
        _, ids = build_elements(plan)
        assert ids == {1: "elem_1"}
        assert result["steps"] == merge_locators(plan, ids, {"elem_1": {"found": False}})


class TestRecordedDropdown:
    """bs record tier: the recorded option rides the FIRST choose step; the read after it gets
    the locator that does not hold the old text, or a placeholder when none was proven."""

    CHOOSE = _step("Select Options By", description="colour dropdown", value="Red")
    CHECK = _step("Get Text", description="colour dropdown")
    PLAN = [OPEN, CHOOSE, CHECK]
    IDS = {1: "elem_1", 2: "elem_1"}

    @staticmethod
    def _entry(**extra):
        return _mapping_entry(locator="css=#dd", **extra)

    def _merge(self, plan, ids, entry):
        return merge_locators(plan, ids, {"elem_1": entry})

    def test_dd03_shape_choose_carries_option_and_check_gets_read_locator(self):
        entry = self._entry(option_locator="css=li >> text=Red", option_typed=False,
                            read_locator='[id="x"]')
        _, choose, check = self._merge(self.PLAN, self.IDS, entry)
        assert choose["option_locator"] == "css=li >> text=Red"
        assert choose["option_typed"] is False
        assert choose["locator"] == "css=#dd"
        assert check["locator"] == '[id="x"]'
        assert "option_locator" not in check and "option_typed" not in check
        assert check["found"] is True

    def test_a_hover_after_the_pick_still_gets_the_read_locator(self):
        """The opener's own locator may hold the text it showed before the pick."""
        entry = self._entry(option_locator="css=li >> text=Red", read_locator='[id="x"]')
        plan = [OPEN, self.CHOOSE, _step("Hover", description="colour dropdown")]
        assert self._merge(plan, self.IDS, entry)[2]["locator"] == '[id="x"]'

    def test_read_locator_drops_the_old_text_alternatives(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator='[id="x"]')
        _, _, check = self._merge(self.PLAN, self.IDS, entry)
        assert check["all_locators"] == []

    def test_read_step_takes_read_stability(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator="xpath=//div[2]/div[1]/a[1]",
                            read_stability="positional")
        _, _, check = self._merge(self.PLAN, self.IDS, entry)
        assert entry["stability"] == "stable"
        assert check["locator"] == "xpath=//div[2]/div[1]/a[1]"
        assert check["stability"] == "positional"

    def test_read_step_without_read_stability_keeps_the_entry_stability(self):
        # An older browser-service sends no read_stability: today's behaviour.
        entry = self._entry(option_locator="css=li >> text=Red", read_locator='[id="x"]', stability="volatile")
        _, _, check = self._merge(self.PLAN, self.IDS, entry)
        assert check["stability"] == "volatile"

    def test_choose_step_ignores_read_stability(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator='[id="x"]',
                            read_stability="positional")
        _, choose, _ = self._merge(self.PLAN, self.IDS, entry)
        assert choose["stability"] == "stable"

    def test_empty_read_locator_makes_the_check_a_placeholder(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator="")
        _, choose, check = self._merge(self.PLAN, self.IDS, entry)
        assert choose["found"] is True
        assert check["found"] is False
        assert "locator" not in check

    def test_empty_read_locator_gives_a_check_after_choice_entry(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator="")
        entries = not_found_entries(self.PLAN, self.IDS, {"elem_1": entry}, "https://e.com")
        assert entries == [{"cause": "check_after_choice", "description": "colour dropdown"}]

    def test_a_read_locator_gives_no_entry(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator='[id="x"]')
        assert not_found_entries(self.PLAN, self.IDS, {"elem_1": entry}, "https://e.com") == []

    def test_refusal_makes_the_choose_step_not_found_with_cause(self):
        entry = {"found": False, "error": "x", "record_tier": "option_missing"}
        _, choose, check = self._merge(self.PLAN, self.IDS, entry)
        assert choose["found"] is False and "locator" not in choose
        assert check["found"] is False
        entries = not_found_entries(self.PLAN, self.IDS, {"elem_1": entry}, "https://e.com")
        assert entries == [{"cause": "option_refused", "description": "colour dropdown"}]

    def test_disabled_option_is_refused_too(self):
        entry = {"found": False, "record_tier": "option_disabled"}
        entries = not_found_entries(self.PLAN, self.IDS, {"elem_1": entry}, "https://e.com")
        assert entries[0]["cause"] == "option_refused"

    def test_native_select_entry_is_unchanged(self):
        _, choose, check = self._merge(self.PLAN, self.IDS, self._entry())
        assert "option_locator" not in choose and "option_typed" not in choose
        assert check["locator"] == "css=#dd"

    def test_read_before_the_choose_keeps_the_opener_locator(self):
        plan = [OPEN, self.CHECK, self.CHOOSE]
        entry = self._entry(option_locator="css=li >> text=Red", read_locator="")
        _, check, choose = self._merge(plan, {1: "elem_1", 2: "elem_1"}, entry)
        assert check["locator"] == "css=#dd" and check["found"] is True
        assert choose["option_locator"] == "css=li >> text=Red"
        assert not_found_entries(plan, {1: "elem_1", 2: "elem_1"}, {"elem_1": entry}, "u") == []

    def test_second_choose_step_keeps_todays_path(self):
        second = _step("Select Options By", description="colour dropdown", value="Blue")
        plan = [OPEN, self.CHOOSE, second, self.CHECK]
        ids = {1: "elem_1", 2: "elem_1", 3: "elem_1"}
        entry = self._entry(option_locator="css=li >> text=Red", option_typed=True,
                            read_locator='[id="x"]')
        _, first, again, check = self._merge(plan, ids, entry)
        assert first["option_locator"] == "css=li >> text=Red"
        assert "option_locator" not in again and "option_typed" not in again
        assert again["locator"] == "css=#dd"
        assert check["locator"] == '[id="x"]'

    def test_end_to_end_through_identify_elements(self):
        entry = self._entry(option_locator="css=li >> text=Red", option_typed=False,
                            read_locator="")
        events = []
        result = identify_elements(
            self.PLAN, "q", run_tool=lambda elements, url, user_query: {
                "status": "success", "locator_mapping": {"elem_1": entry}, "summary": {}},
            on_progress=lambda p, m: events.append((p, m)))
        assert result["not_found"] == [
            {"cause": "check_after_choice", "description": "colour dropdown"}]
        assert result["steps"][1]["keyword"] == "Click" and result["steps"][1]["locator"] == "css=#dd"
        assert result["steps"][2]["locator"] == "css=li >> text=Red"
        assert result["steps"][3]["found"] is False
        # The placeholder check step means the element is not counted found: the summary and
        # both progress lines agree with the not-found list.
        assert result["summary"] == {"total_elements": 1, "found": 0, "not_found": 1}
        assert [m for p, m in events if p == 55] == ["📍 Found 0 of 1 elements on the page"]
        assert [m for p, m in events if p == 60] == ["⚠️ Identified 0 of 1 elements"]

    def test_a_proven_read_locator_still_counts_found(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator='[id="x"]')
        result = identify_elements(
            self.PLAN, "q", run_tool=lambda elements, url, user_query: {
                "status": "success", "locator_mapping": {"elem_1": entry}, "summary": {}})
        assert result["summary"] == {"total_elements": 1, "found": 1, "not_found": 0}

    def test_a_none_read_locator_is_a_placeholder_in_both_places(self):
        entry = self._entry(option_locator="css=li >> text=Red", read_locator=None)
        _, _, check = self._merge(self.PLAN, self.IDS, entry)
        assert check["found"] is False and "locator" not in check
        assert not_found_entries(self.PLAN, self.IDS, {"elem_1": entry}, "u") == [
            {"cause": "check_after_choice", "description": "colour dropdown"}]

    def test_copy_names_the_element_only(self):
        lines = not_found_lines([
            {"cause": "option_refused", "description": "colour dropdown"},
            {"cause": "check_after_choice", "description": "size dropdown"},
        ])
        assert lines[0] == "Delivered — 2 elements were not found while this test was generated"
        assert lines[1].startswith("“colour dropdown” — ")
        assert lines[1] == (
            "“colour dropdown” — the option you asked for was not shown in the list the "
            "dropdown opened, or it is greyed out and cannot be picked, so the test has no "
            "working step for it and will most likely fail there. Check the option in your "
            "description and generate again.")
        assert "not in the dropdown" not in lines[1]
        assert lines[2].startswith("“size dropdown” — ")
        assert lines[-1] == "You can still edit the code or run the test."
        assert len(lines) == 4

    def test_check_after_choice_copy_makes_no_claim_about_the_text_before_the_pick(self):
        lines = not_found_lines([{"cause": "check_after_choice", "description": "size dropdown"}])
        assert lines[1] == (
            "“size dropdown” — the option was picked, but no locator could be proven for reading "
            "the value after the pick, so that check has no working locator and will most likely "
            "fail. Describe where the chosen value is shown and generate again.")
        assert "before the pick" not in lines[1]

    def test_check_after_choice_copy_plural(self):
        lines = not_found_lines([
            {"cause": "check_after_choice", "description": "a"},
            {"cause": "check_after_choice", "description": "b"},
        ])
        assert lines[1] == (
            "“a”, “b” — the options were picked, but no locator could be proven for reading "
            "the values after the picks, so those checks have no working locator and will most "
            "likely fail. Describe where the chosen values are shown and generate again.")

    def test_refusal_copy_plural(self):
        lines = not_found_lines([
            {"cause": "option_refused", "description": "a"},
            {"cause": "option_refused", "description": "b"},
        ])
        assert lines[1] == (
            "“a”, “b” — the options you asked for were not shown in the lists the dropdowns "
            "opened, or they are greyed out and cannot be picked, so the test has no working "
            "step for them and will most likely fail there. Check the options in your "
            "description and generate again.")


class TestNotFoundCopy:

    TITLE_ONE = "Delivered — 1 element was not found while this test was generated"
    FOOTER = "You can still edit the code or run the test."

    def test_lines_cd038b6b(self):
        lines = not_found_lines(
            [{"cause": "not_found", "description": "main heading on the page"}])
        assert lines == [
            self.TITLE_ONE,
            ("“main heading on the page” — not found on the page, so the test has no working "
             "locator for it and will most likely fail at that step. If the web address is "
             "right and the element is on the page, describe it more specifically and "
             "generate again."),
            self.FOOTER,
        ]

    def test_lines_group_by_cause_in_order(self):
        lines = not_found_lines([
            {"cause": "no_description", "keyword": "Click"},
            {"cause": "no_url", "description": "c"},
            {"cause": "not_checked", "description": "a"},
            {"cause": "no_description", "keyword": "Click"},
            {"cause": "not_checked", "description": "b"},
        ])
        assert lines[0] == "Delivered — 5 elements were not found while this test was generated"
        assert lines[1] == (
            "“a”, “b” — the page could not be checked just now, so no locator was found "
            "for them. Generate the test again in a minute.")
        assert lines[2] == (
            "“c” — not checked: your description has no web address, so no page was "
            "opened. Add the page's address (for example https://example.com) and "
            "generate again.")
        assert lines[3] == (
            "2 steps do not name an element (“Click”). Describe each element in your "
            "test description and generate again.")
        assert lines[4] == self.FOOTER
        assert len(lines) == 5

    def test_lines_several_not_found_and_one_no_description(self):
        lines = not_found_lines([
            {"cause": "not_found", "description": "a"},
            {"cause": "not_found", "description": "b"},
            {"cause": "no_description", "keyword": "Get Text"},
        ])
        assert lines[1] == (
            "“a”, “b” — not found on the page, so the test has no working locator for them "
            "and will most likely fail at those steps. If the web address is right and the "
            "elements are on the page, describe them more specifically and generate again.")
        assert lines[2] == (
            "A “Get Text” step does not name an element. Describe the element in your test "
            "description and generate again.")

    def test_lines_nothing_checked_singular_and_plural(self):
        one = not_found_lines([{"cause": "nothing_checked", "description": "a"}])
        assert one == [
            self.TITLE_ONE,
            ("“a” — not found: the browser AI could not point at it on the page, so nothing "
             "was checked and the test has no working locator for it. If the element is on "
             "the page, describe it more specifically and generate again."),
            self.FOOTER,
        ]
        several = not_found_lines([
            {"cause": "nothing_checked", "description": "a"},
            {"cause": "nothing_checked", "description": "b"},
        ])
        assert several[1] == (
            "“a”, “b” — not found: the browser AI could not point at them on the page, so "
            "nothing was checked and the test has no working locator for them. If the "
            "elements are on the page, describe them more specifically and generate again.")

    def test_lines_mixed_not_found_and_nothing_checked_in_order(self):
        lines = not_found_lines([
            {"cause": "no_description", "keyword": "Click"},
            {"cause": "no_url", "description": "d"},
            {"cause": "not_checked", "description": "c"},
            {"cause": "nothing_checked", "description": "b"},
            {"cause": "not_found", "description": "a"},
        ])
        assert lines[0] == "Delivered — 5 elements were not found while this test was generated"
        assert lines[1].startswith("“a” — not found on the page,")
        assert lines[2].startswith("“b” — not found: the browser AI could not point at it")
        assert lines[3].startswith("“c” — the page could not be checked just now")
        assert lines[4].startswith("“d” — not checked: your description has no web address")
        assert lines[5].startswith("A “Click” step does not name an element")
        assert lines[6] == self.FOOTER
        two = not_found_lines([
            {"cause": "not_found", "description": "a"},
            {"cause": "nothing_checked", "description": "b"},
        ])
        assert two[0] == "Delivered — 2 elements were not found while this test was generated"
        assert len(two) == 4

    def test_lines_empty(self):
        assert not_found_lines([]) == []

    def test_notice_singular_and_plural(self):
        assert not_found_notice(1) == (
            "1 element was not found while generating — details in Generation Logs below")
        assert not_found_notice(3) == (
            "3 elements were not found while generating — details in Generation Logs below")


# ─── orphan navigation rendering ─────────────────────────────────────────────

class TestOrphanNavigation:
    """A plan's mid-sequence "Go To" has no element behind it, so nothing in
    the element list triggers it.

    build_workflow_prompt renders one navigation instruction (the workflow's
    url) plus an ordered element list, and the browser-use agent moves between
    pages as a side effect of each element's OWN action. That model holds for
    action-caused page changes and has no way to express "now go here" — the
    URL reaches the agent only inside the user's goal prose, which it follows
    some of the time. Measured over 246 post-navigation element validations,
    58 (24%) happened on a page other than the plan's most recent "Go To".

    navigate_before attaches that URL to the element it precedes, so the
    prompt can put the instruction back at its sequence position.

    Only ORPHAN navigations qualify. A navigation before the first element is
    already the workflow's url (extract_plan_url), and pinning every element to
    its most recent navigation would break the action-causes-page-change model
    — see test_element_after_an_action_driven_page_change_is_not_pinned.
    """

    SIGNIN = _step("Click", description="Sign In submit button in the login form")
    REPORT_URL = "https://billing.example.com/reports/customerReport/"

    def test_mid_sequence_navigation_attaches_to_the_next_element(self):
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value=self.REPORT_URL),
            _step("Click", description="Accounts item in the left sidebar navigation menu"),
        ]
        elements, _ = build_elements(steps)
        assert len(elements) == 2
        assert "navigate_before" not in elements[0]
        assert elements[1]["navigate_before"] == self.REPORT_URL

    def test_single_page_plan_carries_the_key_nowhere(self):
        """The launch step's URL is the workflow's url parameter, not an
        orphan — a plan with no mid-sequence navigation must render exactly as
        it does today."""
        steps = [
            OPEN,
            _step("Input Text", description="search box", value="shoes"),
            _step("Click", description="search button"),
            _step("Get Text", description="first product name"),
        ]
        elements, _ = build_elements(steps)
        assert elements
        assert all("navigate_before" not in e for e in elements)

    def test_navigation_before_the_first_element_is_not_an_orphan(self):
        """"New Page <url>" ahead of every element is the destination
        extract_plan_url already returns. Rendering it again would tell the
        agent to navigate somewhere it is already standing."""
        steps = [
            _step("New Browser", value="chromium"),
            _step("New Page", value="https://shop.example.com/"),
            _step("Click", description="cart icon"),
        ]
        elements, _ = build_elements(steps)
        assert elements == [{"id": "elem_1", "description": "cart icon", "action": "click", "group": False}]

    def test_two_pre_element_navigations_are_both_skipped(self):
        """4.7% of captured plans open a browser AND navigate before the first
        element. Neither is an orphan."""
        steps = [
            _step("Open Browser", value="https://shop.example.com/"),
            _step("Go To", value="https://shop.example.com/"),
            _step("Click", description="cart icon"),
        ]
        elements, _ = build_elements(steps)
        assert "navigate_before" not in elements[0]

    def test_only_the_element_that_follows_the_navigation_carries_it(self):
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value=self.REPORT_URL),
            _step("Click", description="Accounts menu"),
            _step("Get Text", description="first customer name in the report table"),
        ]
        elements, _ = build_elements(steps)
        assert [e.get("navigate_before") for e in elements] == [None, self.REPORT_URL, None]

    def test_the_later_of_two_consecutive_navigations_wins(self):
        """Back-to-back navigations land the agent on the LAST one. Rendering
        the first would send it to a page the plan has already left."""
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value="https://billing.example.com/accounts/"),
            _step("Go To", value=self.REPORT_URL),
            _step("Click", description="Accounts menu"),
        ]
        elements, _ = build_elements(steps)
        assert elements[1]["navigate_before"] == self.REPORT_URL

    def test_a_navigation_without_a_usable_url_attaches_nothing(self):
        """Same bar as extract_plan_url: prose and non-navigable schemes are
        not destinations. Attaching one would send the agent to garbage
        mid-run."""
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value="the reports page"),
            _step("Click", description="Accounts menu"),
        ]
        elements, _ = build_elements(steps)
        assert "navigate_before" not in elements[1]

    def test_about_blank_is_not_a_destination(self):
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value="about:blank"),
            _step("Click", description="Accounts menu"),
        ]
        elements, _ = build_elements(steps)
        assert "navigate_before" not in elements[1]

    def test_dedup_keeps_the_first_occurrence_and_drops_the_navigation(self):
        """build_elements dedups by description. The duplicate maps to an
        element that already rendered EARLIER in the list, so attaching the
        navigation there would put the instruction at the wrong sequence
        position. Keep the first; splitting the element would change element
        counts, step budget and cost on speculation.
        """
        steps = [
            OPEN,
            _step("Click", description="Accounts menu"),
            _step("Go To", value=self.REPORT_URL),
            _step("Click", description="Accounts menu"),
        ]
        elements, _ = build_elements(steps)
        assert len(elements) == 1
        assert "navigate_before" not in elements[0]

    def test_element_after_an_action_driven_page_change_is_not_pinned(self):
        """The regression the design rejects.

        Clicking Save POSTs to a new page and the validation error renders
        there, so finding the Email field on that new page is the
        action-causes-page-change model working correctly. There is no
        navigation step between them, so nothing may be attached; pinning the
        field to the form's URL would force the agent back and destroy the
        post-Save state.
        """
        form_url = "https://billing.example.com/accounts/customer_add/"
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value=form_url),
            _step("Click", description="Save button at the bottom of the customer form"),
            _step("Get Classes", description="Email input field in the customer form"),
        ]
        elements, _ = build_elements(steps)
        assert elements[1]["navigate_before"] == form_url
        assert "navigate_before" not in elements[2]

    def test_navigation_does_not_disturb_action_or_value(self):
        """The key is additive — the dedup precedence and value contracts are
        untouched."""
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value=self.REPORT_URL),
            _step("Input Text", description="customer search box", value="4727985745"),
        ]
        elements, _ = build_elements(steps)
        assert elements[1] == {
            "id": "elem_2",
            "description": "customer search box",
            "action": "input",
            "group": False,
            "value": "4727985745",
            "navigate_before": self.REPORT_URL,
        }

    def test_step_element_ids_still_map_every_locator_step(self):
        """The navigation step itself needs no locator and must not consume an
        element id or a map entry."""
        steps = [
            OPEN,
            self.SIGNIN,
            _step("Go To", value=self.REPORT_URL),
            _step("Click", description="Accounts menu"),
        ]
        elements, step_element_ids = build_elements(steps)
        assert step_element_ids == {1: "elem_1", 3: "elem_2"}
        assert [e["id"] for e in elements] == ["elem_1", "elem_2"]


# ---------------------------------------------------------------------------
# F1: change marks carried BESIDE the merged steps
# ---------------------------------------------------------------------------

def test_change_waits_pair_the_read_with_the_action_locator():
    steps = [{"keyword": "New Page", "value": "https://x"},
             {"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"}]
    ids = {1: "elem_1", 2: "elem_2"}
    mapping = {"elem_1": {"found": True, "best_locator": "a:has-text('Laptops')"},
               "elem_2": {"found": True, "best_locator": "css=#t >> nth=0 >> a", "changed_by_action": "elem_1"}}
    assert change_waits_from(steps, ids, mapping) == [
        {"read_locator": "css=#t >> nth=0 >> a", "action_locator": "a:has-text('Laptops')"}]


@pytest.mark.parametrize("read_entry_extra,action_entry", [
    ({}, {"found": True, "best_locator": "a:has-text('Laptops')"}),                       # no mark
    ({"changed_by_action": "elem_1"}, {"found": False, "error": "x"}),                     # action not found
    ({"changed_by_action": "elem_2"}, {"found": True, "best_locator": "a:has-text('Laptops')"}),  # names itself
])
def test_no_wait_without_a_usable_mark(read_entry_extra, action_entry):
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"}]
    mapping = {"elem_1": action_entry,
               "elem_2": {"found": True, "best_locator": "css=#t >> nth=0 >> a", **read_entry_extra}}
    assert change_waits_from(steps, {0: "elem_1", 1: "elem_2"}, mapping) == []


def test_only_get_text_steps_get_a_wait():
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Hover", "element_description": "first laptop name"}]   # bs reads a hover as get_text
    mapping = {"elem_1": {"found": True, "best_locator": "a:has-text('Laptops')"},
               "elem_2": {"found": True, "best_locator": "css=#t", "changed_by_action": "elem_1"}}
    assert change_waits_from(steps, {0: "elem_1", 1: "elem_2"}, mapping) == []


def test_the_mark_never_reaches_the_assembler_steps():
    # _step() adds the required step_description (the merge builds PlannedStep models).
    steps = [_step("New Page", value="https://www.demoblaze.com"),
             _step("Click", "Laptops link"),
             _step("Get Text", "first laptop name")]
    mapping = {"elem_1": {"found": True, "best_locator": "a:has-text('Laptops')"},
               "elem_2": {"found": True, "best_locator": "css=#t >> nth=0 >> a", "changed_by_action": "elem_1"}}
    out = identify_elements(steps, "q", run_tool=lambda e, u, q: {"status": "success", "locator_mapping": mapping})
    assert all("changed_by_action" not in s for s in out["steps"])
    assert out["change_waits"] == [{"read_locator": "css=#t >> nth=0 >> a", "action_locator": "a:has-text('Laptops')"}]


def test_change_waits_is_empty_when_nothing_is_marked():
    steps = [_step("New Page", value="https://www.demoblaze.com"),
             _step("Get Text", "first laptop name")]
    mapping = {"elem_1": {"found": True, "best_locator": "css=#t"}}
    out = identify_elements(steps, "q", run_tool=lambda e, u, q: {"status": "success", "locator_mapping": mapping})
    assert out["change_waits"] == []


def test_a_malformed_change_mark_never_fails_identification(caplog):
    """browser-service's JSON is external input: a non-string mark (a list is
    unhashable) must cost the wait, never the generation."""
    steps = [_step("New Page", value="https://www.demoblaze.com"),
             _step("Click", "Laptops link"),
             _step("Get Text", "first laptop name")]
    clean = {"elem_1": {"found": True, "best_locator": "a:has-text('Laptops')"},
             "elem_2": {"found": True, "best_locator": "css=#t >> nth=0 >> a"}}
    marked = {"elem_1": clean["elem_1"],
              "elem_2": {**clean["elem_2"], "changed_by_action": ["elem_1"]}}

    def run(mapping):
        return identify_elements(
            steps, "q", run_tool=lambda e, u, q: {"status": "success", "locator_mapping": mapping})

    expected_steps = run(clean)["steps"]
    with caplog.at_level("WARNING", logger="src.backend.crew_ai.element_identification"):
        out = run(marked)
    assert out["change_waits"] == []
    assert out["steps"] == expected_steps
    warnings = [r for r in caplog.records
                if r.name == "src.backend.crew_ai.element_identification"
                and r.levelname == "WARNING"]
    assert len(warnings) == 1


def test_change_waits_are_deduplicated_in_plan_order():
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"},
             {"keyword": "  get   TEXT ", "element_description": "first laptop name again"}]
    mapping = {"elem_1": {"found": True, "best_locator": "a:has-text('Laptops')"},
               "elem_2": {"found": True, "best_locator": "css=#t", "changed_by_action": "elem_1"},
               "elem_3": {"found": True, "best_locator": "css=#t", "changed_by_action": "elem_1"}}
    assert change_waits_from(steps, {0: "elem_1", 1: "elem_2", 2: "elem_3"}, mapping) == [
        {"read_locator": "css=#t", "action_locator": "a:has-text('Laptops')"}]


# ---------------------------------------------------------------------------
# F1: the whole test gets no waits where an undo is possible
# ---------------------------------------------------------------------------

_EI_LOGGER = "src.backend.crew_ai.element_identification"
_CAME_BACK_MESSAGE = (
    "Change-wait: no waits for this test — browser-service saw the value of {id} come back to an "
    "earlier value (signal: change-wait-refused)")
_READ_AGAIN_MESSAGE = (
    "Change-wait: no waits for this test — {id} is read again after an action browser-service "
    "performed after locating it (signal: change-wait-refused)")


def _refusals(caplog):
    return [r.getMessage() for r in caplog.records if r.name == _EI_LOGGER and r.levelname == "WARNING"]


def _entry(locator, **extra):
    return {"found": True, "best_locator": locator, **extra}


def test_a_came_back_entry_refuses_the_whole_test(caplog):
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"}]
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", changed_by_action="elem_1", came_back=True)}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, {0: "elem_1", 1: "elem_2"}, mapping) == []
    assert _refusals(caplog) == [_CAME_BACK_MESSAGE.format(id="elem_2")]


def test_came_back_on_another_read_refuses_a_marked_read_too(caplog):
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"},
             {"keyword": "Get Text", "element_description": "page title"}]
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", changed_by_action="elem_1"),
               "elem_3": _entry("css=h1", came_back=True)}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, {0: "elem_1", 1: "elem_2", 2: "elem_3"}, mapping) == []
    assert _refusals(caplog) == [_CAME_BACK_MESSAGE.format(id="elem_3")]


def test_came_back_on_an_element_outside_the_plan_is_ignored(caplog):
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"}]
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", changed_by_action="elem_1"),
               "elem_9": _entry("css=h1", came_back=True)}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, {0: "elem_1", 1: "elem_2"}, mapping) == [
            {"read_locator": "css=#t", "action_locator": "a:has-text('Laptops')"}]
    assert _refusals(caplog) == []


def test_came_back_on_a_not_found_entry_is_ignored(caplog):
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"},
             {"keyword": "Get Text", "element_description": "missing thing"}]
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", changed_by_action="elem_1"),
               "elem_3": {"found": False, "error": "x", "came_back": True}}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, {0: "elem_1", 1: "elem_2", 2: "elem_3"}, mapping) == [
            {"read_locator": "css=#t", "action_locator": "a:has-text('Laptops')"}]
    assert _refusals(caplog) == []


def _laptops_then_phones(second_read_description="first product"):
    """Click Laptops (elem_1), Get Text first product (elem_2), Click Phones (elem_3), Get Text again."""
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first product"},
             {"keyword": "Click", "element_description": "Phones link"},
             {"keyword": "Get Text", "element_description": second_read_description}]
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", changed_by_action="elem_1"),
               "elem_3": _entry("a:has-text('Phones')"),
               "elem_4": _entry("css=#t2", changed_by_action="elem_3")}
    return steps, mapping


@pytest.mark.parametrize("keyword", ["Click", "Check Checkbox", "Uncheck Checkbox", "Upload File By Selector", "Hover"])
def test_a_read_again_after_an_action_first_met_after_it_refuses_the_whole_test(caplog, keyword):
    steps, mapping = _laptops_then_phones()
    steps[2]["keyword"] = keyword
    ids = {0: "elem_1", 1: "elem_2", 2: "elem_3", 3: "elem_2"}   # the two reads fold into elem_2
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == []
    assert _refusals(caplog) == [_READ_AGAIN_MESSAGE.format(id="elem_2")]


def test_two_reads_with_different_descriptions_are_each_checked_by_browser_service(caplog):
    steps, mapping = _laptops_then_phones("first phone")
    ids = {0: "elem_1", 1: "elem_2", 2: "elem_3", 3: "elem_4"}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == [
            {"read_locator": "css=#t", "action_locator": "a:has-text('Laptops')"},
            {"read_locator": "css=#t2", "action_locator": "a:has-text('Phones')"}]
    assert _refusals(caplog) == []


def test_a_read_again_after_an_action_met_before_it_is_not_refused(caplog):
    # Fill q (elem_1), Get Text (elem_2), Press Keys q Enter (elem_1), Get Text (elem_2):
    # elem_1 was located before elem_2, so browser-service had already performed it.
    steps = [{"keyword": "Fill Text", "element_description": "search box", "value": "q"},
             {"keyword": "Get Text", "element_description": "first result"},
             {"keyword": "Press Keys", "element_description": "search box"},
             {"keyword": "Get Text", "element_description": "first result"}]
    ids = {0: "elem_1", 1: "elem_2", 2: "elem_1", 3: "elem_2"}
    mapping = {"elem_1": _entry("id=q"),
               "elem_2": _entry("css=#r", changed_by_action="elem_1")}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == [
            {"read_locator": "css=#r", "action_locator": "id=q"}]
    assert _refusals(caplog) == []


def test_a_navigation_between_two_reads_of_one_element_refuses_the_whole_test(caplog):
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first product"},
             {"keyword": "Go To", "value": "https://x/other"},
             {"keyword": "Get Text", "element_description": "first product"}]
    ids = {0: "elem_1", 1: "elem_2", 3: "elem_2"}
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", changed_by_action="elem_1")}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == []
    assert _refusals(caplog) == [_READ_AGAIN_MESSAGE.format(id="elem_2")]


def test_a_get_text_between_two_reads_of_one_element_does_not_refuse(caplog):
    # A step between the reads that bs does not perform (another read) is no reason to refuse.
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first product"},
             {"keyword": "Get Text", "element_description": "page title"},
             {"keyword": "Get Text", "element_description": "first product"}]
    ids = {0: "elem_1", 1: "elem_2", 2: "elem_3", 3: "elem_2"}
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", changed_by_action="elem_1"),
               "elem_3": _entry("css=h1")}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == [
            {"read_locator": "css=#t", "action_locator": "a:has-text('Laptops')"}]
    assert _refusals(caplog) == []


def test_a_came_back_entry_with_nothing_marked_returns_nothing_and_logs_nothing(caplog):
    steps = [{"keyword": "Click", "element_description": "Laptops link"},
             {"keyword": "Get Text", "element_description": "first laptop name"}]
    mapping = {"elem_1": _entry("a:has-text('Laptops')"),
               "elem_2": _entry("css=#t", came_back=True)}          # no changed_by_action anywhere
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, {0: "elem_1", 1: "elem_2"}, mapping) == []
    assert _refusals(caplog) == []


def test_a_read_again_shape_with_nothing_marked_returns_nothing_and_logs_nothing(caplog):
    steps, mapping = _laptops_then_phones()
    for entry in mapping.values():
        entry.pop("changed_by_action", None)
    ids = {0: "elem_1", 1: "elem_2", 2: "elem_3", 3: "elem_2"}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == []
    assert _refusals(caplog) == []
    # control: with the mark back, the same plan is refused with its one WARNING
    mapping["elem_2"]["changed_by_action"] = "elem_1"
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == []
    assert _refusals(caplog) == [_READ_AGAIN_MESSAGE.format(id="elem_2")]


def test_both_refusal_reasons_at_once_log_one_warning(caplog):
    steps, mapping = _laptops_then_phones()
    mapping["elem_2"]["came_back"] = True
    ids = {0: "elem_1", 1: "elem_2", 2: "elem_3", 3: "elem_2"}
    with caplog.at_level("WARNING", logger=_EI_LOGGER):
        assert change_waits_from(steps, ids, mapping) == []
    assert _refusals(caplog) == [_CAME_BACK_MESSAGE.format(id="elem_2")]


# ─── org secrets: the map goes beside the steps to browser-service (#131 Part 2) ──

_MARKER = "pw_marker_131"
_SECRETS = "src.backend.auth.secrets"


@pytest.fixture
def signed_in():
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(user_id="user-1")
    yield
    structlog.contextvars.clear_contextvars()


def _run(elements, response, store=None, org="org-1"):
    """Call _fetch_locator_mapping with a recording runner and a patched store."""
    sent = []
    kwargs = []

    def runner(els, url, query, **kw):
        sent.append(els)
        kwargs.append(kw)
        if isinstance(response, Exception):
            raise response
        return response

    with patch(f"{_SECRETS}.org_of", return_value=org) as org_of, \
            patch(f"{_SECRETS}.get_values", return_value=store or {}) as get_values:
        out, _ = _fetch_locator_mapping(elements, "https://x.test", "q", runner)
    return out, sent, org_of, get_values, kwargs


def _pw_elements():
    return [{"id": "elem_1", "description": "password", "action": "input", "value": "{{PW}}"}]


def test_secret_map_goes_beside_the_steps_and_the_answer_is_swapped_back(signed_in):
    elements = _pw_elements() + [{"id": "elem_2", "description": "echo", "action": "click"}]
    entry = {"found": True, "best_locator": f"css=input[value='{_MARKER}']",
             "all_locators": [{"locator": f"text={_MARKER}"}]}
    response = {"status": "success", "locator_mapping": {"elem_1": entry, "elem_2": dict(entry)}}
    out, sent, _, get_values, kwargs = _run(elements, response, {"PW": _MARKER})
    assert sent[0] is elements  # the step keeps its name
    assert sent[0][0]["value"] == "{{PW}}"
    assert kwargs == [{"secrets": {"PW": _MARKER}}]
    assert _MARKER not in repr(sent)
    get_values.assert_called_once_with("org-1", {"PW"})
    assert out["elem_2"]["best_locator"] == "css=input[value='%{NLRF_SECRET_PW}']"
    assert out["elem_2"]["all_locators"] == [{"locator": "text=%{NLRF_SECRET_PW}"}]
    assert _MARKER not in repr(out["elem_2"])
    assert out["elem_1"] == entry  # the typing element is left to link_secret_fields


def test_name_in_braces_with_spaces_and_lower_case_is_a_secret(signed_in):
    elements = [{"id": "e", "value": "{{ pw }}"}]
    _, sent, _, get_values, kwargs = _run(elements, {"status": "success"}, {"PW": _MARKER})
    assert sent[0][0]["value"] == "{{ pw }}"
    assert kwargs == [{"secrets": {"PW": _MARKER}}]
    get_values.assert_called_once_with("org-1", {"PW"})


def test_value_that_only_contains_braces_is_left_alone(signed_in):
    elements = [{"id": "e", "value": "x{{PW}}"}, {"id": "f", "value": "{{PW}}{{PW}}"}]
    _, sent, org_of, get_values, kwargs = _run(elements, {"status": "success"}, {"PW": _MARKER})
    assert sent[0] == elements
    assert kwargs == [{}]
    org_of.assert_not_called()
    get_values.assert_not_called()


def test_no_user_means_no_lookup_and_elements_unchanged():
    structlog.contextvars.clear_contextvars()
    elements = _pw_elements()
    with patch(f"{_SECRETS}.org_of", return_value=None) as org_of, \
            patch(f"{_SECRETS}.get_values") as get_values:
        sent = []
        _fetch_locator_mapping(elements, "u", "q", lambda e, u, q: sent.append(e) or {})
    org_of.assert_called_once_with(None)
    get_values.assert_not_called()
    assert sent[0] == elements


def test_user_without_org_means_no_lookup(signed_in):
    elements = _pw_elements()
    _, sent, _, get_values, kwargs = _run(elements, {}, org=None)
    get_values.assert_not_called()
    assert sent[0] == elements
    assert kwargs == [{}]


def test_a_plain_query_never_touches_the_store(signed_in):
    elements = [{"id": "e", "description": "search", "value": "shoes"}]
    _, sent, org_of, get_values, kwargs = _run(elements, {"status": "success"})
    org_of.assert_not_called()
    get_values.assert_not_called()
    assert sent[0] is elements
    assert kwargs == [{}]


def test_name_the_store_no_longer_holds_is_left_out_of_the_map(signed_in):
    elements = _pw_elements() + [{"id": "elem_2", "value": "{{OTHER}}"}]
    _, sent, _, _, kwargs = _run(elements, {"status": "success"}, {"OTHER": _MARKER})
    assert [e["value"] for e in sent[0]] == ["{{PW}}", "{{OTHER}}"]
    assert kwargs == [{"secrets": {"OTHER": _MARKER}}]


def test_get_values_errors_propagate(signed_in):
    from src.backend.auth.secrets import SecretsUnavailable
    with patch(f"{_SECRETS}.org_of", return_value="org-1"), \
            patch(f"{_SECRETS}.get_values", side_effect=SecretsUnavailable("not set up")):
        runner_calls = []
        with pytest.raises(SecretsUnavailable):
            _fetch_locator_mapping(
                _pw_elements(), "u", "q", lambda e, u, q: runner_calls.append(e) or {})
    assert runner_calls == []


def test_an_unreadable_stored_value_stops_with_a_sentence_not_a_blank_error(signed_in):
    from cryptography.fernet import InvalidToken
    with patch(f"{_SECRETS}.org_of", return_value="org-1"), \
            patch(f"{_SECRETS}.get_values", side_effect=InvalidToken()):
        runner_calls = []
        with pytest.raises(RuntimeError, match="Add them again on the Secrets page") as err:
            _fetch_locator_mapping(
                _pw_elements(), "u", "q", lambda e, u, q: runner_calls.append(e) or {})
    assert "SECRETS_ENCRYPTION_KEY" in str(err.value)
    assert err.value.__cause__ is None and err.value.__suppress_context__ is True
    assert runner_calls == []


def test_only_the_field_rules_swap_keys_messages_and_other_strings_stay(signed_in):
    entry = {"found": True, "best_locator": f"text='{_MARKER}'", "nested": [{"s": f"a {_MARKER} b"}],
             "element_type": _MARKER, "n": 3, "none": None}
    response = {"status": "error", "message": f"typed {_MARKER}",
                "locator_mapping": {f"k_{_MARKER}": entry}}
    out = _swap_values_back(response, {_MARKER: "{{PW}}"}, [{"id": "elem_9", "value": "{{PW}}"}])
    assert out["status"] == "error" and out["message"] == f"typed {_MARKER}"
    swapped = out["locator_mapping"][f"k_{_MARKER}"]  # the key kept the value
    assert swapped["best_locator"] == "text='%{NLRF_SECRET_PW}'"
    assert {k: v for k, v in swapped.items() if k != "best_locator"} == {
        k: v for k, v in entry.items() if k != "best_locator"}  # nothing else changed


def test_the_status_warning_is_masked_and_carries_no_value(signed_in, caplog):
    response = {"status": f"bad {_MARKER}", "locator_mapping": {}}
    with caplog.at_level(logging.WARNING, logger="src.backend.crew_ai.element_identification"):
        _run(_pw_elements(), response, {"PW": _MARKER})
    assert _MARKER not in caplog.text
    assert "status='bad ***'" in caplog.text


def test_a_status_holding_both_quote_kinds_never_logs_the_value_in_an_escaped_form(signed_in, caplog):
    value = "pw'marker"  # repr writes this as pw\'marker inside a status that also holds a double quote
    response = {"status": f'said "hi" {value}', "locator_mapping": {}}
    with caplog.at_level(logging.WARNING, logger="src.backend.crew_ai.element_identification"):
        _run(_pw_elements(), response, {"PW": value})
    assert "marker" not in caplog.text
    assert "***" in caplog.text


def test_a_none_status_keeps_its_plain_log_form_with_secrets_present(signed_in, caplog):
    with caplog.at_level(logging.WARNING, logger="src.backend.crew_ai.element_identification"):
        _run(_pw_elements(), {"status": None, "locator_mapping": {}}, {"PW": _MARKER})
    assert "status=None " in caplog.text


def test_the_status_warning_without_secrets_logs_the_status_as_before(caplog):
    structlog.contextvars.clear_contextvars()
    with caplog.at_level(logging.WARNING, logger="src.backend.crew_ai.element_identification"):
        _fetch_locator_mapping([{"id": "e", "value": "shoes"}], "u", "q",
                               lambda e, u, q: {"status": "error", "locator_mapping": {}})
    assert "status='error'" in caplog.text


def test_longest_value_first_nothing_half_swapped_in_a_locator(signed_in):
    elements = [{"id": "a", "value": "{{SHORT}}"}, {"id": "b", "value": "{{LONG}}"}]
    response = {"status": "success", "locator_mapping": {"x": {
        "found": True, "best_locator": "text='abcd1234 and abcd'"}}}
    out = _run(elements, response, {"SHORT": "abcd", "LONG": "abcd1234"})[0]
    assert out["x"]["best_locator"] == "text='%{NLRF_SECRET_LONG} and %{NLRF_SECRET_SHORT}'"


# ─── #131 row 112: the swap-back is per field and whole word ─────────────────

_REF = "%{NLRF_SECRET_PW}"


def _swap(value, entry, name="PW", typed=("elem_1",), eid="elem_2"):
    """The swapped entry for `eid`; the plan types `{{name}}` into the elements in `typed`."""
    elements = [{"id": t, "value": "{{" + name + "}}"} for t in typed]
    response = {"status": "success", "locator_mapping": {eid: entry}}
    return _swap_values_back(response, {value: "{{" + name + "}}"}, elements)["locator_mapping"][eid]


def _found(loc="id=x", **extra):
    return {"found": True, "best_locator": loc, "element_type": "input",
            "element_info": {"className": "", "tagName": "input"},
            "all_locators": [{"type": "css", "locator": loc}], **extra}


@pytest.mark.parametrize("value, locator, expected", [
    ("put", "role=button[name='Please put it in']", f"role=button[name='Please {_REF} it in']"),
    ("acme-ops", 'text="Signed in as acme-ops"', f'text="Signed in as {_REF}"'),
    ("qa@acme.io", 'role=button[name="Account: Jane (qa@acme.io)"]',
     f'role=button[name="Account: Jane ({_REF})"]'),
    ("O'Brien", 'text="Hello O\'Brien"', f'text="Hello {_REF}"'),
    ("in", 'text="Log in"', f'text="Log {_REF}"'),
    ("acme-ops", 'text="Team acme-ops"', f'text="Team {_REF}"'),
    # the entire value after id= / text= / css=# / #
    ("jane", "id=jane", f"id={_REF}"),
    ("jane", "text=jane", f"text={_REF}"),
    ("jane", "css=#jane", f"css=#{_REF}"),
    ("jane", "#jane", f"#{_REF}"),
    ("email", '#newsletter input[name="email"]', f'#newsletter input[name="{_REF}"]'),  # a coincidence
    # NOT swapped: inside a longer word, another letter case, outside every quote, part of a longer id
    ("put", "role=button[name='input output']", "role=button[name='input output']"),
    ("put", "text='Putting'", "text='Putting'"),
    ("in", 'li:nth-child(1) >> text="Log in" >> input', f'li:nth-child(1) >> text="Log {_REF}" >> input'),
    ("a", "a[href='/home']", "a[href='/home']"),
    ("a", "xpath=//div[1]/a", "xpath=//div[1]/a"),
    ("1", "li:nth-child(1)", "li:nth-child(1)"),
    ("1", '[title="Edit"] >> nth=1', '[title="Edit"] >> nth=1'),
    ("acme-ops", 'text="ACME-OPS"', 'text="ACME-OPS"'),  # stated limit: other letter case
    ("acme-ops", "#avatar-acme-ops", "#avatar-acme-ops"),  # stated limit: unquoted id embeds it
    ("qa@acme.io", "a[href='/u/qa%40acme.io']", "a[href='/u/qa%40acme.io']"),  # stated limit: encoded
    ("jane", "id=jane_doe", "id=jane_doe"),
    ("jane", "id=Jane", "id=Jane"),
])
def test_a_locator_swaps_the_value_as_a_whole_word_inside_a_quote_or_as_the_whole_id(value, locator, expected):
    entry = _found(locator)
    assert _swap(value, entry)["best_locator"] == expected
    assert _swap(value, entry)["all_locators"] == [{"type": "css", "locator": expected}]


# ─── dropdown record tier: a secret value inside option_locator drops it, inside read_locator empties it ─────

def test_a_secret_inside_option_locator_drops_it_and_option_typed():
    entry = _found(option_locator='role=option[name="Germany (alice)"]', option_typed=True, read_locator='[id="x"]')
    out = _swap("alice", entry)
    assert "option_locator" not in out and "option_typed" not in out
    assert out["read_locator"] == '[id="x"]'


def test_a_secret_inside_read_locator_empties_it():
    entry = _found(option_locator='role=option[name="Germany"]', option_typed=False,
                   read_locator='text="Signed in as alice"')
    out = _swap("alice", entry)
    assert out["read_locator"] == ""
    assert out["option_locator"] == 'role=option[name="Germany"]' and out["option_typed"] is False


def test_a_secret_inside_both_recorded_locators_drops_the_option_and_empties_the_read():
    entry = _found(option_locator='role=option[name="Germany (alice)"]', option_typed=True,
                   read_locator='text="Signed in as alice"')
    out = _swap("alice", entry)
    assert "option_locator" not in out and "option_typed" not in out
    assert out["read_locator"] == ""


def test_a_secret_inside_read_locator_makes_the_read_after_the_pick_not_found():
    # Dropping the key reused the opener's pre-pick locator (id=x) for the read, shipped as found.
    entry = _found(option_locator='role=option[name="Germany"]', option_typed=False,
                   read_locator='text="Signed in as alice"')
    out = _swap("alice", entry)
    _, choose, check = merge_locators(TestRecordedDropdown.PLAN, {1: "elem_2", 2: "elem_2"}, {"elem_2": out})
    assert choose["found"] is True and choose["option_locator"] == 'role=option[name="Germany"]'
    assert check["found"] is False and "locator" not in check


def test_a_secret_inside_read_locator_drops_its_read_stability():
    # read_stability described the emptied locator; bs itself sends it only beside a non-empty read_locator.
    entry = _found(option_locator='role=option[name="Germany"]', option_typed=False,
                   read_locator='text="Signed in as alice"', read_stability="positional")
    out = _swap("alice", entry)
    assert out["read_locator"] == ""
    assert "read_stability" not in out
    _, _, check = merge_locators(TestRecordedDropdown.PLAN, {1: "elem_2", 2: "elem_2"}, {"elem_2": out})
    assert check["found"] is False
    assert "stability" not in check


def test_no_secret_in_the_read_locator_keeps_read_stability():
    entry = _found(option_locator='role=option[name="Germany (alice)"]', option_typed=True,
                   read_locator='[id="x"]', read_stability="positional")
    out = _swap("alice", entry)
    assert out["read_locator"] == '[id="x"]'
    assert out["read_stability"] == "positional"


@pytest.mark.parametrize("typed", [("elem_1",), ("elem_2",)])  # typed elsewhere, or this element's own value
@pytest.mark.parametrize("key", ["option_label", "page_text", "a_key_of_a_later_browser_service"])
def test_a_text_of_the_page_with_a_stored_value_is_dropped(key, typed, caplog):
    entry = _found(tab=1, page_count=3, **{key: "Signed in as alice!"})
    with caplog.at_level(logging.INFO, logger="src.backend.crew_ai.element_identification"):
        assert _swap("alice", entry, typed=typed) == _found(tab=1, page_count=3)
    assert f"{key} (signal: page-text-secret)" in caplog.text and "alice" not in caplog.text
    # a part of a word, another letter case (the stated limits of every swap), and no value at all
    for text in ("Signed in as alice2", "Signed in as Alice", "Saved"):
        assert _swap("alice", _found(**{key: text}), typed=typed)[key] == text


def test_the_hover_above_a_click_names_a_stored_value_like_the_click():
    # hover_first is an address, no text of the page: dropped, the test clicks a cross that nobody sees
    cross = "xpath=//li[contains(., '%s')]//button"
    out = _swap("alice", _found(cross % "alice", hover_first=cross % "alice" + " >> xpath=ancestor::*[1]"), typed=("elem_9",))
    assert out["hover_first"] == out["best_locator"] + " >> xpath=ancestor::*[1]" and "alice" not in str(out)


def test_a_label_with_a_stored_value_never_reaches_the_plan(signed_in):
    plan = [OPEN, _step("Fill Text", "user field", "{{PW}}"), _step("Select Options By", "account dropdown", "Main")]
    answer = {"status": "success", "locator_mapping": {"elem_1": _found("id=user"), "elem_2": _found("id=acc", option_label=f"Main {_MARKER}")}}
    with patch(f"{_SECRETS}.org_of", return_value="org-1"), patch(f"{_SECRETS}.get_values", return_value={"PW": _MARKER}):
        out = identify_elements(plan, "log in and pick Main", run_tool=lambda *a, **k: answer)
    assert _MARKER not in str(out) and out["steps"][2]["value"] == "Main"


@pytest.mark.parametrize("typed", [("elem_1",), ("elem_2",)])
def test_the_browser_ais_own_step_swaps_a_stored_value_the_fields_own_too(typed):
    own = {"action": "click", "instead_of": "press Enter", "best_locator": 'text="Go on as alice"', "stability": "stable",
           "element_info": {"tagName": "button", "className": "btn alice"}}
    out = _swap("alice", _found(own_step=own), typed=typed)
    assert out["own_step"] == {**own, "best_locator": f'text="Go on as {_REF}"', "element_info": {"tagName": "button", "className": f"btn {_REF}"}}
    for other in (None, "click", {"action": "none", "instead_of": "press Enter"}):
        assert _swap("alice", _found(own_step=other), typed=typed)["own_step"] == other


def test_no_secret_in_the_new_keys_keeps_them_unchanged():
    entry = _found(option_locator='role=option[name="Germany"]', option_typed=True, read_locator="")
    out = _swap("alice", entry)
    assert (out["option_locator"], out["option_typed"], out["read_locator"]) == (
        'role=option[name="Germany"]', True, "")


# PR #209: the element's OWN secret (plan value exactly `{{PIN}}`) inside a recorded locator drops it too;
# its other fields stay unswapped (link_secret_fields owns that field).

def test_the_elements_own_secret_inside_option_locator_drops_it_and_option_typed():
    entry = _found('role=combobox[name="1234"]', option_locator='role=option[name="1234"]', option_typed=True,
                   read_locator='[id="x"]')
    out = _swap("1234", entry, name="PIN", typed=("elem_2",))
    assert "option_locator" not in out and "option_typed" not in out
    assert out["read_locator"] == '[id="x"]'
    assert out["best_locator"] == 'role=combobox[name="1234"]'
    assert out["all_locators"] == [{"type": "css", "locator": 'role=combobox[name="1234"]'}]


def test_the_elements_own_secret_inside_read_locator_empties_it():
    entry = _found('role=combobox[name="1234"]', option_locator='role=option[name="Germany"]', option_typed=False,
                   read_locator='text="PIN 1234"')
    out = _swap("1234", entry, name="PIN", typed=("elem_2",))
    assert out["read_locator"] == ""
    assert out["option_locator"] == 'role=option[name="Germany"]' and out["option_typed"] is False
    assert out["best_locator"] == 'role=combobox[name="1234"]'


def test_the_elements_own_recorded_locators_without_its_secret_stay():
    entry = _found(option_locator='role=option[name="Germany"]', option_typed=True, read_locator='[id="x"]')
    assert _swap("1234", entry, name="PIN", typed=("elem_2",)) == entry


def test_a_value_as_whole_word_swaps_in_every_quoted_part_not_the_unquoted_ones():
    out = _swap("a", _found("a:has-text('a') >> text=\"a b\" >> a"))
    assert out["best_locator"] == f"a:has-text('{_REF}') >> text=\"{_REF} b\" >> a"


def test_strategy_swaps_the_whole_word_anywhere_but_not_inside_a_word():
    entry = _found("#nav")
    entry["all_locators"] = [{"locator": "#nav", "strategy": "Semantic class CSS (.acme-ops)"},
                             {"locator": "#nav", "strategy": "Semantic class CSS (.acme-opsx)"},
                             {"locator": "#nav"}]
    out = _swap("acme-ops", entry)["all_locators"]
    assert [l.get("strategy") for l in out] == [f"Semantic class CSS (.{_REF})",
                                                "Semantic class CSS (.acme-opsx)", None]
    assert [l["locator"] for l in out] == ["#nav"] * 3


def test_class_names_and_select_id_swap_only_a_whole_token():
    entry = _found("#nav", select_id="acme-ops")
    entry["element_info"] = {"className": "nav-user acme-ops", "parentClassName": "acme-ops-wrap",
                             "tagName": "acme-ops"}
    out = _swap("acme-ops", entry)
    assert out["element_info"] == {"className": f"nav-user {_REF}", "parentClassName": "acme-ops-wrap",
                                   "tagName": "acme-ops"}
    assert out["select_id"] == _REF
    assert _swap("acme-ops", _found("#nav", select_id="acme-ops-2"))["select_id"] == "acme-ops-2"


def test_a_not_found_entry_keeps_its_text():
    entry = {"found": False, "error": f"no element near {_MARKER}", "best_locator": f"id={_MARKER}"}
    assert _swap(_MARKER, entry) == entry


def test_bs_vocabulary_and_other_keys_never_swap():
    entry = _found("#nav", status=None, stability="stable", read_stability="input", changed_by_action="input")
    for value in ("input", "stable", "found", "element_type", "id"):
        out = _swap(value, entry)
        assert out["element_type"] == "input" and out["found"] is True
        assert out["stability"] == "stable" and out["read_stability"] == "input" and out["changed_by_action"] == "input"
        assert out["element_info"]["tagName"] == "input"
        assert set(out) == set(entry)


def test_the_typing_element_is_skipped_for_its_own_name_only():
    other = {"id": "elem_3", "value": "{{USER}}"}
    entry = _found(f"css=input[value='{_MARKER}']")
    elements = [{"id": "elem_1", "value": "{{PW}}"}, other]
    mapping = {"elem_1": entry, "elem_3": entry, "elem_4": entry}
    out = _swap_values_back({"locator_mapping": mapping}, {_MARKER: "{{PW}}"}, elements)["locator_mapping"]
    assert out["elem_1"] == entry  # types {{PW}}: skipped
    assert out["elem_3"]["best_locator"] == f"css=input[value='{_REF}']"  # types {{USER}}: PW swaps
    assert out["elem_4"]["best_locator"] == f"css=input[value='{_REF}']"


def test_the_typing_element_match_reads_braces_and_case_like_the_plan_does():
    entry = _found(f"id={_MARKER}")
    out = _swap(_MARKER, entry, typed=())  # nothing typed under this name: swaps
    assert out["best_locator"] == f"id={_REF}"
    elements = [{"id": "elem_2", "value": "{{ pw }}"}]
    response = {"locator_mapping": {"elem_2": entry}}
    assert _swap_values_back(response, {_MARKER: "{{PW}}"}, elements)["locator_mapping"]["elem_2"] == entry


def test_swap_returns_new_entries_and_never_changes_bs_dicts():
    entry = _found("text='put'")
    snapshot = repr(entry)
    response = {"status": "success", "extra": [1], "locator_mapping": {"elem_2": entry}}
    out = _swap_values_back(response, {"put": "{{PW}}"}, [])
    assert repr(entry) == snapshot
    assert out["locator_mapping"]["elem_2"] is not entry
    assert out["status"] == "success" and out["extra"] == [1]


def test_swap_with_nothing_to_swap_or_a_bad_answer_returns_the_response_as_it_is():
    entry = _found("text='put'")
    response = {"locator_mapping": {"elem_2": entry}}
    assert _swap_values_back(response, {}, []) is response
    assert _swap_values_back({"locator_mapping": None}, {"put": "{{PW}}"}, []) == {"locator_mapping": None}
    assert _swap_values_back({}, {"put": "{{PW}}"}, []) == {}
    bad = {"locator_mapping": {"e": "text", "f": None, "g": {"found": True}}}
    assert _swap_values_back(bad, {"put": "{{PW}}"}, []) == bad


@pytest.mark.parametrize("value", ["1", "a", "elem", "found", "status", "locator", "input", "id"])
def test_a_short_or_common_value_keeps_all_twelve_elements_and_the_answer_shape(value):
    ids = [f"elem_{n}" for n in range(1, 13)]
    mapping = {i: _found(f"id=field-{chr(96 + n)}") for n, i in enumerate(ids, 1)}
    response = {"status": "success", "locator_mapping": mapping}
    out = _swap_values_back(response, {value: "{{PW}}"}, [{"id": "elem_1", "value": "{{PW}}"}])
    assert out["status"] == "success"
    assert list(out["locator_mapping"]) == ids
    assert sum(1 for i in ids if out["locator_mapping"][i]["found"]) == 12
    assert all(out["locator_mapping"][i]["element_type"] == "input" for i in ids)


def test_runner_exception_with_a_value_logs_type_and_masked_text_without_traceback(signed_in, caplog):
    with caplog.at_level(logging.ERROR, logger="src.backend.crew_ai.element_identification"):
        out = _run(_pw_elements(), RuntimeError(f"bad request value={_MARKER}"), {"PW": _MARKER})[0]
    assert out == {}
    assert _MARKER not in caplog.text
    assert "RuntimeError" in caplog.text and "***" in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    assert "Traceback" not in caplog.text


def test_runner_exception_without_secrets_keeps_the_traceback_log(caplog):
    structlog.contextvars.clear_contextvars()
    with caplog.at_level(logging.ERROR, logger="src.backend.crew_ai.element_identification"):
        out, _ = _fetch_locator_mapping(
            [{"id": "e", "value": "shoes"}], "u", "q",
            lambda e, u, q: (_ for _ in ()).throw(RuntimeError("boom")))
    assert out == {}
    records = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(records) == 1 and records[0].exc_info is not None
    assert records[0].getMessage().startswith("batch_browser_automation raised — steps fall back")


def test_default_run_tool_forwards_the_map():
    tool = Mock()
    els = _pw_elements()
    with patch.object(element_identification, "_batch_tool", tool):
        _default_run_tool(els, "u", "q", secrets={"PW": "x-made-up-1"})
        _default_run_tool(els, "u", "q")
    assert tool._run.call_args_list[0].kwargs == {
        "elements": els, "url": "u", "user_query": "q", "secrets": {"PW": "x-made-up-1"}}
    assert tool._run.call_args_list[1].kwargs == {
        "elements": els, "url": "u", "user_query": "q", "secrets": None}


# ─── #166: the plan's typing steps on found fields, kept beside the steps ────

def _merged_input(keyword, value, locator="id=p", found=True):
    step = {"step_description": "s", "keyword": keyword, "element_description": "field", "value": value,
            "found": found}
    if locator is not None:
        step["locator"] = locator
    return step


def test_secret_fields_list_every_typing_step_on_a_found_field_in_plan_order():
    merged = [OPEN, _merged_input("Fill Text", "standard_user", "id=user-name"),
              _merged_input("Input Text", "{{ sauce_password }}", "input[placeholder='Password']"),
              _merged_input("Click", None, "id=login-button"), CLOSE]
    assert secret_fields(merged) == (
        ("id=user-name", None), ("input[placeholder='Password']", "SAUCE_PASSWORD"))


def test_secret_fields_are_empty_without_a_secret_typing_step():
    assert secret_fields([OPEN, _merged_input("Fill Text", "standard_user")]) == ()
    assert secret_fields([]) == ()


@pytest.mark.parametrize("step", [
    _merged_input("Fill Text", "{{PW}}", locator=None, found=False),
    _merged_input("Fill Text", "pre-{{PW}}"),
    _merged_input("Press Keys", "{{PW}}"),
    _merged_input("Get Text", "{{PW}}"),
], ids=["not found", "inside longer text", "press keys", "a read"])
def test_a_step_that_is_not_an_exact_secret_typed_into_a_found_field_gives_no_field(step):
    assert secret_fields([OPEN, step]) == ()


def test_identify_elements_returns_the_fields_beside_the_steps():
    structlog.contextvars.clear_contextvars()  # no user: the stored value is never looked up
    steps = [OPEN, _step("Fill Text", description="password field", value="{{PW}}"), CLOSE]
    result = identify_elements(
        steps, "type {{PW}} on https://example.com",
        run_tool=lambda e, u, q: {"status": "success",
                                  "locator_mapping": {"elem_1": _mapping_entry(locator="id=password")}})
    assert result["secret_fields"] == (("id=password", "PW"),)
    assert result["steps"][1]["value"] == "{{PW}}"  # the steps themselves are unchanged


# ─── #229: a plan Fill Secret / Type Secret step is typed as Fill Text / Type Text ──

_PLAIN_SIGNAL = "(signal: plan-secret-keyword-plain)"


def _plain_signal(old, new):
    return (f"Plan step keyword {old!r} typed as {new!r}: a plan value is never a stored secret (#229) "
            f"{_PLAIN_SIGNAL}")


def _typing_run(steps, caplog):
    """identify_elements with a runner that finds element n at `id=f<n>`; no user, so no stored-value lookup."""
    structlog.contextvars.clear_contextvars()
    sent = []

    def run_tool(elements, url, user_query):
        sent.append(elements)
        return {"status": "success", "locator_mapping": {
            e["id"]: _mapping_entry(locator=f"id=f{n}") for n, e in enumerate(elements, 1)}}

    with caplog.at_level(logging.INFO, logger=_EI_LOGGER):
        result = identify_elements(steps, "type it on https://example.com", run_tool=run_tool)
    signals = [r.getMessage() for r in caplog.records if r.name == _EI_LOGGER and _PLAIN_SIGNAL in r.getMessage()]
    return result, sent, signals


@pytest.mark.parametrize("keyword,expected", [
    ("Fill Secret", "Fill Text"), ("Type Secret", "Type Text"), ("fill  SECRET", "Fill Text"),
    (None, None), ("", None), ("Fill Text", None), ("Type Text", None), ("Input Password", None),
])
def test_plain_typing_keyword(keyword, expected):
    assert plain_typing_keyword(keyword) == expected


def test_a_fill_secret_step_with_a_plain_value_is_typed_as_fill_text(caplog):
    step = _step("Fill Secret", description="password field", value="secret_sauce",
                 loop_type="FOR", loop_source="rows")
    result, sent, signals = _typing_run([OPEN, step, CLOSE], caplog)
    typed = result["steps"][1]
    assert {key: typed[key] for key in step} == {**step, "keyword": "Fill Text"}  # nothing else changes
    assert [e["action"] for e in sent[0]] == ["input"]  # browser-service is asked the same as before
    assert signals == [_plain_signal("Fill Secret", "Fill Text")]


def test_a_type_secret_step_is_typed_as_type_text(caplog):
    result, _, signals = _typing_run(
        [OPEN, _step("Type Secret", description="password field", value="secret_sauce"), CLOSE], caplog)
    assert result["steps"][1]["keyword"] == "Type Text"
    assert result["steps"][1]["value"] == "secret_sauce"
    assert signals == [_plain_signal("Type Secret", "Type Text")]


def test_a_fill_secret_step_naming_a_stored_secret_still_yields_its_secret_field(caplog):
    result, _, signals = _typing_run(
        [OPEN, _step("Fill Secret", description="password field", value="{{PWD}}"), CLOSE], caplog)
    assert result["steps"][1]["keyword"] == "Fill Text"
    assert result["steps"][1]["value"] == "{{PWD}}"
    assert result["secret_fields"] == (("id=f1", "PWD"),)
    assert signals == [_plain_signal("Fill Secret", "Fill Text")]


def test_a_spacing_and_case_variant_is_typed_as_fill_text(caplog):
    result, _, signals = _typing_run(
        [OPEN, _step("fill  SECRET", description="password field", value="secret_sauce"), CLOSE], caplog)
    assert result["steps"][1]["keyword"] == "Fill Text"
    assert signals == [_plain_signal("fill  SECRET", "Fill Text")]


def test_plain_typing_steps_are_left_alone_and_log_nothing(caplog):
    steps = [OPEN, _step("Fill Text", description="user field", value="standard_user"),
             _step("Input Text", description="search box", value="shoes"),
             _step("Type Text", description="note field", value="hello"), CLOSE]
    result, _, signals = _typing_run(steps, caplog)
    assert [s["keyword"] for s in result["steps"]] == [
        "Open Browser", "Fill Text", "Input Text", "Type Text", "Close Browser"]
    assert signals == []


def test_a_planned_step_model_is_typed_too(caplog):
    from src.backend.crew_ai.tasks import PlannedStep
    steps = [
        PlannedStep(step_description="open", keyword="Open Browser", value="https://example.com"),
        PlannedStep(step_description="type", keyword="Fill Secret",
                    element_description="password field", value="secret_sauce"),
    ]
    result, _, signals = _typing_run(steps, caplog)
    assert result["steps"][1]["keyword"] == "Fill Text"
    assert result["steps"][1]["value"] == "secret_sauce"
    assert signals == [_plain_signal("Fill Secret", "Fill Text")]


# ─── a key press that names no element goes to the field the step before it typed into ──

_KEY_SIGNAL = "(signal: plan-key-element)"


def _key_run(*steps, caplog):
    """The steps handed to the assembler (without OPEN), the elements sent to browser-service, and the signal lines."""
    result, sent, _ = _typing_run([OPEN, *steps], caplog)
    lines = [r.getMessage() for r in caplog.records if _KEY_SIGNAL in r.getMessage()]
    return result, result["steps"][1:], sent[0] if sent else [], lines


@pytest.mark.parametrize("before", [
    FILL, _step("Input Text", description="search box", value="milk"), _step("Type Text", description="search box", value="milk"),
])
@pytest.mark.parametrize("keyword", ["Press Keys", "Press Key", "press  KEYS"])
def test_a_key_that_names_no_element_goes_to_the_field_typed_into_before(before, keyword, caplog):
    press = _step(keyword, value="Enter")
    result, steps, elements, lines = _key_run(before, press, caplog=caplog)
    assert len(elements) == 1 and elements[0]["then"] == ["press Enter"]
    assert steps[1] == {**steps[1], "keyword": keyword, "value": "Enter", "found": True, "locator": "id=f1",
                        "element_description": before["element_description"]}
    assert result["not_found"] == [] and result["summary"] == {"total_elements": 1, "found": 1, "not_found": 0}
    assert len(lines) == 1
    assert "element_description" not in press  # the caller's plan stays as it is


def test_several_keys_in_a_row_go_to_the_same_element(caplog):
    _, steps, elements, lines = _key_run(FILL, _key("ArrowDown"), _key("Enter"), caplog=caplog)
    assert [s["locator"] for s in steps] == ["id=f1"] * 3
    assert elements[0]["then"] == ["press ArrowDown", "press Enter"]
    assert len(lines) == 2


def test_a_key_that_names_its_element_keeps_it(caplog):
    _, steps, _, lines = _key_run(FILL, _key("Enter", "password field"), caplog=caplog)
    assert (steps[1]["element_description"], steps[1]["locator"]) == ("password field", "id=f2")
    assert lines == []


@pytest.mark.parametrize("before", [
    [],
    [_step("New Page", value="https://example.com/b")],
    [FILL, _step("Go To", value="https://example.com/b")],
    [FILL, _step("Keyboard Key", value="press    Tab")],
    [FILL, _step("Should Be True", condition_expression="$price < 9999")],
    [_step("Click")],                                              # names no element itself
    [FILL, _key("Tab", "search box")],                             # Tab moves on to the next field
    [FILL, _key("Shift+Tab")],
    [FILL, _key("Tab    Enter", "search box")],
    [CLICK],                                                       # it may have opened a dialog that took the focus
    [CLICK, _key("Escape")],
    [_step("Check Checkbox", description="terms checkbox")],
    [_step("Check Element Visibility", description="cart count")],
    [_step("Select Options By", description="country dropdown", value="label    India")],
    [FILL, _step("Get Text", description="cart count")],           # only read: the focus is elsewhere
    [_step("Hover", description="account menu")],                  # only the mouse is there
    [_step("Upload File By Selector", description="file field", value="C:/a.txt")],  # a key opens the native dialog
    [_step("Double Click Element", description="add button")],     # a keyword this module does not know
], ids=lambda steps: steps[-1]["keyword"] + str(steps[-1].get("value") or "") if steps else "no step")
def test_any_other_key_without_an_element_stays_without_one(before, caplog):
    result, steps, _, lines = _key_run(*before, _key("Enter"), caplog=caplog)
    assert steps[-1]["found"] is False
    assert "locator" not in steps[-1] and "element_description" not in steps[-1]
    assert {"cause": "no_description", "keyword": "Press Keys"} in result["not_found"]
    assert len(lines) == (1 if before and before[-1].get("value") == "Shift+Tab" else 0)


def test_the_line_about_the_key_never_holds_a_value(caplog):
    _, _, _, lines = _key_run(_step("Fill Text", description="password field", value="hunter2"), _key("hunter2"), caplog=caplog)
    assert len(lines) == 1 and "hunter2" not in caplog.text


class TestRobotCell:
    """The four-part Robot escaping rule (design 4.5). `typed=True` rows are the `v2` output of
    bench/private/dropdown/stress/make_controls.js on its `VALS`; a locator cell is `v1(css(s))`."""

    VALS = [
        'role=option[name="O\'Brien \\"Q\\""]', 'role=option[name="$5 \\\\ Plan"]', 'text="${price}"',
        'text="@{a} &{b} %{HOME}"', "#1 Choice", "delay=5", "input=x", "a\\nb", "Price: $5{x}", "naïve – € 5",
    ]
    TYPED = [
        'role\\=option[name="O\'Brien \\\\"Q\\\\""]', 'role\\=option[name="$5 \\\\\\\\ Plan"]', 'text\\="\\${price}"',
        'text\\="\\@{a} \\&{b} \\%{HOME}"', "\\#1 Choice", "delay\\=5", "input\\=x", "a\\\\nb", "Price: $5{x}", "naïve – € 5",
    ]
    LOCATOR = [
        'role=option[name="O\'Brien \\\\"Q\\\\""]', 'role=option[name="$5 \\\\\\\\ Plan"]', 'text="\\${price}"',
        'text="\\@{a} \\&{b} \\%{HOME}"', "css=#1 Choice", "delay=5", "input=x", "a\\\\nb", "Price: $5{x}", "naïve – € 5",
    ]

    @pytest.mark.parametrize("raw,expected", list(zip(VALS, TYPED)))
    def test_typed_value_equals_the_stress_v2_output(self, raw, expected):
        assert robot_cell(raw, typed=True) == expected

    @pytest.mark.parametrize("raw,expected", list(zip(VALS, LOCATOR)))
    def test_locator_gets_parts_1_to_3_only(self, raw, expected):
        assert robot_cell(raw) == expected

    def test_dot_locator_gets_css_prefix_and_a_typed_dot_does_not(self):
        assert robot_cell(".opt") == "css=.opt"
        assert robot_cell(".5 off", typed=True) == ".5 off"

    # Robot's space-separated format splits a cell on 2+ spaces or a tab (PR #211 review).
    @pytest.mark.parametrize("raw,expected", [
        ('css=[data-label="New  York"]', 'css=[data-label="New ${SPACE}York"]'),
        ("a   b", "a ${SPACE}${SPACE}b"),
        ("New York", "New York"),
        ("a\tb", "a\\tb"),
        ("a\nb", "a\\nb"),
        ("a\rb", "a\\rb"),
        ("${x}  y", "\\${x} ${SPACE}y"),
        ("a\\tb", "a\\\\tb"),
        # Robot reads `${SPACE}[USD]` as an item access of ${SPACE}
        ('text="Total  [USD]"', 'text="Total ${SPACE}\\[USD]"'),
        ("a  \\[b]", "a ${SPACE}\\\\[b]"),
        ("${SPACE}[1]", "\\${SPACE}\\[1]"),  # a literal ${SPACE} is escaped like any `${`
    ])
    def test_whitespace_robot_would_split_or_lose_is_encoded(self, raw, expected):
        assert robot_cell(raw) == expected

    def test_a_typed_value_gets_the_same_whitespace_encoding(self):
        assert robot_cell("x  y", typed=True) == "x ${SPACE}y"


class TestExpandRecordedChoices:
    OPENER = _step("Select Options By", description="ship dropdown", value="Germany",
                   locator="css=#ship", found=True, element_type="div", dropdown_framework="react-select",
                   select_id="ship", stability="stable", option_locator='role=option[name="Germany"]',
                   option_typed=False)

    def test_not_typed_choice_becomes_two_clicks(self):
        steps, cells = expand_recorded_choices([OPEN, self.OPENER])
        assert steps[0] == OPEN
        opener, option = steps[1:]
        assert (opener["keyword"], opener["locator"], opener["found"]) == ("Click", "css=#ship", True)
        assert "value" not in opener
        assert (option["keyword"], option["locator"], option["found"]) == ("Click", 'role=option[name="Germany"]', True)
        assert "value" not in option
        assert cells == ['role=option[name="Germany"]']

    def test_typed_choice_becomes_four_steps_with_select_all_and_the_escaped_value(self):
        typed = {**self.OPENER, "value": "#1 Choice", "option_typed": True, "option_locator": "text=#1 Choice"}
        steps, cells = expand_recorded_choices([typed])
        assert [s["keyword"] for s in steps] == ["Click", "Keyboard Key", "Keyboard Input", "Click"]
        shared = {"step_description": typed["step_description"], "element_description": "ship dropdown"}
        # Both keyboard steps act on the focused opener; a locator would bind to Browser's `action` argument
        assert "locator" not in steps[1] and "locator" not in steps[2]
        assert steps[1] == {**shared, "found": True, "keyword": "Keyboard Key", "value": "press    ControlOrMeta+A"}
        assert steps[2] == {**shared, "found": True, "keyword": "Keyboard Input", "value": "insertText    \\#1 Choice"}
        assert steps[0]["keyword"] == "Click" and steps[0]["locator"] == "css=#ship" and "value" not in steps[0]
        assert steps[3]["locator"] == "text=#1 Choice"
        assert cells == ["text=#1 Choice"]

    @pytest.mark.parametrize("typed", [False, None, "missing"])
    def test_untyped_choice_gets_no_select_all_key(self, typed):
        step = dict(self.OPENER)
        if typed == "missing":
            del step["option_typed"]
        else:
            step["option_typed"] = typed
        assert [s["keyword"] for s in expand_recorded_choices([step])[0]] == ["Click", "Click"]

    def test_option_locator_is_escaped_and_prefixed_for_a_dot_start(self):
        step = {**self.OPENER, "option_locator": ".opt ${x}"}
        steps, cells = expand_recorded_choices([step])
        assert steps[1]["locator"] == "css=.opt \\${x}" and cells == ["css=.opt \\${x}"]

    def test_every_step_keeps_its_descriptions_and_drops_the_dropdown_fields(self):
        typed = {**self.OPENER, "option_typed": True}
        for step in expand_recorded_choices([typed])[0]:
            assert step["step_description"] == self.OPENER["step_description"]
            assert step["element_description"] == "ship dropdown"
            assert step["found"] is True
            for key in ("element_type", "dropdown_framework", "select_id", "option_locator", "option_typed"):
                assert key not in step

    def test_conditions_ride_every_expanded_step(self):
        step = {**self.OPENER, "condition_type": "IF", "condition_value": "x"}
        assert all(s["condition_type"] == "IF" for s in expand_recorded_choices([step])[0])

    def test_step_without_option_locator_is_unchanged(self):
        native = _step("Select Options By", description="d", value="v", locator="css=#s", found=True, element_type="select")
        assert expand_recorded_choices([native]) == ([native], [])

    def test_a_read_step_is_unchanged(self):
        read = _step("Get Text", description="ship dropdown", locator='[id="x"]', found=True)
        steps, cells = expand_recorded_choices([self.OPENER, read])
        assert steps[-1] == read and len(steps) == 3 and cells == ['role=option[name="Germany"]']

    @pytest.mark.parametrize("raw,typed_cell", [
        ("label    Volvo", "insertText    Volvo"),
        ("Volvo  XC90", "insertText    Volvo XC90"),
        ("TEXT  Volvo  XC90", "insertText    Volvo XC90"),
        ("United States", "insertText    United States"),  # first token is not an RF prefix: kept
        ("label", "insertText    label"),  # single token: kept
    ])
    def test_typed_cell_is_what_bs_typed(self, raw, typed_cell):
        step = {**self.OPENER, "value": raw, "option_typed": True}
        assert expand_recorded_choices([step])[0][2]["value"] == typed_cell

    PREV_CLICK = _step("Click", description="ship dropdown", locator="css=#ship", found=True)

    def test_opener_click_is_skipped_after_a_click_on_the_same_locator(self):
        steps, _ = expand_recorded_choices([self.PREV_CLICK, self.OPENER])
        assert [(s["keyword"], s["locator"]) for s in steps] == [
            ("Click", "css=#ship"), ("Click", 'role=option[name="Germany"]')]

    def test_typed_opener_click_is_skipped_after_a_click_on_the_same_locator(self):
        typed = {**self.OPENER, "option_typed": True}
        steps, _ = expand_recorded_choices([self.PREV_CLICK, typed])
        assert [s["keyword"] for s in steps] == ["Click", "Keyboard Key", "Keyboard Input", "Click"]

    @pytest.mark.parametrize("keyword", ["Click", "Click Element", "Click Button", "Click Link", "click  element"])
    def test_opener_click_is_skipped_after_any_plain_click_alias_on_the_same_locator(self, keyword):
        prev = {**self.PREV_CLICK, "keyword": keyword}
        steps, _ = expand_recorded_choices([prev, self.OPENER])
        assert [(s["keyword"], s["locator"]) for s in steps] == [
            (keyword, "css=#ship"), ("Click", 'role=option[name="Germany"]')]

    @pytest.mark.parametrize("keyword", ["Check Checkbox", "Uncheck Checkbox", "Press Keys", "Press Key"])
    def test_opener_click_is_kept_after_a_non_plain_click_on_the_same_locator(self, keyword):
        prev = {**self.PREV_CLICK, "keyword": keyword}
        steps, _ = expand_recorded_choices([prev, self.OPENER])
        assert [(s["keyword"], s["locator"]) for s in steps] == [
            (keyword, "css=#ship"), ("Click", "css=#ship"), ("Click", 'role=option[name="Germany"]')]

    def test_opener_click_is_kept_after_a_click_on_another_locator(self):
        other = {**self.PREV_CLICK, "locator": "css=#other"}
        steps, _ = expand_recorded_choices([other, self.OPENER])
        assert [s["keyword"] for s in steps] == ["Click", "Click", "Click"]

    def test_opener_click_is_kept_after_a_non_click_or_not_found_click(self):
        assert len(expand_recorded_choices([OPEN, self.OPENER])[0]) == 3
        lost = {**self.PREV_CLICK, "found": False}
        assert len(expand_recorded_choices([lost, self.OPENER])[0]) == 3

    def test_input_is_not_mutated(self):
        before = dict(self.OPENER)
        expand_recorded_choices([self.OPENER])
        assert self.OPENER == before

    def test_expanded_steps_route_no_dropdown_template(self):
        from src.backend.crew_ai.tasks import select_conditional_blocks
        typed = {**self.OPENER, "option_typed": True}
        steps, _ = expand_recorded_choices([typed])
        assert "DROPDOWN_HANDLING" in select_conditional_blocks([typed])
        assert "DROPDOWN_HANDLING" not in select_conditional_blocks(steps)


class TestIdentifyElementsExpandsRecordedChoices:
    CHOOSE = _step("Select Options By", description="ship dropdown", value="Germany")
    CHECK = _step("Get Text", description="ship dropdown")

    def _run(self, entry):
        return identify_elements([OPEN, self.CHOOSE, self.CHECK], "q", run_tool=lambda *a, **k: {
            "success": True, "locator_mapping": {"elem_1": entry}})

    def test_steps_are_expanded_and_option_cells_returned(self):
        entry = _mapping_entry(locator="css=#ship", option_locator='role=option[name="Germany"]',
                               option_typed=False, read_locator='[id="x"]')
        result = self._run(entry)
        assert [s["keyword"] for s in result["steps"]] == ["Open Browser", "Click", "Click", "Get Text"]
        assert result["option_cells"] == ['role=option[name="Germany"]']
        assert result["steps"][3]["locator"] == '[id="x"]'

    def test_counts_and_not_found_still_see_the_planners_steps(self):
        entry = _mapping_entry(locator="css=#ship", option_locator="text=Germany", read_locator='[id="x"]')
        result = self._run(entry)
        assert result["summary"] == {"total_elements": 1, "found": 1, "not_found": 0}
        assert result["not_found"] == []

    def test_native_select_has_no_option_cells(self):
        result = self._run(_mapping_entry(locator="css=#ship"))
        assert result["option_cells"] == []
        assert [s["keyword"] for s in result["steps"]] == ["Open Browser", "Select Options By", "Get Text"]


# ─── the request's own address opens the test ────────────────────────────────

class TestTheRequestsAddressIsOpened:
    """A plan that spoilt the request's one address gets it back before the browser starts; every other address stays."""

    CLICK = _step("Click", description="Solutions link")
    # two real plans: the model made an address up out of the request's
    PROXY = "https://demoqa.com/webtablesproxy?url=https://demoqa.com/webtables"
    TRACKED = "https://nutronsystems.com/customer-hub/solutions/oem/index.html?utm_source=chatgpt.com/search?q=https://nutronsystems.com/&x=1"

    def _opened(self, request, *plan):
        """(the address browser-service gets, the values of the plan's opening steps)"""
        run_tool = Mock(return_value={"status": "success", "locator_mapping": {"elem_1": _mapping_entry()}})
        steps = identify_elements([*plan, self.CLICK], request, run_tool=run_tool)["steps"]
        return run_tool.call_args.args[1], [step.get("value") for step in steps[:-1]]

    @pytest.mark.parametrize("request_text, address, wrong", [
        ('Go to https://demoqa.com/webtables, type "Cierra" in the search box, and verify the table rows only have data of Cierra',
         "https://demoqa.com/webtables", PROXY),
        ("Open https://nutronsystems.com/ then click on Solutions from the top right and then click on OEM Solution",
         "https://nutronsystems.com/", TRACKED),
        ("Navigate to GitHub using url https://github.com/monkscode, and then get the name of the Pinned project",
         "https://github.com/monkscode", "https://github.com/monkscodeSpecialNote:"),
        ("1. Open the browser and go to https://x.test/a. 2. Click Solutions", "https://x.test/a", "https://x.test/aStep2"),
        ("Please visit (https://x.test/a) and click Solutions", "https://x.test/a", "https://x.test/a_and"),
        ("Search on https://x.test/a?tab=1#top for Solutions", "https://x.test/a?tab=1#top", "https://x.test/a?tab=1#topfor"),
    ])
    def test_a_spoilt_address_is_put_right(self, request_text, address, wrong, caplog):
        with caplog.at_level(logging.INFO):
            assert self._opened(request_text, _step("New Page", value=wrong)) == (address, [address])
        assert caplog.text.count("(signal: plan-address)") == 1

    SPOILT = "https://x.test/search?q=https://x.test/a"

    @pytest.mark.parametrize("words", [
        "Go to", "go  to\n", "Open", "Open the page", "Open the login page", "Open website", "Open the URL:", "Visit", "Navigate to",
        "Browse to", "Launch", "Load", "Please access", "On", "At", "With the link", "URL:", "", "1. ", "First, open up", "Going to ("])
    def test_words_that_open_the_address(self, words):
        assert self._opened(f"{words} https://x.test/a and click Solutions", _step("Go To", value=self.SPOILT))[1] == ["https://x.test/a"]

    @pytest.mark.parametrize("request_text, value", [
        ("Search for https://x.test/a on x.test", SPOILT),
        ("On x.test search for 'https://x.test/a' and click Solutions", SPOILT),
        ("Type https://x.test/a in the search box and click Solutions", SPOILT),
        ("Open x.test, enter the URL https://x.test/a and click Solutions", SPOILT),
        ("Check that Solutions opens https://x.test/a", SPOILT),
        ("Open x.test, click on https://x.test/a and click Solutions", SPOILT),
    ])
    def test_an_address_the_request_only_names_leaves_the_plan(self, request_text, value):
        assert self._opened(request_text, _step("Go To", value=value))[1] == [value]

    def test_only_the_first_opening_step_changes_and_its_words_follow(self):
        plan = [_step("New Browser", value="chromium"),
                _step("New Page", value="https://x.test/aStep, wait_until=load", step_description="Open https://x.test/aStep"),
                _step("Go To", value="https://x.test/cart")]
        steps = identify_elements([*plan, self.CLICK], "Open https://x.test/a and click Solutions", run_tool=Mock(return_value={}))["steps"]
        assert [step.get("value") for step in steps[:3]] == ["chromium", "https://x.test/a", "https://x.test/cart"]
        assert steps[1]["step_description"] == "Open https://x.test/a"

    @pytest.mark.parametrize("request_text, plan", [
        # the plan opens it: written another way
        ("Open https://x.test/ and click Solutions", ["https://x.test"]),
        ("Open https://x.test and click Solutions", ["https://x.test/index.html"]),
        ("Open HTTPS://X.test/shop/ and click Solutions", ["https://www.x.test/shop"]),
        ("Open http://x.test and click Solutions", ["https://x.test"]),
        ("Open https://x.test and click Solutions", ["x.test"]),
        ("Open https://x.test and click Solutions", ["https://y.test", "https://x.test"]),
        # another page of the site: a planner may go there at once, and leave the click out
        ("Open https://x.test and click Login", ["https://x.test/login"]),
        ("Open https://x.test/home and log in as bob", ["https://x.test/login"]),
        ("Open https://x.test and log in as bob", ["https://x.test/#/login"]),
        ("Open https://x.test and click Login", ["https://login.x.test"]),
        # the request names a page of the site in words
        ("Open https://x.test then go to the login page", ["https://x.test/login?next=https://x.test/"]),
        ("Open https://x.test then go to the login page", ["https://x.test/login"]),
        ("Open https://x.test, navigate to Pricing and click Solutions", ["https://x.test/pricing"]),
        ("Open https://x.test and check the products page", ["https://x.test/products"]),
        ("Open https://x.test and in /admin click Solutions", ["https://x.test/admin"]),
        ("Open https://app.x.test and open settings", ["https://login.app.x.test"]),
        # the user's address with something glued to it, or mistyped: the plan has it right
        ("Open \u201chttps://x.test/a\u201d and click Solutions", ["https://x.test/a"]),
        ("Open `https://x.test` and click Solutions", ["https://x.test"]),
        ("Open **https://x.test** and click Solutions", ["https://x.test"]),
        ("Open https://x.test,click Solutions", ["https://x.test"]),
        ("Open https://x.test.Click Solutions", ["https://x.test"]),
        ("Open https://www.flipkrat.com and click Solutions", ["https://www.flipkart.com"]),
        ("Open https://x.co and click Solutions", ["https://x.com"]),
        ("Open https://x.test/wiki/A_(b) and click Solutions", ["https://x.test/wiki/A_(b)"]),
        ("Open (https://x.test/a). Click Solutions", ["https://x.test/a"]),
        ("Open https://x.test and click Solutions", ["https://x.test:443"]),
        ("Open https://x.test and click Solutions", ["https://y.test"]),
        # the right one is opened too
        ("Open https://x.test/a and click Solutions", ["https://x.test/aStep", "https://x.test/a"]),
        # another site the request names in words
        ("Open https://x.test, then on Flipkart click Solutions", ["https://www.flipkart.com"]),
        ("Open https://x.test and compare it with my shop", ["https://my-shop.test"]),
        # no address, two addresses, a stored one
        ("Open x.test and click Solutions", ["https://y.test"]),
        ("Open https://x.test and https://z.test and click Solutions", ["https://y.test"]),
        ("Open https://x.test, click Solutions and compare it with shop.example.org", ["https://y.test"]),
        ("Open https://{{HOST}}/a and click Solutions", ["https://y.test"]),
        # an address the request does not start with: it may be a text to type or to check
        ("Search for https://x.test and click Solutions", ["https://y.test"]),
        ("Open the shop and check that the link opens https://x.test", ["https://shop.example"]),
        ("Open https://x.test and click Solutions", ["http://[broken"]),
    ])
    def test_every_other_plan_keeps_its_address(self, request_text, plan):
        assert self._opened(request_text, *(_step("Go To", value=value) for value in plan))[1] == plan


class TestTheAnswerToADialog:
    """The plan's dialog step reaches browser-service, so its browser answers as the test will (demo run w02)."""

    ASK = {"keyword": "Click", "element_description": "ask button"}
    READ = {"keyword": "Get Text", "element_description": "result text"}

    @staticmethod
    def dialogs(*steps):
        return [e.get("dialog") for e in build_elements([OPEN, *steps])[0]]

    @pytest.mark.parametrize("value, sent", [
        ("accept", {"action": "accept"}),
        ("Dismiss", {"action": "dismiss"}),
        ("action=accept", {"action": "accept"}),
        ("accept    prompt_input=Ann Lee", {"action": "accept", "text": "Ann Lee"}),
        ("action=accept prompt_input=Ann", {"action": "accept", "text": "Ann"}),
        ("accept, Ann", {"action": "accept", "text": "Ann"}),
        ("accept the dialog", None),
        ("accept    prompt_input={{NAME}}", None),
        ("accept    prompt_input=${name}", None),
        ("", None),
        (None, None),
    ])
    def test_the_words_of_the_step(self, value, sent):
        step = {"keyword": "Handle Future Dialogs", "value": value}
        assert self.dialogs(step, self.ASK, self.READ) == [sent, sent]

    def test_it_holds_until_the_next_one(self):
        yes, no = ({"keyword": "Handle Future Dialogs", "value": v} for v in ("accept", "dismiss"))
        other = {"keyword": "Click", "element_description": "delete button"}
        assert self.dialogs(self.READ, yes, self.ASK, no, other) == [
            {"action": "accept"}, {"action": "accept"}, {"action": "dismiss"}]

    def test_named_after_the_click(self):
        step = {"keyword": "Wait For Alert", "value": "dismiss"}
        assert self.dialogs(self.ASK, step, self.READ) == [{"action": "dismiss"}] * 2

    @pytest.mark.parametrize("first, own", [("accept", "dismiss"), ("dismiss", "accept    prompt_input=Ann")])
    def test_the_answer_named_right_after_a_click_beats_the_one_for_all_and_only_there(self, first, own):
        every = {"keyword": "Handle Future Dialogs", "value": first}
        one = {"keyword": "Wait For Alert", "value": own}
        other = {"keyword": "Click", "element_description": "delete button"}
        lasts, once = {"action": first}, self.dialogs(self.ASK, one)[0]
        assert once["action"] != first
        assert self.dialogs(every, self.ASK, one, other, self.READ) == [once, lasts, lasts]
        assert self.dialogs(every, other, self.READ, one, self.ASK)[0] == lasts  # not right after a click

    def test_a_second_click_on_the_element_does_not_change_the_first_ones_answer(self):
        every = {"keyword": "Handle Future Dialogs", "value": "accept"}
        no, yes = ({"keyword": "Wait For Alert", "value": v} for v in ("dismiss", "accept"))
        assert self.dialogs(every, self.ASK, self.ASK, no) == [{"action": "accept"}]
        assert self.dialogs(self.ASK, yes, self.ASK, no) == [{"action": "accept"}]

    def test_each_click_with_an_answer_of_its_own_gives_that_one(self):
        no, yes = ({"keyword": "Wait For Alert", "value": v} for v in ("dismiss", "accept"))
        other = {"keyword": "Click", "element_description": "delete button"}
        assert self.dialogs(self.ASK, no, other, yes) == [{"action": "dismiss"}, {"action": "accept"}]

    def test_a_dialog_is_no_element(self):
        step = {"keyword": "Handle Future Dialogs", "value": "accept", "element_description": "confirm box"}
        elements, ids = build_elements([OPEN, step, self.ASK])
        assert [e["description"] for e in elements] == ["ask button"] and list(ids) == [2]

    def test_a_plan_without_one_sends_nothing(self):
        assert all("dialog" not in e for e in build_elements([OPEN, self.ASK, self.READ])[0])
