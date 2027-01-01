"""
The words of a message the request wants checked and does not say

"Check the success message" names no words, so the test only proved that the message is not empty. Now it demands the words
the page showed while the test was written, and the Generate page asks the user to look at them (owner, 28 Dec 2026). When
a site changes its wording, such a test turns red: that was the known cost.

`message_checks` says which sentences ask for that, `steady_words` which words of the page may be demanded: only those
that will be the same tomorrow. Both are allowlists. What they do not know stays as it was: the text must not be empty.

shortcut: English only, as the plan check is; upgrade when plans in another language come.

Referenced by: src/backend/crew_ai/element_identification.py (which step asks, the words for the plan, the user's line)
Depends on: src/backend/core/pass_quality.py (what a written test case expects)
"""

import re
from collections.abc import Iterable

from src.backend.core.pass_quality import expectations

# What a message may be called. Not "status", "latest", "chat", "email", "commit": such a message is content, new every day.
_KIND = (r"(?:success(?:ful)?|error|failure|warning|validation|confirmation|thank[ -]you|thanks|welcome|info|information|flash|alert"
         r"|toast|result|completion|log-?in|log-?out|sign-?in|sign-?up|registration|submission)")
_NOUN = r"(?:message|notification|notice|toast|alert|confirmation)"
# What may follow: the end, the next step, or where it stands. Never a claim of its own ("is shown", "says", "contains").
_NEXT = r"(?=\s*(?:$|[.,;!]|(?:and|then|after|once|when)\b|(?:text|box|banner)\s*(?:$|[.,;!])))"
_PLACE = r"(?=\s+(?:on|in|at|above|below)\b)"
_WHICH = r"(?:the|an?|its|your|my)\s+"
_MESSAGE = rf"((?:{_KIND}[ -]+)+{_NOUN}(?:{_NEXT}|{_PLACE})|{_NOUN}{_NEXT})"
_CHECK_RE = re.compile(
    rf"\b(?:verify|verifies|checks?|confirm|ensure|validate|assert|make sure of)\s+(?:for\s+)?{_WHICH}{_MESSAGE}", re.IGNORECASE)
_EXPECTED_RE = re.compile(rf"(?:{_WHICH})?{_MESSAGE}", re.IGNORECASE)


def plain(text: str) -> str:
    """Lower case, one space between words, "thank-you" as "thank you"."""
    return " ".join(re.sub(r"[\s-]+", " ", text).split()).casefold()


def message_checks(text: str | None) -> set[str]:
    """The messages a request or a step's sentence asks to check without saying anything about them: {"success message"}."""
    expected = [match[1] for line in expectations(text or "") if (match := _EXPECTED_RE.match(line))]
    return {plain(message) for message in _CHECK_RE.findall(" ".join((text or "").split())) + expected}


_TYPED = "{typed}"  # browser-service's mark for a text the plan typed: it never sends the text itself
_LONGEST = 200
# Nothing Robot or a regular expression would read beyond the whole-word form's own escapes, no digit, no `_`.
_MARKS = frozenset(" .,!?:;()'\"’‘“”«»&/–—-")
# Not the same tomorrow, or not the last state of the message.
_PASSING_RE = re.compile(
    r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b"
    r"|\b(?:january|february|march|april|june|july|august|september|october|november|december)\b|\b(?:in|on|until|by|before|of) may\b"
    r"|\b(?:today|tonight|tomorrow|yesterday|ago|just now)\b|\bgood (?:morning|afternoon|evening|night)\b"
    r"|\b(?:please wait|one moment)\b"
    r"|\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|twenty|(?:thir|for|fif|six|seven|eigh|nine)ty|dozens?|hundreds?|thousands?|millions?|several)\b"
    r"|\b(?:christmas|new year|easter|diwali|holidays?|season|spring|summer|autumn|fall|winter)\b|\bcookies?\b"
    r"|^(?:saving|loading|sending|processing|submitting|uploading|updating|checking|verifying|signing|logging|creating|working)\b"
    r"|(?:\.\.|…)$", re.IGNORECASE)
