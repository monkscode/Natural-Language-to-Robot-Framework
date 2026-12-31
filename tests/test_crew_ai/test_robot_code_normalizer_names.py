"""Tests for rewrite_keyword_names in src.backend.crew_ai.robot_code_normalizer.

A model that copies SeleniumLibrary names (`Click Element`, `Input Text`) gets the Browser keyword with the same
meaning, argument by argument, before any other rewrite reads the test. A call whose meaning would change is left
alone: `robot --dryrun` then fails on it, as before.
"""

from types import SimpleNamespace

import pytest

from src.backend.crew_ai.robot_code_normalizer import rewrite_keyword_names
from src.backend.services.dryrun_service import extract_and_normalize_robot_code


def _file(*steps: str, library: str = "Library    Browser\n", extra: str = "") -> str:
    return (f"*** Settings ***\n{library}\n*** Variables ***\n${{button}}    id=buy\n\n*** Test Cases ***\nBuy\n"
            + "".join(f"    {step}\n" for step in steps) + extra)


def _chain(code: str, fields=()) -> str:
    return extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)), fields)


@pytest.mark.parametrize("old, new", [
    ("Click Element    ${button}", "Click    ${button}"),
    ("click_button    id=buy    # buy it", "Click    id=buy    # buy it"),
    ("ClickLink    text=Home", "Click    text=Home"),
    ("Click Image    css=img.logo", "Click    css=img.logo"),
    ("Input Text    id=q    milk  and", "Input Text    id=q    milk  and"),  # three cells: the third means something else
    ("Input Text    id=q    a=b", "Fill Text    id=q    a=b"),
    ("Input Password    id=pw    hunter2", "Fill Text    id=pw    hunter2"),
    ("Clear Element Text    id=q", "Clear Text    id=q"),
    ("Select Checkbox    id=terms", "Check Checkbox    id=terms"),
    ("Unselect Checkbox    id=terms", "Uncheck Checkbox    id=terms"),
    ("Select From List By Label    id=size    Large", "Select Options By    id=size    label    Large"),
    ("Select From List By Value    id=size    l", "Select Options By    id=size    value    l"),
    ("Select From List By Index    id=size    2", "Select Options By    id=size    index    2"),
    ("Choose File    id=file    ${CURDIR}/a.txt", "Upload File By Selector    id=file    ${CURDIR}/a.txt"),
    ("Upload File    id=file    a.txt", "Upload File By Selector    id=file    a.txt"),
    ("Set Input Files    id=file    a.txt", "Upload File By Selector    id=file    a.txt"),
    ("Mouse Over    id=menu", "Hover    id=menu"),
    # a click with an option is a keyword of its own: `Click` takes `clickCount=2` for its mouse button and stops
    ("Double Click Element    id=buy", "Click With Options    id=buy    clickCount=2"),
    ("Click    ${button}    clickCount=2    # twice", "Click With Options    ${button}    clickCount=2    # twice"),
    ("Click    id=buy    right    delay=100ms", "Click With Options    id=buy    right    delay=100ms"),
    ("Browser.Click    id=buy    force=True", "Browser.Click With Options    id=buy    force=True"),
    ("Scroll Element Into View    id=end", "Scroll To Element    id=end"),
    ("@{rows}=    Get WebElements    css=tr", "@{rows}=    Get Elements    css=tr"),
    ("${row}=    Get WebElement    css=tr", "${row}=    Get Element    css=tr"),
    ("${url}=    Get Location", "${url}=    Get Url"),
    ("Reload Page", "Reload"),
    ("Close All Browsers", "Close Browser    ALL"),
    ("Element Should Be Visible    id=ok", "Wait For Elements State    id=ok    visible"),
    ("Element Should Not Be Visible    id=ok", "Wait For Elements State    id=ok    hidden"),
    ("Element Should Be Enabled    id=ok", "Wait For Elements State    id=ok    enabled"),
    ("Element Should Be Disabled    id=ok", "Wait For Elements State    id=ok    disabled"),
    ("Page Should Contain Element    id=ok", "Wait For Elements State    id=ok    attached"),
    ("Page Should Not Contain Element    id=ok", "Wait For Elements State    id=ok    detached"),
    ("Wait Until Element Is Visible    id=ok", "Wait For Elements State    id=ok    visible"),
    ("Wait Until Element Is Visible    id=ok    10s", "Wait For Elements State    id=ok    visible    10s"),
    ("Wait Until Element Is Not Visible    id=ok    timeout=10s",
     "Wait For Elements State    id=ok    hidden    timeout=10s"),
    ("Wait Until Element Is Enabled    id=ok", "Wait For Elements State    id=ok    enabled"),
    ("Wait Until Page Contains Element    id=ok", "Wait For Elements State    id=ok    attached"),
    ("Wait Until Page Does Not Contain Element    id=ok", "Wait For Elements State    id=ok    detached"),
    ("Element Should Contain    id=ok    Saved", "Get Text    id=ok    contains    Saved"),
    ("Element Should Not Contain    id=ok    Error", "Get Text    id=ok    not contains    Error"),
    ("Element Text Should Be    id=ok    Saved", "Get Text    id=ok    ==    Saved"),
    ("Title Should Be    Home page", "Get Title    ==    Home page"),
    ("Location Should Be    https://x.test/a", "Get Url    ==    https://x.test/a"),
    ("Location Should Contain    /cart", "Get Url    contains    /cart"),
    ("SeleniumLibrary.Click Element    id=buy", "Click    id=buy"),
    ("Browser.Click Element    id=buy", "Browser.Click    id=buy"),
])
def test_an_old_name_becomes_the_browser_keyword_with_the_same_meaning(old, new):
    fixed = rewrite_keyword_names(_file(old))
    assert fixed == _file(new)
    assert rewrite_keyword_names(fixed) == fixed


