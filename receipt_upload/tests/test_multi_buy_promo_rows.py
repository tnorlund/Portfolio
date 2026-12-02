"""A multi-buy promo annotation is never a line item.

CVS prints the deal under each product that earned it (image 896da801,
printed subtotal 5.88)::

    1 BLOOM PEACH MANGO 12Z      2.50F
      ORIGINAL PRICE                      2.99
      2.99 EACH 2 OR MORE @ 2.50          .49 -
    1 BLOOM STRW WTRMLN 12Z      2.50F
      ORIGINAL PRICE                      2.99
      2.99 EACH 2 OR MORE @ 2.50          .49 -
      0 41778 26848 3
    2 4X6 PRINTS PIS    4X6      .88T
      0 41771 06724 3
    1 4X6 SUMMARY PRINT 4X6      .00T

The charged price is the 2.50F on the product line. The annotation's
amounts restate the shelf price and the deal price, and the trailing
".49 -" is an informational per-unit saving, NOT a further discount:
2.50 + 2.50 + .88 + .00 is the printed 5.88. Decoded as a price band, the
annotation became the item "EACH 2 OR MORE @ ,49" at 2.50, twice.

WHAT THE REAL-OCR TEST DOES AND DOES NOT SHOW. On that photograph Vision
shattered every product price ("2. 50F", "Z. 50F", ". 88T", ". OOT"), so
no product band carries a parseable amount. The two phantom items were
the ONLY items the receipt decoded to; with the annotation OUTSIDE it
decodes to none. The guard removes a wrong answer, it does not produce
the right one -- that needs the shattered prices re-read, which is a
different mechanism. The four-product assertion below therefore runs on
a synthetic clean-OCR rendering of the same rows, and spells the last
two prices "0.88T" / "0.00T": the amount reader requires a leading
digit, so the printed ".88T" / ".00T" forms do not parse (pinned
separately below so nobody reads the four-item test as covering them).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from receipt_upload.line_items.blocks import _zone_bands
from receipt_upload.line_items.geometry import (
    MULTI_BUY_PROMO_RE,
    extract_items,
    is_multi_buy_promo_annotation,
    reconcile_detailed,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "multi_buy_promo_zone.json"

# The two band texts the real receipt produced, then the OCR and phrasing
# variants the rule is written to tolerate.
PROMO_ROWS = [
    "2.99 EACH 2 OR MORE @ 2.50 , 49 -",
    "2.99 EACH 2 OR MORE @ 2.50 ,49 -",
    "2.99 EACH 2 OR MORE @ 2.50 .49 -",
    "2.99 EACH 2 OR MORE @ 2,50 .49-",
    "2.99 EA 2 0R MORE (a) 2.50",
    "EACH 2 OR MORE",
    "BUY 2 OR MORE",
    "BUY 2 OR MORE @ 1.99 EA",
    "2 OR MORE @ 2.50",
    "3 OR MORE FOR 1.00 EACH",
    "10 or more at 0.89",
]

# Rows that must stay items: names that contain MORE, a product row with
# the deal glued onto its own band, and "<n> OR MORE" with no anchor.
PRODUCT_ROWS = [
    "S'MORES BAR 2.99",
    "SMORES KIT 4.49",
    "MORE COWBELL 4.00",
    "SYCAMORE HONEY EACH 6.99",
    "BLOOM PEACH 2 OR MORE @ 2.50 2.50",
    "PEACHES EACH 2 OR MORE 1.00",
    "12 OR MORE EGGS 3.99",
    "ONE OR MORE ITEMS 2.00",
]

# Real discount lines that mention the threshold. They carry a named
# saving, so the leftover test keeps them out of the annotation rule and
# the existing discount path decides them.
DISCOUNT_ROWS = [
    "6 OR MORE 10% OFF -1.20",
    "BUY 2 OR MORE SAVE 1.00",
]


def _row(line_id: int, y: float, tokens: list[str]) -> list[dict]:
    return [
        {
            "line_id": line_id,
            "word_id": index + 1,
            "text": token,
            "x": 0.05 + 0.10 * index,
            "y_mid": y,
            "h": 0.012,
        }
        for index, token in enumerate(tokens)
    ]


def _cvs_like_words(prints_price: str, summary_price: str) -> list[dict]:
    rows = [
        ["1", "BLOOM", "PEACH", "MANGO", "12Z", "2.50F"],
        ["ORIGINAL", "PRICE", "2.99"],
        ["2.99", "EACH", "2", "OR", "MORE", "@", "2.50", ".49", "-"],
        ["1", "BLOOM", "STRW", "WTRMLN", "12Z", "2.50F"],
        ["ORIGINAL", "PRICE", "2.99"],
        ["2.99", "EACH", "2", "OR", "MORE", "@", "2.50", ",49", "-"],
        ["0", "41778", "26848", "3"],
        ["2", "4X6", "PRINTS", "PIS", "4X6", prints_price],
        ["0", "41771", "06724", "3"],
        ["1", "4X6", "SUMMARY", "PRINT", "4X6", summary_price],
    ]
    words: list[dict] = []
    for index, tokens in enumerate(rows):
        words += _row(index + 1, 0.90 - 0.03 * index, tokens)
    return words


@pytest.mark.parametrize("text", PROMO_ROWS)
def test_promo_rows_are_recognized(text: str) -> None:
    assert is_multi_buy_promo_annotation(text), text


@pytest.mark.parametrize("text", PRODUCT_ROWS + DISCOUNT_ROWS)
def test_named_rows_are_not_promo_annotations(text: str) -> None:
    assert not is_multi_buy_promo_annotation(text), text


@pytest.mark.parametrize(
    "text", ["S'MORES BAR 2.99", "SMORES KIT 4.49", "MORE COWBELL 4.00"]
)
def test_more_inside_a_name_does_not_match_the_expression(text: str) -> None:
    assert not MULTI_BUY_PROMO_RE.search(text), text


def test_empty_text_is_not_a_promo_row() -> None:
    assert not is_multi_buy_promo_annotation("")


def test_a_product_named_with_more_still_decodes_as_a_product() -> None:
    words = _row(1, 0.50, ["S'MORES", "BAR", "2.99"]) + _row(
        2, 0.47, ["WIDGET", "3.00"]
    )
    items, _ = extract_items(words, {1, 2})

    assert sorted((i["name"], i["price"]) for i in items) == [
        ("S'MORES BAR", 2.99),
        ("WIDGET", 3.00),
    ]


def test_a_promo_band_under_a_product_is_not_an_item() -> None:
    """Classifier in the decode: one product, its annotation, nothing else."""
    words = _row(
        1, 0.50, ["1", "BLOOM", "PEACH", "MANGO", "12Z", "2.50F"]
    ) + _row(
        2, 0.47, ["2.99", "EACH", "2", "OR", "MORE", "@", "2.50", ".49", "-"]
    )
    items, _ = extract_items(words, {1, 2})

    assert [(i["name"], i["price"]) for i in items] == [
        ("BLOOM PEACH MANGO 12Z", 2.50)
    ]
    assert not any(i.get("is_discount") for i in items)


@pytest.mark.parametrize("summary", [None, {"subtotal": 5.88}])
def test_cvs_like_sequence_decodes_to_its_four_products(
    summary: dict | None,
) -> None:
    """Synthetic clean-OCR rendering of the receipt (see module docstring).

    Before the guard the same words decoded to six items: the four
    products plus two "EACH 2 OR MORE @ ..." phantoms at 2.50.
    """
    words = _cvs_like_words("0.88T", "0.00T")
    line_ids = {w["line_id"] for w in words}
    items, _ = extract_items(words, line_ids, summary)

    # decode order is bottom of the receipt first
    assert [(i["name"], i["price"]) for i in items] == [
        ("4X6 SUMMARY PRINT 4X6", 0.00),
        ("4X6 PRINTS PIS 4X6", 0.88),
        ("BLOOM STRW WTRMLN 12Z", 2.50),
        ("BLOOM PEACH MANGO 12Z", 2.50),
    ]
    assert not any(i.get("is_discount") for i in items)
    assert reconcile_detailed(items, {"subtotal": 5.88}).status == "match"


def test_leading_dot_prices_are_still_unread() -> None:
    """Scope marker, not a goal: ".88T" / ".00T" as printed do not parse.

    The amount reader needs a leading digit, so with the receipt's own
    spelling only the two 2.50 products decode. That predates this guard
    and is not addressed by it; if it is ever fixed, this test should
    flip to the four-item expectation above rather than be deleted.
    """
    words = _cvs_like_words(".88T", ".00T")
    items, _ = extract_items(words, {w["line_id"] for w in words})

    assert [(i["name"], i["price"]) for i in items] == [
        ("BLOOM STRW WTRMLN 12Z", 2.50),
        ("BLOOM PEACH MANGO 12Z", 2.50),
    ]


def test_real_ocr_promo_bands_are_outside_and_emit_no_item() -> None:
    """The captured ITEMS zone of image 896da801.

    Both annotation bands are recognized from their real OCR text, and
    no decoded item is named after the deal or takes a discount from the
    trailing savings token. See the module docstring for why this does
    not (and cannot yet) assert the four real products.
    """
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    words = fixture["words"]
    line_ids = set(fixture["items_line_ids"])

    bands = _zone_bands({"words": words, "items_line_ids": sorted(line_ids)})
    promo = [b["text"] for b in bands if "MORE" in b["text"]]
    assert promo == [
        "2.99 EACH 2 OR MORE @ 2.50 , 49 -",
        "2.99 EACH 2 OR MORE @ 2.50 ,49 -",
    ]
    assert all(is_multi_buy_promo_annotation(text) for text in promo)

    for summary in (None, {"subtotal": 5.88, "tax": 0.07}):
        items, _ = extract_items(words, line_ids, summary)
        assert not [i for i in items if "OR MORE" in (i.get("name") or "")]
        assert not any(i.get("is_discount") for i in items)