_GOOD_RE = re.compile(r"\b(?:success\w*|thank\w*|confirm\w*|welcome|completion)\b", re.IGNORECASE)
_BAD_RE = re.compile(
    r"\b(?:errors?|fail\w*|invalid|incorrect|wrong|denied|forbidden|blocked|rejected|declined|refused|unauthori[sz]ed|unsuccess\w*|unable|not|cannot|required|missing|expired|sorry|try again|already|must)\b"
    r"|n[’']t\b", re.IGNORECASE)


# The sentence asks for a failure. Not said, a failure on the page is one the user has to see, never what the test demands.
_FAILURE_ASKED_RE = re.compile(r"\b(?:errors?|fail\w*|warnings?|validation|invalid|wrong)\b", re.IGNORECASE)


_GREETING_RE = re.compile(r"\b(?i:hello|hi|hey|dear|welcome(?: back)?)\b,?\s+(?!(?i:back|to)\b)[^\W\d_a-z]")


def _holds_a_name(words: str) -> bool:
    """A greeting of somebody ("Hello, John Smith"), or a capital inside a sentence that is not written in capitals
    throughout: "Your item Sauce Backpack was added"."""
    if any(match[0][-1].isupper() for match in _GREETING_RE.finditer(words)):
        return True
    inside = [w for part in re.split(r"[.!?:]\s+", words) for w in re.findall(r"[^\W\d_]{2,}", part)[1:]]
    return any(w[0].isupper() for w in inside) and any(w.islower() and len(w) > 3 for w in inside)


def _trimmed(part: str) -> str:
    """From the first letter or digit to the last one, or the sentence's own end mark: "✓ Saved! ×" is "Saved!"."""
    start = next((i for i, c in enumerate(part) if c.isalnum()), len(part))
    end = max((i + 1 for i, c in enumerate(part) if c.isalnum() or c in ".!?)…"), default=0)
    return part[start:end]


def steady_words(text: str, typed: Iterable[str], said: str, request: str = "") -> str | None:
    """The words of the page's `text` a test may demand, on one line; None when they may be others tomorrow.

    None for a text with a digit, of several lines (a section, a list, a title with its text), a very long one, one that
    is still on its way ("Saving..."), a day or a greeting of the hour, a character Robot or a pattern could read, a
    failure where neither the sentence `said` nor the `request` speaks of one ("a wrong password"), one with a name in it, and one that holds a word of a short `typed` text (a first name).
    A typed text itself stands as `{typed}` in it: then the longest part beside it, from three words on.
    """
    lines = [line for line in (" ".join(row.split()) for row in text.splitlines()) if re.search(r"[^\W\d_]{2}", line)]
    if len(lines) != 1 or re.search(r"\d", text):
        return None
    parts = lines[0].split(_TYPED)
    part = max(parts, key=len)
    words = _trimmed(part) if "_" not in part else ""  # the whole-word form does not match beside a `_`
    own = {word for value in typed if len(value.split()) <= 4 for word in re.findall(r"[^\W_]{3,}", value.casefold())}
    if (len(words) > _LONGEST or not all(c.isalpha() or c in _MARKS for c in words) or not words or _PASSING_RE.search(words)
            or (len(parts) > 1 and len(re.findall(r"[^\W\d_]{2,}", words)) < 3)
            or own & set(re.findall(r"[^\W_]+", words.casefold()))
            or _holds_a_name(words)
            or (_BAD_RE.search(words) and (_GOOD_RE.search(said) or not _FAILURE_ASKED_RE.search(f"{said} {request}")))):
        return None
    return words


def message_line(description: str, words: str) -> str:
    """What the user reads about one message whose words the test took from the page."""
    return (f"Your request asks to check “{description}” but does not say its words. The page showed “{words}”, and the test "
            "checks these words: please check that they are right. If they are not right, write the right words in your request "
            "and generate again.")
