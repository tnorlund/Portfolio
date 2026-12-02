"""The owner's word on line items moves the dev-to-prod fingerprint.

Line-item ROWS are deliberately not fingerprinted (the destination
re-derives extractor rows, and writes stated ones from the override).
The override's line-item facts are: the mirror copies the override row,
so a correction confined to stated items or a review flag must register
as a change, and must not register as one again once copied.
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from receipt_dynamo import DynamoClient
from receipt_dynamo.entities.receipt_fact_override import (
    ReceiptFactOverride,
)
from receipt_dynamo.entities.receipt_line_item import ReceiptLineItem

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

IMAGE_ID = "896da801-a865-44ea-99c4-88ee59f1bac5"
STATED = [
    {"name": "BLOOM PEACH MANGO 12Z", "price": "2.50", "line_ids": [9]},
    {"name": "4X6 PRINTS", "price": "0.88", "line_ids": [24], "quantity": 2},
]


def _table(name: str) -> DynamoClient:
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    throughput = {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5}
    indexes = [("GSI1", "GSI1PK", "GSI1SK"), ("GSI2", "GSI2PK", "GSI2SK")]
    indexes.append(("GSI3", "GSI3PK", "GSI3SK"))
    dynamodb.create_table(
        TableName=name,
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": attr, "AttributeType": "S"}
            for attr in ["PK", "SK", "TYPE"]
            + [key for _, pk, sk in indexes for key in (pk, sk)]
        ],
        ProvisionedThroughput=throughput,
        GlobalSecondaryIndexes=[
            {
                "IndexName": index,
                "KeySchema": [
                    {"AttributeName": pk, "KeyType": "HASH"},
                    {"AttributeName": sk, "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
                "ProvisionedThroughput": throughput,
            }
            for index, pk, sk in indexes
        ]
        + [
            {
                "IndexName": "GSITYPE",
                "KeySchema": [{"AttributeName": "TYPE", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
                "ProvisionedThroughput": throughput,
            }
        ],
    )
    return DynamoClient(name)


def _override(items=STATED, **changes):
    fields = dict(
        image_id=IMAGE_ID,
        receipt_id=1,
        line_items=items,
        line_items_reference="read off the receipt photo",
    )
    if items is None:
        fields.pop("line_items_reference")
    fields.update(changes)
    return ReceiptFactOverride(**fields)


def _extractor_row(name="EACH 2 OR MORE @ ,49"):
    return ReceiptLineItem(
        image_id=IMAGE_ID,
        receipt_id=1,
        item_index=0,
        name=name,
        price="2.50",
        line_ids=[13],
        extractor_version="line-items-blocks-v2",
        extracted_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )


@pytest.fixture(autouse=True)
def mock_aws_services(monkeypatch):
    """Replace the root conftest's boto3 MagicMock with moto (no creds)."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    with mock_aws():
        yield


@pytest.fixture
def tables():
    # The destination is named like the protected table: the mirror
    # accessor is the one override write it accepts.
    return _table("SourceTable"), _table("Destination-d7ff76a")


def _fingerprint(client):
    import reconcile_dev_to_prod

    entry = reconcile_dev_to_prod._fingerprint_env(client).get(IMAGE_ID, {})
    return entry.get("fp")


def test_line_item_rows_do_not_move_the_fingerprint(tables):
    source, destination = tables
    source.add_receipt_line_items([_extractor_row()])
    destination.add_receipt_line_items([_extractor_row("SOMETHING ELSE")])

    assert _fingerprint(source) == _fingerprint(destination)


def test_stating_items_moves_it_and_mirroring_settles_it(tables):
    source, destination = tables
    assert _fingerprint(source) == _fingerprint(destination)

    stated = source.add_receipt_fact_override(_override())
    assert _fingerprint(source) != _fingerprint(destination)

    destination.mirror_receipt_fact_override(stated)
    assert _fingerprint(source) == _fingerprint(destination)
    assert destination.receipt_line_items_owner_locked(IMAGE_ID, 1)


