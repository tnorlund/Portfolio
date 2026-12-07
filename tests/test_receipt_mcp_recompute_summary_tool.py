"""recompute_receipt_summary through both MCP entry points.

The local server and the package staged by the Lambda Dockerfile are
loaded with a stubbed ``mcp`` package and exercised end to end
(list_tools schema -> call_tool dispatch -> impl -> the summary updater's
own ``summary_processor``). The Lambda variant imports the processor as
the flat module the Dockerfile ships; the stdio variant loads it from the
repo checkout. Every behaviour test runs against both.
"""

import asyncio
import json
import sys
import types
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# isort: off
# receipt_dynamo is first-party to isort in jobs that do not install it
# and third-party in jobs that do, so the CI legs demand opposite
# groupings for this block. Pin it rather than let one of them fail.
import pytest
from receipt_mcp_test_support import (
    REPO_ROOT,
    SERVER_FILES,
    load_server_module,
    stage_lambda_files,
)

from receipt_dynamo.data._receipt_fact_override import (
    PROTECTED_FACT_TABLE_MARKERS,
)
from receipt_dynamo.data.shared_exceptions import EntityNotFoundError
from receipt_dynamo.entities.receipt_fact_override import ReceiptFactOverride
from receipt_dynamo.entities.receipt_summary import (
    MonetaryTotals,
    ReceiptSummary,
)
from receipt_dynamo.entities.receipt_summary_record import (
    ReceiptSummaryRecord,
)

# isort: on

TOOL = "recompute_receipt_summary"
IMAGE_ID = "3f52804b-2fad-4e00-92c8-b593da3a8ed3"
RECEIPT_ID = 7
PROCESSOR_SOURCE = (
    REPO_ROOT / "infra/receipt_summary_updater/summary_processor.py"
)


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
    return load_server_module(f"receipt_mcp_recompute_summary_{label}", path)


SERVER_MODULES = {
    label: _load_module(label, path) for label, path in SERVER_FILES.items()
}


@pytest.fixture(params=sorted(SERVER_MODULES))
def server(request, monkeypatch, tmp_path):
    """One entry point, with the processor reachable the way it ships.

    The Lambda image has ``summary_processor.py`` on the task root, so
    the staged Dockerfile tree goes on ``sys.path``. The stdio server
    finds no such module and falls back to the repo file.
    """
    module = SERVER_MODULES[request.param]
    monkeypatch.setattr(module, "_SUMMARY_PROCESSOR", None)
    monkeypatch.delitem(sys.modules, "summary_processor", raising=False)
    if request.param == "lambda":
        stage_lambda_files(tmp_path)
        monkeypatch.syspath_prepend(str(tmp_path))
    return module


def _word(line_id, word_id, text):
    return SimpleNamespace(line_id=line_id, word_id=word_id, text=text)


def _label(line_id, word_id, label, status="VALID"):
    return SimpleNamespace(
        line_id=line_id,
        word_id=word_id,
        label=label,
        validation_status=status,
    )


class FakeClient:
    """The DynamoClient surface the updater's summary code reads and writes.

    One receipt: a labelled 47.18 total and a labelled 2026-11-25 date.
    """

    def __init__(self, stored=None, stored_overrides=None, exists=True):
        self.table_name = "synthetic-writable-table"
        self.stored = stored
        self.stored_overrides = list(stored_overrides or [])
        self.exists = exists
        self.upserted = []
        self.deleted_summaries = []
        self.lines = [
            {"line_id": 1, "text": "TOTAL 47.18", "y": 0.5},
            {"line_id": 2, "text": "11/25/2026", "y": 0.4},
        ]
        self.sections = []
        self.words = [_word(1, 2, "47.18"), _word(2, 1, "11/25/2026")]
        self.word_labels = [
            _label(1, 2, "GRAND_TOTAL"),
            _label(2, 1, "DATE"),
        ]
        self.line_items = []
        self.fact_override = None

    def receipt_exists_consistent(self, image_id, receipt_id):
        return self.exists

    def get_receipt(self, image_id, receipt_id):
        if not self.exists:
            raise EntityNotFoundError("no receipt")
        return SimpleNamespace(image_id=image_id, receipt_id=receipt_id)

    def delete_receipt_summary(self, record):
        self.deleted_summaries.append(record)
        self.stored = None

    def list_receipt_word_labels_for_receipt(
        self, image_id, receipt_id, last_evaluated_key=None
    ):
        return self.word_labels, None

    def list_receipt_words_from_receipt(self, image_id, receipt_id):
        return self.words

    def list_receipt_lines_from_receipt(self, image_id, receipt_id):
        return self.lines

    def get_receipt_sections_from_receipt(self, image_id, receipt_id):
        return self.sections

    def get_receipt_line_items_from_receipt(self, image_id, receipt_id):
        return self.line_items

    def get_receipt_place(self, image_id, receipt_id):
        raise EntityNotFoundError("no place")

    def get_receipt_summary(self, image_id, receipt_id):
        if self.stored is None:
            raise EntityNotFoundError("no summary")
        record = ReceiptSummaryRecord.from_summary(self.stored)
        return ReceiptSummaryRecord(
            summary=record.summary,
            timestamp_computed=record.timestamp_computed,
            overrides_applied=self.stored_overrides,
        )

    def get_receipt_fact_override(self, image_id, receipt_id):
        return self.fact_override

    def upsert_receipt_summary(self, record):
        self.upserted.append(record)
        self.stored = record.summary
        self.stored_overrides = list(record.overrides_applied)


