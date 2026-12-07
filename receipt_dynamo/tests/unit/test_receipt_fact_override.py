"""Unit tests for ReceiptFactOverride and the summary's provenance slot."""

from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from receipt_dynamo.data.shared_exceptions import EntityValidationError
from receipt_dynamo.entities.receipt_fact_override import (
    AMOUNT_FACT_FIELDS,
    LINE_ITEM_FACT_FIELDS,
    OVERRIDABLE_FACT_FIELDS,
    OWNER_STATED_EXTRACTOR_VERSION,
    ReceiptFactOverride,
    apply_fact_override,
    fact_reference_field,
    item_to_receipt_fact_override,
    normalize_changed_at,
    normalize_fact_date,
    owner_stated_line_items,
    receipt_fact_override_key,
    summary_with_fact_values,
)
from receipt_dynamo.entities.receipt_summary import (
    MonetaryTotals,
    ReceiptSummary,
)
from receipt_dynamo.entities.receipt_summary_record import (
    ReceiptSummaryRecord,
)

pytestmark = [pytest.mark.unit]

IMAGE_ID = "b7eecdb7-9eaf-47c0-941a-b576604c2e9d"
BANK = "Chase statement 2026-09-01 $47.18"


def override(**changes) -> ReceiptFactOverride:
    fields = dict(
        image_id=IMAGE_ID,
        receipt_id=1,
        revision=1,
        date="2026-09-01",
        date_reference=BANK,
        changed_at="2026-09-10T00:00:00+00:00",
    )
    fields.update(changes)
    return ReceiptFactOverride(**fields)


def test_key_and_type_mirror_the_summary_partition():
    item = override().to_item()

    assert item["PK"] == {"S": f"IMAGE#{IMAGE_ID}"}
    assert item["SK"] == {"S": "RECEIPT#00001#FACT_OVERRIDE"}
    assert item["TYPE"] == {"S": "RECEIPT_FACT_OVERRIDE"}
    assert not any(key.startswith("GSI") for key in item)
    assert receipt_fact_override_key(IMAGE_ID, 1) == override().key


def test_round_trip_preserves_every_field():
    original = override(
        merchant_name="Trader Joe's",
        merchant_name_reference="cropped header",
        revision=4,
    )

    restored = item_to_receipt_fact_override(original.to_item())

    assert restored == original
    assert restored.facts == {
        "date": "2026-09-01",
        "merchant_name": "Trader Joe's",
    }
    assert restored.references == {
        "date": BANK,
        "merchant_name": "cropped header",
    }
    assert restored.to_dict()["source"] == "owner"


def test_unstated_fact_and_its_reference_are_null_and_read_back_as_none():
    item = override().to_item()

    assert item["merchant_name"] == {"NULL": True}
    assert item["merchant_name_reference"] == {"NULL": True}
    restored = item_to_receipt_fact_override(item)
    assert restored.merchant_name is None
    assert restored.merchant_name_reference is None


def test_retracted_override_with_no_facts_is_valid():
    retracted = override(date=None, date_reference=None, revision=5)

    assert retracted.facts == {}
    assert retracted.references == {}
    assert item_to_receipt_fact_override(retracted.to_item()) == retracted


def test_changed_at_defaults_to_aware_utc_now():
    value = override(changed_at=None).changed_at

    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None
    assert value.endswith("+00:00")


def test_changed_at_is_normalised_to_utc():
    value = override(changed_at="2026-09-10T08:30:00-07:00").changed_at

    assert value == "2026-09-10T15:30:00+00:00"