def test_restating_flagging_and_retracting_each_move_it(tables):
    source, destination = tables
    stated = source.add_receipt_fact_override(_override())
    destination.mirror_receipt_fact_override(stated)

    # Only the OCR lines an item is tied to change.
    moved = [dict(STATED[0], line_ids=[10, 11]), STATED[1]]
    restated = stated.with_fact(
        "line_items", moved, "line ids corrected", revision=2
    )
    source.update_receipt_fact_override(restated, expected_revision=1)
    assert _fingerprint(source) != _fingerprint(destination)
    destination.mirror_receipt_fact_override(restated)
    assert _fingerprint(source) == _fingerprint(destination)

    # Only the reason the owner gives for the same items changes.
    sourced = restated.with_fact(
        "line_items", moved, "confirmed against the bank line", revision=3
    )
    source.update_receipt_fact_override(sourced, expected_revision=2)
    assert _fingerprint(source) != _fingerprint(destination)
    destination.mirror_receipt_fact_override(sourced)
    assert _fingerprint(source) == _fingerprint(destination)
    restated = sourced

    flagged = restated.with_fact(
        "line_items_review", "needs_review", "price looks off", revision=4
    )
    source.update_receipt_fact_override(flagged, expected_revision=3)
    assert _fingerprint(source) != _fingerprint(destination)
    destination.mirror_receipt_fact_override(flagged)

    retracted = flagged.with_fact("line_items", None, None, revision=5)
    source.update_receipt_fact_override(retracted, expected_revision=4)
    assert _fingerprint(source) != _fingerprint(destination)
    destination.mirror_receipt_fact_override(retracted)
    assert _fingerprint(source) == _fingerprint(destination)
    assert not destination.receipt_line_items_owner_locked(IMAGE_ID, 1)


def test_every_mirrored_fact_and_reference_moves_it(tables):
    """The destination holds a copy of the whole row, so a change to a
    date, a merchant or only the reason for either must reach it."""
    source, destination = tables
    stated = source.add_receipt_fact_override(
        ReceiptFactOverride(
            image_id=IMAGE_ID,
            receipt_id=1,
            date="2026-09-11",
            date_reference="Chase statement",
        )
    )
    # Stated before the mirror copied overrides: differs once, then not.
    assert _fingerprint(source) != _fingerprint(destination)
    destination.mirror_receipt_fact_override(stated)
    assert _fingerprint(source) == _fingerprint(destination)

    resourced = stated.with_fact(
        "date", "2026-09-11", "printed on the bank export", revision=2
    )
    source.update_receipt_fact_override(resourced, expected_revision=1)
    assert _fingerprint(source) != _fingerprint(destination)
    destination.mirror_receipt_fact_override(resourced)

    named = resourced.with_fact(
        "merchant_name", "CVS Pharmacy", "store number on receipt", revision=3
    )
    source.update_receipt_fact_override(named, expected_revision=2)
    assert _fingerprint(source) != _fingerprint(destination)
    destination.mirror_receipt_fact_override(named)
    assert _fingerprint(source) == _fingerprint(destination)


def test_only_the_mirror_may_write_an_override_to_a_protected_table(tables):
    _source, destination = tables
    from receipt_dynamo.data.shared_exceptions import EntityValidationError

    with pytest.raises(EntityValidationError):
        destination.add_receipt_fact_override(_override())
    with pytest.raises(EntityValidationError):
        destination.restore_receipt_fact_override(_override())
    assert destination.get_receipt_fact_override(IMAGE_ID, 1) is None

    destination.mirror_receipt_fact_override(_override(revision=4))
    stored = destination.get_receipt_fact_override(IMAGE_ID, 1)
    assert stored.revision == 4 and len(stored.line_items) == 2
    with pytest.raises(EntityValidationError):
        destination.update_receipt_fact_override(
            stored.with_fact("line_items", None, None, revision=5),
            expected_revision=4,
        )


def test_a_mirrored_override_never_guards_a_later_replace(tables):
    """Every type the copier writes must be restorable, or the first
    promoted override would block every later REPLACE of its image and
    leave the destination stale on the next correction or retraction."""
    import reconcile_dev_to_prod

    _source, destination = tables
    destination.mirror_receipt_fact_override(_override())

    assert "RECEIPT_FACT_OVERRIDE" in reconcile_dev_to_prod.RESTORABLE_TYPES
    safe, guarded = reconcile_dev_to_prod.guard_replaces(
        destination.table_name, [IMAGE_ID], max_workers=1
    )
    assert safe == [IMAGE_ID] and guarded == []