def _summary(**fields) -> ReceiptSummary:
    fields.setdefault("totals", MonetaryTotals(grand_total=47.18))
    return ReceiptSummary(image_id=IMAGE_ID, receipt_id=RECEIPT_ID, **fields)


def call(server, client, **arguments) -> dict:
    arguments.setdefault("image_id", IMAGE_ID)
    arguments.setdefault("receipt_id", RECEIPT_ID)
    with patch.object(server, "_dynamo_client", client):
        content = asyncio.run(server.call_tool(TOOL, arguments))
    assert len(content) == 1
    return json.loads(content[0].text)


def _converged(server) -> FakeClient:
    """A client whose stored summary is what a recompute produces."""
    client = FakeClient()
    assert call(server, client, dry_run=False)["applied"] is True
    client.upserted.clear()
    return client


def test_both_servers_expose_identical_tool_schemas():
    schemas = {}
    for label, module in SERVER_MODULES.items():
        tools = {
            tool.name: (tool.description, tool.inputSchema)
            for tool in asyncio.run(module.list_tools())
        }
        assert TOOL in tools
        schemas[label] = tools[TOOL]
    assert schemas["stdio"] == schemas["lambda"]

    schema = schemas["stdio"][1]
    assert set(schema["required"]) == {"image_id", "receipt_id"}
    assert schema["properties"]["dry_run"]["default"] is True


def test_lambda_image_ships_the_updaters_own_module(tmp_path):
    stage_lambda_files(tmp_path)

    shipped = tmp_path / "summary_processor.py"
    assert shipped.read_bytes() == PROCESSOR_SOURCE.read_bytes()


def test_image_build_context_includes_the_processor():
    infrastructure = (
        REPO_ROOT / "infra/mcp_server_lambda/infrastructure.py"
    ).read_text()

    assert '"infra/receipt_summary_updater/summary_processor.py"' in (
        infrastructure
    )


def test_each_entry_point_loads_the_processor_the_way_it_ships(
    server, request
):
    processor = server._load_summary_processor()

    expected = (
        "summary_processor"
        if "lambda" in request.node.name
        else "receipt_mcp_summary_processor"
    )
    assert processor.__name__ == expected
    assert server._load_summary_processor() is processor


def test_loading_the_processor_keeps_the_table_variable(server, monkeypatch):
    monkeypatch.setenv("DYNAMODB_TABLE_NAME", "synthetic-writable-table")

    processor = server._load_summary_processor()

    assert processor.dynamo_client is None
    assert processor.TABLE_NAME == ""
    assert (
        server.os.environ["DYNAMODB_TABLE_NAME"] == "synthetic-writable-table"
    )


def test_dry_run_is_the_default_and_writes_nothing(server):
    client = FakeClient(stored=_summary())

    result = call(server, client)

    assert result["dry_run"] is True
    assert result["applied"] is False
    assert result["stored"]["date"] is None
    assert result["recomputed"]["date"].startswith("2026-11-25")
    assert "date" in result["changed_fields"]
    assert "grand_total" not in result["changed_fields"]
    assert client.upserted == []


def test_apply_writes_the_recomputed_summary(server):
    client = FakeClient(stored=_summary())

    result = call(server, client, dry_run=False)

    assert result["applied"] is True
    assert len(client.upserted) == 1
    written = client.upserted[0].summary
    assert written.date == datetime(2026, 11, 25)
    assert written.grand_total == 47.18


def test_apply_creates_a_summary_that_was_never_stored(server):
    client = FakeClient()

    result = call(server, client, dry_run=False)

    assert result["stored"] is None
    assert result["applied"] is True
    assert "grand_total" in result["changed_fields"]
    assert len(client.upserted) == 1


def test_an_unchanged_summary_is_not_rewritten(server):
    client = _converged(server)

    result = call(server, client, dry_run=False)

    assert result["changed_fields"] == []
    assert result["applied"] is False
    assert "already matches" in result["note"]
    assert client.upserted == []


