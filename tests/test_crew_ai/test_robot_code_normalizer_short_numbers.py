"""Tests for read_short_numbers in src.backend.crew_ai.robot_code_normalizer.

The prompt's number line read "12k" as 12, so "fewer than 5000" passed on a page that shows twelve thousand; and it refused
"Star12k (12k)", so nobody could ask for stars or followers. Each case runs the rewritten expression the way Robot does.
"""

import re
import time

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


# ---------------------------------------------------------------------------
# Several numbers and one amount of money (two real tests on 29 Dec 2026)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("checks", [[], ["Should Be True    ${price_numeric} == 14"], ["Should Be True    ${price_numeric} > 5001"]])
@pytest.mark.parametrize("text, number", [
    ("Sprite Yoga Strap 6 foot\n$14.00", 14), ("$8.00 x 1", 8), ("Pack of 3 for ₹1,299.50", 1299.5), ("2 pcs, Rs.500", 500), ("2 pcs, Rs 500", 500),
    ("Gym bag 24\n$ 14.00", 14), ("5 stars £\u00a014 each", 14), ("$8.00 each, 2 for you, $8.00", 8), ("XL 2 US$5", 5), ("4 items EUR 12.50", 12.5),
    # whole numbers beside it, however they are written
    # a minus that belongs to a word: a list, a name, a size
    ("2 - Box $5.00", 5), ("2\n-Tea $5.00", 5), ("1 Blu-ray $14.00", 14), ("1 T-XL $14.00", 14), ("1 Shirt - XL $14.00", 14), ("6-pack $14.00", 14),
    # the same in another script, in front of stars, and a word that the page writes right against the price
    ("2 पीस - कॉटन साड़ी ₹499", 499), ("Tシャツ 2枚-ブルー ¥1,200", 1200), ("3 шт - Чехол €500", 500), ("2 Mugs - ★★★★★ $14.00", 14), ("2 Carry-on$59.00", 59), ("1 T-XL€25", 25),
    ("1,200 reviews $14.00", 14), ("1,20,000 sold, 5 left, ₹1,20,000", 120000), ("No.5 candle 6 oz $14.00", 14), ("$14.00\n$14.00", 14),
])
def test_the_one_amount_of_money_is_read(text, number, checks):
    assert _read(text, *checks) == number


@pytest.mark.parametrize("text", [
    "$5.00 $6.00", "was $20.00 now $14.00", "$8.00 x 1 = 8.00 €", "3 for $5 or 4 USD", "$10-20 a day", "$10 - $20", "$10 – 20",
    "$14 99", "$14\n99", "$1 299.00", "$1\u00a0299.00", "$1.299,50", "3 x $1.299", "$14,00 for 2", "2 for $12k", "2 for $1.2 million", "2 pcs -$5.00",
    "1 item -US$5.00", "2 pcs -    $5.00", "2 pcs -\n\n\n\n\n$5.00", "2 pcs −  \u00a0 US$5.00", "1 item -US $5.00", "1 item −CA\u00a0$5.00", "2 pcs - - $5.00",
    "2 pcs $-5.00", "Balance: - $5.00", "Discount - $5.00", "Balance: − $5.00", "Balance: - Rs 5", "2 pcs -\n$5.00", "2 pcs -\u00a0$5.00", "2 pcs - ($5.00)",
    # another number with decimals: a rating, a weight, a price without its sign
    "Yoga Strap, rating 3.2 / $14.00", "Yoga Strap $14.00, rating 3.2", "4,5 von 5, €14.00", "$14.00 4,75", "0.5 oz $14.00", ".5 oz $14.00", "$8.00 x 1 = 8.00",
    "3.2 $ 4", "$14.00 $14.00", "12 € 3 pieces", "8.00 $ 1 piece", "6 foot 14.00", "6 foot, $ on request, 3 left", "5 sold (3 left)", "$", ""])
def test_two_amounts_or_none_stay_refused(text):
    with pytest.raises((KeyError, ValueError)):
        _read(text, "Should Be True    ${price_numeric} == 14")


def test_one_amount_is_searched_in_a_long_text_at_once():
    for text in ("$ 1 " * 20_000 + "$" * 20_000 + "1" * 20_000, "1 2 " + "-" * 60_000, "1 2 -" + " " * 60_000, "1 2 " + "- $ " * 20_000,
                 "1 2 " + "-US " * 20_000):
        start = time.perf_counter()
        with pytest.raises(KeyError):
            _read(text)
        assert time.perf_counter() - start < 2


# ---------------------------------------------------------------------------
# A copy of the line with other spaces
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("copied", [
    _LINE.replace("([−-]?)[^0-9 ", "([−-]?) [^0-9 "),  # a real test: "300" was refused
    _LINE.replace("[^0-9 −-]{0,3}", "[^0-9−-]{0,3}"), _LINE.replace("{0,3}(", "{0,3}  ("), _LINE.replace(") or {}", ")  or {}")])
def test_a_copy_with_other_spaces_is_the_line(copied):
    assert copied != _LINE
    changed = next(line for line in read_short_numbers(_file()).split("\n") if "    Evaluate    " in line)
    for form in (copied, changed, changed.replace("([−-]?)[", "([−-]?) [")):  # also of the line a repair is handed
        assert read_short_numbers(_file().replace(_LINE, form)) == read_short_numbers(_file())
    assert _read("300") == 300


def test_another_number_line_and_a_file_with_a_try_stay():
    for code in (_file().replace("[^0-9]*'", "[^0-9]+'"), _file("TRY", "    Log    a", "EXCEPT", "    Log    b", "END")):
        assert read_short_numbers(code) == code


