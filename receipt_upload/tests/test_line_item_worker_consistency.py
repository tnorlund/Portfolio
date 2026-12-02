"""The stream stage as a CONSISTENCY CHECKER over worker-written rows.

Phase 2 of moving line-item production onto the Mac worker: the worker
decodes sections + items on device and the ingest handler persists them, so
by the time a summary change fires this Lambda the rows may already exist.
It must then COMPARE rather than blindly overwrite.

Pinned here:
  1. no worker rows -> byte-identical to the pre-worker behavior
  2. a strictly better worker result is preserved, not clobbered
  3. a worse (or unrankable) worker result loses to the recompute
  4. a TIE (equal status, equal |delta|) goes to the recompute, on purpose
  5. divergence is logged under a single queryable marker either way, and
     the skip -- no worker rows to compare -- is logged too, so coverage
     and the agreement rate are computable from logs alone
"""

import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from infra.receipt_line_item_updater import line_item_processor
from receipt_dynamo.entities.ocr_job import OCRJob
from receipt_dynamo.entities.receipt_line_item import ReceiptLineItem
from receipt_dynamo_stream.message_builder import build_messages_from_records

from receipt_upload.line_items.provenance import (
    SWIFT_WORKER_EXTRACTOR_VERSION,
)

IMAGE_ID = "11111111-2222-4333-8444-555555555555"
RECEIPT_ID = 1
CLOUD_EXTRACTOR_VERSION = line_item_processor.EXTRACTOR_VERSION


# ---------------------------------------------------------------------------
# Fixture receipt: three priced product rows summing to 9.00, which is also
# the printed subtotal -- so the cloud recompute reconciles to "match".
# ---------------------------------------------------------------------------

_PRODUCTS = [("APPLES", 3.00), ("BREAD", 4.00), ("MILK", 2.00)]


def _word(line_id, word_id, text, x, y):
    return {
        "line_id": line_id,
        "word_id": word_id,
        "text": text,
        "x": x,
        "y_mid": y,
        "h": 0.01,
    }


def _product_words():
    words = []
    for index, (name, price) in enumerate(_PRODUCTS, start=1):
        y = 0.10 + index * 0.05
        words.append(_word(index, 1, name, 0.10, y))
        words.append(_word(index, 2, f"{price:.2f}", 0.80, y))
    return words


def _items_section():
    return SimpleNamespace(
        section_type="ITEMS",
        line_ids=[1, 2, 3],
        row_ids=[1, 2, 3],
        validation_status="PENDING",
        model_source="swift-worker-v1",
    )


def _worker_row(item_index, name, price, extractor_version=None):
    return ReceiptLineItem(
        image_id=IMAGE_ID,
        receipt_id=RECEIPT_ID,
        item_index=item_index,
        name=name,
        price=f"{price:.2f}",
        line_ids=[item_index + 1],
        extractor_version=(
            extractor_version or SWIFT_WORKER_EXTRACTOR_VERSION
        ),
        extracted_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        reconciliation_status="no-baseline",
        source_model_source="swift-worker-v1",
        source_section_status="PENDING",
    )


class _FakeDynamo:
    """Enough DynamoClient surface for one receipt's recompute."""

    def __init__(self, stored_line_items=None, subtotal=9.00):
        self.stored = list(stored_line_items or [])
        self.subtotal = subtotal
        self.written = []
        self.deleted = 0

    def list_receipt_word_labels_for_receipt(self, *args, **kwargs):
        return [], None

    def receipt_exists_consistent(self, _image_id, _receipt_id):
        return True

    def update_receipt_summary_item_count(self, _image_id, _receipt_id, count):
        self.final_item_count = count

    def list_receipt_words_from_receipt(self, _image_id, _receipt_id):
        return [
            SimpleNamespace(
                line_id=word["line_id"],
                word_id=word["word_id"],
                text=word["text"],
                bounding_box={
                    "x": word["x"],
                    "y": word["y_mid"] - word["h"] / 2,
                    "height": word["h"],
                },
            )
            for word in _product_words()
        ]

    def get_receipt_sections_from_receipt(self, _image_id, _receipt_id):
        return [_items_section()]

    def get_receipt_fact_override(self, _image_id, _receipt_id):
        return None

    def get_receipt_summary(self, _image_id, _receipt_id):
        return SimpleNamespace(
            summary=SimpleNamespace(
                subtotal=self.subtotal,
                tax=0.72,
                grand_total=round(self.subtotal + 0.72, 2),
                merchant_name="Test Mart",
            )
        )

    def get_receipt_rows_from_receipt(self, _image_id, _receipt_id):
        return []

    def update_receipt_section(self, _section):
        raise AssertionError("no boundary extension expected")

    def get_receipt_line_items_from_receipt(self, _image_id, _receipt_id):
        return list(self.stored)

    def delete_receipt_line_items_for_receipt(self, _image_id, _receipt_id):
        self.deleted = len(self.stored)
        return self.deleted

    def add_receipt_line_items(self, line_items):
        self.written.extend(line_items)

    def set_receipt_line_item_merchant_if_missing(self, _row, _merchant):
        return True


