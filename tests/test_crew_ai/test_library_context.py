"""
Unit tests for src.backend.crew_ai.library_context.

Covers:
  - get_library_context factory function (browser-only since Task 11/E8)
  - BrowserLibraryContext properties and methods
  - LibraryContext.get_full_context() dispatch
  - Abstract contract enforcement
"""

import pytest
from src.backend.crew_ai.library_context import (
    get_library_context,
    BrowserLibraryContext,
    LibraryContext,
)


class TestGetLibraryContextFactory:
    """Tests for the get_library_context factory function."""

    def test_browser_type_returns_browser_context(self):
        ctx = get_library_context("browser")
        assert isinstance(ctx, BrowserLibraryContext)

    def test_case_insensitive_browser(self):
        ctx = get_library_context("Browser")
        assert isinstance(ctx, BrowserLibraryContext)

    def test_selenium_raises_value_error(self):
        """SeleniumLibrary support was removed (Task 11/E8) — the factory
        rejects it like any other unknown library."""
        with pytest.raises(ValueError, match="Unknown library type"):
            get_library_context("selenium")

    def test_unknown_type_raises_value_error(self):
        with pytest.raises(ValueError, match="Unknown library type"):
            get_library_context("playwright")

    def test_empty_string_raises_value_error(self):
        with pytest.raises(ValueError):
            get_library_context("")


class TestBrowserLibraryContext:
    """Tests for BrowserLibraryContext."""

    @pytest.fixture
    def ctx(self):
        return BrowserLibraryContext()

    def test_library_name(self, ctx):
        assert ctx.library_name == "Browser"

    def test_library_import(self, ctx):
        assert "Browser" in ctx.library_import

    def test_browser_init_params_has_browser(self, ctx):
        params = ctx.browser_init_params
        assert "browser" in params
        assert params["browser"] == "chromium"

    def test_browser_init_params_has_headless(self, ctx):
        params = ctx.browser_init_params
        assert "headless" in params

    def test_requires_viewport_config_is_true(self, ctx):
        assert ctx.requires_viewport_config is True

    def test_viewport_config_code_sets_explicit_desktop_viewport(self, ctx):
        """viewport=None does not escape headless Chromium's 800x600 default
        window size (only Playwright's viewport *emulation* layer is
        disabled) — confirmed live against nutronsystems.com, where an
        800x600 render collapses the nav into a closed mobile menu and a
        same-text decoy element gets matched instead. An explicit desktop
        size is required, matching the 1920x1080 browser-service already
        uses at identify time (browser_service/tasks/workflow.py)."""
        code = ctx.get_viewport_config_code()
        assert "New Context" in code
        assert "viewport=None" not in code
        assert "1920" in code and "1080" in code

    def test_core_rules_not_empty(self, ctx):
        rules = ctx.core_rules
        assert isinstance(rules, str)
        assert len(rules) > 50

    def test_core_rules_mentions_viewport(self, ctx):
        assert "viewport" in ctx.core_rules.lower()

    def test_core_rules_mentions_new_browser(self, ctx):
        assert "New Browser" in ctx.core_rules

    def test_assembler_base_context_is_the_literal_frame(self, ctx):
        """The base text the assembler's main call sends on every path."""
        from src.backend.crew_ai.library_context import assembler_base_context

        base = assembler_base_context(ctx)
        assert base == (
            "\nYou are an expert Robot Framework developer using Browser.\n\n"
            + ctx.core_rules
            + "\n"
        )
        assert "--- BROWSER LIBRARY CODE STRUCTURE ---" not in base

    def test_planning_rules_not_empty(self, ctx):
        rules = ctx.planning_rules
        assert isinstance(rules, str)
        assert len(rules) > 10

    def test_planning_context_is_string(self, ctx):
        assert isinstance(ctx.planning_context, str)

    def test_planning_context_caching(self, ctx):
        """Two accesses return the same object (caching)."""
        first = ctx.planning_context
        second = ctx.planning_context
        assert first is second

    def test_code_assembly_context_is_string(self, ctx):
        assert isinstance(ctx.code_assembly_context, str)

    def test_code_assembly_context_mentions_new_browser(self, ctx):
        assert "New Browser" in ctx.code_assembly_context

    def test_code_assembly_context_caching(self, ctx):
        first = ctx.code_assembly_context
        second = ctx.code_assembly_context
        assert first is second

    def test_code_assembly_context_excludes_tom_select_template(self, ctx):
        """Task 24R Stage 1 — the Tom Select interaction template moved OUT
        of the always-on system context; its single home is the
        DROPDOWN_HANDLING prompt component (template content pinned by
        test_prompt_components.TestDropdownHandlingPromptComponent)."""
        ctx_str = ctx.code_assembly_context
        assert "TOM SELECT INTERACTION" not in ctx_str
        assert "tomselect" not in ctx_str

    def test_core_rules_use_each_locator_exactly_as_given(self, ctx):
        """#223: a locator ranking (text > role > ...) contradicted "copy the
        locator exactly"; the css= prefix lines below it stay."""
        rules = ctx.core_rules
        assert "5. **LOCATORS:** use each step's locator exactly as given." in rules.splitlines()
        assert "LOCATOR PRIORITY" not in rules
        assert "text > role" not in rules
        assert "- css=<selector> → Prefix RAW CSS selectors with `css=`" in rules

    def test_repair_context_ranks_no_selector_kind(self, ctx):
        """#223: "Text and role selectors are preferred" contradicted the css= rule's
        "use it as-is" in the repair call's prompt."""
        ctx_str = ctx.code_assembly_context
        assert "is not valid CSS and fails\n\n**KEYWORD REFERENCE:**" in ctx_str
        assert "Text and role selectors are preferred" not in ctx_str

    def test_planning_rules_plan_a_wait_only_when_asked(self, ctx):
        """#223: "no explicit wait steps needed" contradicted the planner's
        "wait until X appears" wait step."""
        lines = ctx.planning_rules.splitlines()
        assert ("- AUTO-WAITING: Browser Library waits for each element before acting on it; "
                "plan a wait step only when the user asks for one") in lines
        assert "no explicit wait steps needed" not in ctx.planning_rules

    def test_get_full_context_planner(self, ctx):
        context = ctx.get_full_context("planner")
        assert isinstance(context, str)
        assert len(context) > 0

    def test_get_full_context_assembler(self, ctx):
        context = ctx.get_full_context("assembler")
        assert isinstance(context, str)
        assert len(context) > 0

    def test_get_full_context_unknown_role_raises(self, ctx):
        with pytest.raises(ValueError, match="Unknown agent role"):
            ctx.get_full_context("unknown_role")


class TestLibraryContextContract:
    """Verify the abstract contract is enforced."""

    def test_cannot_instantiate_base_class(self):
        with pytest.raises(TypeError):
            LibraryContext()

    def test_browser_context_is_subclass(self):
        assert issubclass(BrowserLibraryContext, LibraryContext)
