"""
Prompt Components Module for CrewAI Tasks.

This module contains reusable, modular prompt building blocks that are used
across different CrewAI tasks. Each component is a self-contained prompt section
that can be composed together to build complete task prompts.

Benefits:
- Single source of truth for shared instructions
- Easy to maintain and update
- Enables future plug-and-play functionality (conditional prompt inclusion)
- Reduces token consumption by avoiding duplication

Usage:
    from .prompts import PromptComponents
    
    prompt = f"{PromptComponents.ELEMENT_DESCRIPTION_RULES}..."
"""


class PromptComponents:
    """
    Modular, reusable prompt building blocks for CrewAI tasks.
    
    Components are organized into categories:
    - SHARED: Rules used across multiple tasks
    - PLANNING: Specific to plan_steps_task
    - ASSEMBLY: Specific to assemble_code_task
    (IDENTIFICATION components were removed in Task 16 — element
    identification is deterministic Python now, see element_identification.py)
    """
    
    # ═══════════════════════════════════════════════════════════════════════════
    # SHARED COMPONENTS - Used across multiple tasks
    # ═══════════════════════════════════════════════════════════════════════════
    
    ELEMENT_DESCRIPTION_RULES = """
--- ELEMENT DESCRIPTIONS ---
A vision model finds each element from its description, so say what the element is and where it is:
*   Kind and purpose: "email text field in the login form", not "text field".
*   Place: a page region, a container or a neighbour, e.g. "documentation link in the footer navigation", "price text below the title".
*   One item of a list or grid: the container and the position, e.g. "first item in the search results list".
*   When two areas could match, name the one to avoid: "in the results area (not in the filters)".
*   Checkbox or radio button: use that word and name its INPUT element, not the label text, e.g. "the checkbox INPUT element for 'remember me'", "the radio button INPUT element for 'male'".
"""

    # ═══════════════════════════════════════════════════════════════════════════
    # ASSEMBLY COMPONENTS - Used in assemble_code_task
    # ═══════════════════════════════════════════════════════════════════════════

    VARIABLE_DECLARATION_RULES = """
--- VARIABLE DECLARATION RULES ---
Declare in *** Variables *** every variable that no step sets:
```robot
${browser}    chromium
${headless}    True
${url}    <the address of the plan's page step>
${search_box_locator}    <the step's locator>
```
The browser is chromium, unless a step names another browser.
For Get Text results: no row here. The line that reads the text creates the variable. Never write a row without a value.
"""

    LOCATOR_RULES = """
--- LOCATOR RULES ---
The 'locator' of a step with found=true was found and tested on the live page. Copy the EXACT value into a variable of the Variables section.
DO NOT modify, improve or convert it (id=X stays id=X, never xpath=//*[@id='X']). If you think it is wrong, use it anyway and add a comment.

For a step with found=false, use a placeholder of this form, with a number or name of its own for each element. Still generate syntactically valid code: the step stays a LIVE keyword call, NEVER comment out the step:
```robot
*** Variables ***
${product_locator}    xpath=//PLACEHOLDER_FOR_elem_2

*** Test Cases ***
Test
    # WARNING: Locator not found for 'first product name'
    ${product_name}=    Get Text    ${product_locator}
```
"""

    STABILITY_WARNING_RULES = """
--- LOCATOR STABILITY WARNINGS ---
A step whose 'stability' is not 'stable' ('volatile' or 'positional') still uses its locator exactly as provided. Put this comment line directly ABOVE that step:
`# WARNING: locator for '<element_description>' is <stability> — may break in a fresh session`
"""

    VALIDATION_RULES = """
--- RULES FOR VALIDATION ---
**Rule:** Check a text read from the page with `Should Contain` and `ignore_case=True` — Get Text returns the text as displayed, and CSS can change its letter case:
- `Should Contain    ${row_text}    Shipped    ignore_case=True`
Never put the text inside quotes in an expression (`'Shipped' in "${row_text}"`): a line break or a quote in it breaks the test.

**A `Get Text` step with a 'value'**: the value is the words the element must show, so check them with `Should Contain` right after the read (a value that is a variable name, like `product_price`, only names the variable).

**A text that must NOT be there** (a condition like `'undefined' not in ${delivery_text}`) is two lines, because an empty text does not contain it either:
`    Should Not Be Empty    ${delivery_text}`
`    Should Not Contain    ${delivery_text}    undefined    ignore_case=True    collapse_spaces=True`

**NUMBERS (prices, counts)**
When you encounter any other step with keyword 'Should Be True' and a 'condition_expression' key: write it as a `Should Be True` line that is valid Python for Robot Framework. Example for a price:
*Input Step:*
`{"keyword": "Should Be True", "condition_expression": "$product_price < 9999"}`
*Output Code:*
`    ${price_numeric}=    Evaluate    float(''.join((re.fullmatch('[^0-9−-]*([−-]?)[^0-9 −-]{0,3}(?<![^A-Za-z][.])(?<!^[.])([0-9]+(?:(?:,[0-9]{2,3})*,[0-9]{3})?(?:[.][0-9]+)?)(?<![0-9][.][0-9]{3})[^0-9]*', $product_price) or {}['not one clear number: ' + $product_price]).groups()).replace(',', ''))`
`    Should Be True    ${price_numeric} < 9999`
Convert every number read with `Get Text` first, on both sides of a comparison, also for `==` and `!=`: as text, '1299' < '999' is true.
Copy that Evaluate line exactly for a number read with `Get Text`, whatever the currency or unit; change only the two variable names (`$product_price` stands in it twice). It reads `₹1,299.50`, `Rs.500`, `-$50` and `45 USD`, and stops with an error on a text it cannot be sure of (`1.299,50`, an empty one): never catch that error. If the step's expression itself picks one number out of a longer text (a split, a regex), keep that expression.
"""

    CONDITIONAL_LOGIC_HANDLING = """
--- HANDLING CONDITIONAL LOGIC ---
A step with the keys `condition_type` and `condition_value` runs only when that condition holds. You MUST write it with the `Run Keyword If` keyword:
*Input Step:*
`{"keyword": "Fill Text", "locator": "id=discount-code", "value": "SAVE10", "condition_type": "IF", "condition_value": "${total} > 100"}`
*Output Code:*
`    Run Keyword If    ${total} > 100    Fill Text    ${discount_code_locator}    SAVE10`
"""

    LOOP_HANDLING = """
--- HANDLING LOOPS AND COLLECTIONS ---
A step with the keys `loop_type` and `loop_source` becomes a `FOR` loop over `Get Elements`, with its action on the loop variable inside the loop (a `Click` step is `Click    ${element}`):

*Input Steps:*
```
Step 1: {"keyword": "Get Elements", "element_description": "all data rows", "locator": "css=.data-row"}
Step 2: {"keyword": "Get Text", "loop_type": "FOR", "loop_source": "table_rows"}
Step 3: {"keyword": "Should Contain", "value": "expected_text"}
```

*Output Code:*
```robot
    @{elements}=    Get Elements    ${rows_locator}
    FOR    ${element}    IN    @{elements}
        ${text}=    Get Text    ${element}
        Continue For Loop If    len($text.strip()) == 0
        Should Contain    ${text}    expected_text    ignore_case=True
    END
```
Skip an empty/whitespace item and keep looping: `Continue For Loop If    len($text.strip()) == 0`
In an expression write `$text`, never `'${text}'`: a line break in the text breaks it.

**`element_type: "collection"` — the locator matches MANY**
A single-element keyword on it fails at run time with `strict mode violation: locator resolved to N elements`, and `--dryrun` does NOT catch that. Resolve by CARDINALITY, not by the keyword the planner happened to write:

| Planner asked for | On a collection step, generate |
|---|---|
| `Get Text` (read them all) | `Get Elements` + FOR loop, `Get Text ${element}` inside |
| `Get Attribute` (read them all) | `Get Elements` + FOR loop, `Get Attribute ${element}` inside |
| `Click` (act on ONE of many) | use the locator EXACTLY as given — never narrow, filter or loop over it to find the row |
| `Get Element Count` | use it AS-IS — it takes a many-match selector by design |

`Get Elements` is the ONLY bulk-read keyword Browser Library has — never invent a plural one to avoid the loop.

The loop variable is an element reference: read it itself. Usually you do not need to go deeper. When the value genuinely sits on a child, chain with `>>` (`${element} >> h3 > a`), never with `>>>`: that is the iframe entry operator, right only in front of an iframe SELECTOR, and frame piercing is not possible with an element reference.
"""

    REPEAT_UNTIL_HANDLING = """
--- REPEAT UNTIL (loop_type "REPEAT" ... "UNTIL") ---
Consecutive steps with loop_type "REPEAT", followed by a `Get Text` step with loop_type "UNTIL", are ONE loop: do the REPEAT steps, read the UNTIL element, stop when it shows the UNTIL value. Steps before the REPEAT steps run once, before the loop. Assert the value after the loop, so a loop that never reaches it fails.

*Input Steps:*
```
Step 1: {"keyword": "Click", "element_description": "› next month arrow", "loop_type": "REPEAT"}
Step 2: {"keyword": "Get Text", "element_description": "month label", "value": "September 2026", "loop_type": "UNTIL"}
```

*Output Code:*
```robot
    FOR    ${attempt}    IN RANGE    50
        Click    ${next_month_locator}
        ${month_text}=    Get Text    ${month_label_locator}
        ${reached}=    Run Keyword And Return Status    Should Contain    ${month_text}    September 2026    ignore_case=True
        IF    ${reached}    BREAK
    END
    Should Contain    ${month_text}    September 2026    ignore_case=True
```
"""

    DROPDOWN_HANDLING = """
--- HANDLING DROPDOWNS BASED ON element_type AND dropdown_framework ---
Check `dropdown_framework` first, then `element_type`. In a value like 'label    X' the option text is X.

--- DECISION LOGIC ---
1. **IF dropdown_framework='tom-select'** (a box drawn over a hidden `<select>`) → choose through its own API in one line, no clicking. Write the real option text in place of `${value}`.
   The step has a `select_id` (write it in place of `${select_id}`):
```robot
Evaluate JavaScript    id=${select_id}    (el) => { const opt = Array.from(el.options).find(o => o.text.trim() === '${value}'); if (opt && el.tomselect) el.tomselect.setValue(opt.value); }
```
   The step has no `select_id`:
```robot
Evaluate JavaScript    ${locator}    (el) => { const sel = el.closest('.ts-wrapper').parentElement.querySelector('select.tomselected'); if (sel && sel.tomselect) { const opt = Array.from(sel.options).find(o => o.text.trim() === '${value}'); if (opt) sel.tomselect.setValue(opt.value); } }
```
   Any other framework name has no template: go on with `element_type`.

2. **IF element_type='select'** → Select Options By
```robot
Select Options By    ${dropdown_locator}    label    Option Text
```

3. **IF element_type='input'** (filters as you type) → Fill Text + Enter
```robot
Fill Text    ${dropdown_locator}    Option Text
Keyboard Key    press    Enter
```

4. **IF element_type='span', 'button', or 'div'** → click the trigger, then the option text
```robot
Click    ${dropdown_locator}
Click    text=Option Text
```
   If the locator contains `>>>`, the option click needs the same iframe prefix: for `iframe[id="main"] >>> [role='button']` it is `Click    iframe[id="main"] >>> text=Option Text`. (`>>>` enters an iframe, `>>` only chains selectors.)

*Example, Tom Select with select_id:*
Input: `{"locator": "css=#country-ts-control", "element_type": "dropdown", "dropdown_framework": "tom-select", "select_id": "country", "value": "label    India"}`
Output:
```robot
    Evaluate JavaScript    id=country    (el) => { const opt = Array.from(el.options).find(o => o.text.trim() === 'India'); if (opt && el.tomselect) el.tomselect.setValue(opt.value); }
```

**VERIFYING A SELECTION:** `Get Selected Options` returns a flat list of strings, the option labels: `${selected}[0]` is already the text. There is no `[label]` to index and nothing for `Get From Dictionary`, and `--dryrun` does NOT catch that mistake.
```robot
${selected}=    Get Selected Options    ${dropdown_locator}
Should Be Equal    ${selected}[0]    Option 2
```
or in one line: `Get Selected Options    ${dropdown_locator}    label    ==    Option 2`
"""

    CHECKBOX_RADIO_HANDLING = """
--- HANDLING HIDDEN RADIO BUTTONS AND CHECKBOXES ---
**When element_type is 'radio' or 'checkbox':** CSS often hides the real input, and `Click` (it has NO force option) can fail on it. Check a checkbox or select a radio button with:
```robot
    Check Checkbox    ${locator}    force=True
```
Untick a checkbox with:
```robot
    Uncheck Checkbox    ${locator}    force=True
```
For a button, link, div or other element use Click.
"""

    FILE_UPLOAD_HANDLING = """
--- HANDLING FILE UPLOADS (element_type='file-upload') ---
The locator points at the real `<input type="file">`. It is usually hidden behind a styled button: that is expected, do NOT try to make it visible.
**NEVER use Click on it or on the styled button.** A click opens the browser's native file dialog, and the test hangs. Use the file name or path of the step:
```robot
    Upload File By Selector    ${locator}    ${CURDIR}${/}customers.csv
```
If the step names NO file, use `${UPLOAD_FILE}` as the path and declare it, so the user can fill it in:
```robot
*** Variables ***
# TODO: replace with the real file to upload
${UPLOAD_FILE}    ${CURDIR}${/}test_data.csv
```
"""

    DATE_PICKER_HANDLING = """
--- HANDLING DATE PICKERS (element_type='date-picker') ---
**When datepicker_framework='flatpickr':** the input is readonly by design, so do NOT try Fill Text, do NOT remove the attribute and do NOT click through the calendar. Set the step's date through the widget in one line:
```robot
    Evaluate JavaScript    ${locator}    (el) => { const fp = el._flatpickr; if (fp) fp.setDate('2026-07-01', true); }
```
A date without a time is accepted, also when the widget shows date and time.

**When datepicker_framework='native' or missing** (plain input[type=date]): Fill Text with the step's date in ISO form (YYYY-MM-DD):
```robot
    Fill Text    ${locator}    2026-07-01
```
"""

    STATE_VERIFICATION_HANDLING = """
--- HANDLING STATE VERIFICATION (keyword='Get Classes' / 'Get Attribute') ---
A Get Classes step verifies a field's state (shows an error / invalid / highlighted). `element_classes` is the class list observed on the element after the steps before it had run, so it shows the field IN that state. Decide from what was observed, never from a guess, in this order:
1. The marker is a class in `element_classes` that contains 'invalid', 'error', 'danger', or 'warning' (e.g. "form-control invalid" → invalid):
```robot
    Get Classes    ${locator}    contains    <marker>
```
   Base classes like `form-control`, `field`, `input`, `btn` NEVER qualify: they are always on the element, so the test would pass forever, error or not.
   A state word in the step's 'value' is a cross-check only: use it if it appears in `element_classes`; if not, use the marker and add a comment that the user's word was not observed.
2. No such class, but the observed `aria_invalid` is 'true':
```robot
    Get Attribute    ${locator}    aria-invalid    ==    true
```
3. Neither, but `parent_classes` holds such a class (e.g. "form-group has-error" → has-error): check the parent:
```robot
    Get Classes    ${locator} >> xpath=..    contains    <marker>
```
4. None of the observed evidence shows a marker: do NOT pick anything else. Write a placeholder that FAILS until a human fills it, and list the observed classes:
```robot
    # TODO: replace EXPECTED_STATE_CLASS with the class your app applies to this state.
    # Observed on this element: <element_classes>; on its parent: <parent_classes>
    Get Classes    ${locator}    contains    EXPECTED_STATE_CLASS
```

For `Get Attribute` steps (the user named a specific attribute):
```robot
    Get Attribute    ${locator}    <attribute>    ==    <expected>
```
"""

    # ═══════════════════════════════════════════════════════════════════════════
    # PLANNING COMPONENTS - Used in plan_steps_task
    # ═══════════════════════════════════════════════════════════════════════════

    EXPLICIT_ELEMENTS_ONLY_RULES = """
--- ONLY EXPLICIT ELEMENTS ---
Create steps only for elements and actions the user's query mentions, nothing else.

Example, "search for shoes on example.com and get first product name and price":
1. New Page → https://example.com
2. Fill Text → search input field in the top header → "shoes"
3. Press Keys → Enter
4. Get Text → first item title in the main results list (center content area)
5. Get Text → price text below the title in the first result item
"""

    SEARCH_OPTIMIZATION_RULES = """
--- SEARCH RULES ---
*   DEFAULT for search operations: after `Fill Text` into the search box, use `Press Keys` with `Enter` instead of finding and clicking a search button.
*   EXCEPTION: if the user explicitly asks to click a search/submit button, plan that click.
"""

    PLANNING_CONDITIONAL_LOGIC = """
--- COMPARING A NUMBER (price, amount) ---
Plan two steps: `Get Text` retrieves the value, then `Should Be True` compares it in the `condition_expression` key.
Example, "check the price is below 9999":
1. Get Text → price text in the product box → store in product_price
2. Should Be True → condition_expression = "$product_price < 9999"
"""

    PLANNING_STATE_VERIFICATION = """
--- VERIFYING A FIELD'S STATE (shows an error / disabled / highlighted) ---
"The Email field shows an error", "the field is marked invalid", "the button is disabled", "the row is highlighted": each is an ELEMENT-STATE check, not a text check. Many sites show such a state ONLY by a CSS class on the field, so do NOT plan a step to read an error message.
*   Target the field itself ("Email input field in the customer form"), NOT a message element.
*   Use keyword `Get Classes`. Use `Get Attribute` only when the user names a specific attribute ("verify aria-invalid is true").
*   Put the user's own state word in 'value' ("marked invalid" → "invalid"). Leave value empty for vague phrasings like "shows an error": never guess it.

Example, "Click Save without filling anything and verify the Email field shows an error":
1. Click → Save button in the customer form
2. Get Classes → Email input field in the customer form   (no value)
"""

    PLANNING_NAMED_TEXT_CHECK = """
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

    PLANNING_LOOP_HANDLING = """
