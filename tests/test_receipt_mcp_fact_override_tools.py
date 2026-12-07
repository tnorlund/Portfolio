"""set_receipt_fact / get_receipt_fact_override through both MCP entry points.

The local server and the package staged by the Lambda Dockerfile are
loaded with a stubbed ``mcp`` package and exercised end to end
(list_tools schema -> call_tool dispatch -> impl -> DynamoClient) against
moto. Every test runs against both entry points.
"""

import asyncio
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws
from receipt_mcp_test_support import SERVER_FILES, load_server_module

from receipt_dynamo import DynamoClient
from receipt_dynamo.data._receipt_fact_override import (
    PROTECTED_FACT_TABLE_MARKERS,
)
from receipt_dynamo.entities.receipt_fact_override import ReceiptFactOverride

NEW_TOOLS = ("set_receipt_fact", "get_receipt_fact_override")
IMAGE_ID = "b7eecdb7-9eaf-47c0-941a-b576604c2e9d"
RECEIPT_ID = 1


class _FakeTool:
    def __init__(self, name, description, inputSchema):
        self.name = name
        self.description = description
        self.inputSchema = inputSchema


class _FakeContent:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _install_mcp_stubs():
    class _FakeServer:
        def __init__(self, name):
            self.name = name

        def list_tools(self):
            return lambda func: func

        def call_tool(self):
            return lambda func: func

    mcp_mod = types.ModuleType("mcp")
    server_mod = types.ModuleType("mcp.server")
    server_mod.Server = _FakeServer
    stdio_mod = types.ModuleType("mcp.server.stdio")
    stdio_mod.stdio_server = None
    types_mod = types.ModuleType("mcp.types")
    types_mod.Tool = _FakeTool
    types_mod.TextContent = _FakeContent
    types_mod.ImageContent = _FakeContent
    sys.modules["mcp"] = mcp_mod
    sys.modules["mcp.server"] = server_mod
    sys.modules["mcp.server.stdio"] = stdio_mod
    sys.modules["mcp.types"] = types_mod


def _load_module(label: str, path: Path) -> types.ModuleType:
    _install_mcp_stubs()
    return load_server_module(f"receipt_mcp_fact_override_{label}", path)


SERVER_MODULES = {
    label: _load_module(label, path) for label, path in SERVER_FILES.items()
}


@pytest.fixture(params=sorted(SERVER_MODULES))
def server(request):
    return SERVER_MODULES[request.param]


