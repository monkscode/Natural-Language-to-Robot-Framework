"""
Shared URL utilities — used across the framework.

Provides generic URL parsing functions that are independent of any
specific subsystem (optimization, learning, etc.).
"""

from urllib.parse import urlparse


def trim_address(text: str) -> str:
    """An address cut out of a sentence, without the marks that belong to the sentence: "https://x.test/a)." is
    "https://x.test/a". A bracket the address opened itself stays: "…/wiki/Python_(language)"."""
    marks = ".,;:!?\"'>”’»"
    address = text.rstrip(marks)
    extra = address.count(")") - address.count("(")
    while extra > 0 and address.endswith(")"):
        address, extra = address[:-1].rstrip(marks), extra - 1
    return address


def extract_domain(url: str) -> str:
    """
    Extract domain from URL. Generic utility used across the framework.

    Strips the 'www.' prefix and normalises to lowercase.

    Examples:
        "https://www.demoqa.com/elements" → "demoqa.com"
        "http://the-internet.herokuapp.com" → "the-internet.herokuapp.com"
        "invalid" → "unknown"
    """
    try:
        parsed = urlparse(url)
        hostname = parsed.netloc.lower().replace("www.", "")
        return hostname if hostname else "unknown"
    except Exception:
        return "unknown"