@pytest.mark.parametrize(
    "changes",
    [
        {"date_reference": ""},
        {"date_reference": "   "},
        {"date_reference": None},
        {"date": None},
        {"merchant_name": "Costco"},
        {"merchant_name": None, "merchant_name_reference": "x"},
        {"revision": 0},
        {"revision": True},
        {"revision": "1"},
        {"source": "model"},
        {"date": "09/01/2026"},
        {"date": "2026-9-1"},
        {"date": "20260901"},
        {"date": "2026-02-30"},
        {"date": "2026-09-01T00:00:00"},
        {"merchant_name": "", "merchant_name_reference": "x"},
        {"merchant_name": 7, "merchant_name_reference": "x"},
        {"changed_at": "2026-09-10T00:00:00"},
        {"changed_at": "not a timestamp"},
        {"receipt_id": 0},
        {"image_id": "not-a-uuid"},
    ],
)
def test_invalid_fields_are_rejected(changes):
    with pytest.raises(ValueError):
        override(**changes)


def test_validation_error_is_a_value_error_subclass():
    with pytest.raises(EntityValidationError):
        override(date_reference=None)


def test_whitespace_is_trimmed():
    stated = override(
        date_reference="  why  ",
        merchant_name="  Costco  ",
        merchant_name_reference=" logo ",
    )

    assert stated.date_reference == "why"
    assert stated.merchant_name == "Costco"
    assert stated.merchant_name_reference == "logo"


def test_with_fact_states_one_fact_and_keeps_the_other_provenance():
    stated = override()

    updated = stated.with_fact(
        "merchant_name", "Costco", "Costco logo", revision=2
    )

    assert updated.revision == 2
    assert updated.date == "2026-09-01"
    assert updated.date_reference == BANK
    assert updated.merchant_name == "Costco"
    assert updated.merchant_name_reference == "Costco logo"
    assert updated.changed_at != stated.changed_at
    assert stated.merchant_name is None  # the original is untouched


def test_with_fact_retracts_without_touching_the_other_fact():
    stated = override(
        merchant_name="Costco", merchant_name_reference="Costco logo"
    )

    retracted = stated.with_fact("date", None, "ignored", revision=2)

    assert retracted.facts == {"merchant_name": "Costco"}
    assert retracted.date_reference is None
    assert retracted.merchant_name_reference == "Costco logo"


def test_with_fact_rejects_unknown_fact_and_missing_reference():
    with pytest.raises(EntityValidationError):
        override().with_fact("item_count", "1", "x", revision=2)
    with pytest.raises(EntityValidationError):
        override().with_fact("merchant_name", "Costco", None, revision=2)


def test_fact_reference_field_names():
    assert fact_reference_field("date") == "date_reference"
    assert fact_reference_field("merchant_name") == "merchant_name_reference"
    with pytest.raises(EntityValidationError):
        fact_reference_field("total")


def test_normalize_fact_date_accepts_date_objects():
    assert normalize_fact_date(date(2026, 9, 1)) == "2026-09-01"
    assert normalize_fact_date(datetime(2026, 9, 1, 13, 5)) == "2026-09-01"


def test_normalize_changed_at_rejects_naive_datetimes():
    with pytest.raises(EntityValidationError):
        normalize_changed_at(datetime(2026, 9, 10))
    assert normalize_changed_at(
        datetime(2026, 9, 10, tzinfo=timezone.utc)
    ).endswith("+00:00")


@pytest.mark.parametrize(
    "mutation",
    [
        lambda item: item.pop("revision"),
        lambda item: item.update(TYPE={"S": "RECEIPT_SUMMARY"}),
        lambda item: item.update(SK={"S": "RECEIPT#00001#SUMMARY"}),
        lambda item: item.update(PK={"S": "RECEIPT#x"}),
        lambda item: item.update(revision={"N": "abc"}),
        lambda item: item.update(date_reference={"NULL": True}),
    ],
)
def test_from_item_rejects_malformed_items(mutation):
    item = override().to_item()
    mutation(item)

    with pytest.raises(EntityValidationError):
        item_to_receipt_fact_override(item)


def test_replace_re_validates():
    with pytest.raises(EntityValidationError):
        replace(override(), date_reference=None)


def test_hash_is_the_receipt_identity():
    assert hash(override()) == hash(override(revision=9, date="2026-01-01"))


