#!/usr/bin/env python3
"""Generate the Swift line-item decoder parity expectations.

Runs the CANONICAL Python decoder over the canonical golden OCR fixture
(``receipt_upload/tests/fixtures/line_items_golden_ocr.json``) and dumps the
values the Swift port must reproduce exactly.

The original port (#1313) committed the expectations without committing the
generator, so the fixture silently froze while Python gained the non-product
band filter (#1320), the printed-total fallback (#1321), the three-figure
reconciliation baseline (#1324) and the zone-gap boundary rules (#1329) --
"33/33 parity" then proved agreement with a Python that no longer existed.
This script is the single source of the expectations, and
``receipt_upload/tests/test_swift_line_item_parity_fixture.py`` regenerates
and diffs it on every CI run so the snapshot can never freeze again.

Per receipt the expectations carry:

``items``
    ``extract_items(words, items_line_ids)`` -- the unfiltered decode, the
    same call the Python golden regression gate makes.
``summary`` / ``items_with_summary``
    the decode WITH a summary, which activates
    ``blocks.filter_summary_figure_items`` (#1320). The summary is built
    from the hand-labeled ``printed_subtotal`` / ``printed_total`` in
    ``line_items_golden.json``.
``reconcile``
    ``geometry.reconcile_extracted_items`` over the filtered items (the
    discount-aware public result): status plus the #1324
    ``baseline_source`` / ``baseline_figures_agreeing`` grade.
``printed``
    ``find_printed_grand_total`` / ``find_printed_subtotal`` (#1321) over
    the fixture's words, which pins the shared summary-keyword vocabulary
    (including ``TENDER_KEYWORD_RE``).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Optional

from receipt_dynamo.entities.receipt_summary import (
    find_printed_grand_total,
    find_printed_subtotal,
)
from receipt_upload.line_items.geometry import (
    evaluate_items_zone,
    extract_items,
    propose_items_boundary_extension,
    reconcile_extracted_items,
)

SCRIPT_DIR = Path(__file__).resolve().parent
PACKAGE_DIR = SCRIPT_DIR.parent
REPO_ROOT = PACKAGE_DIR.parent

DEFAULT_OCR = (
    REPO_ROOT / "receipt_upload/tests/fixtures/line_items_golden_ocr.json"
)
DEFAULT_GOLDEN = (
    REPO_ROOT / "receipt_upload/tests/fixtures/line_items_golden.json"
)
FIXTURES_DIR = PACKAGE_DIR / "Tests/ReceiptOCRCoreTests/Fixtures"
DEFAULT_OUTPUT = FIXTURES_DIR / "line_items_parity_expected.json"
GUARD_OUTPUT = FIXTURES_DIR / "line_items_guard_parity_expected.json"
SWIFT_OCR_COPY = FIXTURES_DIR / "line_items_golden_ocr.json"


class FixtureWord:
    """Minimal ReceiptWord facade for the printed-total fallback.

    ``find_printed_*`` reads ``text`` / ``line_id`` / ``word_id`` and a
    normalized ``bounding_box``; the compact fixture schema stores the
    y-CENTER and height, so the box is reconstructed as (y_mid - h/2, h).
    Width is unused by the anchor logic and is left at zero.
    """

    def __init__(self, raw: dict) -> None:
        self.line_id = int(raw["line_id"])
        self.word_id = int(raw["word_id"])
        self.text = str(raw["text"])
        self.bounding_box = {
            "x": float(raw["x"]),
            "y": float(raw["y_mid"]) - float(raw["h"]) / 2.0,
            "width": 0.0,
            "height": float(raw["h"]),
        }


def _money(text: Any) -> Optional[float]:
    if text is None:
        return None
    cleaned = str(text).replace("$", "").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def build_summary(golden: Optional[dict]) -> Optional[dict]:
    """Summary dict from the hand-labeled golden truth, or None.

    The golden truth records ``printed_subtotal`` / ``printed_total`` but no
    printed tax, so ``tax`` is always None -- exactly the shape ingest passes
    when a receipt has a subtotal and a total but no isolated tax label.
    """
    if not golden:
        return None
    subtotal = _money(golden.get("printed_subtotal"))
    grand = _money(golden.get("printed_total"))
    if subtotal is None and grand is None:
        return None
    return {"subtotal": subtotal, "tax": None, "grand_total": grand}


def dump_item(item: dict) -> dict:
    return {
        "name": item.get("name"),
        "price": item.get("price"),
        "quantity": item.get("quantity"),
        "unit_price": item.get("unit_price"),
        "is_discount": bool(item.get("is_discount")),
        "name_quality": item.get("name_quality"),
        "line_ids": list(item.get("line_ids") or []),
    }


def build_expectations(ocr_fixture: dict, golden_fixture: dict) -> list[dict]:
    golden_by_key = {
        (r["image_id"], r["receipt_id"]): r for r in golden_fixture["receipts"]
    }
    expected: list[dict] = []
    for receipt in ocr_fixture["receipts"]:
        words = receipt["words"]
        zone = set(receipt["items_line_ids"])
        golden = golden_by_key.get(
            (receipt["image_id"], receipt["receipt_id"])
        )
        summary = build_summary(golden)

        items, _ = extract_items(words, zone)
        filtered, _ = extract_items(words, zone, summary=summary)
        # The PUBLIC reconciliation: discount-aware, as the cloud writer
        # (line_item_processor) and evaluate_items_zone compute it. The
        # gated price repair accepts a decode on this same sum, so a
        # caller that excluded every discount would report a different
        # result from the one the repair was accepted on.
        result = reconcile_extracted_items(filtered, summary)
        facade = [FixtureWord(raw) for raw in words]

        expected.append(
            {
                "image_id": receipt["image_id"],
                "receipt_id": receipt["receipt_id"],
                "merchant": receipt.get("merchant"),
                "items": [dump_item(i) for i in items],
                "summary": summary,
                "items_with_summary": [dump_item(i) for i in filtered],
                "reconcile": {
                    "status": result.status,
                    "item_sum": result.item_sum,
                    "baseline": result.baseline,
                    "baseline_source": result.baseline_source,
                    "baseline_figures_agreeing": (
                        result.baseline_figures_agreeing
                    ),
                },
                "printed": {
                    "grand_total": find_printed_grand_total(facade),
                    "subtotal": find_printed_subtotal(facade),
                },
                "boundary": build_boundary_case(receipt, summary),
            }
        )
    return expected


# ---------------------------------------------------------------------------
# Synthetic guard bands.
#
# The 35-receipt golden set does NOT exercise the #1320 non-product guards --
# verified by re-running the whole fixture with the pre-#1320 regexes, which
# reproduced it byte for byte. So the golden parity alone can never catch a
# stale SETTLEMENT_RE / SALE_PRICE_RE / NON_PRODUCT_NOTE_RE in the Swift port
# (and did not: the port shipped with all three frozen).
#
# These synthetic two-row layouts, lifted from the Python unit tests, are
# decoded by the same real decoder and put the guards under the same
# regenerate-and-diff gate as the golden receipts. Each case is a real
# product row plus one band that must NOT become an item.
# ---------------------------------------------------------------------------

GUARD_BANDS: list[tuple[str, list[str]]] = [
    # #1320 SALE_PRICE_RE: BOGO / pre-discount annotation echoes
    ("sale_price_echo", ["Sale", "Price", "1.99"]),
    ("target_regular_price_echo", ["Regular", "Price", "$22.99"]),
    ("nordstrom_comparable_value", ["Comparable", "Value", "59.95"]),
    ("reg_price_abbreviated", ["Reg.", "Price", "8.49"]),
    # #1320 NON_PRODUCT_NOTE_RE: tip footers and transaction-count notes
    ("tip_percent_equals", ["22%", "Tip", "=", "4.40"]),
    ("bare_percent_equals", ["15%", "=", "10.73"]),
    ("tip_total_parenthesized", ["18%:", "(Tip", "Total", "9.27"]),
    ("items_in_transaction", ["Items", "in", "Transaction:", "5", "5.49"]),
    # ... and the product names the anchors must NOT reach
    ("percent_in_product_name", ["JRG", "A2/A2", "6%", "FAT", "MLK", "7.99"]),
    ("steak_tips_is_a_product", ["STEAK", "TIPS", "12.99"]),
    ("bag_sale_paper_is_a_product", ["BAG", "SALE", "PAPER", "EA", "0.10"]),
    # #1320 SETTLEMENT_RE: scrambled / prefixed / AUTH forms
    ("settlement_scrambled_due_balance", ["17.98", "DUE", "BALANCE"]),
    (
        "settlement_item_prefixed_subtotal",
        ["[1", "item]", "Sub", "Total", "16.00"],
    ),
    ("settlement_auth_debit", ["2014.98", "AUTH", "DEBIT", "$20.47"]),
    ("settlement_amount_due", ["Amount", "Due", "31.20"]),
    ("settlement_total_to_pay", ["Total", "To", "Pay", "9.99"]),
    ("settlement_subttl_ocr_variant", ["SUB-TTL", "42.00"]),
    ("settlement_change_due", ["CHANGE", "DUE", "0.00"]),
    # BRANDED settlement rows: SETTLEMENT_RE requires the row be ONLY the
    # tender word, so these 12 prod forms decoded as phantom items until
    # is_settlement_row's closed vocabulary caught them.
    ("settlement_visa_debit", ["Visa", "Debit", "$37.51"]),
    ("settlement_bare_visa", ["Visa", "13.01"]),
    ("settlement_bare_mastercard", ["MASTERCARD", "32.30"]),
    (
        "settlement_mastercard_swipe",
        ["MasterCard", "1394", "(Swipe)", "20.00"],
    ),
    ("settlement_visa_masked", ["Visa", "...3931", "22.52"]),
    ("settlement_masked_mastercard", ["xXXX5061", "MASTERCARD", "42.14"]),
    (
        "settlement_visa_tendered_batch",
        ["Visa", "Tendered:", "Trans", "*:", "9", "Batch#:", "9.65"],
    ),
    ("settlement_local_cash", ["Local", "Cash", "10.44"]),
    (
        "settlement_mastercard_for_amount",
        ["MASTERCARD", "...8644", "for", "32.30"],
    ),
    ("settlement_payment_cash", ["Payment", "(Cash):", "$40.00"]),
    # ... and the real food the vocabulary must NOT reach
    ("pork_tender_is_a_product", ["33965", "PORK", "TENDER", "19.51"]),
    ("chicken_tender_is_a_product", ["CHICKEN", "TENDER", "15.00"]),
    ("gift_card_is_a_product", ["VISA", "GIFT", "CARD", "25.00"]),
    # DISCOUNT_WORD_RE: "OFF" inside COFFEE / TOFFEE / Office flagged real
    # items as discounts, which excluded them from reconciliation.
    ("coffee_is_not_a_discount", ["ORG", "BIRCHWOOD", "COFFEE", "15.99"]),
    ("toffee_is_not_a_discount", ["TOFFEE", "ICE", "CREAM", "BAR", "6.99"]),
    (
        "skin_off_is_not_a_discount",
        ["SALMON", "FILLET", "SKIN", "OFF", "9.74"],
    ),
    ("percent_off_is_a_discount", ["20%", "OFF", "ORG", "PRODU", "-0.31"]),
    # Trailing single-letter name token (flag or truncation glyph); "S" is
    # excluded because it is more often a truncated plural.
    (
        "trailing_flag_letter_trimmed",
        ["FRUITLANDS", "GOSE", "6", "PK", "I", "8.99"],
    ),
    ("trailing_s_is_kept", ["ORG", "KOSHER", "DILL", "PICKLE", "S", "3.99"]),
    ("short_name_keeps_its_letter", ["UP", "VITAMIN", "C", "7.49"]),
    # is_multi_buy_promo_annotation: CVS "<n> OR MORE" promo notes (image
    # 896da801), including the OCR spellings of the savings token ...
    (
        "multi_buy_promo_cvs",
        ["2.99", "EACH", "2", "OR", "MORE", "@", "2.50", ".49", "-"],
    ),
    (
        "multi_buy_promo_cvs_comma_savings",
        ["2.99", "EACH", "2", "OR", "MORE", "@", "2.50", ",", "49", "-"],
    ),
    (
        "multi_buy_promo_ocr_zero_r_paren_at",
        ["2.99", "EA", "2", "0R", "MORE", "(a)", "2,50"],
    ),
    ("multi_buy_promo_buy_prefix", ["BUY", "2", "OR", "MORE", "@", "1.99"]),
    ("multi_buy_promo_for_each", ["3", "OR", "MORE", "FOR", "1.00", "EACH"]),
    # ... and the product rows the anchors must NOT reach
    ("smores_is_a_product", ["S'MORES", "BAR", "2.99"]),
    (
        "named_row_with_promo_is_a_product",
        ["BLOOM", "PEACH", "2", "OR", "MORE", "@", "2.50", "2.50"],
    ),
    ("unanchored_or_more_is_a_product", ["12", "OR", "MORE", "EGGS", "3.99"]),
    # Short and alphanumeric names fail _name_is_real (digits stripped,
    # fewer than three letters) and lost their item to the promo guard.
    (
        "promo_row_7up_is_a_product",
        ["7UP", "2", "OR", "MORE", "@", "2.50", "2.50"],
    ),
    (
        "promo_row_v8_is_a_product",
        ["1", "V8", "2", "OR", "MORE", "@", "2.50", "2.50"],
    ),
    (
        "promo_row_m_and_m_is_a_product",
        ["M&M", "2", "OR", "MORE", "@", "2.50", "2.50"],
    ),
    (
        "promo_row_wd40_is_a_product",
        ["WD-40", "2", "OR", "MORE", "@", "2.50", "2.50"],
    ),
    (
        "promo_row_non_ascii_name_is_a_product",
        ["\u8336", "2", "OR", "MORE", "@", "2.50", "2.50"],
    ),
    # OCR spellings of the phrase itself
    (
        "multi_buy_promo_zero_in_more",
        ["2.99", "EACH", "2", "OR", "M0RE", "@", "2.50", ".49", "-"],
    ),
    (
        "multi_buy_promo_joined_or_more",
        ["2.99", "EACH", "2", "ORMORE", "@", "2.50", ".49", "-"],
    ),
    (
        "multi_buy_promo_joined_count_or",
        ["2.99", "EACH", "2OR", "MORE", "@", "2.50", ".49", "-"],
    ),
    (
        "multi_buy_promo_flagged_deal_price",
        ["2.99", "EACH", "2", "OR", "MORE", "@", "2.50F"],
    ),
    # Unicode the two regex engines classify differently under \b / \s /
    # \d: a combining accent after MORE, a superscript digit, the
    # U+001C-1E separators, NBSP inside a token, and KELVIN SIGN (which
    # Swift's String equality folds to "K"). The classifier is ASCII by
    # construction, so both sides must give the same answer on each.
    (
        "multi_buy_unicode_combining_accent",
        ["2.99", "EACH", "2", "OR", "MORE\u0301", "@", "2.50"],
    ),
    (
        "multi_buy_unicode_superscript_digit",
        ["2.99", "EACH", "2", "OR", "MORE\u00b2", "@", "2.50"],
    ),
    (
        "multi_buy_unicode_info_separators",
        ["2.99", "EACH\x1c2\x1dOR\x1eMORE", "@", "2.50"],
    ),
    (
        "multi_buy_unicode_nbsp_in_token",
        ["2.99", "EACH\u00a02", "OR", "MORE", "@", "2.50"],
    ),
    (
        "multi_buy_unicode_kelvin_unit",
        ["\u212aG", "2", "OR", "MORE", "@", "2.50"],
    ),
    (
        "multi_buy_unicode_fullwidth_digit",
        ["2.99", "EACH", "\uff12", "OR", "MORE", "@", "2.50"],
    ),
    # Leading-dot tokens (CVS 896da801 prints ".88T" / ".00T"). The repair
    # that reads them is gated on the printed total; these cases are
    # decoded WITHOUT a summary, so on both sides the token must stay
    # unread -- no ungated reader may turn cents, a measurement or a
    # clipped figure into a price. The summary-bearing counterparts are
    # GATED_REPAIR_CASES below.
    ("leading_dot_price_flagged", ["4X6", "PRINTS", ".88T"]),
    ("leading_dot_price_bare", ["GUM", "MINT", ".99"]),
    ("leading_dot_free_item", ["SUMMARY", "PRINT", ".00T"]),
    ("leading_dot_split_flag", ["PHOTO", "PRINT", ".88", "T"]),
    ("leading_dot_alone_is_not_an_item", [".14"]),
    ("leading_dot_before_minus_is_not_a_price", ["PROMO", "NOTE", ".49", "-"]),
    ("leading_dot_one_decimal_is_not_a_price", ["BOLT", "ZINC", ".5"]),
    (
        "leading_dot_after_a_real_price_is_not_the_price",
        ["FLORAL", "PRNT", "1.25", ".25T"],
    ),
    ("leading_dot_on_a_discount_row_is_not_read", ["YOU", "SAVED", ".00"]),
    ("leading_dot_three_decimals_is_not_a_price", ["WIRE", "GAUGE", ".125"]),
    ("leading_dot_cents_of_a_split_price", ["TOMATOES", "5", ".99"]),
    ("leading_dot_cents_of_a_negative_price", ["TOMATOES", "-5", ".99T"]),
    ("leading_dot_after_a_sign", ["RETURNED", "GUM", "-", ".99"]),
    ("leading_dot_after_a_dollar_glyph", ["BLOOM", "Z", ".50F"]),
    ("leading_dot_measurement", ["NET", "WEIGHT", ".88"]),
    ("leading_dot_quantity", ["QUANTITY", ".88"]),
    ("leading_dot_percent", ["INTEREST", "%", ".88"]),
    ("leading_dot_coupon", ["MFR", "CPN", ".50"]),
    ("leading_dot_fullwidth_digits", ["GUM", "MINT", ".\uff18\uff18T"]),
    ("leading_dot_arabic_digits", ["GUM", "MINT", ".\u0668\u0668T"]),
    ("leading_dot_info_separator_flag", ["GUM", "MINT", ".88\x1cT"]),
    ("leading_dot_zero_width_space", ["GUM", "MINT", ".88T\u200b"]),
    ("shattered_flagged_price", ["GUM", "MINT", "2.", "50F"]),
    ("shattered_glyph_price", ["GUM", "MINT", "Z.", "50F"]),
    ("shattered_free_row", ["NET", "WEIGHT", ".", "OO"]),
    # WAS_PRICE_RE (already ported at #1313; pinned so it cannot regress)
    ("was_price_comparison", ["SALE", "2", "@", "$1.89,", "WAS:", "$3.59"]),
]

GUARD_ANCHOR = ["REAL", "WIDGET", "3.00"]

# ---------------------------------------------------------------------------
# Summary-bearing cases: the gated price repair (extract_items' trial
# ladder, blocks.repair_priceless_band).
#
# The guard bands above decode with no summary, so they cannot see anything
# the printed total unlocks -- which is how the Swift worker shipped without
# the trial at all while every parity vector stayed green. Each case here is
# the 3.00 anchor row plus the listed rows, decoded WITH the given summary.
# A row is (name tokens, price tokens): names from the left margin, price
# tokens tight in the price column (inside the fragment-join gap).
#
# Refusal cases carry the subtotal that makes the phantom FIT exactly, so
# the arithmetic gate is satisfied and only the row rule can refuse.
# ---------------------------------------------------------------------------

_MINUS = "\u2212"

GATED_REPAIR_CASES: list[
    tuple[str, list[tuple[list[str], list[str]]], float]
] = [
    # tier 0: the original pure join
    (
        "gated_join_dollars_sep_cents",
        [(["EGGS", "LARGE"], ["5.", "79"])],
        8.79,
    ),
    ("gated_join_dollars_dot_cents", [(["TOMATOES"], ["5", ".99"])], 8.99),
    ("gated_join_one_cent_off", [(["EGGS", "LARGE"], ["5.", "79"])], 8.80),
    # tier 1: leading-dot price
    ("gated_leading_dot_flagged", [(["4X6", "PRINTS"], [".88T"])], 3.88),
    ("gated_leading_dot_bare", [(["GUM", "MINT"], [".99"])], 3.99),
    ("gated_leading_dot_dollar_sign", [(["GUM", "MINT"], ["$.50"])], 3.50),
    (
        "gated_leading_dot_split_flag",
        [(["PHOTO", "PRINT"], [".88", "T"])],
        3.88,
    ),
    ("gated_leading_dot_short_name", [(["7UP"], [".88T"])], 3.88),
    ("gated_leading_dot_hyphen_name", [(["WD-40"], [".88"])], 3.88),
    ("gated_leading_dot_cjk_name", [(["\u8336"], [".88"])], 3.88),
    (
        "gated_leading_dot_with_quantity",
        [(["2", "4X6", "PRINTS"], [".88T"])],
        3.88,
    ),
    ("gated_leading_dot_wrong_total", [(["GUM", "MINT"], [".99"])], 9.00),
    # tier 1 refusals: the cents of a split price are not a price
    ("refuse_cents_after_integer", [(["TOMATOES"], ["5", ".99"])], 3.99),
    ("refuse_cents_after_negative", [(["TOMATOES"], ["-5", ".99T"])], 3.99),
    (
        "refuse_cents_after_unicode_minus",
        [(["TOMATOES"], [_MINUS + "5", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_fullwidth_minus",
        [(["TOMATOES"], ["\uff0d5", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_en_dash",
        [(["TOMATOES"], ["\u20135", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_euro_dollars",
        [(["TOMATOES"], ["\u20ac5", ".99"])],
        3.99,
    ),
    (
        "refuse_cents_after_yen_dollars",
        [(["TOMATOES"], ["\u00a55", ".99"])],
        3.99,
    ),
    (
        "refuse_cents_after_fullwidth_dollars",
        [(["TOMATOES"], ["\uff15", ".99"])],
        3.99,
    ),
    (
        "refuse_cents_after_arabic_dollars",
        [(["TOMATOES"], ["\u0665", ".99"])],
        3.99,
    ),
    (
        "refuse_cents_after_superscript",
        [(["TOMATOES"], ["\u00b2", ".99"])],
        3.99,
    ),
    ("refuse_cents_after_sign", [(["RETURNED", "GUM"], ["-", ".99"])], 3.99),
    (
        "refuse_cents_after_unicode_sign",
        [(["RETURNED", "GUM"], [_MINUS, ".99"])],
        3.99,
    ),
    ("refuse_cents_after_z_glyph", [(["BLOOM"], ["Z", ".50F"])], 3.50),
    ("refuse_cents_after_o_glyph", [(["BLOOM"], ["O", ".50F"])], 3.50),
    ("refuse_cents_after_mixed_glyph", [(["BLOOM"], ["1O", ".50"])], 3.50),
    # separator-only joins supply the dollars too (#1770 round 2)
    (
        "refuse_sep_join_after_integer",
        [(["TOMATOES"], ["5", ".", "99T"])],
        3.99,
    ),
    (
        "refuse_sep_join_after_unicode_minus",
        [(["TOMATOES"], [_MINUS + "5", ".", "99T"])],
        3.99,
    ),
    (
        "refuse_free_row_after_integer",
        [(["TOMATOES"], ["5", ".", "00T"])],
        3.00,
    ),
    (
        "refuse_free_restore_after_integer",
        [(["TOMATOES"], ["5", ".00T"])],
        3.00,
    ),
    # #1770 round 3: the token rule is an allow-list. Whatever stands
    # between the name and the price and is not positively a unit word or
    # a ".dd" refuses every tier -- currency-wrapped figures and signs,
    # digits of other scripts, wrappers, credit markers.
    (
        "refuse_cents_after_us_dollars",
        [(["TOMATOES"], ["US$5", ".99T"])],
        3.99,
    ),
    (
        "refuse_free_row_after_us_dollars",
        [(["TOMATOES"], ["US$5", ".00T"])],
        3.00,
    ),
    (
        "refuse_cents_after_devanagari",
        [(["TOMATOES"], ["\u096b", ".99T"])],
        3.99,
    ),
    ("refuse_cents_after_bengali", [(["TOMATOES"], ["\u09eb", ".99T"])], 3.99),
    (
        "refuse_cents_after_thai_digit",
        [(["TOMATOES"], ["\u0e55", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_cjk_numeral",
        [(["TOMATOES"], ["\u4e94", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_roman_numeral",
        [(["TOMATOES"], ["\u2164", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_circled_digit",
        [(["TOMATOES"], ["\u2464", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_quoted_digit",
        [(["TOMATOES"], ["'5'", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_credit_marker",
        [(["TOMATOES"], ["5CR", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_currency_code",
        [(["TOMATOES"], ["USD", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_glyph_credit",
        [(["TOMATOES"], ["ZCR", ".99T"])],
        3.99,
    ),
    (
        "refuse_cents_after_wrapped_glyph",
        [(["TOMATOES"], ["Z/", ".99T"])],
        3.99,
    ),
    ("refuse_cents_after_percent", [(["INTEREST"], ["%", ".88"])], 3.88),
    (
        "refuse_cents_after_parenthesized",
        [(["TOMATOES"], ["(5)", ".99T"])],
        3.99,
    ),
    ("refuse_cents_after_plus", [(["TOMATOES"], ["+5", ".99T"])], 3.99),
    (
        "refuse_join_after_currency_sign",
        [(["RETURNED", "GUM"], ["-$", "2.", "50F"])],
        5.50,
    ),
    (
        "refuse_join_after_sign_currency",
        [(["RETURNED", "GUM"], ["$-", "2.", "50F"])],
        5.50,
    ),
    (
        "refuse_join_after_unicode_currency_sign",
        [(["RETURNED", "GUM"], ["\u2212\u20ac", "2.", "50F"])],
        5.50,
    ),
    (
        "refuse_join_after_negative_integer",
        [(["RETURNED", "GUM"], ["-1", "2.", "50F"])],
        5.50,
    ),
    (
        "refuse_join_after_bare_integer",
        [(["GUM", "MINT"], ["12", "2.", "50F"])],
        5.50,
    ),
    (
        "refuse_glyph_join_after_currency",
        [(["GUM", "MINT"], ["US$", "Z.", "50F"])],
        5.50,
    ),
    (
        "refuse_original_join_after_sign",
        [(["RETURNED", "EGGS"], ["-", "5.", "79"])],
        8.79,
    ),
    (
        "refuse_original_join_after_currency_sign",
        [(["RETURNED", "EGGS"], ["-$", "5.", "79"])],
        8.79,
    ),
    (
        "refuse_original_join_with_devanagari_on_band",
        [(["EGGS", "\u096b", "LARGE"], ["5.", "79"])],
        8.79,
    ),
    (
        "refuse_free_row_after_currency_sign",
        [(["FREE", "SAMPLE"], ["-$", ".", "OOT"])],
        3.00,
    ),
    # ... and what the allow-list must still accept
    ("gated_unit_word_before_price", [(["GUM", "MINT", "EA"], [".99"])], 3.99),
    ("gated_cents_token_before_price", [(["CRV", ".05"], ["$.05"])], 3.05),
    ("gated_sku_before_name", [(["99980", "DEPOSIT"], [".10", "F"])], 3.10),
    ("gated_accented_name", [(["CAF\u00c9"], [".99"])], 3.99),
    (
        "gated_cjk_numeral_inside_name",
        [(["\u4e09\u30c4\u77e2"], [".99"])],
        3.99,
    ),
    ("gated_abbreviated_name", [(["DR.", "PEPPER"], [".99"])], 3.99),
    # tier 1 refusals: no name, not band end, discount row, not money
    ("refuse_leading_dot_alone", [([], [".14"])], 3.14),
    ("refuse_leading_dot_unit_only", [(["EA"], [".88"])], 3.88),
    ("refuse_leading_dot_symbol_name", [(["\u20ac"], [".88"])], 3.88),
    (
        "refuse_leading_dot_before_minus",
        [(["PROMO", "NOTE"], [".49", "-"])],
        3.49,
    ),
    (
        "refuse_leading_dot_before_word",
        [(["GUM", "MINT"], [".88", "X1"])],
        3.88,
    ),
    ("refuse_leading_dot_you_saved", [(["YOU", "SAVED"], [".50"])], 3.50),
    ("refuse_leading_dot_coupon", [(["MFR", "COUPON"], [".50"])], 3.50),
    (
        "refuse_leading_dot_percent_off",
        [(["20%", "Off", "Wine"], [".50"])],
        3.50,
    ),
    ("refuse_leading_dot_one_decimal", [(["BOLT", "ZINC"], [".5"])], 3.50),
    (
        "refuse_leading_dot_three_decimals",
        [(["WIRE", "GAUGE"], [".125"])],
        3.12,
    ),
    ("refuse_leading_dot_comma", [(["STRAY", "MARK"], [",49"])], 3.49),
    (
        "refuse_leading_dot_fullwidth_digits",
        [(["GUM", "MINT"], [".\uff18\uff18T"])],
        3.88,
    ),
    (
        "refuse_leading_dot_arabic_digits",
        [(["GUM", "MINT"], [".\u0668\u0668T"])],
        3.88,
    ),
    (
        "refuse_leading_dot_info_separator",
        [(["GUM", "MINT"], [".88\x1cT"])],
        3.88,
    ),
    (
        "refuse_leading_dot_zero_width_space",
        [(["GUM", "MINT"], [".88T\u200b"])],
        3.88,
    ),
    ("refuse_leading_dot_signed", [(["GUM", "MINT"], ["-.88"])], 3.88),
    # descriptive decimals: unread unless the receipt is short by exactly
    # that amount (the stated residual of an arithmetic gate)
    ("descriptive_net_weight_unproven", [(["NET", "WEIGHT"], [".88"])], 4.10),
    ("descriptive_quantity_unproven", [(["QUANTITY"], [".88"])], 4.10),
    ("descriptive_interest_unproven", [(["INTEREST", "%"], [".88"])], 4.10),
    ("descriptive_mfr_cpn_unproven", [(["MFR", "CPN"], [".50"])], 4.10),
    ("descriptive_net_weight_fits", [(["NET", "WEIGHT"], [".88"])], 3.88),
    # tiers 2 and 3
    ("gated_flagged_cents", [(["GUM", "MINT"], ["2.", "50F"])], 5.50),
    ("gated_separator_only", [(["GUM", "MINT"], [".", "88T"])], 3.88),
    (
        "gated_separator_split_flag",
        [(["GUM", "MINT"], [".", "88", "T"])],
        3.88,
    ),
    ("gated_glyph_repair", [(["GUM", "MINT"], ["Z.", "50F"])], 5.50),
    ("gated_glyph_split_flag", [(["GUM", "MINT"], ["Z.", "50", "F"])], 5.50),
    ("gated_glyph_one_cent_off", [(["GUM", "MINT"], ["Z.", "50F"])], 5.51),
    (
        "gated_size_before_shattered_price",
        [(["BLOOM", "1ZZ"], ["2.", "50F"])],
        5.50,
    ),
    (
        "refuse_join_not_at_band_end",
        [(["GUM", "MINT"], ["2.", "50F", "X1"])],
        5.50,
    ),
    (
        "refuse_join_after_sign",
        [(["RETURNED", "GUM"], ["-", "2.", "50F"])],
        5.50,
    ),
    (
        "refuse_join_after_unicode_sign",
        [(["RETURNED", "GUM"], [_MINUS, "2.", "50F"])],
        5.50,
    ),
    ("refuse_glyph_unit_dollars", [(["GUM", "MINT"], ["OZ.", "50"])], 3.50),
    (
        "refuse_glyph_fullwidth_dollars",
        [(["GUM", "MINT"], ["\uff12.", "50F"])],
        5.50,
    ),
    # what the gate returns: counted repairs only, free rows on evidence
    (
        "refuse_zero_repair_without_flag",
        [(["GUM", "MINT"], ["Z.", "50F"]), (["NET", "WEIGHT"], [".", "OO"])],
        5.50,
    ),
    (
        "free_row_with_flag",
        [(["GUM", "MINT"], ["Z.", "50F"]), (["FREE", "SAMPLE"], [".", "OOT"])],
        5.50,
    ),
    (
        "free_row_leading_dot_split_flag",
        [(["GUM", "MINT"], ["2.50F"]), (["FREE", "SAMPLE"], [".00", "F"])],
        5.50,
    ),
    (
        "free_row_on_an_already_exact_receipt",
        [(["FREE", "SAMPLE"], [".", "OOT"])],
        3.00,
    ),
    (
        "refuse_free_row_on_inexact_receipt",
        [(["FREE", "SAMPLE"], [".", "OOT"])],
        9.00,
    ),
    (
        "refuse_free_row_discount",
        [(["YOU", "SAVED"], [".00T"])],
        3.00,
    ),
    (
        "refuse_free_row_nameless",
        [([], [".00T"])],
        3.00,
    ),
    (
        "refuse_repair_on_discount_row",
        [(["GUM", "MINT"], ["Z.", "50F"]), (["COUPON"], ["Z.", "50F"])],
        5.50,
    ),
    (
        "refuse_cancelling_repairs",
        [(["TOMATOES"], ["5", ".", "99"]), (["NET", "WEIGHT"], ["5.", "OO"])],
        8.99,
    ),
    (
        "narrower_tier_is_not_displaced",
        [(["EGGS", "LARGE"], ["5.", "79"]), (["SIZE", "NOTE"], ["Z.", "50"])],
        8.79,
    ),
]


def priced_row(
    line_id: int, y: float, name: list[str], price: list[str]
) -> list[dict]:
    """A row with its price tokens tight in the price column (x=0.70)."""
    words = [
        {
            "line_id": line_id,
            "word_id": index + 1,
            "text": token,
            "x": 0.05 + 0.10 * index,
            "y_mid": y,
            "h": 0.012,
        }
        for index, token in enumerate(name)
    ]
    words += [
        {
            "line_id": line_id,
            "word_id": len(name) + index + 1,
            "text": token,
            "x": 0.70 + 0.04 * index,
            "y_mid": y,
            "h": 0.012,
        }
        for index, token in enumerate(price)
    ]
    return words


def build_gated_repair_cases() -> list[dict]:
    cases = []

    def add(name: str, words: list[dict], line_ids: list[int], summary):
        items, _ = extract_items(words, set(line_ids), summary=summary)
        # The public result a caller reports for this decode, not only
        # the item list: reconcile_extracted_items and evaluate_items_zone.
        result = reconcile_extracted_items(items, summary)
        zone = evaluate_items_zone(words, summary, set(line_ids))
        cases.append(
            {
                "case": name,
                "words": words,
                "items_line_ids": line_ids,
                "summary": summary,
                "items": [dump_item(i) for i in items],
                "reconcile": {
                    "status": result.status,
                    "item_sum": result.item_sum,
                    "baseline": result.baseline,
                    "baseline_source": result.baseline_source,
                    "baseline_figures_agreeing": (
                        result.baseline_figures_agreeing
                    ),
                },
                "zone": {
                    "status": zone["status"],
                    "items_sum": zone["items_sum"],
                    "baseline": zone["baseline"],
                    "delta": zone["delta"],
                    "n_items": zone["n_items"],
                },
            }
        )

    for name, rows, subtotal in GATED_REPAIR_CASES:
        words = priced_row(9, 0.60, ["REAL", "WIDGET"], ["3.00"])
        for index, (row_name, row_price) in enumerate(rows):
            words += priced_row(
                index + 1, 0.50 - 0.10 * index, row_name, row_price
            )
        add(
            name,
            words,
            sorted({w["line_id"] for w in words}),
            {"subtotal": subtotal, "tax": None, "grand_total": None},
        )
    # A repair that reconciles only once a discount is counted (#1770
    # round 4): 3.00 + shattered 1.01 - 1.00 coupon against 3.01. The
    # repair is accepted on the discount-aware sum, so the public result
    # must be that same 3.01 match -- with every discount excluded it was
    # reported as 4.01 "near", worse than the unrepaired tolerant match.
    discounted = (
        priced_row(9, 0.60, ["REAL", "WIDGET"], ["3.00"])
        + priced_row(1, 0.50, ["GUM", "MINT"], ["1.", "01F"])
        + priced_row(2, 0.40, ["STORE", "COUPON"], ["-1.00"])
    )
    for label, summary in (
        ("subtotal", {"subtotal": 3.01, "tax": None, "grand_total": None}),
        (
            "three_figures",
            {"subtotal": 3.01, "tax": 0.24, "grand_total": 3.25},
        ),
        ("grand_total", {"subtotal": None, "tax": 0.24, "grand_total": 3.25}),
    ):
        add(
            f"repair_counted_with_discount_{label}",
            discounted,
            [1, 2, 9],
            summary,
        )
    # ... and discount-aware reconciliation with no repair involved.
    plain = (
        priced_row(9, 0.60, ["REAL", "WIDGET"], ["3.00"])
        + priced_row(1, 0.50, ["GUM", "MINT"], ["1.01"])
        + priced_row(2, 0.40, ["STORE", "COUPON"], ["-1.00"])
    )
    add(
        "discount_counted_without_repair",
        plain,
        [1, 2, 9],
        {"subtotal": 3.01, "tax": None, "grand_total": None},
    )
    add(
        "discount_not_counted_when_excluding_matches",
        plain,
        [1, 2, 9],
        {"subtotal": 4.01, "tax": None, "grand_total": None},
    )
    # The stacked layout from the review: a dimension over its real price.
    stacked = priced_row(1, 0.50, ["BOLT", "ZINC"], [])
    stacked += [
        {
            "line_id": 1,
            "word_id": 3,
            "text": ".25",
            "x": 0.30,
            "y_mid": 0.50,
            "h": 0.012,
        },
        {
            "line_id": 2,
            "word_id": 1,
            "text": "5.00",
            "x": 0.70,
            "y_mid": 0.47,
            "h": 0.012,
        },
    ]
    for subtotal in (5.00, 5.25):
        add(
            f"refuse_stacked_dimension_{subtotal:.2f}",
            stacked,
            [1, 2],
            {"subtotal": subtotal, "tax": None, "grand_total": None},
        )
    # The motivating receipt: CVS 896da801's real ITEMS-zone OCR.
    cvs = json.loads(
        (
            REPO_ROOT
            / "receipt_upload/tests/fixtures/multi_buy_promo_zone.json"
        ).read_text(encoding="utf-8")
    )
    clearer = [
        dict(w, text="2." if w["text"] == "Z." else w["text"])
        for w in cvs["words"]
    ]
    for name, words, summary in (
        (
            "cvs_zone_printed_totals",
            cvs["words"],
            {"subtotal": 5.88, "tax": 0.07, "grand_total": 5.95},
        ),
        (
            "cvs_zone_subtotal_only",
            cvs["words"],
            {"subtotal": 5.88, "tax": None, "grand_total": None},
        ),
        (
            "cvs_zone_wrong_subtotal",
            cvs["words"],
            {"subtotal": 6.88, "tax": None, "grand_total": None},
        ),
        ("cvs_zone_no_summary", cvs["words"], None),
        (
            "cvs_zone_clearer_glyph",
            clearer,
            {"subtotal": 5.88, "tax": None, "grand_total": None},
        ),
    ):
        add(name, words, cvs["items_line_ids"], summary)
    return cases


def synth_row(line_id: int, y: float, tokens: list[str]) -> list[dict]:
    """One synthetic visual row, laid out left to right.

    Identical geometry to the ``row`` helper in
    ``receipt_upload/tests/test_line_item_geometry.py`` so the vectors stay
    comparable with the hand-written Python unit tests.
    """
    return [
        {
            "line_id": line_id,
            "word_id": index + 1,
            "text": token,
            "x": 0.1 + 0.2 * index,
            "y_mid": y,
            "h": 0.02,
        }
        for index, token in enumerate(tokens)
    ]


def build_guard_cases() -> list[dict]:
    cases = []
    for name, tokens in GUARD_BANDS:
        words = synth_row(1, 0.30, GUARD_ANCHOR) + synth_row(2, 0.25, tokens)
        items, _ = extract_items(words, {1, 2})
        cases.append(
            {
                "case": name,
                "words": words,
                "items_line_ids": [1, 2],
                "items": [dump_item(i) for i in items],
            }
        )
    # Real item-zone OCR exercises numeric SKU + alphanumeric model codes.
    fixture = json.loads(
        (
            REPO_ROOT
            / "receipt_upload/tests/fixtures/stacked_model_code_names.json"
        ).read_text(encoding="utf-8")
    )
    items, _ = extract_items(fixture["words"], set(fixture["items_line_ids"]))
    cases.append(
        {
            "case": "stacked_model_code_names",
            "words": fixture["words"],
            "items_line_ids": fixture["items_line_ids"],
            "items": [dump_item(item) for item in items],
        }
    )
    cases.extend(build_gated_repair_cases())
    return cases


# ---------------------------------------------------------------------------
# Boundary-extension vectors (#1329).
#
# The golden fixture stores only ITEMS-zone words, so a zone shrunk by its
# outermost line is the only way to give the extension search somewhere to
# grow back into. Rows are one-per-OCR-line (the same facade the section
# parity generator uses), which keeps both sides deterministic.
# ---------------------------------------------------------------------------


def build_boundary_case(receipt: dict, summary: Optional[dict]) -> dict:
    words = receipt["words"]
    zone = sorted(set(receipt["items_line_ids"]))
    line_ids = sorted({int(w["line_id"]) for w in words})
    rows = [
        {
            "row_id": index,
            "line_ids": [line_id],
            "y_min": min(
                float(w["y_mid"]) - float(w["h"]) / 2.0
                for w in words
                if int(w["line_id"]) == line_id
            ),
        }
        for index, line_id in enumerate(line_ids)
    ]
    # Shrink the zone by its outermost line so the search has a candidate.
    shrunk = set(zone[1:-1]) if len(zone) >= 4 else set(zone)
    proposal = propose_items_boundary_extension(
        words,
        summary,
        shrunk,
        sections=[],
        rows=rows,
        current_row_ids=None,
    )
    return {
        "image_id": receipt["image_id"],
        "receipt_id": receipt["receipt_id"],
        "current_line_ids": sorted(shrunk),
        "rows": rows,
        "summary": summary,
        "proposal": (
            None
            if proposal is None
            else {
                "line_ids": proposal["line_ids"],
                "added_line_ids": proposal["added_line_ids"],
                "added_row_ids": proposal["added_row_ids"],
                "before": proposal["before"],
                "after": proposal["after"],
            }
        ),
    }


def render(expected: Any) -> str:
    """Serialize exactly as the committed fixture is written."""
    return json.dumps(expected, indent=1, sort_keys=False) + "\n"


def generate(ocr_path: Path, golden_path: Path) -> dict[Path, str]:
    """Every committed artifact this generator owns: path -> exact bytes."""
    ocr_fixture = json.loads(ocr_path.read_text(encoding="utf-8"))
    golden_fixture = json.loads(golden_path.read_text(encoding="utf-8"))
    return {
        DEFAULT_OUTPUT: render(
            build_expectations(ocr_fixture, golden_fixture)
        ),
        GUARD_OUTPUT: render(build_guard_cases()),
        # The Swift package needs its own copy of the golden OCR words, and a
        # copy is exactly the thing that silently goes stale. Regenerating it
        # here makes the drift check own it too.
        SWIFT_OCR_COPY: ocr_path.read_text(encoding="utf-8"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ocr", type=Path, default=DEFAULT_OCR)
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    parser.add_argument(
        "--check",
        action="store_true",
        help="do not write; exit 1 when any committed file is stale",
    )
    args = parser.parse_args()

    artifacts = generate(args.ocr, args.golden)

    if args.check:
        stale = [
            path
            for path, payload in artifacts.items()
            if not path.exists() or path.read_text(encoding="utf-8") != payload
        ]
        if stale:
            raise SystemExit(
                "STALE Swift parity expectations (the Python decoder moved "
                "and the committed snapshot did not):\n  "
                + "\n  ".join(str(p) for p in stale)
                + "\nRegenerate with `python receipt_ocr_swift/Scripts/"
                "generate_line_items_parity.py`."
            )
        print(f"fresh: {len(artifacts)} artifacts match the Python decoder")
        return

    for path, payload in artifacts.items():
        path.write_text(payload, encoding="utf-8")
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
