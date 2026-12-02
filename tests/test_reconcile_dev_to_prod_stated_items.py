"""Owner-stated line items move the dev-to-prod fingerprint.

Extractor rows are deliberately not fingerprinted (the destination
re-derives them). Owner-stated rows are the exception: the destination
keeps them, so a correction confined to them must register as a change
and must not register as one again after it has been copied.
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
    owner_stated_line_items,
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


def _stated_rows(items):
    return owner_stated_line_items(
        ReceiptFactOverride(
            image_id=IMAGE_ID,
            receipt_id=1,
            line_items=items,
            line_items_reference="read off the receipt photo",
        ),
        merchant_name="CVS Pharmacy",
        reconciliation_status="match",
    )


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
    return _table("SourceTable"), _table("DestinationTable")


def _fingerprint(client):
    import reconcile_dev_to_prod

    # An image whose only rows are extractor line items is not listed.
    entry = reconcile_dev_to_prod._fingerprint_env(client).get(IMAGE_ID, {})
    return entry.get("fp")


def test_extractor_rows_do_not_move_the_fingerprint(tables):
    source, destination = tables
    source.add_receipt_line_items([_extractor_row()])
    destination.add_receipt_line_items([_extractor_row("SOMETHING ELSE")])

    assert _fingerprint(source) == _fingerprint(destination)


def test_stating_items_moves_it_and_copying_them_settles_it(tables):
    source, destination = tables
    source.add_receipt_line_items([_extractor_row()])
    destination.add_receipt_line_items([_extractor_row()])
    before = _fingerprint(source)

    source.delete_receipt_line_items_for_receipt(IMAGE_ID, 1)
    source.add_receipt_line_items(_stated_rows(STATED))
    assert _fingerprint(source) != before
    assert _fingerprint(source) != _fingerprint(destination)

    # The mirror copies the rows; the destination keeps them as stated.
    destination.delete_receipt_line_items_for_receipt(IMAGE_ID, 1)
    destination.add_receipt_line_items(_stated_rows(STATED))
    assert _fingerprint(source) == _fingerprint(destination)


def test_restating_items_moves_it_again(tables):
    source, destination = tables
    source.add_receipt_line_items(_stated_rows(STATED))
    destination.add_receipt_line_items(_stated_rows(STATED))
    assert _fingerprint(source) == _fingerprint(destination)

    source.delete_receipt_line_items_for_receipt(IMAGE_ID, 1)
    source.add_receipt_line_items(
        _stated_rows([{"name": "ONLY ITEM", "price": "5.88", "line_ids": [9]}])
    )
    assert _fingerprint(source) != _fingerprint(destination)


def test_restating_only_the_line_ids_moves_it(tables):
    source, destination = tables
    source.add_receipt_line_items(_stated_rows(STATED))
    destination.add_receipt_line_items(_stated_rows(STATED))

    moved = [dict(STATED[0], line_ids=[10, 11]), STATED[1]]
    source.delete_receipt_line_items_for_receipt(IMAGE_ID, 1)
    source.add_receipt_line_items(_stated_rows(moved))

    assert _fingerprint(source) != _fingerprint(destination)
