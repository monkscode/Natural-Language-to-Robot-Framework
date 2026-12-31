"""A message the request checks without saying its words: from the request to the finished test and the user's line.

browser-service is a stand-in here (its answer is given); its own side is tests/test_agent/test_message_text_live.py there.
"""

import re
from types import SimpleNamespace

import pytest

from src.backend.core.pass_quality import check_pass_quality
from src.backend.crew_ai.element_identification import (
    build_elements,
    identify_elements,
    not_found_lines,
    not_found_notice,
    words_to_demand,
)
from src.backend.crew_ai.page_words import message_checks, steady_words
from src.backend.crew_ai.plan_check import plan_misses
from src.backend.crew_ai.robot_code_normalizer import demanded_words, remove_row_click_guard
from src.backend.services.dryrun_service import extract_and_normalize_robot_code
from tests.test_crew_ai.test_element_identification import OPEN, _mapping_entry, _step

QUERY = "Open https://example.com, sign in with ann, check the success message, then log out"
BOX = "success alert message box"
SAID = "You logged into a secure area!"


# ---------------------------------------------------------------------------
# Which sentences ask for it
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, found", [
    (QUERY, {"success message"}),
    ("send the form and check the thank you message", {"thank you message"}),
    ("Verify the thank-you message after sending the form.", {"thank you message"}),
    ("check the login success notification at the top and check for a confirmation", {"login success notification", "confirmation"}),
    ("Submit it, verify the message.", {"message"}),
    ("check the  error message; then check the welcome message", {"error message", "welcome message"}),
    ("1. Open https://x.test\n2. Click Send\nExpected: a success message", {"success message"}),
    ("Click Send.\nExpected result: Error message at the top, the form stays", {"error message"}),
    ("Given I am on https://x.test\nWhen I click Send\nThen the thank-you message", {"thank you message"}),
])
def test_a_request_that_checks_a_message_and_says_no_words(text, found):
    assert message_checks(text) == found


@pytest.mark.parametrize("text", [
    "check that a success message is shown", "check the success message says Saved", "verify the success message 'Saved'",
    "check the success message is visible", "check the success message contains the order number", "check the success message of order 5",
    "check the last message", "check the chat message", "check the message in the inbox", "check the commit message", "check the status message",
    "check the messages", "check the error messages", "read the success message", "check the login page", "check the products heading",
    "check the first row", "check the price", "", None,
    "1. Click Send\nExpected: a success message is shown", "Click Send\nExpected: the message \"Saved\"", "Click Send, then the success message",
    "Given a\nWhen b\nThen a message says that the cart is empty", "Expected: the last message",
])
def test_a_request_that_does_not(text):
    """Words that are new every day, words the request says itself, and a message that only has to appear."""
    assert message_checks(text) == set()


# ---------------------------------------------------------------------------
# Which words of the page
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text, words", [
    (SAID, SAID), ("  You\u00a0logged \n×\n", "You logged"), ("✓ Saved", "Saved"), ("“Saved”", "Saved"), ("Saved – many thanks.", "Saved – many thanks."),
    ("We'll get back to you (soon)", "We'll get back to you (soon)"),
    ("Thanks for getting in touch {typed}!", "Thanks for getting in touch"),
    ("{typed}, your message was sent to {typed}.", "your message was sent to"),
])
def test_words_that_are_the_same_tomorrow(text, words):
    assert steady_words(text, ["Anna Berg", "I would like to thank you for getting back"], "Check the success message") == words