def test_facts_follow_the_application_order():
    stated = override(merchant_name="X", merchant_name_reference="y")

    assert tuple(stated.facts) == OVERRIDABLE_FACT_FIELDS[:2]


def summary(**changes) -> ReceiptSummary:
    fields = dict(
        image_id=IMAGE_ID,
        receipt_id=1,
        merchant_name="Academy LA",
        date=datetime(2026, 8, 30),
        totals=MonetaryTotals(grand_total=47.18),
    )
    fields.update(changes)
    return ReceiptSummary(**fields)


def test_apply_fact_override_without_override_returns_the_input():
    base = summary()

    assert apply_fact_override(base, None) == (base, [])


def test_apply_fact_override_with_retracted_row_changes_nothing():
    base = summary()
    retracted = override(date=None, date_reference=None)

    assert apply_fact_override(base, retracted) == (base, [])


def test_apply_fact_override_lets_stated_facts_win():
    base = summary()

    result, applied = apply_fact_override(
        base,
        override(merchant_name="Trader Joe's", merchant_name_reference="x"),
    )

    assert applied == ["date", "merchant_name"]
    assert result.date == datetime(2026, 9, 1)
    assert result.merchant_name == "Trader Joe's"
    assert result.grand_total == 47.18  # unstated facts untouched
    assert base.date == datetime(2026, 8, 30)  # input not mutated


def test_apply_fact_override_is_deterministic():
    stated = override(
        merchant_name="Trader Joe's", merchant_name_reference="x"
    )

    first = apply_fact_override(summary(), stated)
    second = apply_fact_override(summary(), stated)

    assert first == second


def summary_record(**changes) -> ReceiptSummaryRecord:
    return ReceiptSummaryRecord(
        summary=ReceiptSummary(image_id=IMAGE_ID, receipt_id=1),
        timestamp_computed="2026-09-10T00:00:00+00:00",
        **changes,
    )


def test_summary_record_without_overrides_is_byte_identical():
    record = summary_record()

    assert record.overrides_applied == []
    assert "overrides_applied" not in record.to_item()
    assert record.to_dict()["overrides_applied"] == []
    restored = ReceiptSummaryRecord.from_item(record.to_item())
    assert restored.overrides_applied == []


def test_summary_record_round_trips_overrides_applied():
    record = summary_record(overrides_applied=["date", "merchant_name"])

    item = record.to_item()
    assert item["overrides_applied"] == {
        "L": [{"S": "date"}, {"S": "merchant_name"}]
    }
    assert ReceiptSummaryRecord.from_item(item) == record
    assert record.to_dict()["overrides_applied"] == ["date", "merchant_name"]


@pytest.mark.parametrize(
    "value", [["total"], ["date", "date"], "date", [None]]
)
def test_summary_record_rejects_unknown_overrides(value):
    with pytest.raises(ValueError):
        summary_record(overrides_applied=value)


def test_summary_record_from_summary_copies_the_list():
    applied = ["date"]
    record = ReceiptSummaryRecord.from_summary(
        ReceiptSummary(image_id=IMAGE_ID, receipt_id=1), applied
    )
    applied.append("merchant_name")

    assert record.overrides_applied == ["date"]


def test_date_source_reports_owner_when_the_date_was_overridden():
    owner = ReceiptSummaryRecord(
        summary=ReceiptSummary(
            image_id=IMAGE_ID, receipt_id=1, date=datetime(2026, 9, 1)
        ),
        timestamp_computed="2026-09-10T00:00:00+00:00",
        overrides_applied=["date"],
    )

    assert owner.date_source == "owner"
    assert owner.effective_date == datetime(2026, 9, 1)
    assert owner.to_dict()["date_source"] == "owner"
    assert ReceiptSummaryRecord.from_item(owner.to_item()).date_source == (
        "owner"
    )