def _create_table(table_name: str) -> str:
    dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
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
        ],
        ProvisionedThroughput=throughput,
        GlobalSecondaryIndexes=[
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
def client(server):
    dynamo_client = DynamoClient(_create_table("MyMockedTable"))
    with patch.object(server, "_dynamo_client", dynamo_client):
        yield dynamo_client


def call(server, name: str, **arguments) -> dict:
    content = asyncio.run(server.call_tool(name, arguments))
    assert len(content) == 1
    return json.loads(content[0].text)


def set_fact(server, field="date", value="2026-09-01", expected=None, **kw):
    arguments = dict(
        image_id=IMAGE_ID,
        receipt_id=RECEIPT_ID,
        field=field,
        value=value,
        reference="Chase statement 2026-09-01 $47.18",
        expected_revision=expected,
    )
    arguments.update(kw)
    return call(server, "set_receipt_fact", **arguments)


def get_fact(server) -> dict:
    return call(
        server,
        "get_receipt_fact_override",
        image_id=IMAGE_ID,
        receipt_id=RECEIPT_ID,
    )


def test_both_servers_expose_identical_tool_schemas():
    schemas = {}
    for label, module in SERVER_MODULES.items():
        tools = {
            tool.name: (tool.description, tool.inputSchema)
            for tool in asyncio.run(module.list_tools())
        }
        assert set(NEW_TOOLS) <= set(tools)
        schemas[label] = {name: tools[name] for name in NEW_TOOLS}
    assert schemas["stdio"] == schemas["lambda"]

    set_schema = schemas["stdio"]["set_receipt_fact"][1]
    assert set(set_schema["required"]) == {
        "image_id",
        "receipt_id",
        "field",
        "value",
        "reference",
        "expected_revision",
    }
    assert set_schema["properties"]["field"]["enum"] == [
        "date",
        "merchant_name",
        "grand_total",
        "subtotal",
        "tax",
        "tip",
        "line_items",
        "line_items_review",
    ]
    assert set_schema["properties"]["expected_revision"]["type"] == [
        "integer",
        "null",
    ]
    get_schema = schemas["stdio"]["get_receipt_fact_override"][1]
    assert set(get_schema["required"]) == {"image_id", "receipt_id"}


def test_both_servers_share_the_accessor_denylist():
    for module in SERVER_MODULES.values():
        assert tuple(module.FACT_OVERRIDE_TABLE_DENYLIST) == tuple(
            PROTECTED_FACT_TABLE_MARKERS
        )


def test_create_writes_a_revision_one_override(server, client):
    result = set_fact(server)

    assert result["action"] == "created"
    assert result["override"]["revision"] == 1
    assert result["override"]["date"] == "2026-09-01"
    assert result["override"]["date_reference"] == (
        "Chase statement 2026-09-01 $47.18"
    )
    assert result["override"]["merchant_name"] is None
    assert result["override"]["merchant_name_reference"] is None
    assert result["override"]["source"] == "owner"
    assert result["override"]["changed_at"].endswith("+00:00")
    assert result["override"]["facts"] == {"date": "2026-09-01"}
    assert result["override"]["references"] == {
        "date": "Chase statement 2026-09-01 $47.18"
    }
    assert "next_step" in result

    stored = client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID)
    assert isinstance(stored, ReceiptFactOverride)
    assert stored.date_reference == "Chase statement 2026-09-01 $47.18"
    assert get_fact(server)["override"] == result["override"]


def test_get_reports_none_when_nothing_stated(server, client):
    result = get_fact(server)

    assert result == {
        "image_id": IMAGE_ID,
        "receipt_id": RECEIPT_ID,
        "override": None,
    }


def test_create_refuses_when_an_override_exists(server, client):
    set_fact(server)

    result = set_fact(server, value="2026-09-02")

    assert "already exists" in result["error"]
    assert client.get_receipt_fact_override(IMAGE_ID, 1).date == "2026-09-01"


def test_update_with_current_revision_adds_a_second_fact(server, client):
    set_fact(server)

    result = set_fact(
        server,
        field="merchant_name",
        value="Trader Joe's",
        expected=1,
        reference="receipt header is cropped",
    )

    assert result["action"] == "updated"
    assert result["override"]["revision"] == 2
    assert result["override"]["date"] == "2026-09-01"
    assert result["override"]["merchant_name"] == "Trader Joe's"
    # Each fact keeps its own provenance.
    assert result["override"]["references"] == {
        "date": "Chase statement 2026-09-01 $47.18",
        "merchant_name": "receipt header is cropped",
    }
    stored = client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID)
    assert stored.revision == 2
    assert stored.merchant_name == "Trader Joe's"
    assert stored.date_reference == "Chase statement 2026-09-01 $47.18"


def test_update_with_stale_revision_is_refused(server, client):
    set_fact(server)
    set_fact(server, value="2026-09-02", expected=1)

    result = set_fact(server, value="2026-09-03", expected=1)

    assert "revision conflict" in result["error"]
    assert result["current_revision"] == 2
    assert client.get_receipt_fact_override(IMAGE_ID, 1).date == "2026-09-02"


def test_update_without_an_override_is_refused(server, client):
    result = set_fact(server, expected=1)

    assert "no override exists" in result["error"]
    assert client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID) is None


def test_retracting_the_last_fact_keeps_the_row_and_revision(server, client):
    set_fact(server)

    result = set_fact(server, value=None, expected=1)

    assert result["action"] == "retracted"
    assert result["override"]["revision"] == 2
    assert result["override"]["facts"] == {}
    assert result["override"]["date_reference"] is None
    stored = client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID)
    assert stored is not None and stored.facts == {}
    assert get_fact(server)["override"]["revision"] == 2