@pytest.fixture
def run(monkeypatch):
    def _run(fake):
        monkeypatch.setattr(line_item_processor, "dynamo_client", fake)
        monkeypatch.delenv("TRIGGER_REOCR_FUNCTION_NAME", raising=False)
        return line_item_processor.update_receipt_line_items(
            IMAGE_ID, RECEIPT_ID
        )

    return _run


def _marker_logs(caplog, marker):
    return [
        json.loads(record.getMessage().split(marker + " ", 1)[1])
        for record in caplog.records
        if record.getMessage().startswith(marker)
    ]


def _divergence_logs(caplog):
    return _marker_logs(caplog, line_item_processor.DIVERGENCE_MARKER)


def _skip_logs(caplog):
    return _marker_logs(caplog, line_item_processor.NO_WORKER_ROWS_MARKER)


def test_refine_completion_repairs_count_without_recursive_refine(
    run, monkeypatch, caplog
):
    """A delayed completion refetches current data and is redelivery-safe."""
    now = datetime(2026, 9, 10, tzinfo=timezone.utc)
    job_args = {
        "image_id": IMAGE_ID,
        "job_id": "22222222-3333-4444-8555-666666666666",
        "s3_bucket": "test-bucket",
        "s3_key": "old-result.json",
        "created_at": now,
        "receipt_id": RECEIPT_ID,
        "job_type": "LINE_ITEM_REFINE",
        # Old event payload is intentionally different from current state.
        "refine_summary": {
            "subtotal": 100.0,
            "tax": 0.0,
            "grand_total": 100.0,
        },
    }
    pending = OCRJob(**job_args, status="PENDING")
    completed = OCRJob(**job_args, status="COMPLETED", updated_at=now)
    messages = build_messages_from_records(
        [
            {
                "eventName": "MODIFY",
                "dynamodb": {
                    "Keys": pending.key,
                    "OldImage": pending.to_item(),
                    "NewImage": completed.to_item(),
                },
            }
        ]
    )
    assert len(messages) == 1
    sqs_records = [
        {
            "messageId": message_id,
            "body": json.dumps({"entity_data": messages[0].entity_data}),
        }
        for message_id in ("first", "duplicate")
    ]
    unique, malformed = line_item_processor.deduplicate_messages(sqs_records)
    assert malformed == []
    assert unique == {(IMAGE_ID, RECEIPT_ID): ["first", "duplicate"]}

    fake = _FakeDynamo([_worker_row(0, "STALE", 100.0)])
    fake.final_item_count = 99
    # The current summary has already had its own completed refinement.
    # A delayed event must neither restore its old figures nor enqueue again.
    fake.list_ocr_jobs_for_image = lambda _image_id: (
        [
            SimpleNamespace(
                job_type="LINE_ITEM_REFINE",
                receipt_id=RECEIPT_ID,
                status="COMPLETED",
                refine_summary={
                    "subtotal": 9.0,
                    "tax": 0.72,
                    "grand_total": 9.72,
                },
            )
        ],
        None,
    )
    monkeypatch.setenv("ENABLE_LINE_ITEM_REFINE", "true")
    monkeypatch.setenv("OCR_JOB_QUEUE_NAME", "unused-test-queue")
    monkeypatch.delenv("OCR_JOB_QUEUE_URL", raising=False)

    repeated = replace(completed, updated_at=now + timedelta(seconds=60))
    # The Swift worker runs again on upstream queue redelivery, rewrites
    # rows, and updates an already-completed job. That event needs repair too.
    repeated_messages = build_messages_from_records(
        [
            {
                "eventName": "MODIFY",
                "dynamodb": {
                    "Keys": completed.key,
                    "OldImage": completed.to_item(),
                    "NewImage": repeated.to_item(),
                },
            }
        ]
    )
    assert len(repeated_messages) == 1
    assert repeated_messages[0].entity_data == messages[0].entity_data
    for _ in (messages[0], repeated_messages[0]):
        result = run(fake)
        assert result["reconciliation"] == "match"
        assert result["items"] == fake.final_item_count == 3
        assert result["refine_triggered"] is False
        assert [item.name for item in fake.written[-3:]] == [
            name for name, _ in _PRODUCTS
        ]
    assert not [record for record in caplog.records if record.levelno >= 40]