def test_date_source_keeps_label_and_bank_without_a_date_override():
    label = ReceiptSummaryRecord(
        summary=ReceiptSummary(
            image_id=IMAGE_ID,
            receipt_id=1,
            merchant_name="Costco",
            date=datetime(2026, 9, 1),
        ),
        timestamp_computed="2026-09-10T00:00:00+00:00",
        overrides_applied=["merchant_name"],
    )
    bank = ReceiptSummaryRecord(
        summary=ReceiptSummary(
            image_id=IMAGE_ID,
            receipt_id=1,
            bank_date=datetime(2026, 9, 2),
            bank_match_confidence=0.95,
        ),
        timestamp_computed="2026-09-10T00:00:00+00:00",
    )
    none = summary_record()

    assert label.date_source == "label"
    assert label.to_dict()["date_source"] == "label"
    assert bank.date_source == "bank"
    assert none.date_source is None


# ---------------------------------------------------------------------------
# Line-item facts: the review flag and owner-stated items
# ---------------------------------------------------------------------------

CVS_ITEMS = [
    {"name": "BLOOM PEACH MANGO 12Z", "price": 2.5, "line_ids": [9, 10]},
    {"name": "BLOOM STRW WTRMLN 12Z", "price": "2.50", "line_ids": [14]},
    {
        "name": "4X6 PRINTS",
        "price": 0.88,
        "line_ids": [24],
        "quantity": 2,
        "unit_price": 0.44,
    },
    {"name": "4X6 SUMMARY PRINT", "price": 0, "line_ids": [27]},
]
RECEIPT_PHOTO = "read off the receipt photo; items sum to subtotal 5.88"


def test_row_without_line_item_facts_keeps_the_original_item_shape():
    item = override().to_item()

    for name in LINE_ITEM_FACT_FIELDS:
        assert name not in item
        assert fact_reference_field(name) not in item
    restored = item_to_receipt_fact_override(item)
    assert restored.line_items is None
    assert restored.line_items_review is None
    assert restored.line_item_facts == {}
    assert not restored.line_items_need_review


def test_line_item_facts_never_reach_the_summary():
    stated = override(
        line_items=CVS_ITEMS,
        line_items_reference=RECEIPT_PHOTO,
        line_items_review="needs_review",
        line_items_review_reference="promo lines read as products",
    )

    assert stated.facts == {"date": "2026-09-01"}
    assert list(stated.line_item_facts) == list(LINE_ITEM_FACT_FIELDS)
    assert stated.line_item_references == {
        "line_items": RECEIPT_PHOTO,
        "line_items_review": "promo lines read as products",
    }
    assert set(LINE_ITEM_FACT_FIELDS).isdisjoint(OVERRIDABLE_FACT_FIELDS)


def test_stated_line_items_are_normalised_and_round_trip():
    stated = override(line_items=CVS_ITEMS, line_items_reference=RECEIPT_PHOTO)

    assert [it["price"] for it in stated.line_items] == [
        "2.50",
        "2.50",
        "0.88",
        "0.00",
    ]
    assert stated.line_items[2] == {
        "name": "4X6 PRINTS",
        "price": "0.88",
        "quantity": 2.0,
        "unit_price": 0.44,
        "is_discount": False,
        "line_ids": [24],
    }
    restored = item_to_receipt_fact_override(stated.to_item())
    assert restored == stated
    assert restored.line_items == stated.line_items


def test_review_flag_round_trips_and_needs_a_reason():
    flagged = override(
        line_items_review="needs_review",
        line_items_review_reference="promo lines read as products",
    )

    assert flagged.line_items_need_review
    assert item_to_receipt_fact_override(flagged.to_item()) == flagged
    with pytest.raises(EntityValidationError):
        override(line_items_review="needs_review")
    with pytest.raises(EntityValidationError):
        override(
            line_items_review="bad", line_items_review_reference="because"
        )


