"""Owner-stated line items lock a receipt's RECEIPT_LINE_ITEM rows.

The line-item stage deletes and rewrites every row of a receipt each
time its summary or ITEMS section changes, so a hand-corrected receipt
was lost on the next label edit. A ReceiptFactOverride that states
``line_items`` is the durable form of that correction: the stage writes
exactly the stated rows, on every pass, instead of the extractor's.

Runs against moto through the real DynamoClient, so the delete-then-put
and the rows a reader gets back are both observed on the table.
"""

from datetime import datetime, timezone

import boto3
import pytest
from infra.receipt_line_item_updater import line_item_processor
from moto import mock_aws
from receipt_dynamo import DynamoClient
from receipt_dynamo.entities.receipt_fact_override import (
    OWNER_STATED_EXTRACTOR_VERSION,
    ReceiptFactOverride,
    owner_stated_line_items,
)
from receipt_dynamo.entities.receipt_line_item import ReceiptLineItem
from receipt_dynamo.entities.receipt_summary import (
    MonetaryTotals,
    ReceiptSummary,
)
from receipt_dynamo.entities.receipt_summary_record import (
    ReceiptSummaryRecord,
)

IMAGE_ID = "896da801-a865-44ea-99c4-88ee59f1bac5"
RECEIPT_ID = 1
MERCHANT = "CVS Pharmacy"
# The CVS receipt behind this feature: the extractor read the promo
# lines ("2.99 EACH 2 OR MORE @ 2.50") as the products.
STATED = [
    {"name": "BLOOM PEACH MANGO 12Z", "price": "2.50", "line_ids": [9, 10]},
    {"name": "BLOOM STRW WTRMLN 12Z", "price": "2.50", "line_ids": [14, 15]},
    {
        "name": "4X6 PRINTS",
        "price": "0.88",
        "line_ids": [24, 28],
        "quantity": 2,
        "unit_price": 0.44,
    },
    {"name": "4X6 SUMMARY PRINT", "price": "0.00", "line_ids": [27, 29]},
]


