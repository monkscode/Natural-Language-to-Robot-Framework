"""
Smoke tests for src.backend.crew_ai.prompts.components.PromptComponents.

DROPDOWN_HANDLING teaches the Code Assembler how to generate dropdown
interaction code.  Tom Select uses Evaluate JavaScript (not Click chains)
because TomSelect's setValue() API is viewport-agnostic and works across
all websites regardless of internal option values.

These tests guard:
  - Framework routing order (dropdown_framework checked before element_type)
  - Correct JS templates for both code paths (select_id known / unknown)
  - Decision logic priority (Tom Select before native select)
  - One worked example: the select_id template with real values in it

Reference: docs/ELEMENT_TYPE_CLASSIFIER_ARCHITECTURE.md Section 6.
"""

import re
from types import SimpleNamespace

import pytest

from src.backend.crew_ai.plan_check import _compared_words, unset_names
from src.backend.crew_ai.prompts.components import PromptComponents
from src.backend.crew_ai.robot_code_normalizer import read_short_numbers
from src.backend.services.dryrun_service import extract_and_normalize_robot_code


class TestDropdownHandlingPromptComponent:

    def test_prompt_is_non_empty_string(self):
        assert isinstance(PromptComponents.DROPDOWN_HANDLING, str)
        assert len(PromptComponents.DROPDOWN_HANDLING) > 0

    def test_framework_routing_precedes_element_type_fallback(self):
        """dropdown_framework routing must be introduced before element_type
        rules so the agent reads it first and doesn't shadow Tom Select with a
        generic type match."""
        body = PromptComponents.DROPDOWN_HANDLING
        assert "dropdown_framework" in body
        assert "tom-select" in body
        framework_idx = body.index("dropdown_framework")
        element_type_idx = body.index("element_type")
        assert framework_idx < body.rindex("element_type"), (
            "Framework routing must be introduced before element_type fallback"
        )
        assert framework_idx <= element_type_idx + 200, (
            "Framework routing must appear early in the prompt, not buried"
        )

    def test_tom_select_preferred_path_uses_evaluate_javascript(self):
        """When select_id is set the template must call Evaluate JavaScript
        targeting id=${select_id} (the hidden <select>) and resolve the option
        by display text via Array.from(el.options).find(...)."""
        body = PromptComponents.DROPDOWN_HANDLING
        assert "Evaluate JavaScript" in body
        assert "id=${select_id}" in body
        assert "Array.from(el.options).find" in body
        assert "el.tomselect.setValue" in body
        # Must NOT contain the old broken click-chain selectors.
        assert "css=#${select_id}-ts-control" not in body
        assert "css=#${select_id}-ts-dropdown" not in body
        assert ".ts-option" not in body

    def test_tom_select_fallback_path_uses_dom_traversal(self):
        """When select_id is null the template must call Evaluate JavaScript
        on the locator and find the hidden <select> via select.tomselected —
        position-independent, not relying on DOM sibling order."""
        body = PromptComponents.DROPDOWN_HANDLING
        assert "closest('.ts-wrapper').parentElement.querySelector('select.tomselected')" in body
        # Null-guard must be present — querySelector returns null if TomSelect
        # hasn't initialised or the class is absent.
        assert "if (sel && sel.tomselect)" in body
        # Old position-dependent traversal must be absent.
        assert "previousElementSibling" not in body

    def test_decision_logic_lists_tom_select_first(self):
        """Within the DECISION LOGIC block the Tom Select check must precede
        the element_type rules — otherwise element_type routing would shadow
        it on elements that carry both dropdown_framework and a generic type."""
        body = PromptComponents.DROPDOWN_HANDLING
        decision_idx = body.find("--- DECISION LOGIC ---")
        assert decision_idx != -1, "DECISION LOGIC section missing"
        decision_block = body[decision_idx:]

        framework_check = decision_block.find("dropdown_framework='tom-select'")
        select_check = decision_block.find("element_type='select'")
        assert framework_check != -1, "Tom Select framework rule missing in DECISION LOGIC"
        assert select_check != -1, "element_type='select' rule missing in DECISION LOGIC"
        assert framework_check < select_check, (
            "Tom Select framework check must take priority over element_type routing"
        )

    def test_tom_select_example_shows_the_real_values_in_the_template(self):
        """One worked example gives the LLM a concrete substitution pattern: it is the
        select_id template with the step's own select_id and option text filled in."""
        body = PromptComponents.DROPDOWN_HANDLING
        template = next(ln for ln in body.splitlines() if ln.startswith("Evaluate JavaScript    id=${select_id}"))
        assert '"select_id": "country", "value": "label    India"' in body
        assert "    " + template.replace("${select_id}", "country").replace("${value}", "India") in body.splitlines()


