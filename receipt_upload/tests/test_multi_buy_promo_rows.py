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
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

# isort: off
# Editable local packages land in different groups across the two CI venvs.
from receipt_dynamo.entities.receipt_section import ReceiptSection
from receipt_upload.line_items.blocks import _zone_bands
from receipt_upload.line_items.geometry import (
    MULTI_BUY_PROMO_RE,
    extract_items,
    is_multi_buy_promo_annotation,
    propose_items_boundary_extension,
    reconcile_detailed,
)

# isort: on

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
    # OCR spellings of the phrase itself: 0 for O in MORE, a dropped
    # space on either side of OR.
    "2.99 EACH 2 OR M0RE @ 2.50 .49 -",
    "2.99 EACH 2 ORMORE @ 2.50 .49 -",
    "2.99 EACH 2OR MORE @ 2.50 .49 -",
    "2.99 EACH 2 0RM0RE @ 2.50 .49 -",
    # a taxability flag fused onto the deal price is not a name
    "2.99 EACH 2 OR MORE @ 2.50F",
    "2.99 EA 2 OR MORE @ 2.50 T",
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
    # Loosened spacing must not reach into ordinary tokens.
    "COLOR MORE @ 2.50",
    "SIZE 20R MORE 4.00",
    "X2 OR MORE @ 2.50",
    "12OR MORE EGGS 3.99",
]

# Product rows that share a band with the deal text and whose names fail
# ``_name_is_real`` (digits stripped, fewer than three letters left). The
# first version of this guard used that test and dropped every one.
SHORT_NAME_PRODUCT_ROWS = [
    "7UP 2 OR MORE @ 2.50 2.50",
    "1 V8 2 OR MORE @ 2.50 2.50",
    "M&M 2 OR MORE @ 2.50 2.50",
    "WD-40 2 OR MORE @ 2.50 2.50",
    "A1 2 OR MORE @ 2.50 2.50",
    "DR 2 OR MORE @ 2.50 2.50",
    "\u8336 2 OR MORE @ 2.50 2.50",
]

# Unicode that Python's ``re`` and Foundation's regex classify differently
# under \\b / \\s / \\d. Before the classifier was made ASCII-only these
# gave different answers in the two decoders; the same strings are parity
# guard bands, so the verdicts below are also what Swift must return.
UNICODE_ROWS = [
    ("2.99 EACH 2 OR MORE\u0301 @ 2.50", False),  # combining accent
    ("2.99 EACH 2 OR MORE\u00b2 @ 2.50", False),  # superscript two
    ("2.99 EACH\x1c2\x1dOR\x1eMORE @ 2.50", False),  # info separators
    ("2.99 EACH\u00a02 OR MORE @ 2.50", False),  # NBSP is not a space
    ("\u212aG 2 OR MORE @ 2.50", False),  # KELVIN SIGN + G is not "KG"
    ("2.99 EACH \uff12 OR MORE @ 2.50", False),  # fullwidth digit
    ("KG 2 OR MORE @ 2.50", True),  # ... while the ASCII unit is noise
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


@pytest.mark.parametrize(
    "text", PRODUCT_ROWS + DISCOUNT_ROWS + SHORT_NAME_PRODUCT_ROWS
)
def test_named_rows_are_not_promo_annotations(text: str) -> None:
    assert not is_multi_buy_promo_annotation(text), text


@pytest.mark.parametrize("text,expected", UNICODE_ROWS)
def test_unicode_rows_classify_by_ascii_rules_only(
    text: str, expected: bool
) -> None:
    assert is_multi_buy_promo_annotation(text) is expected, repr(text)


@pytest.mark.parametrize("text", SHORT_NAME_PRODUCT_ROWS)
def test_short_name_product_on_a_promo_band_keeps_its_item(text: str) -> None:
    words = _row(1, 0.50, ["REAL", "WIDGET", "3.00"]) + _row(
        2, 0.47, text.split(" ")
    )
    items, _ = extract_items(words, {1, 2})

    assert sorted(i["price"] for i in items) == [2.50, 3.00]


@pytest.mark.parametrize(
    "text",
    [
        "2.99 EACH 2 OR M0RE @ 2.50 .49 -",
        "2.99 EACH 2 ORMORE @ 2.50 .49 -",
        "2.99 EACH 2OR MORE @ 2.50 .49 -",
    ],
)
def test_ocr_spellings_of_the_phrase_emit_no_item(text: str) -> None:
    words = _row(1, 0.50, ["REAL", "WIDGET", "3.00"]) + _row(
        2, 0.47, text.split(" ")
    )
    items, _ = extract_items(words, {1, 2})

    assert [(i["name"], i["price"]) for i in items] == [("REAL WIDGET", 3.00)]


def test_boundary_extension_reaches_the_product_past_a_promo_row() -> None:
    """The guard is deliberately NOT in ``_is_non_product_row``.

    A promo note sits mid-zone, so it must not end the boundary scan.
    The scan walks past it, and the proposal that includes the real item
    behind it is the one the arithmetic guard accepts.
    """

    def word(line_id, word_id, text, x, y):
        return {
            "line_id": line_id,
            "word_id": word_id,
            "text": text,
            "x": x,
            "y_mid": y,
            "h": 0.02,
        }

    words = [
        word(1, 1, "APPLES", 0.05, 0.10),
        word(1, 2, "3.00", 0.80, 0.10),
        word(2, 1, "BANANAS", 0.05, 0.15),
        word(2, 2, "2.00", 0.80, 0.15),
        word(3, 1, "2", 0.05, 0.20),
        word(3, 2, "OR", 0.10, 0.20),
        word(3, 3, "MORE", 0.18, 0.20),
        word(3, 4, "@", 0.30, 0.20),
        word(3, 5, "2.50", 0.80, 0.20),
        word(4, 1, "MILK", 0.05, 0.25),
        word(4, 2, "2.50", 0.80, 0.25),
    ]
    section = ReceiptSection(
        receipt_id=1,
        image_id="3f2a1b0c-4d5e-4f70-8192-a3b4c5d6e7f8",
        section_type="ITEMS",
        line_ids=[1, 2],
        row_ids=[1, 2],
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        model_source="section-seed-v0",
        validation_status="VALID",
    )
    proposal = propose_items_boundary_extension(
        words=words,
        summary={"subtotal": 7.50, "tax": None, "grand_total": None},
        current_line_ids={1, 2},
        sections=[section],
        rows=[
            SimpleNamespace(row_id=i, line_ids=[i], y_min=0.05 + 0.05 * i)
            for i in (1, 2, 3, 4)
        ],
        current_row_ids=[1, 2],
    )

    assert proposal is not None
    assert 4 in proposal["added_line_ids"]
    assert proposal["after"]["status"] == "match"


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