# ---------------------------------------------------------------------------
# The model's own sum on the text (two real tests on a star button, 28 Dec 2026): "Star12k (12k)" ended in a ValueError
# ---------------------------------------------------------------------------

_OWN = "float($stars.replace('k', '')) * 1000 > 5000 if 'k' in $stars else int($stars.replace(',', '')) > 5000"
_OWN_2 = "float($stars.replace('k', '')) * (1000 if 'k' in $stars else 1) > 5000"
_HEAD = "*** Settings ***\nLibrary    Browser\n\n*** Test Cases ***\nT\n    ${stars}=    Get Text    id=star\n"


def _verdict(code: str, text: str) -> bool:
    """What the two lines give on a page that shows `text`; the error when the number cannot be read."""
    number, check = (line.split("    ") for line in code.splitlines()[-2:])
    assert number[1:3] == ["${stars_number}=", "Evaluate"] and check[1] == "Should Be True"
    value = eval(number[3].replace("$stars", "text"), {"re": re, "text": text})
    return eval(check[2].replace("${stars_number}", repr(value)))


@pytest.mark.parametrize("own", [
    _OWN, _OWN_2, _OWN.replace("5000 if", "5000.0 if").replace("> 5000", "> 5000.0", 1).replace("> 5000.0.0", "> 5000.0"),
    "float($stars.replace('k', '')) > 5000", "1000 * float($stars.strip().lower().replace('k', '').replace(',', '')) > 5000",
    "(float($stars.replace('k', '')) * 1000 if $stars.endswith('k') else float($stars)) > 5000",
    "float($stars.replace('M', '')) * 1000000 > 5000 if 'M' in $stars else float($stars.replace('k', '')) * 1000 > 5000"])
def test_the_models_own_sum_becomes_the_number_line(own):
    code = read_short_numbers(_HEAD + f"    Should Be True    {own}")
    assert read_short_numbers(code) == code and code.startswith(_HEAD)
    for text, passes in (("12k", True), ("Star12k\n\u00a0(12k)", True), ("Star12k\u00a0(12k)", True), ("12,034", True), ("6000", True),
                         ("4.1k", False), ("900", False), ("12", False), ("Star900\n(900)", None), ("no number", None), ("5k", None), ("", None)):
        if passes is None:
            with pytest.raises(KeyError, match="not one clear number"):
                _verdict(code, text)
        else:
            assert _verdict(code, text) is passes


@pytest.mark.parametrize("own", [
    "int(float($stars.replace('k', ''))) * 1000 > 5000",                     # 5.9k is 5000 there
    "float($stars.replace('k', '')) * 1000 * 1000 > 5000", "1000 * float($stars.replace('k', '')) * 1000 > 5000",
    "float($stars.replace('k', '')) > 5",                                    # counted in thousands: 900 would pass as 900,000
    "float($stars.replace('m', '')) * 1000 > 5000",                          # an m that is worth a thousand
    "float($stars.replace('k', '')) * 100 > 5000", "float($stars.replace('k', '')) + 1000 > 5000",
    "float($stars.replace('k', '')) * 1000 > $other", "float($stars.replace('k', '')) * 1000 == 12000",
    "float($stars.replace('k', '')) * 1000 > 5000 if 'k' in $stars else int($stars) > 6000",
    "float($stars.replace('k', '')) * 1000 > 5000 or 'many' in $stars", "5000 < float($stars.replace('k', '')) * 1000",
    "float($stars.replace('k', '000')) > 5000", "float($stars.split()[0].replace('k', '')) * 1000 > 5000",
    "float($stars.replace('k', '')) * 1000 > -5000", "float($stars.replace('k', '')) * (1000 if $x else 1) > 5000",
    "float('${stars}'.replace('k', '')) * 1000 > 5000", "float($stars.replace('k', '') * 1000 > 5000", "'k' in $stars",
    "float($stars.replace(',', '')) > 5000"])
def test_any_other_sum_stays(own):
    code = _HEAD + f"    Should Be True    {own}"
    assert read_short_numbers(code) == code


@pytest.mark.parametrize("body", [
    "    ${stars}=    Get Attribute    id=star    title\n    Should Be True    {own}",
    "    ${stars}=    Get Text    id=star\n    ${stars}=    Set Variable    12k\n    Should Be True    {own}",
    "    ${stars}=    Get Text    id=star\n    ${stars_number}=    Set Variable    1\n    Should Be True    {own}",
    "    ${stars}=    Get Text    id=star\n    Should Not Be True    {own}"])
def test_a_sum_on_anything_but_a_text_of_the_page_stays(body):
    code = _HEAD.split("    ${stars}")[0] + body.replace("{own}", _OWN)
    assert read_short_numbers(code) == code


def test_the_old_message_goes_with_its_condition_and_another_one_stays():
    code = read_short_numbers(_HEAD + f"    Should Be True    {_OWN}    msg='{_OWN}' should be true. stars: ${{stars}}")
    assert code.endswith("\n    Should Be True    ${stars_number} > 5000")
    code = read_short_numbers(_HEAD + f"    Should Be True    {_OWN}    msg=Too few stars")
    assert code.endswith("\n    Should Be True    ${stars_number} > 5000    msg=Too few stars")


def test_windows_line_ends_around_the_two_lines():
    crlf = (_HEAD + f"    Should Be True    {_OWN}\n    Close Browser").replace("\n", "\r\n")
    after = read_short_numbers(crlf)
    assert "${stars_number}" in after and "\n" not in after.replace("\r\n", "")