def create_table(table_name: str) -> str:
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
    indexes = [
        ("GSI1", "GSI1PK", "GSI1SK"),
        ("GSI2", "GSI2PK", "GSI2SK"),
        ("GSI3", "GSI3PK", "GSI3SK"),
    ]
    throughput = {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5}
    dynamodb.create_table(
        TableName=table_name,
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
            {"AttributeName": "TYPE", "AttributeType": "S"},
        ]
        + [
            {"AttributeName": attr, "AttributeType": "S"}
            for _, pk, sk in indexes
            for attr in (pk, sk)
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
    dynamodb.meta.client.get_waiter("table_exists").wait(TableName=table_name)
    return table_name


@pytest.fixture
def client(monkeypatch):
    with mock_aws():
        dynamo_client = DynamoClient(create_table("MyMockedTable"))
        monkeypatch.setattr(
            line_item_processor, "dynamo_client", dynamo_client
        )
        # The stage refuses to write under a deleted parent receipt; the
        # parent row itself is not what these tests are about.
        monkeypatch.setattr(
            dynamo_client, "receipt_exists_consistent", lambda *_: True
        )
        yield dynamo_client


def summary(subtotal=5.88):
    return ReceiptSummaryRecord(
        summary=ReceiptSummary(
            image_id=IMAGE_ID,
            receipt_id=RECEIPT_ID,
            merchant_name=MERCHANT,
            date=datetime(2026, 11, 28, tzinfo=timezone.utc),
            totals=MonetaryTotals(
                grand_total=round(subtotal + 0.07, 2),
                subtotal=subtotal,
                tax=None,
            ),
            item_count=0,
        ),
        timestamp_computed="2026-12-01T00:00:00+00:00",
    )


def extractor_row(item_index):
    return ReceiptLineItem(
        image_id=IMAGE_ID,
        receipt_id=RECEIPT_ID,
        item_index=item_index,
        name="EACH 2 OR MORE @ ,49",
        price="2.50",
        line_ids=[13 + item_index],
        extractor_version="line-items-blocks-v2",
        extracted_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        raw_text="2.99 EACH 2 OR MORE @ 2.50 ,49 -",
        merchant_name=MERCHANT,
        reconciliation_status="near",
        source_section_status="PENDING",
        source_model_source="swift-worker-v1",
    )


def state(client, items=STATED, **changes):
    fields = dict(
        image_id=IMAGE_ID,
        receipt_id=RECEIPT_ID,
        line_items=items,
        line_items_reference="read off the receipt photo",
    )
    fields.update(changes)
    return client.add_receipt_fact_override(ReceiptFactOverride(**fields))


def stored(client):
    return sorted(
        client.get_receipt_line_items_from_receipt(IMAGE_ID, RECEIPT_ID),
        key=lambda item: item.item_index,
    )


def test_stated_items_replace_the_extractor_rows(client):
    client.upsert_receipt_summary(summary())
    client.add_receipt_line_items([extractor_row(0), extractor_row(1)])
    state(client)

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["reason"] == "owner-stated"
    assert result["items"] == 4 and result["deleted"] == 2
    assert result["reconciliation"] == "match"
    rows = stored(client)
    assert [(row.name, row.price) for row in rows] == [
        ("BLOOM PEACH MANGO 12Z", "2.50"),
        ("BLOOM STRW WTRMLN 12Z", "2.50"),
        ("4X6 PRINTS", "0.88"),
        ("4X6 SUMMARY PRINT", "0.00"),
    ]
    assert {row.extractor_version for row in rows} == {
        OWNER_STATED_EXTRACTOR_VERSION
    }
    assert {row.merchant_name for row in rows} == {MERCHANT}
    assert {row.reconciliation_status for row in rows} == {"match"}
    assert rows[2].quantity == 2.0 and rows[2].unit_price == 0.44
    record = client.get_receipt_summary(IMAGE_ID, RECEIPT_ID)
    assert record.summary.item_count == 4


def test_stated_items_survive_every_later_pass(client):
    """No words or ITEMS section exist: without the lock this pass would
    delete every row as "no-items-zone"."""
    client.upsert_receipt_summary(summary())
    state(client)

    first = line_item_processor.update_receipt_line_items(IMAGE_ID, RECEIPT_ID)
    second = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert first["reason"] == second["reason"] == "owner-stated"
    assert second["deleted"] == 4 and second["items"] == 4
    assert [row.name for row in stored(client)] == [
        item["name"] for item in STATED
    ]


def test_stated_items_that_do_not_add_up_stay_visible_as_such(client):
    """The lock never launders bad arithmetic into a match."""
    client.upsert_receipt_summary(summary(subtotal=25.00))
    state(client)

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["reconciliation"] == "mismatch"
    assert {row.reconciliation_status for row in stored(client)} == {
        "mismatch"
    }


def test_stated_items_without_a_summary_are_no_baseline(client):
    state(client)

    result = line_item_processor._write_owner_stated_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["items"] == 4
    assert result["reconciliation"] == "no-baseline"
    assert {row.merchant_name for row in stored(client)} == {None}


def test_review_flag_alone_does_not_lock_the_rows(client):
    """A flag says the rows are wrong; it states nothing to write."""
    client.upsert_receipt_summary(summary())
    client.add_receipt_fact_override(
        ReceiptFactOverride(
            image_id=IMAGE_ID,
            receipt_id=RECEIPT_ID,
            line_items_review="needs_review",
            line_items_review_reference="promo lines read as products",
        )
    )

    assert (
        line_item_processor._write_owner_stated_line_items(
            IMAGE_ID, RECEIPT_ID
        )
        is None
    )


def test_retracting_the_statement_hands_the_receipt_back(client):
    client.upsert_receipt_summary(summary())
    override = state(client)
    line_item_processor.update_receipt_line_items(IMAGE_ID, RECEIPT_ID)
    assert len(stored(client)) == 4

    client.update_receipt_fact_override(
        override.with_fact("line_items", None, None, revision=2),
        expected_revision=1,
    )
    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    # No words or sections in this table, so the extractor has nothing.
    assert result["reason"] == "no-items-zone"
    assert stored(client) == []


def test_stated_discounts_count_in_the_reconciled_sum(client):
    """A 10.00 item with a stated -2.00 coupon sums to 8.00, which is
    not the printed 10.00: the extractor's discount-subset search would
    drop the coupon and call it a match."""
    client.upsert_receipt_summary(summary(subtotal=10.00))
    state(
        client,
        items=[
            {"name": "WIDGET", "price": "10.00", "line_ids": [3]},
            {
                "name": "COUPON",
                "price": "-2.00",
                "line_ids": [4],
                "is_discount": True,
            },
        ],
    )

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["reconciliation"] == "mismatch"

    client.upsert_receipt_summary(summary(subtotal=8.00))
    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )
    assert result["reconciliation"] == "match"


