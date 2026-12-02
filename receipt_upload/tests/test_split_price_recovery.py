"""Leading-dot prices and shattered price-column fragments, gated.

Both come from one photograph, CVS image 896da801 (printed subtotal 5.88,
total 5.95), whose ITEMS zone is ``fixtures/multi_buy_promo_zone.json``::

    1 BLOOM PEACH MANGO 12Z      2.50F     OCR: "2."  "50F"
    1 BLOOM STRW WTRMLN 12Z      2.50F     OCR: "Z."  "50F"
    2 4X6 PRINTS PIS    4X6       .88T     OCR: "."   "88T"
    1 4X6 SUMMARY PRINT 4X6       .00T     OCR: "."   "OOT"

Turning any of that text into a price is a guess, so NOTHING here is read
by the ordinary decode. ``extract_items`` trials the repairs tier by
tier (``blocks.repair_priceless_band``) and keeps a tier only when

* the decode then equals the printed total to the cent, and
* every repaired word is the price of a returned, counted item --
  positive and not a discount.

Without a summary there is no proof and nothing is repaired.

The first version of this change restored leading-dot prices in
``_zone_bands``, ungated. Review (PR #1770) showed that minted prices:
``TOMATOES 5 .99`` shipped 0.99, ``NET WEIGHT .88`` shipped 0.88, a
stacked ``BOLT ZINC .25`` split a 5.00 item in two. Those rows are the
refusal cases below, and they must stay refused with AND without a
summary that happens to make the phantom fit, wherever a row rule (not
the arithmetic) is what refuses them.

WHAT THE GATE CANNOT DO, so nobody reads these tests as more than they
are. An exact total proves that the repaired prices sum correctly; it
cannot prove each one sits on the right row. ``NET WEIGHT .88`` in the
price column of a receipt that is short by exactly 0.88 is read as a
0.88 item. The row rules (name, price column, no dollars/sign before the
dot, no discount row) narrow that; they do not close it. And a free
(0.00) row moves no sum at all, so it is read only on independent
evidence -- taxability flag, product name, price column -- once the
receipt is exact by any route.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from receipt_upload.line_items.blocks import (
    _join_new_shape,
    merge_price_fragments,
    repair_priceless_band,
    should_reocr_items_zone,
)
from receipt_upload.line_items.geometry import (
    _repair_token_class,
    evaluate_items_zone,
    extract_items,
    reconcile_detailed,
    reconcile_extracted_items,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "multi_buy_promo_zone.json"
_CVS_SUMMARY = {"subtotal": 5.88, "tax": 0.07, "grand_total": 5.95}


def W(line_id, word_id, text, x, y, h=0.012):
    return {
        "line_id": line_id,
        "word_id": word_id,
        "text": text,
        "x": x,
        "y_mid": y,
        "h": h,
    }


def _row(line_id: int, y: float, name: list[str], price: list[str]):
    """Name tokens from the left margin, price tokens tight at x=0.70."""
    words = [
        W(line_id, i + 1, t, 0.05 + 0.10 * i, y) for i, t in enumerate(name)
    ]
    words += [
        W(line_id, len(name) + i + 1, t, 0.70 + 0.04 * i, y)
        for i, t in enumerate(price)
    ]
    return words


_ANCHOR = _row(9, 0.60, ["REAL", "WIDGET"], ["3.00"])


def _decode(words, summary):
    return extract_items(words, {w["line_id"] for w in words}, summary)[0]


def _prices(words, summary):
    return sorted(i["price"] for i in _decode(words, summary))


def _named(words, summary):
    return sorted((i["name"], i["price"]) for i in _decode(words, summary))


def _texts(words):
    return [w["text"] for w in sorted(words, key=lambda w: w["x"])]


def _fixture():
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    return fixture["words"], set(fixture["items_line_ids"])


# --- the real receipt ------------------------------------------------------


def test_real_cvs_zone_decodes_to_its_four_products() -> None:
    words, line_ids = _fixture()
    items, _ = extract_items(words, line_ids, _CVS_SUMMARY)

    # Names are the OCR's ("1ZZ" for 12Z, "WIRMLN" for WTRMLN); decode
    # order is bottom of the receipt first.
    assert [(i["name"], i["price"], i["quantity"]) for i in items] == [
        ("4X6 SUMMARY PRINT 4X6", 0.00, 1.0),
        ("4X6 PRINTS PIS 4X6", 0.88, 2.0),
        ("BLOOM STRW WIRMLN 12Z", 2.50, 1.0),
        ("BLOOM PEACH MANGO 1ZZ", 2.50, 1.0),
    ]
    assert not any(i["is_discount"] for i in items)
    result = reconcile_extracted_items(items, _CVS_SUMMARY)
    assert result.status == "match"
    assert result.item_sum == pytest.approx(5.88)


def test_real_cvs_zone_without_a_summary_repairs_nothing() -> None:
    words, line_ids = _fixture()

    assert extract_items(words, line_ids)[0] == []


def test_real_cvs_zone_against_a_wrong_total_ships_no_repair() -> None:
    words, line_ids = _fixture()

    assert extract_items(words, line_ids, {"subtotal": 6.88})[0] == []


def test_free_row_does_not_depend_on_which_tier_reconciled() -> None:
    """Review finding 6. Reading "Z." as the clearer "2." lets an earlier
    tier reconcile the receipt; the free SUMMARY PRINT row must still be
    read. It used to vanish, because the 0.00 repair lived in the glyph
    tier and that tier was never reached."""
    words, line_ids = _fixture()
    clearer = [
        dict(w, text="2." if w["text"] == "Z." else w["text"]) for w in words
    ]
    items, _ = extract_items(clearer, line_ids, _CVS_SUMMARY)

    assert [(i["name"], i["price"]) for i in items] == [
        ("4X6 SUMMARY PRINT 4X6", 0.00),
        ("4X6 PRINTS PIS 4X6", 0.88),
        ("BLOOM STRW WIRMLN 12Z", 2.50),
        ("BLOOM PEACH MANGO 1ZZ", 2.50),
    ]


def test_free_row_is_read_when_no_repair_was_needed_at_all() -> None:
    words = (
        _ANCHOR
        + _row(1, 0.50, ["BLOOM", "PEACH"], ["2.50F"])
        + _row(2, 0.40, ["SUMMARY", "PRINT"], [".", "OOT"])
    )

    assert _named(words, {"subtotal": 5.50}) == [
        ("BLOOM PEACH", 2.50),
        ("REAL WIDGET", 3.00),
        ("SUMMARY PRINT", 0.00),
    ]
    # ... and never when the receipt does not reconcile
    assert _prices(words, {"subtotal": 9.00}) == [2.50, 3.00]
    assert _prices(words, None) == [2.50, 3.00]


# --- leading-dot prices: read only under the gate --------------------------


@pytest.mark.parametrize(
    "name,price,value",
    [
        (["4X6", "PRINTS"], [".88T"], 0.88),
        (["GUM", "MINT"], [".99"], 0.99),
        (["GUM", "MINT"], ["$.50"], 0.50),
        (["PHOTO", "PRINT"], [".88", "T"], 0.88),  # separate flag token
        (["7UP"], [".88T"], 0.88),  # short names are names (finding 9)
        (["WD-40"], [".88"], 0.88),
        (["茶"], [".88"], 0.88),
        (["2", "4X6", "PRINTS"], [".88T"], 0.88),  # leading quantity is fine
    ],
)
def test_leading_dot_price_is_read_when_the_total_proves_it(
    name: list[str], price: list[str], value: float
) -> None:
    words = _ANCHOR + _row(1, 0.50, name, price)

    assert _prices(words, {"subtotal": round(3.00 + value, 2)}) == [
        value,
        3.00,
    ]
    # no summary, or a total it does not complete: unread
    assert _prices(words, None) == [3.00]
    assert _prices(words, {"subtotal": 9.00}) == [3.00]


# Rows a ROW RULE refuses. Each is given the subtotal that would make the
# phantom fit exactly, so the arithmetic gate is satisfied and only the
# rule under test can be doing the refusing.
_ROW_RULE_REFUSALS = [
    # the cents of a split price are not a price (findings 1, review 2)
    (["TOMATOES"], ["5", ".99"], 0.99),
    (["TOMATOES"], ["-5", ".99T"], 0.99),
    (["RETURNED", "GUM"], ["-", ".99"], 0.99),
    (["BLOOM"], ["Z", ".50F"], 0.50),
    (["BLOOM"], ["O", ".50F"], 0.50),
    (["BLOOM"], ["1O", ".50"], 0.50),
    # ... in any sign or digit form OCR returns (#1770 round 2). U+2212
    # MINUS made "\u22125" the NAME anchor: non-ASCII counted as a letter,
    # so the token hid itself from the prefix check and 0.99 shipped.
    (["TOMATOES"], ["\u22125", ".99T"], 0.99),
    (["TOMATOES"], ["\uff0d5", ".99T"], 0.99),
    (["TOMATOES"], ["\u20135", ".99T"], 0.99),
    (["TOMATOES"], ["\ufe635", ".99T"], 0.99),
    (["RETURNED", "GUM"], ["\u2212", ".99"], 0.99),
    (["TOMATOES"], ["\u20ac5", ".99"], 0.99),
    (["TOMATOES"], ["\u00a55", ".99"], 0.99),
    (["TOMATOES"], ["\uff045", ".99"], 0.99),
    (["TOMATOES"], ["\uff15", ".99"], 0.99),
    (["TOMATOES"], ["\u0665", ".99"], 0.99),
    (["TOMATOES"], ["\u00b2", ".99"], 0.99),
    # a separator-only join supplies the dollars just as a restore does
    (["TOMATOES"], ["5", ".", "99T"], 0.99),
    (["TOMATOES"], ["\u22125", ".", "99T"], 0.99),
    (["BLOOM"], ["Z", ".", "50F"], 0.50),
    # #1770 round 3: currency-wrapped figures, digits of scripts nobody
    # listed, wrappers and credit markers. The token rule is an
    # allow-list now, so none of these needs to be known in advance.
    (["TOMATOES"], ["US$5", ".99T"], 0.99),
    (["TOMATOES"], ["CAD$5", ".99T"], 0.99),
    (["TOMATOES"], ["\u096b", ".99T"], 0.99),  # Devanagari five
    (["TOMATOES"], ["\u09eb", ".99T"], 0.99),  # Bengali five
    (["TOMATOES"], ["\u0e55", ".99T"], 0.99),  # Thai five
    (["TOMATOES"], ["\u4e94", ".99T"], 0.99),  # CJK numeral five
    (["TOMATOES"], ["\u2164", ".99T"], 0.99),  # Roman numeral five
    (["TOMATOES"], ["\u2464", ".99T"], 0.99),  # circled five
    (["TOMATOES"], ["'5'", ".99T"], 0.99),
    (["TOMATOES"], ["(5)", ".99T"], 0.99),
    (["TOMATOES"], ["+5", ".99T"], 0.99),
    (["TOMATOES"], ["5CR", ".99T"], 0.99),
    (["TOMATOES"], ["USD", ".99T"], 0.99),
    (["TOMATOES"], ["ZCR", ".99T"], 0.99),
    (["TOMATOES"], ["Z/", ".99T"], 0.99),
    (["INTEREST"], ["%", ".88"], 0.88),
    # a symbol is not a product name
    (["\u20ac"], [".88"], 0.88),
    (["\u2212"], [".88"], 0.88),
    (["\uff15\uff15"], [".88"], 0.88),
    # no product name on the row
    ([], [".14"], 0.14),
    (["EA"], [".88"], 0.88),
    # not at the band end
    (["PROMO", "NOTE"], [".49", "-"], 0.49),
    (["GUM", "MINT"], [".88", "X1"], 0.88),
    # a discount row carries no sign (Michaels 2ab39193, Smith's a3e910b8)
    (["YOU", "SAVED"], [".50"], 0.50),
    (["MFR", "COUPON"], [".50"], 0.50),
    (["20%", "Off", "Wine"], [".50"], 0.50),
    # not money: one / three decimals, words, commas, non-ASCII digits
    (["BOLT", "ZINC"], [".5"], 0.50),
    (["WIRE", "GAUGE"], [".125"], 0.12),
    (["VISIT", "SITE"], [".COM"], 0.00),
    (["STRAY", "MARK"], [",49"], 0.49),
    (["GUM", "MINT"], [".８８T"], 0.88),
    (["GUM", "MINT"], [".٨٨T"], 0.88),
    (["GUM", "MINT"], [".88\x1cT"], 0.88),
    (["GUM", "MINT"], [".88T​"], 0.88),
    (["GUM", "MINT"], ["-.88"], 0.88),
]


@pytest.mark.parametrize("name,price,value", _ROW_RULE_REFUSALS)
def test_leading_dot_row_rules_refuse_even_when_the_total_fits(
    name: list[str], price: list[str], value: float
) -> None:
    words = _ANCHOR + _row(1, 0.50, name, price)
    fits = {"subtotal": round(3.00 + value, 2)}

    assert _prices(words, fits) == [3.00]
    assert _prices(words, None) == [3.00]


# Rows only the ARITHMETIC refuses: named, in the price column, nothing
# before the dot. Vocabulary cannot tell these from a product without a
# word list, so they are unread unless the receipt is short by exactly
# that amount (see the module docstring for the residual).
_ARITHMETIC_REFUSALS = [
    ["NET", "WEIGHT"],
    ["QUANTITY"],
    ["INTEREST", "%"],
    ["MFR", "CPN"],
]


@pytest.mark.parametrize("name", _ARITHMETIC_REFUSALS)
def test_descriptive_decimal_is_unread_without_proof(name: list[str]) -> None:
    words = _ANCHOR + _row(1, 0.50, name, [".88"])

    assert _prices(words, None) == [3.00]
    for subtotal in (3.00, 3.87, 4.10, 9.00):
        assert _prices(words, {"subtotal": subtotal}) == [3.00]


def test_a_descriptive_decimal_no_longer_hides_a_reocr_trigger() -> None:
    """Review finding 2: ``NET WEIGHT .88`` beside a 3.00 item against a
    4.10 subtotal flipped ``should_reocr_items_zone`` from True to False,
    because the ungated 0.88 phantom shrank the gap under the trigger."""
    words = _ANCHOR + _row(1, 0.50, ["NET", "WEIGHT"], [".88"])
    items = _decode(words, {"subtotal": 4.10})

    assert [i["price"] for i in items] == [3.00]
    assert should_reocr_items_zone(items, 4.10)


def test_stacked_name_over_price_is_one_item() -> None:
    """Review: ``BOLT ZINC .25`` (the .25 at x=0.30, a dimension) printed
    over its real 5.00 at x=0.70 is ONE 5.00 item. The ungated restore
    split it into a 0.25 item and a nameless 5.00 -- two names' worth of
    amounts from one amount column."""
    words = [
        W(1, 1, "BOLT", 0.05, 0.50),
        W(1, 2, "ZINC", 0.15, 0.50),
        W(1, 3, ".25", 0.30, 0.50),
        W(2, 1, "5.00", 0.70, 0.47),
    ]

    for summary in (None, {"subtotal": 5.00}, {"subtotal": 5.25}):
        items = _decode(words, summary)
        assert [i["price"] for i in items] == [5.00]


def test_leading_dot_outside_the_price_column_is_not_read() -> None:
    """Same row rule, isolated: the total fits, the column does not."""
    words = _ANCHOR + [
        W(1, 1, "BOLT", 0.05, 0.50),
        W(1, 2, "ZINC", 0.15, 0.50),
        W(1, 3, ".25", 0.30, 0.50),
    ]

    assert _prices(words, {"subtotal": 3.25}) == [3.00]
    in_column = _ANCHOR + _row(1, 0.50, ["BOLT", "ZINC"], [".25"])
    assert _prices(in_column, {"subtotal": 3.25}) == [0.25, 3.00]


def test_leading_dot_after_a_real_price_does_not_replace_it() -> None:
    """Dollar Tree 4bdefa9e: "... 9X8 1.25 .25T" is a 1.25 item; the
    ".25T" is the clipped tail of a second "1.25T". A band that already
    has a line price is never repaired."""
    words = [
        W(1, 1, "FLORAL", 0.15, 0.50),
        W(1, 2, "PRNT", 0.27, 0.50),
        W(1, 3, "9X8", 0.47, 0.50),
        W(1, 4, "1.25", 0.72, 0.50),
        W(1, 5, ".25T", 0.92, 0.50),
    ]

    for summary in (None, {"subtotal": 1.25}, {"subtotal": 0.25}):
        assert [i["price"] for i in _decode(words, summary)] == [1.25]


def test_shattered_dollars_plus_dot_cents_is_never_read_as_cents() -> None:
    """ "5" + ".99" is 5.99 when the total proves it, nothing otherwise."""
    words = _ANCHOR + _row(1, 0.50, ["TOMATOES"], ["5", ".99"])

    assert _prices(words, None) == [3.00]
    assert _prices(words, {"subtotal": 8.99}) == [3.00, 5.99]
    assert _prices(words, {"subtotal": 3.99}) == [3.00]  # not 0.99
    # the same pair too far apart to join is still not a 0.99 item
    wide = _ANCHOR + [
        W(1, 1, "TOMATOES", 0.05, 0.50),
        W(1, 2, "5", 0.70, 0.50),
        W(1, 3, ".99", 0.79, 0.50),
    ]
    for subtotal in (None, 3.99, 8.99):
        summary = None if subtotal is None else {"subtotal": subtotal}
        assert _prices(wide, summary) == [3.00]


# --- what the gate returns -------------------------------------------------


def test_zero_valued_repair_needs_independent_evidence() -> None:
    """Review finding 3a. ``NET WEIGHT . OO`` beside an exact receipt used
    to ship as a 0.00 item: the sum cannot object to a zero. A free row
    now needs a taxability flag on the price as well as a name and the
    price column."""
    base = _ANCHOR + _row(1, 0.50, ["GUM", "MINT"], ["Z.", "50F"])
    exact = {"subtotal": 5.50}

    for price in (
        [".", "OO"],
        [".", "00"],
        [".00"],
        ["0.", "00"],
        ["O.", "OO"],
    ):
        words = base + _row(2, 0.40, ["NET", "WEIGHT"], price)
        assert _prices(words, exact) == [2.50, 3.00], price
    # flagged, named, in the column: read
    for price in ([".", "OOT"], [".00T"], [".", "00", "T"], [".00", "F"]):
        words = base + _row(2, 0.40, ["FREE", "SAMPLE"], price)
        assert _prices(words, exact) == [0.00, 2.50, 3.00], price
    # flagged but nameless, off-column, or on a discount row: not read
    assert _prices(base + _row(2, 0.40, [], [".00T"]), exact) == [2.50, 3.00]
    assert _prices(
        base + _row(2, 0.40, ["YOU", "SAVED"], [".00T"]), exact
    ) == [2.50, 3.00]
    off = base + [
        W(2, 1, "FREE", 0.05, 0.40),
        W(2, 2, "SAMPLE", 0.15, 0.40),
        W(2, 3, ".00T", 0.30, 0.40),
    ]
    assert _prices(off, exact) == [2.50, 3.00]


# Signs and prefixes before a join that carries its own dollars. The
# first is the round-3 reproduction: "-$" was not a sign token and the
# prefix check was skipped for own-dollars joins, so a positive,
# non-discount 2.50 shipped for a return.
_JOIN_PREFIX_REFUSALS = [
    (["RETURNED", "GUM"], ["-$", "2.", "50F"], 2.50),
    (["RETURNED", "GUM"], ["$-", "2.", "50F"], 2.50),
    (["RETURNED", "GUM"], ["\u2212\u20ac", "2.", "50F"], 2.50),
    (["RETURNED", "GUM"], ["-1", "2.", "50F"], 2.50),
    (["RETURNED", "GUM"], ["(", "2.", "50F"], 2.50),
    (["GUM", "MINT"], ["12", "2.", "50F"], 2.50),
    (["GUM", "MINT"], ["US$", "Z.", "50F"], 2.50),
    (["GUM", "MINT"], ["\u096b", "2.", "50F"], 2.50),
    (["RETURNED", "EGGS"], ["-", "5.", "79"], 5.79),  # original join too
    (["RETURNED", "EGGS"], ["-$", "5.", "79"], 5.79),
    (["RETURNED", "EGGS"], ["$", "5", ".99"], 5.99),
    # a foreign character anywhere left of the price refuses the band
    (["EGGS", "\u096b", "LARGE"], ["5.", "79"], 5.79),
    (["\u22125", "EGGS", "LARGE"], ["2.", "50F"], 2.50),
]


@pytest.mark.parametrize("name,price,value", _JOIN_PREFIX_REFUSALS)
def test_join_refuses_a_sign_or_prefix_at_every_tier(
    name: list[str], price: list[str], value: float
) -> None:
    words = _ANCHOR + _row(1, 0.50, name, price)

    assert _prices(words, {"subtotal": round(3.00 + value, 2)}) == [3.00]


@pytest.mark.parametrize(
    "token,kind",
    [
        ("TOMATOES", "name"),
        ("7UP", "name"),
        ("WD-40", "name"),
        ("M&M", "name"),
        ("S'MORES", "name"),
        ("4X6", "name"),
        ("DR.", "name"),
        ("CAF\u00c9", "name"),
        ("\u8336", "name"),
        ("\u4e09\u30c4\u77e2", "name"),  # a CJK numeral inside a name
        ("EA", "noise"),
        ("LB", "noise"),
        ("T", "noise"),
        (".05", "cents"),
        ("Z", "glyph"),
        ("O", "glyph"),  # a flag letter, but it could be a zero
        ("1O", "glyph"),
        ("1ZZ", "glyph"),
        ("12Z", "glyph"),
        ("5", "other"),
        ("-5", "other"),
        ("5-", "other"),
        ("-", "other"),
        ("$5", "other"),
        ("US$5", "other"),
        ("-$", "other"),
        ("(5.00)", "other"),
        ("'5'", "other"),
        ("Z/", "other"),
        ("%", "other"),
        ("*", "other"),
        ("5CR", "other"),
        ("CR", "other"),
        ("USD", "other"),
        ("USDZ", "other"),
        ("USDCR", "other"),
        ("ZCR", "other"),
        ("\u4e94", "other"),  # CJK five on its own
        ("", "other"),
        ("\u22125", "foreign"),
        ("\u20ac5", "foreign"),
        ("\uff15", "foreign"),
        ("\u096b", "foreign"),
        ("\u00b2", "foreign"),
        ("5\u00a0", "foreign"),
        ("GUM\u200b", "foreign"),
        ("\u2164", "foreign"),
    ],
)
def test_repair_token_class(token: str, kind: str) -> None:
    assert _repair_token_class(token) == kind


# --- adversarial sweep -----------------------------------------------------
# A compact version of the sweep run while writing the allow-list (the
# full product, 9.2 million band x tier checks, shipped no repair). Every
# prefix is built from a sign, a currency symbol, a digit in some script
# and a wrapper, attached as one token or split into several, and placed
# between a real name and each repair shape. The claim under test is the
# closed one: NO such prefix lets any tier repair the band.
_SWEEP_SIGNS = ["", "-", "\u2212", "\u2013", "\uff0d", "+"]
_SWEEP_CURRENCY = ["", "$", "US$", "\u00a3", "\u20ac", "\uff04", "USD"]
_SWEEP_DIGITS = [
    "",
    "5",
    "12",
    "\uff15",
    "\u0665",
    "\u096b",
    "\u0e55",
    "\u00b2",
    "\u2164",
    "\u4e94",
    "Z",
    "1O",
]
_SWEEP_WRAPPERS = [
    "{}",
    "({})",
    "{}-",
    "{}CR",
    "'{}'",
    "{}/",
    "{}\u00a0",
    "*{}",
]
_SWEEP_SHAPES = [
    ("supplies", [".99T"]),
    ("supplies", [".", "99T"]),
    ("own", ["2.", "50F"]),
    ("own", ["Z.", "50F"]),
    ("own", ["5.", "79"]),
    ("supplies", [".", "OOT"]),
    ("supplies", [".00T"]),
]


def _sweep_prefixes():
    seen = set()
    for sign in _SWEEP_SIGNS:
        for currency in _SWEEP_CURRENCY:
            for digits in _SWEEP_DIGITS:
                if not (sign or currency or digits):
                    continue
                for wrapper in _SWEEP_WRAPPERS:
                    parts = [p for p in (sign, currency, digits) if p]
                    for tokens in (
                        (wrapper.format(sign + currency + digits),),
                        (wrapper.format(currency + sign + digits),),
                        (wrapper.format(parts[0]), *parts[1:]),
                    ):
                        if tokens not in seen:
                            seen.add(tokens)
                            yield tokens


def _is_size_exception(tokens: tuple[str, ...], kind: str) -> bool:
    """The one prefix the rule accepts by design: an ASCII-alphanumeric
    O/Z token directly before a join that carries its own dollars (the
    real CVS row is "... 1ZZ 2. 50F")."""
    token = tokens[0]
    return (
        kind == "own"
        and len(tokens) == 1
        and token.isascii()
        and token.isalnum()
        and _repair_token_class(token) == "glyph"
    )


def test_adversarial_prefixes_never_let_a_tier_repair_the_band() -> None:
    checked = shipped_by_design = 0
    for tokens in _sweep_prefixes():
        for kind, price in _SWEEP_SHAPES:
            band = [W(1, 1, "TOMATOES", 0.05, 0.50)]
            x0 = 0.70 - 0.04 * len(tokens)
            band += [
                W(1, 2 + i, t, x0 + 0.04 * i, 0.50)
                for i, t in enumerate(tokens)
            ]
            band += [
                W(1, 20 + i, t, 0.70 + 0.04 * i, 0.50)
                for i, t in enumerate(price)
            ]
            for level in range(4):
                for zero_only in (False, True):
                    checked += 1
                    _, repaired = repair_priceless_band(
                        band, level, col_x=0.70, zero_only=zero_only
                    )
                    if repaired and _is_size_exception(tokens, kind):
                        shipped_by_design += 1
                        continue
                    assert not repaired, (tokens, price, level, zero_only)
    # The sweep really ran, and the control really repairs: without a
    # prefix every shape is read at its tier.
    assert checked > 100_000
    assert shipped_by_design > 0
    for _, price in _SWEEP_SHAPES:
        band = [W(1, 1, "TOMATOES", 0.05, 0.50)] + [
            W(1, 20 + i, t, 0.70 + 0.04 * i, 0.50) for i, t in enumerate(price)
        ]
        assert any(
            repair_priceless_band(band, 3, col_x=0.70, zero_only=z)[1]
            for z in (False, True)
        ), price


def test_adversarial_prefixes_end_to_end() -> None:
    """The same claim through ``extract_items``, on a sample, with the
    subtotal that makes each phantom fit exactly."""
    values = {
        (".99T",): 0.99,
        (".", "99T"): 0.99,
        ("2.", "50F"): 2.50,
        ("Z.", "50F"): 2.50,
        ("5.", "79"): 5.79,
        (".", "OOT"): 0.00,
        (".00T",): 0.00,
    }
    sample = [t for i, t in enumerate(_sweep_prefixes()) if i % 37 == 0]
    assert len(sample) > 50
    for tokens in sample:
        for kind, price in _SWEEP_SHAPES:
            if _is_size_exception(tokens, kind):
                continue
            words = _ANCHOR + _row(1, 0.50, ["TOMATOES", *tokens], price)
            # keep the price tokens in the anchor's price column
            for w in words:
                if w["line_id"] == 1 and w["text"] in price:
                    w["x"] = 0.70 + 0.04 * price.index(w["text"])
            for i, t in enumerate(tokens):
                words[len(_ANCHOR) + 1 + i]["x"] = 0.70 - 0.04 * (
                    len(tokens) - i
                )
            subtotal = round(3.00 + values[tuple(price)], 2)
            assert _prices(words, {"subtotal": subtotal}) == [3.00], (
                tokens,
                price,
            )


def test_free_row_pass_does_not_read_cents_after_an_integer() -> None:
    """#1770 round 2: on an already-exact receipt ``TOMATOES 5 . 00T``
    became a free TOMATOES row. The free-row pass supplies the dollars
    too, so the printed 5 before the separator refuses it."""
    for price in (["5", ".", "00T"], ["5", ".00T"], ["\u22125", ".", "OOT"]):
        words = _ANCHOR + _row(1, 0.50, ["TOMATOES"], price)
        assert _prices(words, {"subtotal": 3.00}) == [3.00], price


def test_a_join_with_its_own_dollars_ignores_a_size_token() -> None:
    """The prefix rule is for repairs that SUPPLY the dollars. The real
    CVS row is "... MANGO 1ZZ 2. 50F": "1ZZ" is OCR for the size 12Z and
    must not veto the join that already carries its dollars."""
    words = _ANCHOR + _row(1, 0.50, ["BLOOM", "1ZZ"], ["2.", "50F"])

    assert _prices(words, {"subtotal": 5.50}) == [2.50, 3.00]


def test_repair_on_a_discount_row_is_not_made() -> None:
    """Review finding 3b. ``COUPON Z. 50F`` came back as a POSITIVE 2.50
    discount: excluded from the 5.50 the gate accepted, yet returned, so
    the returned prices summed to 8.00."""
    words = (
        _ANCHOR
        + _row(1, 0.50, ["GUM", "MINT"], ["Z.", "50F"])
        + _row(2, 0.40, ["COUPON"], ["Z.", "50F"])
    )
    items = _decode(words, {"subtotal": 5.50})

    assert sorted(i["price"] for i in items) == [2.50, 3.00]
    assert not any(i["is_discount"] for i in items)
    # a discount row is not repaired at any tier, original join included
    band = _row(2, 0.40, ["COUPON"], ["5.", "79"])
    assert repair_priceless_band(band, 0)[1] == set()


def test_cancelling_errors_do_not_reconcile() -> None:
    """Review finding 3c: a wide-gap ``TOMATOES 5 .99`` read as 0.99 plus
    ``NET WEIGHT 5. OO`` read as 5.00 summed to the true 5.99 + 3.00."""
    words = (
        _ANCHOR
        + [
            W(1, 1, "TOMATOES", 0.05, 0.50),
            W(1, 2, "5", 0.70, 0.50),
            W(1, 3, ".99", 0.79, 0.50),
        ]
        + _row(2, 0.40, ["NET", "WEIGHT"], ["5.", "OO"])
    )

    assert _prices(words, {"subtotal": 8.99}) == [3.00]


def test_repair_counted_with_a_discount_reports_the_sum_it_was_accepted_on() -> (
    None
):
    """#1770 round 4. 3.00 + a shattered 1.01 - a 1.00 coupon against a
    printed 3.01: the repair reconciles only once the coupon counts.

    The public result must be that same discount-aware sum. The Swift
    zone evaluator and structure pipeline still excluded every discount,
    so they reported 4.01 "near" for a decode the repair had reconciled
    at 3.01 -- worse than the unrepaired receipt's tolerant match. The
    summary-bearing parity cases pin the public result on both sides;
    this pins what Python reports.
    """
    words = (
        _ANCHOR
        + _row(1, 0.50, ["GUM", "MINT"], ["1.", "01F"])
        + _row(2, 0.40, ["STORE", "COUPON"], ["-1.00"])
    )
    summary = {"subtotal": 3.01, "tax": None, "grand_total": None}
    line_ids = {w["line_id"] for w in words}
    items, _ = extract_items(words, line_ids, summary)

    assert sorted((i["price"], i["is_discount"]) for i in items) == [
        (-1.00, True),
        (1.01, False),
        (3.00, False),
    ]
    result = reconcile_extracted_items(items, summary)
    assert (result.status, result.item_sum) == ("match", 3.01)
    zone = evaluate_items_zone(words, summary, line_ids)
    assert (zone["status"], zone["items_sum"], zone["delta"]) == (
        "match",
        3.01,
        0.0,
    )
    # with every discount excluded the same decode reads 4.01 "near"
    excluded = reconcile_detailed(
        [i for i in items if not i["is_discount"]], summary
    )
    assert (excluded.status, excluded.item_sum) == ("near", 4.01)


def test_a_join_after_a_sign_is_refused() -> None:
    words = _ANCHOR + _row(1, 0.50, ["RETURNED", "GUM"], ["-", "2.", "50F"])

    assert _prices(words, {"subtotal": 5.50}) == [3.00]
    assert _prices(words, {"subtotal": 0.50}) == [3.00]


# --- fragment shapes -------------------------------------------------------


@pytest.mark.parametrize(
    "left,right,level,joined",
    [
        ("2.", "50F", 2, "2.50F"),
        ("2,", "50F", 2, "2.50F"),
        (".", "88T", 2, "0.88T"),
        (".", "88", 2, "0.88"),
        ("$.", "88", 2, "$0.88"),
        ("Z.", "50F", 3, "2.50F"),
        (".", "OOT", 3, "0.00T"),
        ("1O.", "5O", 3, "10.50"),
    ],
)
def test_new_fragment_shapes_join_at_their_tier(
    left: str, right: str, level: int, joined: str
) -> None:
    assert _join_new_shape(left, right, level, at_band_end=True) == joined
    assert _join_new_shape(left, right, level - 1, at_band_end=True) is None
    assert _join_new_shape(left, right, 3, at_band_end=False) is None


@pytest.mark.parametrize(
    "left,right",
    [
        ("OZ.", "50"),  # a unit, not dollars
        ("12.", "OZ"),  # a unit, not cents
        ("ZZZ.", "50"),  # more than two repaired dollars glyphs
        ("S.", "50"),  # not in the observed confusion table
        ("2.", "5OZ"),
        ("2.", "50Z"),  # Z is a size suffix, not a tax flag
        ("2)", "50F"),
        ("A.", "50"),
        ("２.", "50F"),  # ASCII digits only (finding 5)
        ("2.", "５０F"),
        (".", "٨٨T"),
    ],
)
def test_join_refuses_what_is_not_a_price_shape(left: str, right: str) -> None:
    assert _join_new_shape(left, right, 3, at_band_end=True) is None


def test_the_original_join_function_is_unchanged() -> None:
    """``merge_price_fragments`` keeps its original two shapes and no
    others; the wider shapes exist only in the gated band repair."""
    band = _row(1, 0.50, ["BLOOM", "STRW"], ["Z.", "50F"])
    assert _texts(merge_price_fragments(band)) == [
        "BLOOM",
        "STRW",
        "Z.",
        "50F",
    ]
    band = _row(1, 0.50, ["EGGS"], ["5.", "79"])
    assert _texts(merge_price_fragments(band)) == ["EGGS", "5.79"]


def test_band_repair_levels() -> None:
    band = _row(1, 0.50, ["BLOOM", "STRW"], ["Z.", "50F"])

    for level in (0, 1, 2):
        fixed, keys = repair_priceless_band(band, level)
        assert _texts(fixed) == ["BLOOM", "STRW", "Z.", "50F"]
        assert keys == set()
    fixed, keys = repair_priceless_band(band, 3)
    assert _texts(fixed) == ["BLOOM", "STRW", "2.50F"]
    assert keys == {(1, 3)}


def test_fragments_too_far_apart_are_not_joined() -> None:
    band = [
        W(1, 1, "EGGS", 0.05, 0.50),
        W(1, 2, "MED", 0.15, 0.50),
        W(1, 3, ".", 0.60, 0.50),
        W(1, 4, "88T", 0.70, 0.50),
    ]

    assert repair_priceless_band(band, 3)[1] == set()


@pytest.mark.parametrize(
    "price,subtotal,value",
    [
        (["2.", "50F"], 5.50, 2.50),
        ([".", "88T"], 3.88, 0.88),
        ([".", "88", "T"], 3.88, 0.88),  # finding 8: separate flag token
        (["Z.", "50", "F"], 5.50, 2.50),
        (["Z.", "50F"], 5.50, 2.50),
    ],
)
def test_shattered_price_ships_only_on_a_cent_exact_total(
    price: list[str], subtotal: float, value: float
) -> None:
    words = _ANCHOR + _row(1, 0.50, ["GUM", "MINT"], price)

    assert _named(words, {"subtotal": subtotal}) == [
        ("GUM MINT", value),
        ("REAL WIDGET", 3.00),
    ]
    assert _prices(words, None) == [3.00]
    # One cent off is inside the tolerant "match" window and still not
    # proof: the repaired price is not shipped.
    for off in (round(subtotal + 0.01, 2), 9.00):
        assert _prices(words, {"subtotal": off}) == [3.00]


def test_shattered_price_not_at_the_band_end_is_not_joined() -> None:
    words = _ANCHOR + _row(1, 0.50, ["GUM", "MINT"], ["2.", "50F", "X1"])

    assert _prices(words, {"subtotal": 5.50}) == [3.00]


def test_a_narrower_tier_that_reconciles_is_not_displaced() -> None:
    """Tier 0 already proves 5.79 + 3.00; the glyph tier is never tried.

    If tiers were merged into one trial, the "Z." + "50" row would add a
    2.50 item and break the exact match the pure join had earned.
    """
    words = (
        _ANCHOR
        + _row(1, 0.50, ["EGGS", "LARGE"], ["5.", "79"])
        + _row(3, 0.40, ["SIZE", "NOTE"], ["Z.", "50"])
    )

    assert _named(words, {"subtotal": 8.79}) == [
        ("EGGS LARGE", 5.79),
        ("REAL WIDGET", 3.00),
    ]