class TestFileUploadHandlingPromptComponent:
    """Task E (G5): file-upload steps must emit Upload File By Selector on
    the (usually hidden) input - never Click, which opens the browser's
    NATIVE file dialog and hangs the test until timeout."""

    def test_prompt_is_non_empty_string(self):
        assert isinstance(PromptComponents.FILE_UPLOAD_HANDLING, str)
        assert len(PromptComponents.FILE_UPLOAD_HANDLING) > 0

    def test_routes_on_element_type(self):
        body = PromptComponents.FILE_UPLOAD_HANDLING
        assert "element_type='file-upload'" in body

    def test_mandates_upload_keyword_and_forbids_click(self):
        body = PromptComponents.FILE_UPLOAD_HANDLING
        assert "Upload File By Selector" in body
        assert "NEVER use Click" in body
        # The why matters for LLM compliance: native dialog hangs.
        assert "native" in body.lower()

    def test_hidden_input_is_expected_not_an_error(self):
        """The locator targets a display:none input by design - the agent
        must not try to make it visible or click the styled button."""
        body = PromptComponents.FILE_UPLOAD_HANDLING
        assert "HIDDEN" in body or "hidden" in body
        assert "legal" in body.lower() or "expected" in body.lower()

    def test_placeholder_variable_when_no_file_value(self):
        """Review-then-execute contract: with no file path in the step,
        declare a Variables-section placeholder the user fills in."""
        body = PromptComponents.FILE_UPLOAD_HANDLING
        assert "${UPLOAD_FILE}" in body
        assert "*** Variables ***" in body

    def test_worked_example_present(self):
        body = PromptComponents.FILE_UPLOAD_HANDLING
        assert "    Upload File By Selector    ${locator}    ${CURDIR}${/}customers.csv" in body.splitlines()

    def test_wired_into_assemble_task(self):
        """The block only helps if assemble_code_task actually includes it."""
        from pathlib import Path
        import src.backend.crew_ai.tasks as tasks_mod
        src_text = Path(tasks_mod.__file__).read_text(encoding="utf-8")
        assert "FILE_UPLOAD_HANDLING" in src_text


class TestDatePickerHandlingPromptComponent:
    """Task D (G4): flatpickr date pickers render READONLY inputs — Fill
    Text waits for editability and dies with a timeout, every run. The
    only robust path is the widget's own API via one Evaluate JavaScript
    line (verified live on ASTPP 2026-07-08). Native input[type=date]
    keeps plain Fill Text."""

    def test_prompt_is_non_empty_string(self):
        assert isinstance(PromptComponents.DATE_PICKER_HANDLING, str)
        assert len(PromptComponents.DATE_PICKER_HANDLING) > 0

    def test_routes_on_element_type_and_framework(self):
        body = PromptComponents.DATE_PICKER_HANDLING
        assert "element_type='date-picker'" in body
        assert "datepicker_framework='flatpickr'" in body

    def test_flatpickr_path_uses_setdate_js(self):
        """The template must call setDate(value, true) on el._flatpickr —
        state update + change event in one call, no calendar clicking."""
        body = PromptComponents.DATE_PICKER_HANDLING
        assert "Evaluate JavaScript" in body
        assert "el._flatpickr" in body
        assert "setDate" in body
        # Null-guard: the instance can be absent if the page re-rendered.
        assert "if (fp)" in body

    def test_flatpickr_path_forbids_fill_text(self):
        """The readonly input is EXPECTED — the agent must not 'fix' it
        by trying Fill Text first."""
        body = PromptComponents.DATE_PICKER_HANDLING
        assert "readonly" in body.lower()
        assert "do NOT try Fill Text" in body

    def test_native_path_keeps_fill_text(self):
        """Plain input[type=date] accepts Fill Text with an ISO date —
        no JS needed."""
        body = PromptComponents.DATE_PICKER_HANDLING
        assert "datepicker_framework='native'" in body
        assert "Fill Text" in body

    def test_worked_example_present(self):
        """A line with a real date in it gives the LLM a concrete
        substitution pattern, one per path."""
        lines = PromptComponents.DATE_PICKER_HANDLING.splitlines()
        assert ("    Evaluate JavaScript    ${locator}    (el) => { const fp = el._flatpickr; "
                "if (fp) fp.setDate('2026-07-01', true); }") in lines
        assert "    Fill Text    ${locator}    2026-07-01" in lines

    def test_wired_into_assemble_task(self):
        from pathlib import Path
        import src.backend.crew_ai.tasks as tasks_mod
        src_text = Path(tasks_mod.__file__).read_text(encoding="utf-8")
        assert "DATE_PICKER_HANDLING" in src_text

    def test_merge_forwards_datepicker_framework(self):
        """The Assembler only sees what the deterministic merge staples onto
        the step (Task 16) — datepicker_framework must survive the pipe
        (same pipe as dropdown_framework/select_id)."""
        from src.backend.crew_ai.element_identification import merge_locators
        steps = [{"keyword": "Fill Text", "element_description": "from date",
                  "value": "2026-07-01", "step_description": "fill date"}]
        merged = merge_locators(steps, {0: "elem_1"}, {"elem_1": {
            "found": True, "best_locator": "id=customer_cdr_from_date",
            "element_type": "date-picker", "datepicker_framework": "flatpickr",
        }})
        assert merged[0]["datepicker_framework"] == "flatpickr"