def test_stale_revision_never_becomes_valid_again(server, client):
    # Editor A reads revision 1; editor B retracts and re-states the date.
    set_fact(server)
    set_fact(server, value=None, expected=1)
    restated = set_fact(server, value="2026-09-09", expected=2)
    assert restated["override"]["revision"] == 3

    # A's stale write with revision 1 is refused, and so is a fresh create.
    stale = set_fact(server, value="2026-09-02", expected=1)
    recreate = set_fact(server, value="2026-09-02")

    assert "revision conflict" in stale["error"]
    assert "already exists" in recreate["error"]
    assert client.get_receipt_fact_override(IMAGE_ID, 1).date == "2026-09-09"


def test_retracting_one_of_two_facts_keeps_the_other_provenance(
    server, client
):
    set_fact(server)
    set_fact(
        server,
        field="merchant_name",
        value="Trader Joe's",
        expected=1,
        reference="cropped header",
    )

    result = set_fact(server, value=None, expected=2)

    assert result["action"] == "retracted"
    assert result["override"]["revision"] == 3
    assert result["override"]["facts"] == {"merchant_name": "Trader Joe's"}
    assert result["override"]["references"] == {
        "merchant_name": "cropped header"
    }


def test_create_requires_a_value(server, client):
    result = set_fact(server, value=None)

    assert "value is required" in result["error"]
    assert client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID) is None


@pytest.mark.parametrize(
    "arguments",
    [
        {"value": "09/01/2026"},
        {"value": "2026-13-01"},
        {"field": "merchant_name", "value": "   "},
        {"reference": ""},
        {"field": "item_count", "value": "3"},
        {"field": "tax", "value": "0.925"},
        {"field": "tax", "value": "ninety-two cents"},
        {"field": "tax", "value": True},
        {"field": "tax", "value": [0.92]},
        {"field": "tip", "value": -3},
        {"field": "date", "value": 0.92},
        {"expected": 0},
        {"expected": "1"},
        {"value": 20260901},
        {"image_id": "not-a-uuid"},
        {"receipt_id": 0},
    ],
)
def test_invalid_input_is_refused_without_a_write(server, client, arguments):
    result = set_fact(server, **arguments)

    assert "error" in result
    assert client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID) is None


def test_protected_table_is_refused_before_any_read_or_write(server):
    def _forbidden(*args, **kwargs):
        raise AssertionError("the protected table must not be touched")

    guard = SimpleNamespace(
        table_name="ReceiptsTable-d7ff76a",
        get_receipt_fact_override=_forbidden,
        add_receipt_fact_override=_forbidden,
        update_receipt_fact_override=_forbidden,
        delete_receipt_fact_override=_forbidden,
    )
    with patch.object(server, "_dynamo_client", guard):
        created = set_fact(server)
        updated = set_fact(server, expected=1)
        cleared = set_fact(server, value=None, expected=1)

    for result in (created, updated, cleared):
        assert "refuses the configured table" in result["error"]


def test_dev_table_names_are_not_refused(server):
    assert (
        server._refuse_protected_fact_table(
            SimpleNamespace(table_name="ReceiptsTable-dc5be22")
        )
        is None
    )


# ---------------------------------------------------------------------------
# Line-item facts: the review flag and owner-stated items
# ---------------------------------------------------------------------------

STATED_ITEMS = [
    {"name": "BLOOM PEACH MANGO 12Z", "price": 2.5, "line_ids": [9, 10]},
    {"name": "4X6 PRINTS", "price": "0.88", "line_ids": [24], "quantity": 2},
]


def _summary_record(overrides_applied=()):
    from receipt_dynamo.entities.receipt_summary import (
        MonetaryTotals,
        ReceiptSummary,
    )
    from receipt_dynamo.entities.receipt_summary_record import (
        ReceiptSummaryRecord,
    )

    return ReceiptSummaryRecord(
        summary=ReceiptSummary(
            image_id=IMAGE_ID,
            receipt_id=RECEIPT_ID,
            merchant_name="CVS Pharmacy",
            totals=MonetaryTotals(grand_total=3.45, subtotal=3.38, tax=0.07),
            item_count=2,
        ),
        timestamp_computed="2026-01-01T00:00:00+00:00",
        overrides_applied=list(overrides_applied),
    )