def test_bare_words_in_a_variable_are_no_locator_either():
    code = _file("Click Button    ${button}").replace("${button}    id=buy", "${button}    Submit")
    assert rewrite_keyword_names(code) == code


@pytest.mark.parametrize("step", [
    "Click    id=buy",
    "Click    id=buy    right",
    "Click    id=buy    button=right",
    "Click    text=clickCount=2",
    "Click With Options    id=buy    clickCount=2",
    "Handle Alert    ACCEPT",  # no Browser keyword with this meaning in the table
    "Check Element    id=terms",  # tick it, or check it?
    "Click Element    id=buy    modifier=CTRL",
    "Click Button    Submit",  # Selenium looks for the words, Browser for a <Submit> tag
    "Click Element    locator=id=buy",
    "Input Text    id=q    text=milk",  # Selenium's own argument name; Browser would type "text=milk"
    "Input Text    id=q    milk    clear=False",
    "Input Text    id=q",
    "Element Should Contain    id=ok    Saved    ignore_case=True",
    "Wait Until Element Is Visible    id=ok    error=Not there",
    "Wait Until Element Is Visible    id=ok    5s    Not there",
    "Wait Until Element Contains    id=ok    Saved",  # Get Text retries for 1 s only
    "Get Element Attribute    id=ok    href",  # Selenium returns the property
    "Press Keys    id=q    ENTER",  # both libraries have it
    "Other.Click Element    id=buy",
    "Run Keyword And Ignore Error    Click Element    id=buy",
    "Click Element\n    ...    id=buy",
])
def test_a_call_whose_meaning_would_change_is_left_alone(step):
    assert rewrite_keyword_names(_file(step)) == _file(step)


# Playwright raises on each of these (chromium, `page.locator(form).count()`): the dryrun must refuse them, not the run.
_SELENIUM_LOCATORS = [
    "id:buy", "name:q", "css:.a", "xpath://a", "link:Home", "partial link:Hom", "class:x", "tag:a", "identifier:q",
    "dom:document.links[0]", "jquery:.a", "sizzle:.a", "data:testid:t", "default:buy", "id: buy",
    "name=q", "link=Home", "partial link=Hom", "class=x", "tag=a", "identifier=q", "dom=document.links[0]", "jquery=.a",
    "sizzle=.a", "data=testid", "default=buy", "NAME=q", "name = q", "ID=buy", "CSS=.a", "XPATH=//a",
]


@pytest.mark.parametrize("locator", _SELENIUM_LOCATORS)
def test_a_locator_only_selenium_reads_leaves_the_call_to_the_dryrun(locator):
    code = _file(f"Click Element    {locator}", f"Input Text    {locator}    milk", "${n}=    Set Variable    " + locator,
                 "Element Should Be Visible    ${n}", "Click Element    ${sel}").replace(
        "${button}    id=buy\n", f"${{button}}    id=buy\n${{sel}}    {locator}\n")
    assert rewrite_keyword_names(code) == code


@pytest.mark.parametrize("locator", [
    "id=buy", "css=.a", "xpath=//a", "text=Home", '"Home"', "//a", "(//a)[1]", "css=#a", ".x", "a:hover", "data-testid=t",
    "input[name=q]", 'button:has-text("name=q")', "id=buy >> css=a", 'iframe[name="f"] >>> id=buy', "${EMPTY}",
])
def test_a_locator_browser_reads_too_keeps_the_new_name(locator):
    assert rewrite_keyword_names(_file(f"Click Element    {locator}")) == _file(f"Click    {locator}")