@pytest.mark.parametrize("text", [
    "", " \n ", "×", "!", "A",
    "Order 1234 was sent", "You have ٣ messages", "Saved at 10:30",
    "Saved\nYour changes are live", "Name\nEmail\nPhone",
    "word " * 60,
    "Saving...", "Saving…", "Processing your request", "Please wait", "Loading",
    "Come back on Monday", "Offer ends in May", "Welcome, today is your day", "Good evening, Ann", "Sent a minute ago",
    "Use ${name} here", "a \\d b", "50% off", "a = b", "a #tag", "me@example.com", "file_name", "a [b] c", "a | b", "a * b", "a $ b", "a + b", "x{y}",
    "Your username is invalid!", "Sorry, that did not work", "Can't sign you in",
    "Thanks {typed}!", "Hello {typed}", "{typed}",
    "Thanks Anna, we got your message", "BERG was added",
])
def test_words_that_are_not_or_that_robot_would_read(text):
    assert steady_words(text, ["Anna Berg"], "Check the success message") is None


@pytest.mark.parametrize("text", [
    "Welcome back, John Smith!", "Hello, John Smith", "Welcome, Anna Berg!", "Welcome John!", "Your item Sauce Backpack was added to the cart", "Added to cart. Only three left in stock",
    "You have two new notifications", "You have thirteen new messages",
    "Forty people joined", "Your spring discount is active", "Merry Christmas! Your message was sent", "We use cookies to improve your experience. Accept",
    "One item added", "Zero items in your cart", "Fall sale has started", "_Saved_", "Saved_"])
def test_a_name_a_number_a_season_and_a_cookie_note_are_not_the_message(text):
    assert steady_words(text, (), "Check the success message") is None


@pytest.mark.parametrize("text", ["Your Order Has Been Placed", "MESSAGE SENT", "Welcome Back!", "Welcome to the secure area", "Welcome To Our Shop", "Thank you! Your message was sent."])
def test_capitals_that_name_nobody(text):
    assert steady_words(text, (), "Check the success message") is not None


@pytest.mark.parametrize("text", ["Action unsuccesful, please try again", "You cannot do that", "Forbidden", "Access blocked"])
def test_a_failure_is_demanded_only_when_the_sentence_asks_for_one(text):
    assert steady_words(text, (), "Check the notification message") is None
    assert steady_words(text, (), "Check the error message") == text
    assert steady_words(text, (), "Check the message", "Log in with a wrong password and check the message") == text
    assert steady_words(text, (), "Check the success message", "Log in with a wrong password, then a right one") is None


def test_a_failure_is_the_message_when_the_sentence_does_not_check_a_success():
    assert steady_words("Your username is invalid!", (), "Check the error message") == "Your username is invalid!"


# ---------------------------------------------------------------------------
# The plan: who is asked, and what comes back
# ---------------------------------------------------------------------------

def read(said="Check the success message", **more):
    return _step("Get Text", BOX, **{"step_description": said, **more})


def shown(said="Check the success message is visible", value="visible", **more):
    return _step("Wait For Elements State", BOX, value, **{"step_description": said, **more})


def asked(*steps, query=QUERY):
    return [bool(e.get("wants_text")) for e in build_elements([OPEN, *steps], query)[0] if e["description"] == BOX]


TYPE = _step("Fill Text", "user name field", "ann")
GO = _step("Click", "sign in button")


@pytest.mark.parametrize("steps, query", [
    ([TYPE, GO, read()], QUERY), ([TYPE, GO, shown()], QUERY), ([shown(value=None)], QUERY), ([shown(), read()], QUERY),
    ([read()], "log in"),                                                 # the plan's own sentence says it
    ([read("Get the text of the success message")], QUERY),               # the request does
])
def test_browser_service_is_asked_for_the_words(steps, query):
    assert asked(*steps, query=query) == [True]


@pytest.mark.parametrize("steps, query", [
    ([shown()], "log in and check that a success message is shown"),      # to be shown is all it asks
    ([read(value="Saved")], QUERY), ([shown(value="hidden")], QUERY), ([shown("Check the success message is gone")], QUERY),
    ([read("Get the text of the success message")], "log in"), ([read("Check the products heading")], "check the products heading"),
    ([read(loop_type="FOR")], QUERY), ([read(condition_type="IF", condition_value="${n} > 1")], QUERY),
    ([_step("Get Texts", BOX, step_description="Check the success message")], QUERY),
    ([_step("Fill Text", BOX, "x"), read()], QUERY),                      # browser-service acts on it
    ([_step("Drag And Drop", "a box"), read()], QUERY),             # a step nobody did stands before it
])
def test_and_not_for_any_other_step(steps, query):
    assert not any(asked(*steps, query=query))