class TestStabilityWarningPromptComponent:
    """Task 16 (#10): steps whose stapled stability != 'stable' must get an
    in-code WARNING comment above them — the in-code comment is the
    disclosure channel (Task 12 precedent), NOT a UI/SSE warning. The field
    arrives on the step via the deterministic merge (element_identification)."""

    def test_prompt_is_non_empty_string(self):
        assert isinstance(PromptComponents.STABILITY_WARNING_RULES, str)
        assert len(PromptComponents.STABILITY_WARNING_RULES) > 0

    def test_routes_on_stability_field(self):
        body = PromptComponents.STABILITY_WARNING_RULES
        assert "stability" in body
        assert "stable" in body

    def test_mandates_warning_comment_above_the_step(self):
        body = PromptComponents.STABILITY_WARNING_RULES
        assert "# WARNING" in body
        assert "above" in body.lower()

    def test_covers_volatile_and_positional(self):
        """browser-service emits 'stable' | 'volatile' | 'positional' —
        anything but 'stable' warns."""
        body = PromptComponents.STABILITY_WARNING_RULES
        assert "volatile" in body
        assert "positional" in body

    def test_warning_does_not_change_the_locator(self):
        """The locator itself is still used exactly as provided — the
        warning is disclosure, not a licence to substitute."""
        body = PromptComponents.STABILITY_WARNING_RULES
        assert "still use" in body.lower() or "use it anyway" in body.lower() \
            or "exactly as provided" in body.lower()

    def test_the_comment_line_is_given_once_to_fill_in(self):
        body = PromptComponents.STABILITY_WARNING_RULES
        assert body.count("`# WARNING: locator for '<element_description>' is <stability> — may break in a fresh session`") == 1

    def test_wired_into_assemble_task(self):
        from pathlib import Path
        import src.backend.crew_ai.tasks as tasks_mod
        src_text = Path(tasks_mod.__file__).read_text(encoding="utf-8")
        assert "STABILITY_WARNING_RULES" in src_text


class TestStateVerificationPlanning:
    """Task G (G7): planner side of class-state verification.

    'Verify the Email field shows an error' on ASTPP: the site shows NO
    error text anywhere — the server round-trip adds class `invalid` to
    the input. The planner's only verification patterns were read-text
    and check-number, so it planned a Get Text hunt for a message that
    does not exist → dead step. The planner must instead target the
    FIELD ITSELF with Get Classes."""

    def test_prompt_is_non_empty_string(self):
        assert isinstance(PromptComponents.PLANNING_STATE_VERIFICATION, str)
        assert len(PromptComponents.PLANNING_STATE_VERIFICATION) > 0

    def test_plans_get_classes_against_the_field(self):
        body = PromptComponents.PLANNING_STATE_VERIFICATION
        assert "Get Classes" in body
        assert "field itself" in body

    def test_forbids_hunting_for_message_text(self):
        """The failure mode being fixed: planning a Get Text step for an
        error message element that does not exist on class-only sites."""
        body = PromptComponents.PLANNING_STATE_VERIFICATION
        assert "do NOT plan a step to read an error message" in body

    def test_covers_the_state_phrasing_family(self):
        """'shows an error' is one of a family: disabled, highlighted,
        marked invalid — all are element-state checks, not text checks."""
        body = PromptComponents.PLANNING_STATE_VERIFICATION
        assert "shows an error" in body
        assert "disabled" in body
        assert "highlighted" in body

    def test_wired_into_plan_task(self):
        from pathlib import Path
        import src.backend.crew_ai.tasks as tasks_mod
        src_text = Path(tasks_mod.__file__).read_text(encoding="utf-8")
        assert "PLANNING_STATE_VERIFICATION" in src_text