def test_with_fact_states_and_retracts_line_item_facts():
    flagged = override().with_fact(
        "line_items_review", "needs_review", "sum is 0.88 short", revision=2
    )
    assert flagged.line_items_need_review
    assert flagged.date == "2026-09-01"

    stated = flagged.with_fact(
        "line_items", CVS_ITEMS, RECEIPT_PHOTO, revision=3
    )
    cleared = stated.with_fact("line_items_review", None, None, revision=4)
    assert not cleared.line_items_need_review
    assert cleared.line_items_review_reference is None
    assert len(cleared.line_items) == 4

    released = cleared.with_fact("line_items", None, None, revision=5)
    assert released.line_items is None
    assert released.line_items_reference is None


@pytest.mark.parametrize(
    "items",
    [
        [],
        "BLOOM 2.50",
        [{"name": "", "price": 1, "line_ids": [1]}],
        [{"name": "A", "price": "abc", "line_ids": [1]}],
        [{"name": "A", "price": True, "line_ids": [1]}],
        [{"name": "A", "price": float("nan"), "line_ids": [1]}],
        [{"name": "A", "price": 1}],
        [{"name": "A", "price": 1, "line_ids": []}],
        [{"name": "A", "price": 1, "line_ids": [-1]}],
        [{"name": "A", "price": 1, "line_ids": [1], "quantity": -2}],
        [{"name": "A", "price": 1, "line_ids": [1], "is_discount": "no"}],
        [{"name": "A", "price": 1, "line_ids": [1], "sku": "123"}],
        # Would overflow the row's GSI1 sort key on regeneration.
        [{"name": "A" * 201, "price": 1, "line_ids": [1]}],
    ],
)
def test_invalid_stated_line_items_are_refused(items):
    with pytest.raises(EntityValidationError):
        override(line_items=items, line_items_reference=RECEIPT_PHOTO)


def test_stated_line_items_need_a_reference():
    with pytest.raises(EntityValidationError):
        override(line_items=CVS_ITEMS)


def test_owner_stated_line_items_builds_marked_rows():
    assert owner_stated_line_items(None) is None
    assert owner_stated_line_items(override()) is None

    stated = override(line_items=CVS_ITEMS, line_items_reference=RECEIPT_PHOTO)
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rows = owner_stated_line_items(
        stated,
        merchant_name="CVS Pharmacy",
        reconciliation_status="match",
        baseline_figures_agreeing=1,
        extracted_at=when,
    )

    assert [row.item_index for row in rows] == [0, 1, 2, 3]
    assert [row.price for row in rows] == ["2.50", "2.50", "0.88", "0.00"]
    assert {row.extractor_version for row in rows} == {
        OWNER_STATED_EXTRACTOR_VERSION
    }
    assert {row.source_model_source for row in rows} == {"owner"}
    assert {row.merchant_name for row in rows} == {"CVS Pharmacy"}
    assert {row.reconciliation_status for row in rows} == {"match"}
    assert rows[2].quantity == 2.0 and rows[2].unit_price == 0.44
    assert rows[0].line_ids == [9, 10]
    # Every row survives the table round trip the writers put it through.
    for row in rows:
        assert row.to_item()["extractor_version"] == {
            "S": OWNER_STATED_EXTRACTOR_VERSION
        }


# --- owner-stated amounts (grand_total / subtotal / tax / tip) ------------

OCR_SPLIT = 'printed TAX 0.92; OCR split it into "0." and "92"'


def test_row_without_amount_facts_keeps_the_original_item_shape():
    item = override().to_item()

    for name in AMOUNT_FACT_FIELDS:
        assert name not in item
        assert fact_reference_field(name) not in item
        assert getattr(item_to_receipt_fact_override(item), name) is None