def test_a_message_that_was_clicked_is_asked_for_at_its_second_look():
    assert asked(_step("Click", BOX), read()) == [False, True]


def identified(*steps, query=QUERY, found=True, **answer):
    def run_tool(elements, url, user_query):
        return {"status": "success", "locator_mapping": {
            e["id"]: _mapping_entry("id=flash", **answer) if e.get("wants_text") and found else _mapping_entry(f"id={e['id']}")
            for e in elements}}
    return identify_elements([dict(step) for step in (OPEN, *steps)], query, run_tool=run_tool)


def test_the_words_go_on_the_plan_the_writer_never_sees():
    out = identified(TYPE, GO, shown(), page_text=SAID)
    assert SAID not in str(out["steps"]) and "page_words" not in str(out["steps"])
    assert words_to_demand(out["plan_steps"]) == (("id=flash", SAID, BOX),)
    assert [{k: v for k, v in step.items() if k != "page_words"} for step in out["plan_steps"]] == out["steps"]


@pytest.mark.parametrize("answer", [{}, {"page_text": None}, {"page_text": 5}, {"page_text": "Order 5 sent"}, {"page_text": "Hello ann again"}])
def test_without_steady_words_the_plan_is_as_before(answer):
    """An older browser-service sends no key at all."""
    out = identified(TYPE, GO, read(), **answer)
    assert out["plan_steps"] == out["steps"] and words_to_demand(out["plan_steps"]) == ()


def test_a_fault_costs_the_words_never_the_generation(monkeypatch):
    monkeypatch.setattr("src.backend.crew_ai.element_identification._page_words", lambda *a: 1 / 0)
    out = identified(read(), page_text=SAID)
    assert out["plan_steps"] == out["steps"] and out["summary"]["found"] == 1


def test_a_stored_secret_is_no_typed_word():
    """Its name must not cut a word of the page."""
    out = identified(_step("Fill Text", "field", "{{SECURE_AREA}}"), read(), page_text=SAID)
    assert words_to_demand(out["plan_steps"])


# ---------------------------------------------------------------------------
# The finished test
# ---------------------------------------------------------------------------

HEAD = ("*** Settings ***\nLibrary    Browser    timeout=30s\n\n*** Variables ***\n${flash}    id=flash\n\n*** Test Cases ***\nT\n"
        "    New Browser    chromium    headless=True\n    New Context    viewport={'width': 1920, 'height': 1080}\n    New Page    https://example.com\n")
READ = "    ${message}=    Get Text    ${flash}\n"
VISIBLE = "    Wait For Elements State    ${flash}    visible\n"
END = "    Click    id=out\n"
PATTERN = ("(?i)(?<![0-9a-z_])You[^\\\\S\\\\r\\\\n]+logged[^\\\\S\\\\r\\\\n]+into[^\\\\S\\\\r\\\\n]+a[^\\\\S\\\\r\\\\n]+secure[^\\\\S\\\\r\\\\n]+area!")
WAIT = f"    Run Keyword And Ignore Error    Wait Until Keyword Succeeds    30s    250ms    Get Text    ${{flash}}    matches    {PATTERN}\n"


def check(variable="message"):
    return (f"    Should Match Regexp    ${{{variable}}}    {PATTERN}    msg='${{{variable}}}' does not contain '{SAID}' "
            "(whole words, any letter case)    values=False\n")


def plan(*steps, words=SAID):
    return [{**step, "found": True, "locator": "id=flash", **({"page_words": words} if words else {})} for step in steps or (read(),)]


def chain(body, steps=None):
    code = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=HEAD + body)), (), plan() if steps is None else steps)
    again = extract_and_normalize_robot_code(SimpleNamespace(pydantic=SimpleNamespace(code=code)), (), plan() if steps is None else steps)
    assert again == code
    return code + "\n"


