"""Leading-dot prices and shattered price-column fragments.

Both come from one photograph, CVS image 896da801 (printed subtotal 5.88,
total 5.95), whose ITEMS zone is ``fixtures/multi_buy_promo_zone.json``::

    1 BLOOM PEACH MANGO 12Z      2.50F     OCR: "2."  "50F"
    1 BLOOM STRW WTRMLN 12Z      2.50F     OCR: "Z."  "50F"
    2 4X6 PRINTS PIS    4X6       .88T     OCR: "."   "88T"
    1 4X6 SUMMARY PRINT 4X6       .00T     OCR: "."   "OOT"

Two separate things are wrong there, and they get two separate rules.

LEADING-DOT PRICES are a property of the receipt: CVS prints ".88T". A
whole token of that shape is restored to "0.88T" before banding
(``restore_leading_dot_amounts``), ungated, because nothing was guessed
-- but only on a named row, at the end of the band, and never when a
bare integer sits directly to its left (that is the cents of a shattered
"5"+".99", which would otherwise decode as 0.99).

SHATTERED PRICES are a property of the OCR, and joining fragments is a
guess. ``merge_price_fragments`` therefore only ever runs inside
``extract_items``'s trial, which keeps a merged decode when the item sum
then equals the printed total to the cent and discards it otherwise.
This file adds two wider join tiers under that same gate: a fused tax
flag / separator-only dollars token, and the ``O``->``0`` / ``Z``->``2``
glyph repair. Without a summary nothing is joined at all.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from receipt_upload.line_items.blocks import (
    _join_price_fragment_pair,
    merge_price_fragments,
)
from receipt_upload.line_items.geometry import (
    extract_items,
    reconcile_extracted_items,
    restore_leading_dot_amounts,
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
    """Name tokens from the left margin, price tokens tight at the right."""
    words = [
        W(line_id, i + 1, t, 0.05 + 0.10 * i, y) for i, t in enumerate(name)
    ]
    words += [
        W(line_id, len(name) + i + 1, t, 0.70 + 0.04 * i, y)
        for i, t in enumerate(price)
    ]
    return words


def _decode(words, summary):
    return extract_items(words, {w["line_id"] for w in words}, summary)[0]


def _texts(words):
    return [w["text"] for w in sorted(words, key=lambda w: w["x"])]


# --- the real receipt ------------------------------------------------------


def test_real_cvs_zone_decodes_to_its_four_products() -> None:
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    line_ids = set(fixture["items_line_ids"])
    items, _ = extract_items(fixture["words"], line_ids, _CVS_SUMMARY)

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


def test_real_cvs_zone_without_a_summary_joins_nothing() -> None:
    """No printed total, no proof, no join -- the gate is the whole point."""
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    items, _ = extract_items(fixture["words"], set(fixture["items_line_ids"]))

    assert items == []


def test_real_cvs_zone_against_a_wrong_total_ships_no_repair() -> None:
    """The same fragments against a total they cannot reach stay unread."""
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    items, _ = extract_items(
        fixture["words"], set(fixture["items_line_ids"]), {"subtotal": 6.88}
    )

    assert items == []


# --- leading-dot prices ----------------------------------------------------


@pytest.mark.parametrize(
    "price,expected",
    [(".88T", 0.88), (".00T", 0.00), (".99", 0.99), ("$.50", 0.50)],
)
def test_leading_dot_price_on_a_named_row_is_read(
    price: str, expected: float
) -> None:
    words = _row(1, 0.50, ["4X6", "PRINTS"], [price]) + _row(
        2, 0.47, ["REAL", "WIDGET"], ["3.00"]
    )
    items = _decode(words, None)

    assert sorted((i["name"], i["price"]) for i in items) == sorted(
        [("4X6 PRINTS", expected), ("REAL WIDGET", 3.00)]
    )


def test_leading_dot_restore_copies_and_leaves_other_words_alone() -> None:
    words = _row(1, 0.50, ["GUM", "MINT"], [".99"])
    restored = restore_leading_dot_amounts(words)

    assert _texts(restored) == ["GUM", "MINT", "0.99"]
    assert _texts(words) == ["GUM", "MINT", ".99"]
    plain = _row(1, 0.50, ["GUM", "MINT"], ["0.99"])
    assert restore_leading_dot_amounts(plain) is plain


@pytest.mark.parametrize(
    "name,price",
    [
        ([], [".14"]),  # alone on its row: a clipped figure (HD ccfbeaca)
        (["PROMO", "NOTE"], [".49", "-"]),  # savings note, minus follows
        (["BOLT", "ZINC"], [".5"]),  # one decimal
        (["WIRE", "GAUGE"], [".125"]),  # three decimals
        (["VISIT", "SITE"], [".COM"]),
        (["STRAY", "MARK"], [",49"]),  # comma is not a leading dot
        (["TOMATOES"], ["5", ".99"]),  # cents of a shattered 5.99
        (["YOU", "SAVED"], [".00"]),  # discount row (Michaels 2ab39193)
        (["20%", "Off", "Wine"], [".50"]),  # (Smith's a3e910b8)
    ],
)
def test_leading_dot_token_that_is_not_a_line_price_is_left_alone(
    name: list[str], price: list[str]
) -> None:
    words = _row(1, 0.50, name, price)

    assert restore_leading_dot_amounts(words) == words
    items = _decode(words + _row(2, 0.47, ["REAL", "WIDGET"], ["3.00"]), None)
    assert [i["price"] for i in items] == [3.00]


def test_leading_dot_after_a_real_price_does_not_replace_it() -> None:
    """Dollar Tree 4bdefa9e: "... 9X8 1.25 .25T" is a 1.25 item.

    The ".25T" is the clipped tail of a second "1.25T". Reading it as the
    band's price turned a receipt that matched its 6.25 subtotal into a
    mismatch during the corpus measurement for this change.
    """
    words = [
        W(1, 1, "FLORAL", 0.15, 0.50),
        W(1, 2, "PRNT", 0.27, 0.50),
        W(1, 3, "9X8", 0.47, 0.50),
        W(1, 4, "1.25", 0.72, 0.50),
        W(1, 5, ".25T", 0.92, 0.50),
    ]

    assert restore_leading_dot_amounts(words) == words
    assert [i["price"] for i in _decode(words, None)] == [1.25]


def test_shattered_dollars_plus_dot_cents_is_never_read_as_cents() -> None:
    """ "5" + ".99" is 5.99 when the total proves it, and nothing otherwise.

    The leading-dot rule must not turn the cents fragment into a 0.99
    item: that would mint a price the receipt did not print.
    """
    words = _row(1, 0.50, ["TOMATOES"], ["5", ".99"]) + _row(
        2, 0.47, ["REAL", "WIDGET"], ["3.00"]
    )

    assert [i["price"] for i in _decode(words, None)] == [3.00]
    proven = _decode(words, {"subtotal": 8.99})
    assert sorted(i["price"] for i in proven) == [3.00, 5.99]
    unproven = _decode(words, {"subtotal": 20.00})
    assert [i["price"] for i in unproven] == [3.00]


# --- fragment join tiers ---------------------------------------------------


@pytest.mark.parametrize(
    "left,right,level,joined",
    [
        ("5.", "79", 0, "5.79"),
        ("5,", "90", 0, "5.90"),
        ("5", ".99", 0, "5.99"),
        ("2.", "50F", 1, "2.50F"),
        ("2,", "50F", 1, "2.50F"),
        (".", "88T", 1, ".88T"),
        (".", "88", 1, ".88"),
        ("Z.", "50F", 2, "2.50F"),
        (".", "OOT", 2, ".00T"),
        ("1O.", "5O", 2, "10.50"),
    ],
)
def test_fragment_pair_joins_at_its_tier(
    left: str, right: str, level: int, joined: str
) -> None:
    assert (
        _join_price_fragment_pair(left, right, level=level, at_band_end=True)
        == joined
    )
    if level:
        assert (
            _join_price_fragment_pair(
                left, right, level=level - 1, at_band_end=True
            )
            is None
        )


@pytest.mark.parametrize(
    "left,right",
    [
        (".", "88T"),  # separator-only dollars: band end only
        ("Z.", "50F"),  # glyph repair: band end only
        (".", "OOT"),
    ],
)
def test_wider_shapes_are_only_read_at_the_band_end(
    left: str, right: str
) -> None:
    assert (
        _join_price_fragment_pair(left, right, level=2, at_band_end=False)
        is None
    )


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
    ],
)
def test_glyph_repair_refuses_what_is_not_a_price_shape(
    left: str, right: str
) -> None:
    assert (
        _join_price_fragment_pair(left, right, level=2, at_band_end=True)
        is None
    )


def test_merge_levels_on_one_band() -> None:
    band = _row(1, 0.50, ["BLOOM", "STRW"], ["Z.", "50F"])

    assert _texts(merge_price_fragments(band)) == [
        "BLOOM",
        "STRW",
        "Z.",
        "50F",
    ]
    assert _texts(merge_price_fragments(band, level=1)) == [
        "BLOOM",
        "STRW",
        "Z.",
        "50F",
    ]
    assert _texts(merge_price_fragments(band, level=2)) == [
        "BLOOM",
        "STRW",
        "2.50F",
    ]


def test_fragments_too_far_apart_are_not_joined() -> None:
    band = [
        W(1, 1, "EGGS", 0.05, 0.50),
        W(1, 2, ".", 0.60, 0.50),
        W(1, 3, "88T", 0.70, 0.50),
    ]

    assert _texts(merge_price_fragments(band, level=2)) == [
        "EGGS",
        ".",
        "88T",
    ]


def test_flagged_and_separator_only_fragments_ship_when_exact() -> None:
    words = _row(1, 0.50, ["BLOOM", "PEACH"], ["2.", "50F"]) + _row(
        2, 0.47, ["4X6", "PRINTS"], [".", "88T"]
    )

    assert _decode(words, None) == []
    items = _decode(words, {"subtotal": 3.38})
    assert sorted((i["name"], i["price"]) for i in items) == [
        ("4X6 PRINTS", 0.88),
        ("BLOOM PEACH", 2.50),
    ]


def test_glyph_repair_ships_only_on_a_cent_exact_total() -> None:
    words = _row(1, 0.50, ["BLOOM", "STRW"], ["Z.", "50F"]) + _row(
        2, 0.47, ["REAL", "WIDGET"], ["3.00"]
    )

    exact = _decode(words, {"subtotal": 5.50})
    assert sorted((i["name"], i["price"]) for i in exact) == [
        ("BLOOM STRW", 2.50),
        ("REAL WIDGET", 3.00),
    ]
    # One cent off is inside the tolerant "match" window and still not
    # proof: the repaired price is not shipped.
    for subtotal in (5.51, 6.00, 8.00):
        near = _decode(words, {"subtotal": subtotal})
        assert [(i["name"], i["price"]) for i in near] == [
            ("REAL WIDGET", 3.00)
        ]


def test_a_narrower_tier_that_reconciles_is_not_displaced() -> None:
    """Tier 0 already proves 5.79 + 3.00; the repair tier is never tried.

    If tiers were merged into one trial, the "Z." + "50" row would add a
    2.50 item and break the exact match the pure join had earned.
    """
    words = (
        _row(1, 0.50, ["EGGS"], ["5.", "79"])
        + _row(2, 0.47, ["REAL", "WIDGET"], ["3.00"])
        + _row(3, 0.44, ["SIZE", "NOTE"], ["Z.", "50"])
    )
    items = _decode(words, {"subtotal": 8.79})

    assert sorted((i["name"], i["price"]) for i in items) == [
        ("EGGS", 5.79),
        ("REAL WIDGET", 3.00),
    ]