@pytest.mark.parametrize("extra", [
    "\n*** Keywords ***\nClick Element\n    [Arguments]    ${x}\n    Log    ${x}\n",
    "\n*** Keywords ***\nClick\n    [Arguments]    ${x}\n    Log    ${x}\n",
])
def test_a_file_with_its_own_keyword_of_that_name_is_left_alone(extra):
    code = _file("Click Element    id=buy", extra=extra)
    assert rewrite_keyword_names(code) == code


@pytest.mark.parametrize("library", [
    "Library    Browser\nLibrary    AppiumLibrary\n", "Library    Browser\nResource    shop.resource\n"])
def test_a_library_or_resource_that_may_define_the_name_leaves_the_file_alone(library):
    code = _file("Click Element    id=buy", "Split String    a b", library=library)
    assert rewrite_keyword_names(code) == code


def test_a_templated_test_is_left_alone():
    code = _file("[Template]    Click Element", "id=buy")
    assert rewrite_keyword_names(code) == code


def test_steps_in_a_loop_are_renamed_too():
    code = _file("FOR    ${i}    IN RANGE    3", "    Click Element    id=next", "END")
    assert rewrite_keyword_names(code) == code.replace("Click Element", "Click")


@pytest.mark.parametrize("old", ["Library    SeleniumLibrary\n", "Library    SeleniumLibrary    timeout=10s\n"])
def test_the_selenium_import_becomes_browser(old):
    assert rewrite_keyword_names(_file("Click Element    id=buy", library=old)) == _file("Click    id=buy")


@pytest.mark.parametrize("old", [
    "Library    SeleniumLibrary    AS    S\n", "Library    SeleniumLibrary\n...    timeout=10s\n"])
def test_an_aliased_or_continued_selenium_import_stays(old):
    assert old in rewrite_keyword_names(_file("Click    id=buy", library=old))


@pytest.mark.parametrize("step", [
    "${low}=    Convert To Lower Case    ${text}",
    "${low}=    Convert To Lowercase    ${text}",
    "Run Keyword If    ${x}    Split String    a b",
])
def test_the_string_library_is_imported_when_one_of_its_keywords_is_used(step):
    fixed = rewrite_keyword_names(_file(step, library="Library    Browser\r\nLibrary    Collections\n"))
    assert fixed == _file(step, library="Library    String\r\nLibrary    Browser\r\nLibrary    Collections\n")
    assert rewrite_keyword_names(fixed) == fixed


@pytest.mark.parametrize("code", [
    _file("${low}=    Convert To Lower Case    ${text}", library="Library    Browser\nLibrary    String\n"),
    _file("${low}=    Convert To Lower Case    ${text}",
          extra="\n*** Keywords ***\nConvert To Lower Case\n    [Arguments]    ${x}\n    RETURN    ${x}\n"),
    _file("Log    split"),
])
def test_the_string_library_is_not_imported_twice_or_for_an_own_keyword(code):
    assert rewrite_keyword_names(code) == code


@pytest.mark.parametrize("code", ["", "Click Element    id=buy", None])
def test_no_suite(code):
    assert rewrite_keyword_names(code) == code


# ── the chain: the names come first, so a password never lands in a line that shows it ──────────────────────

@pytest.mark.parametrize("typed", ["Input Text", "Input Password", "input_text", "SeleniumLibrary.Input Password"])
@pytest.mark.parametrize("value", ["{{SHOP_PW}}", "hunter2", "%{NLRF_SECRET_SHOP_PW}"])
def test_a_secret_typed_with_an_old_name_ends_as_fill_secret(typed, value):
    code = _chain(_file("New Browser    chromium    headless=True",
                        "New Context    viewport={'width': 1920, 'height': 1080}", "New Page    https://x.test",
                        f"{typed}    id=pw    {value}"), [("id=pw", "SHOP_PW")])
    assert "    Fill Secret    id=pw    %NLRF_SECRET_SHOP_PW" in code
    assert "hunter2" not in code and "{{" not in code and "%{" not in code


def test_a_secret_in_a_variable_typed_with_an_old_name_ends_as_fill_secret():
    code = _chain("*** Settings ***\nLibrary    SeleniumLibrary\n\n*** Variables ***\n${pw}    hunter2\n\n"
                  "*** Test Cases ***\nLogin\n    Open Browser    https://x.test    chrome\n"
                  "    Input Password    css=#pw    ${pw}\n", [("id=pw", "SHOP_PW")])
    assert "    Fill Secret    css=#pw    %NLRF_SECRET_SHOP_PW" in code and "hunter2" not in code


def test_a_bare_css_id_in_an_old_call_is_a_locator():
    code = _chain(_file("Upload File    #file    a.txt", "Page Should Contain Element    #done"))
    assert "    Upload File By Selector    css=#file    a.txt\n" in code
    assert "    Wait For Elements State    css=#done    attached" in code