def test_a_statement_replaced_mid_write_is_written_again(client, monkeypatch):
    """Revision 1's rows must not outlive revision 2's statement."""
    client.upsert_receipt_summary(summary())
    first = state(client)
    newer = [{"name": "ONLY ITEM", "price": "5.88", "line_ids": [9]}]
    real_add = client.add_receipt_line_items
    raced = []

    def add_then_restate(entities):
        real_add(entities)
        if not raced:
            # Another editor restates the items after this pass read
            # revision 1 and while its rows are landing.
            raced.append(True)
            client.update_receipt_fact_override(
                first.with_fact(
                    "line_items", newer, "corrected again", revision=2
                ),
                expected_revision=1,
            )

    monkeypatch.setattr(client, "add_receipt_line_items", add_then_restate)

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["override_revision"] == 2
    assert [row.name for row in stored(client)] == ["ONLY ITEM"]


def test_a_statement_retracted_mid_write_returns_to_the_extractor(
    client, monkeypatch
):
    client.upsert_receipt_summary(summary())
    first = state(client)
    real_add = client.add_receipt_line_items

    def add_then_retract(entities):
        real_add(entities)
        client.update_receipt_fact_override(
            first.with_fact("line_items", None, None, revision=2),
            expected_revision=1,
        )

    monkeypatch.setattr(client, "add_receipt_line_items", add_then_retract)

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    # No words or sections here, so the extractor clears the rows.
    assert result["reason"] == "no-items-zone"
    assert stored(client) == []


def test_a_statement_made_during_an_extractor_pass_wins(client, monkeypatch):
    """A pass that read no statement must not leave its extraction (or
    its "no-items-zone" delete) over items stated while it ran."""
    client.upsert_receipt_summary(summary())
    real_delete = client.delete_receipt_line_items_for_receipt
    raced = []

    def state_then_delete(image_id, receipt_id):
        if not raced:
            # The owner states the items, and a second pass writes them,
            # after this pass looked for a statement and found none.
            raced.append(True)
            state(client)
            line_item_processor._write_owner_stated_line_items(
                image_id, receipt_id
            )
        return real_delete(image_id, receipt_id)

    monkeypatch.setattr(
        client, "delete_receipt_line_items_for_receipt", state_then_delete
    )

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["reason"] == "owner-stated"
    assert result["superseded_extraction"] is True
    assert [row.name for row in stored(client)] == [
        item["name"] for item in STATED
    ]


def test_copied_owner_stated_rows_survive_where_no_override_exists(client):
    """The dev-to-prod mirror copies stated rows but never the override
    (the data layer refuses that write), so the destination's own
    recompute must keep them instead of re-deriving the rows."""
    client.upsert_receipt_summary(summary())
    copied = owner_stated_line_items(
        ReceiptFactOverride(
            image_id=IMAGE_ID,
            receipt_id=RECEIPT_ID,
            line_items=STATED,
            line_items_reference="stated on the source table",
        ),
        merchant_name=MERCHANT,
        reconciliation_status="match",
    )
    client.add_receipt_line_items(copied)

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    # No words or ITEMS section here: without the rule this pass would
    # delete every row as "no-items-zone".
    assert result["reason"] == "owner-stated-copied"
    assert result["items"] == 4 and result["deleted"] == 0
    assert [row.name for row in stored(client)] == [
        item["name"] for item in STATED
    ]


