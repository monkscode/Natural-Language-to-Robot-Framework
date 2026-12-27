"""Prompt-generality pins for the search-Enter rule (2026-07-16 review).

The rule was stated TWICE (SEARCH_OPTIMIZATION_RULES + PLANNING_OUTPUT_RULES
old rule 7) as an absolute — "This applies to ALL websites" — which directly
contradicted the explicit-elements-only contract: a user who explicitly asks
to click the search button would have been overridden. It is now a DEFAULT
with a user-intent exception, stated once, with no brand names in the rule
text (worked examples elsewhere keep their concrete sites — examples are not
the genericity problem, rules are).

NOTE: behavioral planner-prompt change — gated on its own bench run before
merging (bench discipline), like every planner behavior change.
"""

from unittest.mock import MagicMock, patch

from src.backend.crew_ai.prompts.components import PromptComponents
from src.backend.crew_ai.library_context import BrowserLibraryContext


def _capture_plan_description(hint_context=None):
    from src.backend.crew_ai.tasks import RobotTasks
    tasks = RobotTasks(library_context=BrowserLibraryContext(),
                       hint_context=hint_context)
    with patch("src.backend.crew_ai.tasks.Task") as mock_task:
        tasks.plan_steps_task(agent=MagicMock(), query="click the button")
    return mock_task.call_args.kwargs["description"]


class TestNamedTextCheckComposition:

    def test_block_sits_between_state_verification_and_loops(self):
        desc = _capture_plan_description()
        assert PromptComponents.PLANNING_NAMED_TEXT_CHECK.strip() in desc
        state = desc.index("--- VERIFYING A FIELD'S STATE")
        named = desc.index("--- VERIFYING THAT NAMED TEXT IS DISPLAYED ---")
        loops = desc.index("--- HANDLING LOOPS ---")
        assert state < named < loops


class TestSearchEnterRule:

    def test_enter_is_a_default_with_user_intent_exception(self):
        """User's explicit instructions must win over the Enter heuristic."""
        rules = PromptComponents.SEARCH_OPTIMIZATION_RULES
        assert "DEFAULT" in rules
        assert "explicitly asks to click" in rules

    def test_no_absolute_all_websites_claim(self):
        desc = _capture_plan_description()
        assert "applies to ALL websites" not in desc

    def test_rule_not_duplicated_in_output_rules(self):
        """The near-verbatim restatement (old rule 7) is gone — the rule
        lives once, in SEARCH_OPTIMIZATION_RULES."""
        assert "Press Keys" not in PromptComponents.PLANNING_OUTPUT_RULES

    def test_popup_rule_survives_renumbering(self):
        """Removing old rule 7 renumbers the list — the MOST CRITICAL
        popup/explicit-only output rule must survive."""
        assert ("DO NOT add popup dismissal"
                in PromptComponents.PLANNING_OUTPUT_RULES)

    def test_search_rule_carries_no_brand_names(self):
        """Rules stay generic; concrete sites belong to worked examples
        only (EXPLICIT_ELEMENTS_ONLY_RULES keeps its Flipkart example)."""
        rules = PromptComponents.SEARCH_OPTIMIZATION_RULES.lower()
        for brand in ("flipkart", "amazon", "google"):
            assert brand not in rules

    def test_no_site_rule_replaces_the_search_engine_fallback(self):
        """#225: output rule 5 no longer sends a site-less search to a search
        engine (headless Google answers with a CAPTCHA); it plans no page."""
        rules = PromptComponents.PLANNING_OUTPUT_RULES
        assert ("5.  If the query names no website (no URL and no site name), do not choose one: "
                "plan no step that opens a page.") in rules
        assert "google" not in rules.lower()

    def test_exception_reaches_composed_description(self):
        desc = _capture_plan_description()
        assert "explicitly asks to click" in desc


class TestPlannerMissionStaysExplicitOnly:
    """#223: the "junior test engineer" mission and the "log in" sentence
    (add navigate / username / password / submit steps) told the planner to
    add steps the user never asked for, against the explicit-only rules."""

    def test_mission_asks_for_a_step_by_step_plan_only(self):
        desc = _capture_plan_description()
        assert "decompose it into a step-by-step test plan.\n" in desc
        assert "junior test engineer" not in desc

    def test_explicitness_principle_drops_the_log_in_expansion(self):
        desc = _capture_plan_description()
        assert ("1.  **Explicitness:** Your plan must be explicit. "
                "Do not assume any prior context.\n") in desc
        assert 'If a user says "log in"' not in desc


class TestCheckRule:
    """#223 row 2: output rule 3 sent every check to a Python `Should Be True`;
    q06 wrote `'Cierra' in $table_rows` on a list of joined rows, always False.
    Rule 3 now sends a text check to `Get Text` and keeps `Should Be True` for
    numbers, counts, comparisons and must-not checks."""

    NEW = ("3.  A check that text contains, only has or says the user's words is a `Get Text` step "
           "on the element that shows the text (on many rows: the rows), with the words in 'value'. "
           'Use "Should Be True" with a "condition_expression" key only for numbers, counts, '
           "comparisons (more than, less than, equal to a value) and text that must NOT contain the words.")
    OLD = '3.  For validation steps, use "Should Be True" keyword with a "condition_expression" key.'

    def test_new_rule_3_is_a_whole_line(self):
        assert self.NEW in PromptComponents.PLANNING_OUTPUT_RULES.splitlines()

    def test_old_rule_3_is_gone(self):
        assert self.OLD not in PromptComponents.PLANNING_OUTPUT_RULES

    def test_rules_stay_numbered_1_to_6_in_order(self):
        lines = PromptComponents.PLANNING_OUTPUT_RULES.splitlines()
        positions = []
        for n in range(1, 7):
            hits = [i for i, line in enumerate(lines) if line.startswith(f"{n}.  ")]
            assert len(hits) == 1, (n, hits)
            positions.append(hits[0])
        assert positions == sorted(positions)

    def test_new_rule_reaches_composed_description_once(self):
        assert _capture_plan_description().count(self.NEW) == 1