def test_the_planner_is_taught_browser_keyword_names_only():
    """A cheaper model copies the names it is shown: DeepSeek planned `Open Browser` in 9 of 10 plans (2026-12-23)."""
    from unittest.mock import MagicMock, patch
    from src.backend.crew_ai.library_context import get_library_context
    from src.backend.crew_ai.tasks import RobotTasks

    with patch("src.backend.crew_ai.tasks.Task") as task:
        RobotTasks(library_context=get_library_context("browser")).plan_steps_task(MagicMock(), "search for shoes")
    text = task.call_args.kwargs["description"].lower()
    assert not [old for old in ("open browser", "input text", "click element") if old in text]
    assert "new page" in text and "fill text" in text


class TestStateVerificationHandling:
    """Task G (G7): assembler side of class-state verification.

    The identify agent forwards the classes the locator engine OBSERVED
    on the field at locate time — captured after the preceding steps ran,
    so on ASTPP the empty-form Save has already happened and the observed
    list is 'text field medium form-control invalid'. The assembler picks
    the state marker from that observed evidence; it never guesses. When
    no token reads as a state marker, it emits a loud placeholder that
    fails until a human fills it — never a silently-green base-class
    assertion (Bootstrap 3 puts has-error on the PARENT, so the field's
    own list can legitimately contain no marker)."""

    def test_prompt_is_non_empty_string(self):
        assert isinstance(PromptComponents.STATE_VERIFICATION_HANDLING, str)
        assert len(PromptComponents.STATE_VERIFICATION_HANDLING) > 0

    def test_routes_on_get_classes_keyword(self):
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "Get Classes" in body
        assert "element_classes" in body

    def test_auto_picks_marker_from_observed_classes(self):
        """The common case must be fully automatic: pick the error-family
        token from the observed class list — no user input needed."""
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "invalid" in body
        assert "error" in body
        assert "danger" in body

    def test_base_classes_never_qualify(self):
        """Picking a base/layout class (present error or not) produces a
        test that passes forever — the silent-green disease. The prompt
        must name form-control as a NEVER-qualifying example."""
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "form-control" in body
        assert "NEVER" in body

    def test_user_word_is_cross_check_only(self):
        """Owner decision 2026-07-09: observation decides. A user-named
        state word is used only when it appears in the observed list."""
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "observed" in body
        assert "cross-check" in body

    def test_placeholder_fallback_is_loud(self):
        """No marker in the observed list → EXPECTED_STATE_CLASS placeholder
        with a TODO comment listing what WAS observed, so the test fails
        loudly until a human fills it (Task 12 contract)."""
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "EXPECTED_STATE_CLASS" in body
        assert "TODO" in body

    def test_worked_example_uses_astpp_reality(self):
        """A worked example with the live-verified ASTPP data gives the
        LLM a concrete substitution pattern."""
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "form-control invalid" in body

    def test_wired_into_assemble_task(self):
        from pathlib import Path
        import src.backend.crew_ai.tasks as tasks_mod
        src_text = Path(tasks_mod.__file__).read_text(encoding="utf-8")
        assert "STATE_VERIFICATION_HANDLING" in src_text

    def test_merge_forwards_element_classes(self):
        """The Assembler only sees what the deterministic merge staples onto
        the step (Task 16) — element_info.className must land on the step as
        element_classes (the pipe verified in browser-service
        smart_locator.py element_info payload)."""
        from src.backend.crew_ai.element_identification import merge_locators
        steps = [{"keyword": "Get Classes", "element_description": "email field",
                  "step_description": "verify state"}]
        merged = merge_locators(steps, {0: "elem_1"}, {"elem_1": {
            "found": True, "best_locator": "id=email",
            "element_info": {"tagName": "input",
                             "className": "text field medium form-control invalid"},
        }})
        assert merged[0]["element_classes"] == "text field medium form-control invalid"

    def test_aria_invalid_rule_before_placeholder(self):
        """Sites that mark invalid fields via ARIA instead of a CSS class
        (aria-invalid='true' observed, no error-family class) must get a
        real Get Attribute assertion, not the placeholder — the aria rule
        must sit between the class-marker rules and the fallback."""
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "aria_invalid" in body
        assert "Get Attribute    ${locator}    aria-invalid    ==    true" in body
        assert body.index("aria_invalid") < body.index("EXPECTED_STATE_CLASS")

    def test_merge_forwards_aria_invalid(self):
        """Same pipe: element_info.ariaInvalid (added in browser-service
        e0ebfea) must land on the step as aria_invalid."""
        from src.backend.crew_ai.element_identification import merge_locators
        steps = [{"keyword": "Get Classes", "element_description": "email field",
                  "step_description": "verify state"}]
        merged = merge_locators(steps, {0: "elem_1"}, {"elem_1": {
            "found": True, "best_locator": "id=email",
            "element_info": {"tagName": "input", "ariaInvalid": "true"},
        }})
        assert merged[0]["aria_invalid"] == "true"

    def test_parent_class_rule_before_placeholder(self):
        """Bootstrap 3 marks invalid fields on the PARENT div (form-group
        has-error) while the field's own list stays clean — the one real
        case that previously forced the placeholder despite the error
        state being visibly observed. The parent-marker rule must sit
        before the fallback and assert one level up via xpath=.. chaining."""
        body = PromptComponents.STATE_VERIFICATION_HANDLING
        assert "parent_classes" in body
        assert ">> xpath=.." in body
        assert "has-error" in body
        assert body.index("parent_classes") < body.index("EXPECTED_STATE_CLASS")

    def test_merge_forwards_parent_classes(self):
        """Same pipe: element_info.parentClassName (added in
        browser-service 97b3e10) must land on the step as parent_classes."""
        from src.backend.crew_ai.element_identification import merge_locators
        steps = [{"keyword": "Get Classes", "element_description": "email field",
                  "step_description": "verify state"}]
        merged = merge_locators(steps, {0: "elem_1"}, {"elem_1": {
            "found": True, "best_locator": "id=email",
            "element_info": {"tagName": "input",
                             "parentClassName": "form-group has-error"},
        }})
        assert merged[0]["parent_classes"] == "form-group has-error"