def test_flagging_line_items_for_review_and_clearing_the_flag(server, client):
    flagged = set_fact(
        server,
        field="line_items_review",
        value="needs_review",
        reference="promo lines read as products",
    )

    assert flagged["action"] == "created"
    assert flagged["override"]["facts"] == {}
    assert flagged["override"]["line_item_facts"] == {
        "line_items_review": "needs_review"
    }
    assert flagged["override"]["line_item_references"] == {
        "line_items_review": "promo lines read as products"
    }
    assert "list_reconciliation_worklist" in flagged["next_step"]
    assert "summary_rewritten" not in flagged
    stored = client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID)
    assert stored.line_items_need_review

    cleared = set_fact(
        server, field="line_items_review", value=None, expected=1
    )
    assert cleared["action"] == "retracted"
    assert cleared["override"]["line_item_facts"] == {}
    stored = client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID)
    assert not stored.line_items_need_review and stored.revision == 2


def test_review_flag_refuses_an_unknown_state(server, client):
    result = set_fact(server, field="line_items_review", value="looks odd")

    assert "invalid fact" in result["error"]
    assert client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID) is None


def test_stating_line_items_touches_the_summary_for_the_stream(server, client):
    client.upsert_receipt_summary(_summary_record(overrides_applied=["date"]))

    result = set_fact(
        server,
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
    )

    assert result["action"] == "created"
    assert result["summary_rewritten"] is True
    stated = result["override"]["line_item_facts"]["line_items"]
    assert [item["price"] for item in stated] == ["2.50", "0.88"]
    assert stated[1]["quantity"] == 2.0
    record = client.get_receipt_summary(IMAGE_ID, RECEIPT_ID)
    # Only the timestamp moved: that is what fires the line-item stage.
    assert record.timestamp_computed != "2026-01-01T00:00:00+00:00"
    assert record.overrides_applied == ["date"]
    assert record.summary.totals.subtotal == 3.38
    stored = client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID)
    assert stored.line_items[0]["name"] == "BLOOM PEACH MANGO 12Z"
    assert get_fact(server)["override"] == result["override"]


def test_stating_line_items_without_a_summary_still_stores_them(
    server, client
):
    result = set_fact(
        server,
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
    )

    assert result["action"] == "created"
    assert result["summary_rewritten"] is False
    assert client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID).line_items


def test_line_item_facts_leave_the_summary_facts_alone(server, client):
    set_fact(server)
    stated = set_fact(
        server,
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
        expected=1,
    )
    assert stated["override"]["facts"] == {"date": "2026-09-01"}

    released = set_fact(server, field="line_items", value=None, expected=2)
    assert released["action"] == "retracted"
    assert released["override"]["line_item_facts"] == {}
    assert released["override"]["facts"] == {"date": "2026-09-01"}


@pytest.mark.parametrize(
    "value",
    [
        "BLOOM 2.50",
        [],
        [{"name": "A", "price": 1}],
        [{"name": "A", "price": "x", "line_ids": [1]}],
    ],
)
def test_invalid_line_items_are_refused_without_a_write(server, client, value):
    result = set_fact(server, field="line_items", value=value)

    assert "error" in result
    assert client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID) is None


def test_a_statement_read_back_can_be_edited_and_resubmitted(server, client):
    """The stored form carries explicit nulls for the optional numbers;
    the tool schema must accept what the tools themselves return."""
    created = set_fact(
        server,
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
    )
    returned = created["override"]["line_item_facts"]["line_items"]
    assert returned[0]["quantity"] is None

    item_schema = {
        tool.name: tool.inputSchema
        for tool in asyncio.run(server.list_tools())
    }["set_receipt_fact"]["properties"]["value"]["items"]
    for name in ("quantity", "unit_price"):
        assert "null" in item_schema["properties"][name]["type"]

    returned[0]["name"] = "BLOOM PEACH MANGO"
    updated = set_fact(
        server,
        field="line_items",
        value=returned,
        reference="name corrected",
        expected=1,
    )
    assert updated["action"] == "updated"
    assert (
        client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID).line_items[0][
            "name"
        ]
        == "BLOOM PEACH MANGO"
    )