def test_item_count_drift_alone_is_reported_not_written(server):
    client = _converged(server)
    client.word_labels.append(_label(3, 1, "LINE_TOTAL"))
    client.words.append(_word(3, 1, "5.00"))

    result = call(server, client, dry_run=False)

    assert result["changed_fields"] == ["item_count"]
    assert result["item_count_drift"] is True
    assert result["applied"] is False
    assert client.upserted == []


def test_an_owner_fact_lands_without_a_label_change(server):
    client = _converged(server)
    client.fact_override = ReceiptFactOverride(
        image_id=IMAGE_ID,
        receipt_id=RECEIPT_ID,
        revision=1,
        date="2026-11-28",
        date_reference="Sale Time printed on the receipt",
    )

    result = call(server, client, dry_run=False)

    assert result["applied"] is True
    assert result["recomputed"]["overrides_applied"] == ["date"]
    assert result["recomputed"]["date"].startswith("2026-11-28")
    assert client.upserted[0].overrides_applied == ["date"]


def test_an_owner_stated_amount_lands_on_the_totals(server):
    """The tax OCR split into "0." "92" has no label to carry it."""
    client = _converged(server)
    client.fact_override = ReceiptFactOverride(
        image_id=IMAGE_ID,
        receipt_id=RECEIPT_ID,
        revision=1,
        tax="0.92",
        tax_reference='printed TAX 0.92; OCR split it into "0." "92"',
    )

    result = call(server, client, dry_run=False)

    assert result["applied"] is True
    assert result["recomputed"]["overrides_applied"] == ["tax"]
    stored = client.upserted[0]
    assert stored.overrides_applied == ["tax"]
    assert stored.summary.tax == 0.92
    assert stored.summary.grand_total == 47.18  # the labelled total stays

    # Retracting hands the field back to the labels (none here).
    client.fact_override = client.fact_override.with_fact(
        "tax", None, None, revision=2
    )
    client.upserted.clear()

    assert call(server, client, dry_run=False)["applied"] is True
    assert client.upserted[0].overrides_applied == []
    assert client.upserted[0].summary.tax is None


def test_a_stated_amount_is_carried_forward_where_facts_are_read_only(server):
    """On a protected table with no override row, the stored record's
    owner amount survives a recompute (it lives on the nested totals)."""
    processor = server._load_summary_processor()
    client = FakeClient(
        stored=_summary(totals=MonetaryTotals(grand_total=47.18, tax=0.92)),
        stored_overrides=["tax"],
    )
    client.table_name = f"synthetic-{PROTECTED_FACT_TABLE_MARKERS[0]}-table"

    computed = processor.compute_receipt_summary(
        IMAGE_ID, RECEIPT_ID, client=client
    )

    assert computed.overrides_applied == ["tax"]
    assert computed.summary.tax == 0.92
    assert computed.summary.grand_total == 47.18


def test_a_missing_receipt_is_refused_and_its_summary_left_alone(server):
    client = FakeClient(stored=_summary(), exists=False)

    result = call(server, client, dry_run=False)

    assert "not found" in result["error"]
    assert client.upserted == []
    assert client.deleted_summaries == []


def test_a_receipt_deleted_mid_write_is_reported_as_skipped(server):
    client = FakeClient(stored=_summary())
    client.receipt_exists_consistent = lambda image_id, receipt_id: False

    result = call(server, client, dry_run=False)

    assert result["applied"] is False
    assert result["skipped"] == "parent receipt deleted"


@pytest.mark.parametrize(
    "arguments",
    [
        {"receipt_id": 0},
        {"receipt_id": "7"},
        {"receipt_id": True},
        {"dry_run": "false"},
    ],
)
def test_invalid_input_is_refused_without_a_read(server, arguments):
    def _forbidden(*args, **kwargs):
        raise AssertionError("invalid input must not reach the table")

    client = SimpleNamespace(
        table_name="synthetic-writable-table", get_receipt=_forbidden
    )

    assert "error" in call(server, client, **arguments)


def test_protected_table_is_refused_before_any_read_or_write(server):
    def _forbidden(*args, **kwargs):
        raise AssertionError("the protected table must not be touched")

    guard = SimpleNamespace(
        table_name=f"synthetic-{PROTECTED_FACT_TABLE_MARKERS[0]}-table",
        get_receipt=_forbidden,
        get_receipt_summary=_forbidden,
        upsert_receipt_summary=_forbidden,
        delete_receipt_summary=_forbidden,
    )

    for dry_run in (True, False):
        result = call(server, guard, dry_run=dry_run)
        assert "refuses the configured table" in result["error"]