# ---------------------------------------------------------------------------
# 1. Back-compat: nothing worker-written -> nothing changes
# ---------------------------------------------------------------------------


def test_no_worker_rows_keeps_the_pre_worker_behavior(run, caplog):
    caplog.set_level(logging.INFO)
    fake = _FakeDynamo()

    result = run(fake)

    assert result["reconciliation"] == "match"
    assert result["worker_divergence"] is None
    assert [item.name for item in fake.written] == [
        name for name, _ in _PRODUCTS
    ]
    assert all(
        item.extractor_version == CLOUD_EXTRACTOR_VERSION
        for item in fake.written
    )
    assert _divergence_logs(caplog) == []


def test_prior_cloud_rows_are_not_mistaken_for_worker_rows(run, caplog):
    """A previous recompute's own rows must not trip the checker."""
    caplog.set_level(logging.INFO)
    stale = [
        _worker_row(
            index,
            name,
            price,
            extractor_version=CLOUD_EXTRACTOR_VERSION,
        )
        for index, (name, price) in enumerate(_PRODUCTS)
    ]
    fake = _FakeDynamo(stored_line_items=stale)

    result = run(fake)

    assert result["worker_divergence"] is None
    assert _divergence_logs(caplog) == []


# ---------------------------------------------------------------------------
# 2. A strictly better worker result survives the recompute
# ---------------------------------------------------------------------------


def test_strictly_better_worker_rows_are_not_clobbered(run, caplog):
    """Worker reconciles to match; the recompute misses an item entirely.

    A printed subtotal of 12.00 makes the cloud's three-item decode a
    mismatch (delta -3.00) while the worker's four-item decode lands on the
    baseline exactly -- smaller |delta| AND a better status, the two things
    ``items_boundary_extension_guard`` demands.
    """
    caplog.set_level(logging.INFO)
    worker = [
        _worker_row(index, name, price)
        for index, (name, price) in enumerate(_PRODUCTS + [("EGGS", 3.00)])
    ]
    fake = _FakeDynamo(stored_line_items=worker, subtotal=12.00)

    result = run(fake)

    assert result["reconciliation"] == "match"
    assert [item.name for item in fake.written] == [
        "APPLES",
        "BREAD",
        "MILK",
        "EGGS",
    ]
    # Preserved rows keep the worker's provenance...
    assert all(
        item.extractor_version == SWIFT_WORKER_EXTRACTOR_VERSION
        for item in fake.written
    )
    # ...and gain the context only the cloud has.
    assert all(item.merchant_name == "Test Mart" for item in fake.written)
    assert all(item.reconciliation_status == "match" for item in fake.written)
    assert all(item.baseline_figures_agreeing for item in fake.written)

    record = result["worker_divergence"]
    assert record["decision"] == "keep-worker"
    assert record["divergent"] == 1
    assert record["worker_status"] == "match"
    assert record["cloud_status"] == "mismatch"
    assert record["worker_count"] == 4
    assert record["cloud_count"] == 3
    assert record["worker_extractor_version"] == (
        SWIFT_WORKER_EXTRACTOR_VERSION
    )
    assert _divergence_logs(caplog) == [record]


# ---------------------------------------------------------------------------
# 3. A worse (or unrankable) worker result loses
# ---------------------------------------------------------------------------


def test_worse_worker_rows_lose_to_the_recompute(run, caplog):
    caplog.set_level(logging.INFO)
    worker = [_worker_row(0, "APPLES", 3.00)]
    fake = _FakeDynamo(stored_line_items=worker)

    result = run(fake)

    assert result["reconciliation"] == "match"
    assert [item.name for item in fake.written] == [
        name for name, _ in _PRODUCTS
    ]
    assert all(
        item.extractor_version == CLOUD_EXTRACTOR_VERSION
        for item in fake.written
    )
    record = result["worker_divergence"]
    assert record["decision"] == "keep-recompute"
    assert record["divergent"] == 1
    assert record["cloud_status"] == "match"
    # The guard refuses to displace an already-matching recompute, and says
    # so -- reusing the ITEMS-boundary wording verbatim.
    assert "already reconciles" in record["guard_reason"]


