"""The cleanup chain gives its own output back: chain(chain(x)) == chain(x).

A repaired test runs through `extract_and_normalize_robot_code` again, and so does every copy of an answer that is
cleaned twice; a rewrite that reacts to its own output would change a test the user has already seen pass. One sample
per kind of rewrite, several per file where they meet.
"""

from types import SimpleNamespace

import pytest

from src.backend.crew_ai.prompts.components import PromptComponents
from src.backend.services.dryrun_service import extract_and_normalize_robot_code

_NUMBER_LINE = next(line.strip("`") for line in PromptComponents.VALIDATION_RULES.splitlines() if "    Evaluate    float" in line)
_PAGE = "    New Browser    chromium    headless=True\n    New Page    https://x.test\n"
_READ = _PAGE + "    ${x}=    Get Text    ${loc}\n"
_BODIES = {
    "old names and a missing import": _READ + "    Input Text    id=q    #1 best\n    Click Element    #go\n"
        "    ${low}=    Convert To Lowercase    ${x}\n    Element Should Contain    id=a    Saved\n"
        "    Wait Until Element Is Visible    id=b    10s\n    Title Should Be    Home\n",
    "only a Go To": "    Go To    https://x.test\n    Click    id=a\n",
    "Open Browser, then a Go To": "    Open Browser    https://x.test    chrome\n    Go To    https://x.test/cart\n",
    "a context and a late Go To": "    New Context    locale=de-DE\n    Set Browser Timeout    30s\n    Go To    https://x.test\n",
    "quoted and pasted page text": _READ + "    Should Be True    'undefined' not in \"$x\" and len(${x}.strip()) > 0\n",
    "a page text beside a number": _READ + "    Should Be True    $x != 0 and 9999 > ${x}.strip()\n    Should Be True    $x == 6\n",
    "a name inside a generator": _READ + r"    Should Be True    any(re.search(p, $x) for p in ['\d+', 'Tue'])" + "\n",
    "patterns": _READ + "    Should Match Regexp    ${x}    \\$\\d+\\.\\d{2}\n    Get Text    id=a    matches    #\\d+\n",
    "texts that start with a hash": _READ + "    ${want}=    Set Variable    #1234\n    Should Contain    ${x}    ${want}\n"
        "    Get Url    contains    #results\n",
    "a text check, a visibility check": _READ + "    Should Contain    ${x}    Order placed\n"
        "    Get Element States    id=a    contains    visible\n",
    "rows": _READ + "    @{rows}=    Get Elements    css=tr\n    FOR    ${row}    IN    @{rows}\n"
        "        ${text}=    Get Text    ${row}\n        Continue For Loop If    len(${text}.strip()) == 0\n"
        "        Should Contain    ${text}    a\n    END\n",
    "a read of one row above the loop over all": _READ + "    Get Text    ${loc}    contains    Oak\n    @{rows}=    Get Elements    ${loc}\n"
        "    ${found}=    Set Variable    ${False}\n    FOR    ${row}    IN    @{rows}\n        ${text}=    Get Text    ${row}\n"
        "        ${ok}=    Run Keyword And Return Status    Should Contain    ${text}    Oak    ignore_case=True\n        IF    ${ok}\n"
        "            ${found}=    Set Variable    ${True}\n        END\n    END\n    Should Be True    ${found}\n",
    "a row click": _READ + "    @{rows}=    Get Elements    css=tr\n    FOR    ${row}    IN    @{rows}\n"
        "        ${text}=    Get Text    ${row}\n        IF    'a' in '${text}'\n            Click    ${row}\n"
        "            BREAK\n        END\n    END\n",
    "counts that are compared": _READ + "    ${before}=    Get Element Count    css=li\n    Click    id=a\n"
        "    ${n}=    Get Element Count    css=li\n    Should Be True    $n == $before + 1\n    Get Element Count    id=b    ==    0\n",
    "a number that may be shortened": _READ + _NUMBER_LINE.replace("$product_price", "$x") + "\n    Should Be True    ${price_numeric} > 5000\n",
    "a model's own sum on a short number": _READ + "    Should Be True    float($x.replace('k', '')) * (1000 if 'k' in $x else 1) > 5000\n",
    "a double click and a sum of decimals": _READ + "    Click    id=a    clickCount=2\n" + _NUMBER_LINE.replace("$product_price", "$x")
        + "\n    Should Be True    ${price_numeric} * 10 == 62.1371192237\n",
    "an element that was never found": _READ + "    ${n}=    Get Element Count    xpath=//PLACEHOLDER_FOR_a\n    Should Be True    $n == 0\n"
        "    Wait For Elements State    xpath=//PLACEHOLDER_FOR_a    hidden\n    ${f}=    Download    xpath=//PLACEHOLDER_FOR_b\n",
    "a secret": _READ + "    Input Password    ${pw}    {{SHOP_PW}}\n    Log    ${pw}\n",
    "a typed value read back": _PAGE + "    Fill Text    id=q    Two\n    ${v}=    Get Attribute    id=q    value\n"
        "    Should Be Equal    ${v}    Two\n    Select Options By    id=s    label    Red\n    ${s}=    Get Text    id=s\n"
        "    Should Contain    ${s}    Red\n",
    "a typed value beside a text of two words": _READ + "    Should Contain    ${x}    Order placed\n    Fill Text    id=q    Two\n"
        "    ${v}=    Get Attribute    id=q    value\n    Should Be Equal    ${v}    Two\n",
    "several answers to dialogs": _READ + "".join(f"    Handle Future Dialogs    action={a}\n    Click    id=a\n"
                                                  for a in ("accept", "dismiss")),
    "one click with an answer of its own": _READ + "    Handle Future Dialogs    action=accept\n    Click    id=a\n"
        "    Wait For Alert    action=dismiss\n    Click    id=b\n",
}


def _chain(code: str) -> str:
    return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)))


@pytest.mark.parametrize("library", ["Browser", "SeleniumLibrary"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize("body", _BODIES.values(), ids=_BODIES)
def test_the_chain_gives_its_own_output_back(body, eol, library):
    code = (f"*** Settings ***\nLibrary    {library}\n\n*** Variables ***\n${{loc}}    #a\n${{pw}}    #pw\n\n"
            f"*** Test Cases ***\nT\n{body}").replace("\n", eol)
    once = _chain(code)
    assert once != code.strip()  # control: there is something to repeat
    assert _chain(once) == once


@pytest.mark.parametrize("body", _BODIES.values(), ids=_BODIES)
def test_no_rewrite_switches_another_one_off(body):
    """A `#` value makes the first rewrite write a `\\#` into the file; every rewrite after it must still do its work:
    the file comes out as with a plain value, but for that one row."""
    def with_tag(tag):
        return _chain("*** Settings ***\nLibrary    Browser\n\n*** Variables ***\n${loc}    #a\n${pw}    id=pw\n"
                      f"${{tag}}    {tag}\n\n*** Test Cases ***\nOther\n    Should Be Equal    ${{tag}}    ${{tag}}\nT\n{body}")
    assert with_tag("#tag") == with_tag("tag").replace("${tag}    tag", "${tag}    \\#tag")