@pytest.mark.parametrize("own", ["", "    Should Not Be Empty    ${message}\n", "    Should Not Be Empty    ${message}    msg=No message\n"])
def test_the_test_demands_the_words(own):
    """In place of the writer's own `Should Not Be Empty`; the form is the one of every other text check."""
    assert chain(READ + own + END) == HEAD + WAIT + READ + check() + END
    written = f"    Should Contain    ${{message}}    {SAID}\n"
    assert chain(READ + written + END, []) == HEAD + READ + check() + END


def test_a_log_may_stand_between():
    log = "    Log    ${message}\n"
    assert chain(READ + log + "    Should Not Be Empty    ${message}\n" + END) == HEAD + WAIT + READ + log + check() + END
    assert chain(READ + log + END) == HEAD + WAIT + READ + check() + log + END


def test_a_test_that_only_waits_for_the_message():
    read_it = "    ${flash_text}=    Get Text    ${flash}\n"
    for steps in (plan(shown()), plan(read())):
        assert chain(VISIBLE + END, steps) == HEAD + VISIBLE + WAIT + read_it + check("flash_text") + END
    literal = VISIBLE.replace("${flash}", "id=flash")
    assert "    ${message_text}=    Get Text    id=flash\n" in chain(literal + END)


def test_without_the_pages_words_everything_is_as_it_was():
    assert chain(VISIBLE + END, plan(shown(), words=None)) == HEAD + VISIBLE + END
    assert "    Should Not Be Empty    ${message}    msg=The element shows no text" in chain(READ + END, plan(words=None))


@pytest.mark.parametrize("body", [
    READ + "    Should Contain    ${message}    Welcome\n", READ + "    Should Be True    len($message) > 3\n",
    READ + "    ${low}=    Convert To Lower Case    ${message}\n", "    Get Text    ${flash}    ==    Saved\n",
    VISIBLE + READ + "    Should Contain    ${message}    Welcome\n",
    VISIBLE + VISIBLE, "    Wait For Elements State    ${flash}    hidden\n", "    Wait For Elements State    id=other    visible\n",
    VISIBLE + "    ${flash_text}=    Get Text    id=other\n    Should Not Be Empty    ${flash_text}\n",
    "    IF    1 > 0\n    " + READ + "    END\n", "    IF    1 > 0\n    " + VISIBLE + "    END\n",
    "    [Timeout]    1 minute\n" + READ, "    TRY\n    " + VISIBLE + "    EXCEPT\n        Log    a\n    END\n" + VISIBLE,
    READ + "\n*** Keywords ***\nShould Match Regexp\n    [Arguments]    ${x}\n    Log    ${x}\n",
])
def test_a_test_that_checks_the_text_itself_or_is_not_plain_is_left_alone(body):
    assert "secure" not in chain(body)


def test_two_reads_of_the_element_only_must_not_be_empty():
    """Before and after a click: nobody knows which of them the page's words belong to."""
    out = chain(READ + END + READ.replace("message", "later"))
    assert "secure" not in out and out.count("Should Not Be Empty") == 2


def test_an_empty_check_of_another_text_stays():
    """It names the message only in its own error text."""
    other = "    ${other}=    Get Text    id=other\n    Should Not Be Empty    ${other}    msg=${message}\n"
    assert "    Should Not Be Empty    ${other}    msg=${message}\n" in chain(READ + other + END)


@pytest.mark.parametrize("body", [VISIBLE, READ])
def test_a_branch_that_may_change_the_locator_demands_no_words(body):
    branch = "    IF    ${False}\n        ${flash}=    Set Variable    id=other\n    END\n"
    steps = [{**step, "locator": "id=other"} for step in plan()]
    assert "secure" not in chain(branch + body + END, steps)