# The block's exact text is pinned on purpose. Every wording of it was measured with a
# planner probe before it shipped (an earlier wording changed the plan of requests it
# does not name), so an edit must fail here first and be probed again.
NAMED_TEXT_CHECK_BLOCK = """
--- VERIFYING THAT NAMED TEXT IS DISPLAYED ---
This rule is ONLY for the visibility words "is displayed / visible / shown /
present", "appears" and "can be seen". With those words, when the user names
the words the element shows, they ask two things: that the element is
visible, and that it shows those words. An element can be visible and show
other words, or hold the words while it is still hidden.
Examples: "verify the Products heading is displayed", "check the message
'Saved' is visible", "make sure the Logout link appears".
*   Plan TWO steps on that element, with the same element_description:
    first the visibility check with value = "visible", then keyword
    `Get Text` with the user's words in 'value' (e.g. value = "Products").
Plan only the visibility check, with value = "visible", when:
*   the user names no words the element shows: "verify the logo is
    displayed", "verify the search results are visible", "verify an error
    message appears";
*   the element shows no text: images, icons, empty fields — even when the
    user names them ("verify the Backpack image is displayed").
When the user asks that something is NOT displayed, hidden or gone, keep
the hidden check (value = "hidden").
Every other check keeps the shape the other rules give it: "contains",
"only has", "says", "is selected", counts ("verify 6 products are
displayed") and element states (checked, enabled, disabled, shows an error).
"""


class TestPlanningNamedTextCheckBlock:

    def test_block_text_is_exact(self):
        assert PromptComponents.PLANNING_NAMED_TEXT_CHECK == NAMED_TEXT_CHECK_BLOCK

    def test_named_words_plan_a_visibility_step_then_a_text_step(self):
        block = PromptComponents.PLANNING_NAMED_TEXT_CHECK
        assert "Plan TWO steps on that element, with the same element_description:" in block
        two_steps = block[block.index("Plan TWO steps"):block.index("Plan only the visibility check")]
        assert 'first the visibility check with value = "visible"' in two_steps
        assert two_steps.index('value = "visible"') < two_steps.index("`Get Text`")
        assert "with the user's words in 'value'" in two_steps

    def test_visibility_only_line_carries_visible(self):
        lines = PromptComponents.PLANNING_NAMED_TEXT_CHECK.splitlines()
        only = [ln for ln in lines if ln.startswith("Plan only the visibility check")]
        assert only == ['Plan only the visibility check, with value = "visible", when:']

    def test_hidden_line_and_keep_list_stay(self):
        block = PromptComponents.PLANNING_NAMED_TEXT_CHECK
        assert 'the hidden check (value = "hidden").' in block
        assert "Every other check keeps the shape the other rules give it" in block
        for kept in ('"contains"', '"only has"', '"says"', '"is selected"', "counts", "element states"):
            assert kept in block

    def test_no_words_in_value_phrase_is_gone(self):
        assert "no words in 'value'" not in PromptComponents.PLANNING_NAMED_TEXT_CHECK