def test_a_failed_refresh_trigger_is_repaired_by_resending(
    server, client, monkeypatch
):
    """Stating items is two writes. If the second (the summary timestamp
    that makes the stream rewrite the rows) fails, the saved statement
    must still be finishable by sending the same request again."""
    client.upsert_receipt_summary(_summary_record())
    real_touch = client.touch_receipt_summary_timestamp
    calls = []

    def flaky_touch(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("throughput exceeded")
        return real_touch(*args)

    monkeypatch.setattr(client, "touch_receipt_summary_timestamp", flaky_touch)
    request = dict(
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
    )

    first = set_fact(server, **request)
    assert first["action"] == "created"
    assert first["summary_rewritten"] is False
    assert "throughput exceeded" in first["refresh_error"]
    stamp = client.get_receipt_summary(IMAGE_ID, RECEIPT_ID)
    assert stamp.timestamp_computed == "2026-01-01T00:00:00+00:00"

    again = set_fact(server, **request)
    assert again["action"] == "unchanged"
    assert again["summary_rewritten"] is True
    assert again["override"]["revision"] == 1
    stamp = client.get_receipt_summary(IMAGE_ID, RECEIPT_ID)
    assert stamp.timestamp_computed != "2026-01-01T00:00:00+00:00"


def test_a_replayed_update_or_retraction_also_reaches_the_trigger(
    server, client
):
    client.upsert_receipt_summary(_summary_record())
    set_fact(
        server,
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
    )
    retract = dict(field="line_items", value=None, expected=1)

    assert set_fact(server, **retract)["action"] == "retracted"
    replay = set_fact(server, **retract)
    assert replay["action"] == "unchanged"
    assert replay["summary_rewritten"] is True
    assert replay["override"]["revision"] == 2


def test_a_different_statement_at_a_stale_revision_is_still_a_conflict(
    server, client
):
    set_fact(
        server,
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
    )
    other = [{"name": "ONLY ITEM", "price": "3.38", "line_ids": [9]}]

    created_again = set_fact(
        server, field="line_items", value=other, reference="different"
    )
    assert "already exists" in created_again["error"]

    set_fact(
        server,
        field="line_items",
        value=other,
        reference="corrected",
        expected=1,
    )
    stale = set_fact(
        server,
        field="line_items",
        value=STATED_ITEMS,
        reference="read off the receipt photo",
        expected=1,
    )
    assert "revision conflict" in stale["error"]


# --- owner-stated amounts -------------------------------------------------


@pytest.mark.parametrize("value", ["0.92", 0.92])
def test_stating_an_amount_stores_a_two_decimal_string(server, client, value):
    result = set_fact(server, field="tax", value=value, reference="split OCR")

    assert result["action"] == "created"
    assert result["override"]["tax"] == "0.92"
    assert result["override"]["tax_reference"] == "split OCR"
    assert result["override"]["facts"] == {"tax": "0.92"}
    assert client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID).tax == "0.92"
    assert get_fact(server)["override"] == result["override"]


def test_an_amount_joins_and_leaves_the_other_facts(server, client):
    set_fact(server)
    added = set_fact(
        server, field="tip", value=3, reference="handwritten", expected=1
    )

    assert added["action"] == "updated"
    assert added["override"]["facts"] == {"date": "2026-09-01", "tip": "3.00"}

    retracted = set_fact(server, field="tip", value=None, expected=2)

    assert retracted["action"] == "retracted"
    assert retracted["override"]["facts"] == {"date": "2026-09-01"}
    stored = client.get_receipt_fact_override(IMAGE_ID, RECEIPT_ID)
    assert (stored.tip, stored.tip_reference, stored.revision) == (
        None,
        None,
        3,
    )