def test_agreeing_worker_rows_are_logged_but_not_flagged(run, caplog):
    """Identical decodes still emit the marker, with divergent = 0.

    The recompute wins by default (it carries the graded reconciliation),
    but the line must exist so a CloudWatch query can measure the agreement
    rate, not just the failures.
    """
    caplog.set_level(logging.INFO)
    worker = [
        _worker_row(index, name, price)
        for index, (name, price) in enumerate(_PRODUCTS)
    ]
    fake = _FakeDynamo(stored_line_items=worker)

    result = run(fake)

    record = result["worker_divergence"]
    assert record["divergent"] == 0
    assert record["decision"] == "keep-recompute"
    assert record["name_mismatches"] == 0
    assert record["price_mismatches"] == 0
    logged = _divergence_logs(caplog)
    assert logged == [record]


def test_divergence_marker_is_greppable_json(run, caplog):
    """One marker, one JSON body -> a CloudWatch Insights filter."""
    caplog.set_level(logging.INFO)
    worker = [_worker_row(0, "APPLES", 3.00)]
    fake = _FakeDynamo(stored_line_items=worker)

    run(fake)

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(
            line_item_processor.DIVERGENCE_MARKER
        )
    ]
    assert len(messages) == 1
    prefix, body = messages[0].split(" ", 1)
    assert prefix == "LINE_ITEM_DIVERGENCE"
    payload = json.loads(body)
    assert set(payload) >= {
        "image_id",
        "receipt_id",
        "divergent",
        "decision",
        "worker_count",
        "cloud_count",
        "worker_status",
        "cloud_status",
        "worker_delta",
        "cloud_delta",
        "name_mismatches",
        "price_mismatches",
        "worker_extractor_version",
    }


# ---------------------------------------------------------------------------
# 4. Ties go to the recompute -- deliberately, not incidentally
# ---------------------------------------------------------------------------


def test_tie_on_status_and_delta_goes_to_the_recompute(run, caplog):
    """Equal status AND equal |delta| is a tie, and the cloud wins it.

    A printed subtotal of 12.00 leaves the cloud's three items (9.00) at
    delta -3.00 / mismatch. The worker decodes only TWO items that also sum
    to 9.00 -- a genuinely different decode with an identical arithmetic
    projection. This is the steady-state case (both sides are ports of the
    same decoder, so agreement is normal), and preferring the worker here
    would hand the rows over on a coincidence of sums while dropping the
    band text the on-device contract has no field for.
    """
    caplog.set_level(logging.INFO)
    worker = [
        _worker_row(index, name, price)
        for index, (name, price) in enumerate(
            [("BUNDLE", 5.00), ("BREAD", 4.00)]
        )
    ]
    fake = _FakeDynamo(stored_line_items=worker, subtotal=12.00)

    result = run(fake)

    record = result["worker_divergence"]
    assert record["worker_status"] == record["cloud_status"] == "mismatch"
    assert record["worker_delta"] == record["cloud_delta"] == -3.00
    assert record["decision"] == "keep-recompute"
    assert "Arithmetic guard failed" in record["guard_reason"]
    # The recompute's rows -- and its raw_text -- are what get stored.
    assert [item.name for item in fake.written] == [
        name for name, _ in _PRODUCTS
    ]
    assert all(
        item.extractor_version == CLOUD_EXTRACTOR_VERSION
        for item in fake.written
    )


def test_strict_improvement_still_beats_the_tie_rule(run):
    """The tie rule must not swallow the strict-improvement escape hatch.

    Same fixture as the tie test, but the worker's extra item closes the
    3.00 gap exactly: strictly smaller |delta| AND a better status, so the
    worker still wins. This is the dev IMG_3404 shape -- a Lambda running
    older decoder code losing to a worker that is arithmetically right.
    """
    worker = [
        _worker_row(index, name, price)
        for index, (name, price) in enumerate(_PRODUCTS + [("EGGS", 3.00)])
    ]
    fake = _FakeDynamo(stored_line_items=worker, subtotal=12.00)

    result = run(fake)

    assert result["worker_divergence"]["decision"] == "keep-worker"
    assert abs(result["worker_divergence"]["worker_delta"]) < abs(
        result["worker_divergence"]["cloud_delta"]
    )
    assert all(
        item.extractor_version == SWIFT_WORKER_EXTRACTOR_VERSION
        for item in fake.written
    )