class TestAssemblerComparesIgnoreCase:
    """Every shown-as-correct Should Contain carries ignore_case=True."""

    def test_validation_rules_correct_line_and_rule(self):
        lines = PromptComponents.VALIDATION_RULES.splitlines()
        rule = [ln for ln in lines if ln.startswith("**Rule:**")]
        assert len(rule) == 1
        assert "`Should Contain` and `ignore_case=True`" in rule[0]
        assert lines[lines.index(rule[0]) + 1] == "- `Should Contain    ${row_text}    Shipped    ignore_case=True`"
        wrong = [ln for ln in lines if '"${row_text}"' in ln]
        assert len(wrong) == 1
        assert wrong[0].startswith("Never put the text inside quotes in an expression")
        assert "ignore_case" not in wrong[0]

    def test_loop_handling_example_and_rule(self):
        lines = PromptComponents.LOOP_HANDLING.splitlines()
        example = [ln for ln in lines if ln.strip().startswith("Should Contain")]
        assert example == ["        Should Contain    ${text}    expected_text    ignore_case=True"]
        quoted = [ln for ln in lines if "'${text}'" in ln]
        assert len(quoted) == 1
        assert quoted[0].startswith("In an expression write `$text`, never `'${text}'`")

    def test_exactly_four_places(self):
        """Three code examples (four spaces before the argument; one is the
        must-not text) and one prose rule; nothing else mentions ignore_case."""
        lines = (PromptComponents.VALIDATION_RULES
                 + PromptComponents.LOOP_HANDLING).splitlines()
        mentions = [ln for ln in lines if "ignore_case=True" in ln]
        assert len(mentions) == 4
        assert sum("    ignore_case=True" in ln for ln in mentions) == 3
        assert not [ln for ln in lines if "Should Contain    $" in ln and "ignore_case=True" not in ln]


def _example_lines(rules: str) -> list[str]:
    """The Robot lines a rule shows on a line of their own, without the backticks."""
    return [ln.strip("`") for ln in rules.splitlines() if ln.startswith("`    ")]


def _read_number(text: str) -> float:
    """What the prompt's own number line makes of a page text, as Robot's Evaluate runs it."""
    line = next(ln for ln in _example_lines(PromptComponents.VALIDATION_RULES) if "    Evaluate    " in ln)
    expression = line.split("    Evaluate    ")[1]
    return eval(expression.replace("$product_price", "text"), {"re": re, "text": text})