def test_the_user_is_told_about_the_message_whose_words_are_checked():
    """Two messages say the same; the test checks the words of the first and only reads the second twice."""
    second = "    ${late}=    Get Text    id=second\n"
    steps = plan()
    steps.append({**steps[0], "locator": "id=second", "element_description": "second message"})
    code = chain(READ + second + END + second.replace("late", "later"), steps)
    assert code.count("Should Match Regexp") == 1
    assert [told["description"] for told in demanded_words(code, words_to_demand(steps))] == [steps[0]["element_description"]]


def test_two_texts_of_one_element_are_none():
    assert "secure" not in chain(READ + END, [*plan(), *plan(words="You are out")])


def test_windows_line_ends_and_the_last_line():
    for body in (READ, VISIBLE):
        want = chain(body)
        crlf = extract_and_normalize_robot_code(
            SimpleNamespace(pydantic=SimpleNamespace(code=(HEAD + body).replace("\n", "\r\n")[:-2])), (), plan())
        assert crlf.replace("\r\n", "\n").rstrip("\n") == want.rstrip("\n") and "\n" not in crlf.replace("\r\n", "")


def test_the_pattern_finds_the_message_and_not_another_one():
    pattern = PATTERN.replace("\\\\", "\\")
    for text in (SAID, "YOU LOGGED  INTO a\u00a0secure area!\n×"):
        assert re.search(pattern, text)
    for text in ("", "You logged out of the secure area!", "You logged\ninto a secure area!", "xYou logged into a secure area!"):
        assert not re.search(pattern, text)


def test_learning_the_repair_the_suggestion_and_the_plan_check_see_a_check():
    code = chain(READ + END)
    shown_to_them = remove_row_click_guard(code)
    assert shown_to_them == HEAD + READ + check() + END
    assert [f for f in check_pass_quality(shown_to_them, QUERY) if f.hollow] == []
    assert [f.shape for f in check_pass_quality(HEAD + READ + END, QUERY) if f.hollow] == ["VERIFY_WITHOUT_ASSERTION"]
    steps = [*plan(), {**GO, "found": True, "locator": "id=out"}]
    assert plan_misses(code, steps) == []
    # a repair that dropped our check gets it back, one that wrote another check keeps its own
    assert chain(shown_to_them.removeprefix(HEAD).replace(check(), "")) == code


# ---------------------------------------------------------------------------
# What the user reads
# ---------------------------------------------------------------------------

def test_the_user_is_told_only_what_the_finished_test_checks():
    words = words_to_demand(plan())
    assert demanded_words(chain(READ + END), words) == [{"description": BOX, "words": SAID}]
    assert demanded_words(chain(READ + END, plan(words=None)), words) == []
    assert demanded_words(chain(READ + END), ()) == []


def test_the_user_is_told_when_the_check_reads_a_copy_or_the_file_cannot_be_read():
    words, told = words_to_demand(plan()), [{"description": BOX, "words": SAID}]
    code = chain(READ + END)
    copy = "    ${copy}=    Set Variable    ${message}\n"
    copied = code.replace(check(), copy + check("copy"))
    assert demanded_words(copied, words) == told
    assert demanded_words(copied.replace(copy, copy.replace("${message}", "Saved")), words) == []
    unread = code.replace(HEAD, HEAD + "    VAR    ${n}    1\n")
    assert demanded_words(unread, words) == told
    assert demanded_words(unread.replace(check(), "    # " + check().strip() + "\n"), words) == []


def test_the_line_and_the_subtitle():
    lines = not_found_lines([], texts=[{"description": BOX, "words": SAID}])
    assert lines == [
        "Delivered — the test checks words the page showed, not your request",
        f"Your request asks to check “{BOX}” but does not say its words. The page showed “{SAID}”, and the test checks these "
        "words: please check that they are right. If they are not right, write the right words in your request and generate again.",
        "You can still edit the code or run the test."]
    assert not_found_notice(0, page_words=True) == "The test checks words the page showed — details in Generation Logs below"
    assert not_found_lines([], idle_enters=["search"], texts=[{"description": BOX, "words": SAID}])[0].startswith("Delivered — pressing Enter")
