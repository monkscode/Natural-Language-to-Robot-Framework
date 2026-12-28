"""Tests for read_short_numbers in src.backend.crew_ai.robot_code_normalizer.

The prompt's number line read "12k" as 12, so "fewer than 5000" passed on a page that shows twelve thousand; and it refused
"Star12k (12k)", so nobody could ask for stars or followers. Each case runs the rewritten expression the way Robot does.
"""

import re

import pytest

from src.backend.crew_ai.prompts.components import PromptComponents
from src.backend.crew_ai.robot_code_normalizer import read_short_numbers

_LINE = next(line.strip("`") for line in PromptComponents.VALIDATION_RULES.splitlines() if "    Evaluate    float" in line)


def _file(*checks: str) -> str:
    return ("*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    ${product_price}=    Get Text    id=p\n"
            + "\n".join([_LINE, *(f"    {check}" for check in checks)]))


def _read(text: str, *checks: str) -> float:
    after = read_short_numbers(_file(*checks))
    assert read_short_numbers(after) == after
    line = next(line for line in after.split("\n") if "    Evaluate    " in line)
    assert after.replace(line, _LINE) == _file(*checks)  # nothing else changes
    assert "\\" not in line and len(line.strip().split("    ")) == 3
    return eval(line.split("    Evaluate    ")[1].replace("$product_price", "text"), {"re": re, "text": text})


@pytest.mark.parametrize("text, number", [
    ("12k", 12000), ("12K", 12000), ("Star12k\n(12k)", 12000), ("Star 12.3k", 12300), ("1.2M views", 1200000), ("3,4 Mio. Aufrufe", 3400000),
    ("3,4\u00a0Mio.", 3400000), ("12 thousand", 12000), ("2 Million", 2000000), ("350 Tsd.", 350000), ("$400k", 400000), ("10k+ downloads", 10000),
    # as before
    ("12,034", 12034), ("₹1,299.50", 1299.5), ("Rs.500", 500), ("45 USD", 45), ("5 km", 5), ("3 kB", 3), ("4 m", 4), ("12MB", 12),
    ("(6)", 6), ("7 minutes", 7), ("30 Mbit", 30),
    # a letter with an accent is a letter, in every alphabet that mixes with these three
    ("499 Kč", 499), ("499Kč", 499), ("12 Käufer", 12), ("3 Mädchen", 3), ("5 März", 5), ("3 Müşteri", 3), ("5 Kştır", 5), ("3 Mỹ", 3),
    ("5 kΩ", 5), ("5 км", 5), ("12 Μήνες", 12),
    # a sign, or a script that puts no space between a number and its word, is none
    ("12k★", 12000), ("12k…", 12000), ("12k€", 12000), ("3M×", 3000000), ("12k人", 12000), ("12k명", 12000),
])
def test_a_plain_short_number_is_read_for_more_or_less_than(text, number):
    assert _read(text, "Should Be True    ${price_numeric} > 5001") == number


@pytest.mark.parametrize("text", [
    "12k", "Star12k\n(12k)", "1.2M", "3,4 Mio.", "12 thousand"])
@pytest.mark.parametrize("checks", [
    ["Should Be True    ${price_numeric} == 12000"], ["Should Be True    ${price_numeric} != 5"],
    ["Should Be Equal As Numbers    ${price_numeric}    12"], ["Should Be True    ${price_numeric} < ${other}"],
    ["Should Be True    ${price_numeric} > 5", "Should Be True    ${price_numeric} < 99999999"], ["Log    ${price_numeric}"], []])
def test_it_is_refused_for_everything_else(text, checks):
    """Before: 12k == 12, and 1.2M != 5000."""
    with pytest.raises(KeyError) as error:
        _read(text, *checks)
    assert error.value.args == (f"not one clear number: {text}",)


@pytest.mark.parametrize("text, limit, clear", [
    ("12k", "11000", True), ("12k", "11001", False), ("12k", "12000", False), ("12k", "12034", False), ("12k", "12999", False), ("12k", "13000", True),
    ("1.2M", "1100000", True), ("1.2M", "1250000", False), ("1.2M", "1300000", True), ("5k", "5000", False), ("5.1k", "5000", True)])
def test_it_is_refused_when_the_limit_is_too_near(text, limit, clear):
    """12k is anything from 11,500 (rounded) to 12,999 (cut): nobody knows whether that is more than 12,000."""
    if clear:
        assert _read(text, f"Should Be True    ${{price_numeric}} > {limit}") > 1000
    else:
        with pytest.raises(KeyError, match="not one clear number"):
            _read(text, f"Should Be True    ${{price_numeric}} > {limit}")


def test_a_plus_sign_of_another_word_is_none():
    assert _read("12k C++ repos", "Should Be True    ${price_numeric} < 20000") == 12000


@pytest.mark.parametrize("text", ["10k+", "10k+ downloads (10k+)", "10k (10k+)", "10k+10k+", "10 thousand+", "0.01M +"])
@pytest.mark.parametrize("check, proved", [
    ("> 5001", True), ("> 9999", True), (">= 10000", True), ("> 10000", False), (">= 10001", False),
    ("< 20000", False), ("<= 99999999", False), ("< 5000", False)])
def test_an_open_ended_number_is_read_only_where_its_lower_bound_is_enough(text, check, proved):
    """"10k+" may be 25,000: "fewer than 20000" passed on it."""
    if proved:
        assert _read(text, f"Should Be True    ${{price_numeric}} {check}") == 10000
    else:
        with pytest.raises(KeyError, match="not one clear number"):
            _read(text, f"Should Be True    ${{price_numeric}} {check}")


@pytest.mark.parametrize("text, number", [("+10k", 10000), ("10,000+", 10000)])
def test_a_plus_in_front_or_behind_a_written_out_number_changes_nothing(text, number):
    assert _read(text, "Should Be True    ${price_numeric} < 20000") == number


@pytest.mark.parametrize("text", [
    "12 k", "40 M", "1,200k", "12.345k", ".5k", "-12k", "12k of 15k", "12k (12,034)", "5 items 12k", "3 billion", "2bn", "12k - 15k", "1 200k"])
def test_what_is_not_plain_is_never_guessed(text):
    with pytest.raises((KeyError, ValueError)):
        _read(text, "Should Be True    ${price_numeric} > 5001")


def test_every_letter_of_the_latin_greek_and_cyrillic_alphabets_is_one():
    line = next(x for x in read_short_numbers(_file("Should Be True    ${price_numeric} > 5001")).split("\n") if "    Evaluate    " in x)
    code = compile(line.split("    Evaluate    ")[1].replace("$product_price", "text"), "line", "eval")
    letters = [c for c in map(chr, [*range(0x250), *range(0x370, 0x530), *range(0x1E00, 0x2000)]) if c.isalpha() and c not in "ªµº"]
    assert len(letters) > 1000
    assert [c for c in letters if eval(code, {"re": re, "text": f"5 K{c}"}) != 5] == []


def test_another_number_line_and_a_file_with_a_try_stay():
    for code in (_file().replace("[^0-9]*'", "[^0-9]+'"), _file("TRY", "    Log    a", "EXCEPT", "    Log    b", "END")):
        assert read_short_numbers(code) == code
