"""
Browser Library context for dynamic code generation.

This module provides Browser Library-specific knowledge by combining:
- Dynamic keyword extraction from installed library (via libdoc)
- Static best practices and code structure templates
"""

from .base import LibraryContext
from .dynamic_context import DynamicLibraryDocumentation
import logging

logger = logging.getLogger(__name__)


class BrowserLibraryContext(LibraryContext):
    """Context provider for Browser Library with dynamic keyword extraction."""

    def __init__(self):
        """Initialize with dynamic documentation extractor."""
        self._doc_extractor = DynamicLibraryDocumentation("Browser")
        # Lazy-loaded caches for contexts
        self._planning_context_cache = None
        self._code_assembly_context_cache = None

    @property
    def library_name(self) -> str:
        return "Browser"

    @property
    def library_import(self) -> str:
        return "Library    Browser"

    @property
    def browser_init_params(self) -> dict:
        """Return browser initialization parameters for Browser Library."""
        return {
            'browser': 'chromium',
            'headless': 'True'
        }

    @property
    def requires_viewport_config(self) -> bool:
        """Browser Library requires explicit viewport configuration."""
        return True

    def get_viewport_config_code(self) -> str:
        """Return viewport configuration code for Browser Library."""
        return "    New Context    viewport={'width': 1920, 'height': 1080}"

    @property
    def core_rules(self) -> str:
        """
        Core Browser Library rules that must always be included (~300 tokens).
        
        These critical rules ensure correct code generation even in optimized mode.
        """
        return """
**BROWSER LIBRARY CORE RULES:**

1. **OPENING:** always these three lines, in this order:
   ```robot
   New Browser    ${browser}    headless=${headless}
   New Context    viewport={'width': 1920, 'height': 1080}
   New Page    ${url}
   ```

2. **VIEWPORT:** always give New Context that size ("viewport=None" does NOT do it). In a small
   window many sites switch to a mobile layout, and a text locator can silently match the wrong element.

3. **PARAMETERS:** Browser Library syntax, NOT SeleniumLibrary syntax (no 'options' parameter).
   Valid browsers: chromium, firefox, webkit.

4. **AUTO-WAITING:** Browser Library auto-waits for elements; explicit waits are rarely needed.

5. **LOCATORS:** use each step's locator exactly as given.
   - css=<selector> → Prefix RAW CSS selectors with `css=` (e.g. `css=#searchBox`, `css=.btn`):
     a bare `#` at the start of a value or argument is a Robot Framework comment, and the locator is lost.
     NEVER add `css=` to a locator that already carries a strategy prefix
     (`id=`, `xpath=`, `text=`, `role=`, `data-testid=`).
"""

    @property
    def new_tab_rules(self) -> str:
        """For the Code Assembler, only when a step carries a `line` (element_identification._switch_tabs)."""
        return """
--- ANOTHER BROWSER TAB ---
A step with the key `line` is that one line of the test: write it in its place, character for character. It moves the
test to the tab the click before it opened, or to an earlier one. Write no `Switch Page` of your own.
"""

    @property
    def planning_rules(self) -> str:
        """
        Minimal planning-level rules for Browser Library (~50 tokens).
        
        Focuses on critical planning considerations without implementation details.
        """
        return """
- AUTO-WAITING: Browser Library waits for each element before acting on it; plan a wait step only when the user asks for one
"""

    @property
    def planning_context(self) -> str:
        """
        Minimal context for Test Automation Planner Agent.
        Returns high-level action categories without detailed keyword information.
        Uses lazy loading with caching for performance.
        """
        if self._planning_context_cache is None:
            self._planning_context_cache = self._doc_extractor.get_minimal_planning_context()
        return self._planning_context_cache

    @property
    def code_assembly_context(self) -> str:
        """
        Detailed context for Code Assembler Agent.
        Focuses on code structure and syntax rules.
        Uses lazy loading with caching for performance.
        """
        if self._code_assembly_context_cache is None:
            # Code structure template with critical syntax rules
            code_structure = """
--- BROWSER LIBRARY CODE STRUCTURE ---

```robot
*** Settings ***
Library    Browser

*** Variables ***
${browser}    chromium
${headless}    True
# Locators and other variables no step sets

*** Test Cases ***
Generated Test
    New Browser    ${browser}    headless=${headless}
    New Context    viewport={'width': 1920, 'height': 1080}
    New Page    ${url}
    # Test steps here
    Close Browser
```

**RULES:**
1. Browser Library uses 'browser' and 'headless' parameters (NOT 'options')
2. Browser Library auto-waits, so explicit waits are rarely needed
3. Prefix RAW CSS selectors with `css=` (e.g. `css=#searchBox`, `css=.btn`) — a bare `#` at the
   start of a variable value is parsed as a Robot Framework comment and the locator becomes empty.
   NEVER add `css=` to a locator that already has a strategy prefix (`id=`, `xpath=`, `text=`,
   `role=`, `data-testid=`) — use it as-is; `css=id=searchBox` is not valid CSS and fails

**KEYWORD REFERENCE:**
Common keywords:
    Fill Text    ${locator}    <text>
    Keyboard Key    press    Enter
    Click    ${locator}
    ${result}=    Get Text    ${locator}
    Wait For Elements State    ${locator}    visible    timeout=10s
"""
            # NOTE: the Tom Select recipe lives in the DROPDOWN_HANDLING prompt
            # component (conditional assembly block) — not here (Task 24R F1/F2
            # dedup: this context is the dryrun repair call's system-prompt text).
            self._code_assembly_context_cache = code_structure
        
        return self._code_assembly_context_cache