def test_extractor_rows_without_an_override_are_still_rederived(client):
    client.upsert_receipt_summary(summary())
    client.add_receipt_line_items([extractor_row(0), extractor_row(1)])

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["reason"] == "no-items-zone"
    assert stored(client) == []


def test_a_statement_made_then_retracted_mid_pass_leaves_no_stated_rows(
    client, monkeypatch
):
    """Stated during the extractor pass, then retracted while the stage
    was putting the stated rows back: the stale rows must not stay."""
    client.upsert_receipt_summary(summary())
    real_delete = client.delete_receipt_line_items_for_receipt
    real_add = client.add_receipt_line_items
    made = []

    def state_during_extraction(image_id, receipt_id):
        if not made:
            made.append(state(client))
        return real_delete(image_id, receipt_id)

    def retract_during_repair(entities):
        real_add(entities)
        if len(made) == 1:
            made.append(True)
            client.update_receipt_fact_override(
                made[0].with_fact("line_items", None, None, revision=2),
                expected_revision=1,
            )

    monkeypatch.setattr(
        client,
        "delete_receipt_line_items_for_receipt",
        state_during_extraction,
    )
    monkeypatch.setattr(
        client, "add_receipt_line_items", retract_during_repair
    )

    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["reason"] == "no-items-zone"
    assert stored(client) == []
    record = client.get_receipt_summary(IMAGE_ID, RECEIPT_ID)
    assert record.summary.item_count == 0


def test_copied_rows_are_re_reconciled_when_the_summary_changes(client):
    """The items stay; a stale "match" must not hide the receipt from
    the worklist, which filters on the stored status."""
    client.upsert_receipt_summary(summary())
    copied = owner_stated_line_items(
        ReceiptFactOverride(
            image_id=IMAGE_ID,
            receipt_id=RECEIPT_ID,
            line_items=STATED,
            line_items_reference="stated on the source table",
        ),
        merchant_name=MERCHANT,
        reconciliation_status="match",
    )
    client.add_receipt_line_items(copied)

    client.upsert_receipt_summary(summary(subtotal=25.00))
    result = line_item_processor.update_receipt_line_items(
        IMAGE_ID, RECEIPT_ID
    )

    assert result["reason"] == "owner-stated-copied"
    assert result["reconciliation"] == "mismatch"
    rows = stored(client)
    assert {row.reconciliation_status for row in rows} == {"mismatch"}
    assert [(row.name, row.price) for row in rows] == [
        (item["name"], item["price"]) for item in STATED
    ]
    assert {row.extractor_version for row in rows} == {
        OWNER_STATED_EXTRACTOR_VERSION
    }


def test_owner_lock_is_one_question_for_every_writer(client):
    locked = client.receipt_line_items_owner_locked
    assert locked(IMAGE_ID, RECEIPT_ID) is False

    # Extractor rows, no override: not locked.
    client.add_receipt_line_items([extractor_row(0)])
    assert locked(IMAGE_ID, RECEIPT_ID) is False

    # Owner-stated rows with no override row: a copied statement.
    client.delete_receipt_line_items_for_receipt(IMAGE_ID, RECEIPT_ID)
    client.add_receipt_line_items(
        owner_stated_line_items(
            ReceiptFactOverride(
                image_id=IMAGE_ID,
                receipt_id=RECEIPT_ID,
                line_items=STATED,
                line_items_reference="stated on the source table",
            )
        )
    )
    assert locked(IMAGE_ID, RECEIPT_ID) is True

    # A mixed set is not a copied statement.
    client.add_receipt_line_items([extractor_row(7)])
    assert locked(IMAGE_ID, RECEIPT_ID) is False
    client.delete_receipt_line_items_for_receipt(IMAGE_ID, RECEIPT_ID)

    # Stated here: locked whatever the rows are.
    override = state(client)
    assert locked(IMAGE_ID, RECEIPT_ID) is True

    # Retracted here: the fact-less row unlocks even leftover stated rows.
    client.add_receipt_line_items(owner_stated_line_items(override))
    client.update_receipt_fact_override(
        override.with_fact("line_items", None, None, revision=2),
        expected_revision=1,
    )
    assert locked(IMAGE_ID, RECEIPT_ID) is False