@pytest.mark.parametrize(
    ("stated", "stored"),
    [
        ("0.92", "0.92"),
        (0.92, "0.92"),
        (22, "22.00"),
        (" $1,234.5 ", "1234.50"),
        ("-16.25", "-16.25"),
        (-0.0, "0.00"),
    ],
)
def test_stated_amounts_are_normalised_and_round_trip(stated, stored):
    row = override(tax=stated, tax_reference=OCR_SPLIT)

    assert row.tax == stored
    item = row.to_item()
    assert item["tax"] == {"S": stored}
    assert item["tax_reference"] == {"S": OCR_SPLIT}
    assert item_to_receipt_fact_override(item) == row
    assert row.facts == {"date": "2026-09-01", "tax": stored}
    assert row.references["tax"] == OCR_SPLIT


@pytest.mark.parametrize(
    "changes",
    [
        {"tax": "0.92"},  # no reference
        {"tax": None, "tax_reference": "x"},
        {"tax": "0.925", "tax_reference": "x"},
        {"tax": 0.925, "tax_reference": "x"},
        {"tax": "ninety-two cents", "tax_reference": "x"},
        {"tax": "", "tax_reference": "x"},
        {"tax": True, "tax_reference": "x"},
        {"tax": float("nan"), "tax_reference": "x"},
        {"tax": float("inf"), "tax_reference": "x"},
        {"tax": [0.92], "tax_reference": "x"},
        {"grand_total": "1000000", "grand_total_reference": "x"},
        {"tip": "-3.00", "tip_reference": "x"},
    ],
)
def test_invalid_amounts_are_rejected(changes):
    with pytest.raises(ValueError):
        override(**changes)


def test_apply_fact_override_states_amounts_on_the_totals():
    base = summary(totals=MonetaryTotals(grand_total=22.01, subtotal=21.09))

    result, applied = apply_fact_override(
        base,
        override(
            date=None,
            date_reference=None,
            tax="0.92",
            tax_reference=OCR_SPLIT,
            tip=3,
            tip_reference="handwritten on the merchant copy",
        ),
    )

    assert applied == ["tax", "tip"]
    assert result.tax == 0.92
    assert result.tip == 3.0
    assert result.grand_total == 22.01  # unstated amounts untouched
    assert result.subtotal == 21.09
    assert base.tax is None  # input (and its totals) not mutated
    assert base.totals is not result.totals


def test_amounts_apply_after_date_and_merchant_in_a_fixed_order():
    stated = override(
        tip="4.00",
        tip_reference="x",
        grand_total="30.69",
        grand_total_reference="x",
        merchant_name="MOOYAH",
        merchant_name_reference="x",
    )

    _, applied = apply_fact_override(summary(), stated)

    assert applied == ["date", "merchant_name", "grand_total", "tip"]
    assert list(OVERRIDABLE_FACT_FIELDS) == [
        "date",
        "merchant_name",
        *AMOUNT_FACT_FIELDS,
    ]


def test_with_fact_states_and_retracts_an_amount():
    stated = override().with_fact("tax", "0.92", OCR_SPLIT, revision=2)

    assert (stated.tax, stated.tax_reference) == ("0.92", OCR_SPLIT)
    assert stated.date == "2026-09-01"  # the other fact is untouched

    retracted = stated.with_fact("tax", None, "ignored", revision=3)

    assert (retracted.tax, retracted.tax_reference) == (None, None)
    assert "tax" not in retracted.to_item()


def test_summary_record_accepts_amounts_in_overrides_applied():
    record = summary_record(overrides_applied=["date", "tax"])

    assert ReceiptSummaryRecord.from_item(record.to_item()) == record


def test_summary_with_fact_values_sets_nested_totals_and_plain_fields():
    base = summary()

    result = summary_with_fact_values(
        base, {"tax": 0.92, "merchant_name": "Ralphs"}
    )

    assert (result.tax, result.merchant_name) == (0.92, "Ralphs")
    assert result.grand_total == 47.18
    assert summary_with_fact_values(base, {}) is base
    with pytest.raises(ValueError):
        summary_with_fact_values(base, {"item_count": 3})