class TestAssemblerValidationExamples:
    """The writer copies these lines, so they are run here, not only looked for."""

    @pytest.mark.parametrize("text, number", [
        ("₹1,299", 1299), ("₹1,299.50", 1299.5), ("-₹50", -50), ("₹-50", -50), ("₹ 1,299", 1299), ("₹\u00a01,299", 1299),
        ("₹1,29,999", 129999), ("$1,299.00", 1299), ("-$1,299.00", -1299), ("45 USD", 45), ("USD 45", 45), ("Rs. 500", 500),
        ("12.5%", 12.5), ("12 items", 12), ("(6)", 6), ("0", 0), ("83.1234", 83.1234), ("₹1,299\nM.R.P.", 1299),
        ("Rs.500", 500), ("Rs.1,299.00", 1299), ("-Rs.500", -500), ("MRP Rs.1,299/-", 1299), ("-$50", -50),
    ])
    def test_the_number_line_reads_a_number(self, text, number):
        assert _read_number(text) == number

    @pytest.mark.parametrize("text", [
        "", " ", "free", "undefined", "1.299,50", "1,50", "1.299", "€1.299", "1 299,50 €", "1,299,50", "$.50",
        "₹500 – ₹900", "4.5 out of 5", "Price - ₹500", ".50", "Rs .50", "Rs.1.299", "1,299.500", "Rs.500 Rs.900",
    ])
    def test_the_number_line_stops_where_it_cannot_be_sure(self, text):
        """An error that names the text, never a wrong number: "1.299,50" used to read as 1.2995, and 1.2995 < 9999 passes."""
        with pytest.raises(KeyError) as error:
            _read_number(text)
        assert error.value.args == (f"not one clear number: {text}",)

    def test_the_number_line_stops_at_a_typographic_minus(self):
        with pytest.raises(ValueError, match="could not convert string to float: '\u221250'"):
            _read_number("\u2212₹50")

    def test_the_number_rule_leaves_an_expression_that_picks_the_number_itself(self):
        """The copied line refuses "4.5 out of 5", so a plan that takes the 4.5 out itself would never pass with it."""
        said = PromptComponents.VALIDATION_RULES.splitlines()[-1]
        assert said.startswith("Copy that Evaluate line exactly for a number read with `Get Text`")
        assert said.endswith("If the step's expression itself picks one number out of a longer text (a split, a regex), "
                             "keep that expression.")

    def test_every_number_read_is_converted_on_both_sides(self):
        assert ("Convert every number read with `Get Text` first, on both sides of a comparison, also for `==` and `!=`: "
                "as text, '1299' < '999' is true.") in PromptComponents.VALIDATION_RULES.splitlines()
        assert '1299' < '999'

    def test_the_examples_survive_json_robot_and_the_cleanup(self):
        lines = _example_lines(PromptComponents.VALIDATION_RULES)
        assert len(lines) == 4
        assert not any("\\" in ln or '"' in ln for ln in lines)  # nothing to escape in the JSON answer
        assert re.findall(r"\$\w*", lines[2].split("=", 1)[1]) == ["$product_price"] * 2  # the sentence below says "twice"
        assert all(len(ln.strip().split("    ")) == n for ln, n in zip(lines, (2, 5, 3, 2), strict=True))
        code = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Test Cases ***\nT\n    New Page    https://x.test\n"
                "    ${product_price}=    Get Text    id=p\n    ${delivery_text}=    Get Text    id=d\n" + "\n".join(lines))
        out = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)))
        assert "\n".join(lines[:2]) in out and out.split("\n")[-1] == lines[3]
        assert out.split("\n")[-2] == read_short_numbers(code).split("\n")[-2] != lines[2]

    def test_a_text_that_must_not_be_there_is_two_lines(self):
        """Without `collapse_spaces` a must-not "Not available" passes on a page that shows "Not&nbsp;available"."""
        lines = _example_lines(PromptComponents.VALIDATION_RULES)
        assert lines[:2] == ["    Should Not Be Empty    ${delivery_text}",
                             "    Should Not Contain    ${delivery_text}    undefined    ignore_case=True    collapse_spaces=True"]

    def test_one_sentence_says_what_a_get_text_value_is(self):
        said = [ln for ln in PromptComponents.VALIDATION_RULES.splitlines() if ln.startswith("**A `Get Text` step with a 'value'")]
        assert len(said) == 1
        assert "the element must show" in said[0] and "`Should Contain`" in said[0]
        assert "`product_price`" in said[0]  # the planner also puts the variable's name there

    def test_the_number_rule_leaves_the_must_not_text_to_its_own(self):
        """A must-not text also comes as Should Be True + condition_expression; every other condition stays with this rule."""
        rules = PromptComponents.VALIDATION_RULES
        claim = "When you encounter any other step with keyword 'Should Be True' and a 'condition_expression' key:"
        assert rules.index("**A text that must NOT be there**") < rules.index(claim)
        assert ".replace('₹', '').replace(',', ''))`" not in rules


_SKIP_BLANK = "Continue For Loop If    len($text.strip()) == 0"


class TestAssemblerRulesDoNotContradict:
    """#222 / #223: a rule that contradicted another rule of the same call.

    Stopping the loop at the first blank item ended a check loop at a blank
    row, so the rows after it were never checked: the loop now skips it."""

    def test_loop_example_skips_a_blank_item(self):
        lines = PromptComponents.LOOP_HANDLING.splitlines()
        assert "        " + _SKIP_BLANK in lines
        assert "        Exit For Loop If    len($text.strip()) == 0" not in lines

    def test_the_rule_says_to_skip_a_blank_item_and_keep_looping(self):
        lines = PromptComponents.LOOP_HANDLING.splitlines()
        assert f"Skip an empty/whitespace item and keep looping: `{_SKIP_BLANK}`" in lines
        assert not any("on empty/whitespace" in ln for ln in lines)

    def test_no_loop_text_stops_the_loop(self):
        assert "Exit For Loop If" not in PromptComponents.LOOP_HANDLING

    def test_click_on_a_collection_uses_the_locator_exactly(self):
        """Narrowing the locator contradicted "copy every locator exactly"."""
        lines = PromptComponents.LOOP_HANDLING.splitlines()
        assert ("| `Click` (act on ONE of many) | use the locator EXACTLY as given — "
                "never narrow, filter or loop over it to find the row |") in lines
        assert "narrow the locator to the intended row first" not in PromptComponents.LOOP_HANDLING

    def test_price_example_passes_the_variable_unquoted(self):
        """Quoting '${var}' in Evaluate contradicted the newline-safe rule."""
        lines = PromptComponents.VALIDATION_RULES.splitlines()
        price = [ln for ln in lines if ln.startswith("`    ${price_numeric}=    Evaluate    ")]
        assert len(price) == 1 and ", $product_price)" in price[0]
        assert "'${product_price}'" not in PromptComponents.VALIDATION_RULES

    def test_output_rules_carry_no_example_without_new_context(self):
        """The example opened a page with no New Context, against "New Context
        is REQUIRED"; the format line stays."""
        rules = PromptComponents.ASSEMBLY_OUTPUT_RULES
        assert '{"code": "*** Settings ***\\nLibrary    Browser\\n..."}' in rules
        assert "**CORRECT Example:**" not in rules
        assert "New Browser" not in rules