def test_strict_regression_is_still_rejected(run):
    """A worker that widens |delta| loses even against a non-match cloud."""
    worker = [_worker_row(0, "APPLES", 3.00)]
    fake = _FakeDynamo(stored_line_items=worker, subtotal=12.00)

    result = run(fake)

    record = result["worker_divergence"]
    assert record["decision"] == "keep-recompute"
    assert abs(record["worker_delta"]) > abs(record["cloud_delta"])
    assert all(
        item.extractor_version == CLOUD_EXTRACTOR_VERSION
        for item in fake.written
    )


def test_preserving_the_worker_costs_the_band_text(run):
    """The measured price of ever preferring the worker, made countable.

    ``ReceiptLineItemPayload`` (Swift) has no ``raw_text`` field, so worker
    rows always arrive with an empty one. The divergence record counts them
    so the cost of the keep-worker path is auditable in CloudWatch rather
    than anecdotal.
    """
    worker = [
        _worker_row(index, name, price)
        for index, (name, price) in enumerate(_PRODUCTS + [("EGGS", 3.00)])
    ]
    fake = _FakeDynamo(stored_line_items=worker, subtotal=12.00)

    result = run(fake)

    assert result["worker_divergence"]["decision"] == "keep-worker"
    assert result["worker_divergence"]["worker_rows_missing_raw_text"] == 4
    assert all(item.raw_text == "" for item in fake.written)


# ---------------------------------------------------------------------------
# 5. The skip is countable, so agreement rate is computable from logs alone
# ---------------------------------------------------------------------------


def test_no_worker_rows_emits_the_skip_marker_exactly_once(run, caplog):
    caplog.set_level(logging.INFO)
    fake = _FakeDynamo()

    run(fake)

    skips = _skip_logs(caplog)
    assert len(skips) == 1
    assert skips[0] == {
        "image_id": IMAGE_ID,
        "receipt_id": RECEIPT_ID,
        "stored_count": 0,
        "cloud_count": 3,
        "cloud_status": "match",
        "worker_sourced_section": 0,
    }
    # ...and it is NOT a divergence line: the two markers are disjoint so a
    # CloudWatch query can bucket them independently.
    assert _divergence_logs(caplog) == []


def test_skip_marker_flags_an_already_overwritten_receipt(run, caplog):
    """The case silence used to hide: worker ran, cloud already replaced it.

    Rows stamped with the cloud's extractor_version but inheriting
    ``source_model_source == "swift-worker-v1"`` are a second recompute of a
    receipt the worker DID decode -- not a receipt outside worker coverage.
    Counting the two together would inflate the "never compared" bucket.
    """
    caplog.set_level(logging.INFO)
    overwritten = [
        _worker_row(
            index, name, price, extractor_version=CLOUD_EXTRACTOR_VERSION
        )
        for index, (name, price) in enumerate(_PRODUCTS)
    ]
    fake = _FakeDynamo(stored_line_items=overwritten)

    run(fake)

    skips = _skip_logs(caplog)
    assert len(skips) == 1
    assert skips[0]["worker_sourced_section"] == 1
    assert skips[0]["stored_count"] == 3


def test_skip_marker_is_absent_whenever_a_comparison_happened(run, caplog):
    """Every receipt emits exactly one of the two markers, never both."""
    caplog.set_level(logging.INFO)
    worker = [
        _worker_row(index, name, price)
        for index, (name, price) in enumerate(_PRODUCTS)
    ]
    fake = _FakeDynamo(stored_line_items=worker)

    run(fake)

    assert _skip_logs(caplog) == []
    assert len(_divergence_logs(caplog)) == 1


def test_skip_marker_is_greppable_json(run, caplog):
    caplog.set_level(logging.INFO)

    run(_FakeDynamo())

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(
            line_item_processor.NO_WORKER_ROWS_MARKER
        )
    ]
    assert len(messages) == 1
    prefix, body = messages[0].split(" ", 1)
    assert prefix == "LINE_ITEM_NO_WORKER_ROWS"
    # The documented CloudWatch bucketing greps these literals.
    assert '"worker_sourced_section": 0' in body
    assert set(json.loads(body)) >= {
        "image_id",
        "receipt_id",
        "stored_count",
        "cloud_count",
        "cloud_status",
        "worker_sourced_section",
    }