--- HANDLING LOOPS ---
When the query asks for every item of a group (e.g., "for every link", "for each item"), give that step two additional keys:
*   `loop_type`: Should be "FOR".
*   `loop_source`: Should be the element that contains the items to loop over (e.g., "the main menu").

--- REPEATING UNTIL THE PAGE SHOWS A TEXT ---
When the user asks to repeat actions until the page shows a text ("click Next until it says Done", "keep calculating again until the screen shows 5", "use the › arrow to go forward to September 2026"):
*   Plan the repeated actions once, in order, each with loop_type = "REPEAT". Steps done once before them stay ordinary steps.
*   Right after them, plan a `Get Text` step on the element that shows the text (e.g. "month label in the calendar header"), value = the text, loop_type = "UNTIL".
*   "Wait until X appears" repeats nothing: it is a wait.
"""

    PLANNING_OUTPUT_RULES = """
--- FINAL OUTPUT RULES ---
1.  You MUST respond with ONLY valid JSON in this exact format: {"steps": [...]}
2.  Each object in "steps" is a single test step with the keys "step_description", "element_description", "value", and "keyword".
3.  A check that text contains, only has or says the user's words is a `Get Text` step on the element that shows the text (on many rows: the rows), with the words in 'value'. Use "Should Be True" with a "condition_expression" key only for numbers, counts, comparisons (more than, less than, equal to a value) and text that must NOT contain the words.
4.  The keys `condition_type`, `condition_value`, `loop_type`, and `loop_source` are only for steps with conditional logic or loops; leave them out or null in every other step.
5.  If the query names no website (no URL and no site name), do not choose one: plan no step that opens a page.
6.  DO NOT add popup dismissal, cookie consent, or any steps not explicitly mentioned in user query.
"""

    # NOTE: the IDENTIFICATION COMPONENTS (FORM_ELEMENT_HANDLING,
    # SPATIAL_CONTEXT_PRESERVATION, BATCH_TOOL_FORMAT) were removed in Task 16
    # together with identify_elements_task. The one real rule they carried —
    # the checkbox/radio/toggle description rewrite — is now code:
    # element_identification.rewrite_form_description(). Descriptions are
    # forwarded verbatim by build_elements(), and there is no LLM tool call
    # left to format.

    # ═══════════════════════════════════════════════════════════════════════════
    # ASSEMBLY OUTPUT RULES
    # ═══════════════════════════════════════════════════════════════════════════

    ASSEMBLY_OUTPUT_RULES = """
--- OUTPUT JSON FORMAT ---
Write the test as Robot Framework code and reply with one JSON object and nothing else:
{"code": "*** Settings ***\\nLibrary    Browser\\n..."}
"code" holds the complete file, with \\n for newlines. No markdown fences, no explanations, no thinking text.
"""