def _texts() -> dict[str, str]:
    return {name: text for name, text in vars(PromptComponents).items() if name.isupper()}


class TestPromptsAgreeWithTheCode:
    """A sentence that is wrong makes a wrong test: each of these was in a prompt before 2026-12-24."""

    def test_no_variable_row_without_a_value(self):
        """`Should Contain    ${product}    ${product_name}` with an empty ${product_name} passes on every page."""
        assert ("For Get Text results: no row here. The line that reads the text creates the variable. "
                "Never write a row without a value.") in PromptComponents.VARIABLE_DECLARATION_RULES.splitlines()
        assert not [ln for text in _texts().values() for ln in text.splitlines() if re.fullmatch(r"\$\{\w+\}\s*", ln)]
        assert "no initial value needed" not in PromptComponents.VARIABLE_DECLARATION_RULES

    def test_the_opening_names_no_address_of_its_own(self):
        """A copied `https://example.com` opens the wrong site, and a check that a text is absent passes there. A copied
        `${url}` without its row is a name without a value, which the plan check reports."""
        from src.backend.crew_ai.library_context.browser_context import BrowserLibraryContext

        assert "${url}    <the address of the plan's page step>" in PromptComponents.VARIABLE_DECLARATION_RULES.splitlines()
        context = BrowserLibraryContext()
        for text in (context.core_rules, context.code_assembly_context):
            assert [ln.split() for ln in text.splitlines() if "New Page" in ln] == [["New", "Page", "${url}"]]
            assert "http" not in text
            opening = "\n".join(ln for ln in text.splitlines() if re.match(r"\s+New (?:Browser|Context|Page)    ", ln))
            assert unset_names(f"*** Variables ***\n${{browser}}    chromium\n${{headless}}    True\n\n"
                               f"*** Test Cases ***\nT\n{opening}\n") == ["${url}"]

    def test_the_browser_is_the_one_a_step_names(self):
        rules = PromptComponents.VARIABLE_DECLARATION_RULES.splitlines()
        assert "${browser}    chromium" in rules
        assert "The browser is chromium, unless a step names another browser." in rules

    def test_each_element_that_was_not_found_has_a_placeholder_of_its_own(self):
        """Two elements with the example's `elem_2` share one locator, and one repair of it would serve both."""
        assert ("use a placeholder of this form, with a number or name of its own for each element."
                in PromptComponents.LOCATOR_RULES)
        assert "xpath=//PLACEHOLDER_FOR_elem_2" in PromptComponents.LOCATOR_RULES

    def test_planner_and_writer_show_the_same_price_condition(self):
        """`${float(product_price...) < 9999}` is no Robot variable: copied into a test it fails on a right page."""
        shown = '"$product_price < 9999"'
        assert f"condition_expression = {shown}" in PromptComponents.PLANNING_CONDITIONAL_LOGIC
        assert f'"condition_expression": {shown}' in PromptComponents.VALIDATION_RULES
        assert _compared_words(shown.strip('"')) == {"9999.0"}  # the plan check finds the number in it
        assert not [name for name, text in _texts().items() if "${float(" in text]

    def test_a_for_step_clicks_the_loop_variable(self):
        """The table's `Click` row (ONE of many) must not be read as the answer to "click every link"."""
        assert "(a `Click` step is `Click    ${element}`)" in PromptComponents.LOOP_HANDLING

    def test_no_customer_site_or_bench_word(self):
        """The prompts serve any site: no name of one, and no answer of a bench query."""
        found = [(name, word) for name, text in _texts().items()
                 for word in ("astpp", "flipkart", "cierra", "rt-tr-group", "customer_") if word in text.lower()]
        assert found == []

    def test_libraries_section_gives_the_right_reason(self):
        from unittest.mock import MagicMock, patch
        from src.backend.crew_ai.tasks import RobotTasks

        with patch("src.backend.crew_ai.tasks.Task") as task:
            RobotTasks().assemble_code_task(MagicMock(), '{"steps": []}')
        text = task.call_args.kwargs["description"]
        assert "- Collections (for list and dictionary keywords such as Get From List)\n" in text
        assert "Get Length" not in text  # it is built in
