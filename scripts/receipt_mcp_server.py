#!/usr/bin/env python3
"""
MCP Server for Receipt Tools.

Exposes receipt search and retrieval tools via Model Context Protocol,
allowing Claude to directly query the receipt database.

Usage:
    # Start the server (stdio mode for Claude Code)
    python scripts/receipt_mcp_server.py

    # Or via uv (recommended)
    uv run scripts/receipt_mcp_server.py

Environment:
    Requires Pulumi config for DynamoDB credentials.
    Set PORTFOLIO_ENV=dev or PORTFOLIO_ENV=prod

    The semantic search tools (search_receipts, search_product_lines)
    embed the query with OpenAI and retrieve through the receipt table's
    DynamoDB vector indexes; every other tool is served from DynamoDB /
    Lambda / Athena directly.
"""

import asyncio
import base64
import importlib
import importlib.util
import json
import logging
import os
import re
import sys
import urllib.request
from collections import defaultdict
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

# Add paths for local packages
script_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(script_dir)
sys.path.insert(0, parent_dir)
sys.path.insert(0, os.path.join(parent_dir, "receipt_agent"))
sys.path.insert(0, os.path.join(parent_dir, "receipt_dynamo"))
sys.path.insert(0, os.path.join(parent_dir, "receipt_upload"))
sys.path.insert(0, os.path.join(parent_dir, "receipt_embeddings"))

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import ImageContent, TextContent, Tool

# The canonical word-label vocabulary. Imported at module scope (not lazily
# inside the impl) because `list_tools` has to publish it as the JSON-Schema
# `enum` for create_word_label's `label` argument -- the label name becomes
# part of the DynamoDB sort key, so a caller must be told the legal values
# up front instead of minting a new pseudo-label-type.
from receipt_dynamo.constants import (  # noqa: E402
    CORE_LABEL_NAMES,
    invalid_label_message,
    normalize_label_alias,
)

if TYPE_CHECKING:
    from receipt_dynamo import DynamoClient

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Global clients (initialized lazily on first use)
_dynamo_client = None
_embed_fn = None
_config: dict[str, Any] | None = None
ModelActivator = Callable[["DynamoClient", str], Awaitable[dict[str, Any]]]

# Tools that embed the query (OpenAI) before searching the DynamoDB vector
# indexes. Every other tool is served from DynamoDB / Lambda / Athena.
VECTOR_TOOLS = frozenset({"search_receipts", "search_product_lines"})


def _mode_unavailable(search_type: str, query: str) -> dict:
    """Structured result for retired substring/label search modes."""
    return {
        "search_type": search_type,
        "query": query,
        "error": (
            f"search_type '{search_type}' is not supported by the "
            "DynamoDB vector indexes; use 'semantic' or the "
            "DynamoDB-backed tools instead"
        ),
        "total_matches": 0,
        "results": [],
    }


_vector_search_client = None


def get_vector_search_client():
    """Resolve the similarity backend for SEMANTIC retrieval.

    SearchVectors on the receipt table's vector indexes. The session's
    configured table (and its low-level boto3 client) is threaded
    through, so semantic search targets the SAME table as every other
    tool instead of backend.py's environment fallback (E3 review P1-3).
    """
    global _vector_search_client

    from receipt_embeddings.backend import vector_search_client

    if _vector_search_client is None:
        dynamo_client = get_dynamo_client()
        _vector_search_client = vector_search_client(
            dynamodb_client=getattr(dynamo_client, "_client", None),
            table_name=getattr(dynamo_client, "table_name", None),
        )
    return _vector_search_client


def _load_config(
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Cache supplied Lambda configuration or load local Pulumi settings."""
    global _config

    if config is not None:
        _config = config

    if _config is None:
        from receipt_dynamo.data._pulumi import load_env, load_secrets

        env = os.environ.get("PORTFOLIO_ENV", "dev")
        logger.info("Loading %s environment...", env)

        config = load_env(env=env)
        secrets = load_secrets(env=env)

        # Merge secrets
        for key, value in secrets.items():
            normalized_key = (
                key.replace("portfolio:", "").lower().replace("-", "_")
            )
            config[normalized_key] = value

        _config = config

    if _config.get("openai_api_key"):
        os.environ["RECEIPT_AGENT_OPENAI_API_KEY"] = _config["openai_api_key"]

    return _config


def get_dynamo_client():
    """Get or initialize the DynamoDB client."""
    global _dynamo_client

    if _dynamo_client is None:
        from receipt_agent.clients.factory import create_dynamo_client

        config = _load_config()
        _dynamo_client = create_dynamo_client(
            table_name=config["dynamodb_table_name"]
        )
        logger.info("DynamoDB client initialized")

    return _dynamo_client


def get_embed_fn():
    """Get or initialize the OpenAI embedding function.

    Only the VECTOR_TOOLS need it; it is built lazily so every other tool
    works without an OpenAI key.
    """
    global _embed_fn

    if _embed_fn is None:
        from receipt_agent.clients.factory import create_embed_fn

        _load_config()
        _embed_fn = create_embed_fn()
        logger.info("Embedding function initialized")

    return _embed_fn


# Create MCP server
server = Server("receipt-tools")


def _resegment_word_ref_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "line_id": {"type": "integer"},
            "word_id": {"type": "integer"},
            "word_ids": {"type": "array", "items": {"type": "integer"}},
        },
        "required": ["line_id"],
        "oneOf": [{"required": ["word_id"]}, {"required": ["word_ids"]}],
    }


def _resegment_visible_region_schema() -> dict:
    return {
        "type": "object",
        "description": (
            "A visible PHOTO region in normalized IMAGE coordinates (x left-to-right, "
            "y bottom-to-top). Disconnected receipts may provide multiple regions."
        ),
        "properties": {
            "region_id": {"type": "string"},
            "line_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Optional lines expected in this visible component.",
            },
            "points": {
                "type": "array",
                "minItems": 3,
                "items": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "minimum": 0, "maximum": 1},
                        "y": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["x", "y"],
                },
            },
        },
        "required": ["points"],
    }


def _resegment_segment_schema(*, legacy_selectors: bool = True) -> dict:
    properties = {
        "segment_key": {"type": "string"},
        "place_policy": {
            "type": "string",
            "enum": ["inherit", "none"],
            "default": "none",
        },
        "z_index": {
            "type": "integer",
            "default": 0,
            "description": "PHOTO layer order; larger values are in front.",
        },
        "occluded_by": {
            "type": "array",
            "items": {"type": "string"},
        },
        "visible_regions": {
            "type": "array",
            "items": _resegment_visible_region_schema(),
        },
    }
    if legacy_selectors:
        properties.update(
            {
                "include_line_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                },
                "include_word_refs": {
                    "type": "array",
                    "items": _resegment_word_ref_schema(),
                },
            }
        )
    return {
        "type": "object",
        "properties": properties,
        "required": ["segment_key"],
    }


def _resegment_assignments_schema() -> dict:
    return {
        "type": "object",
        "description": (
            "Schema v2 line-first ownership. Every line must appear exactly once in "
            "lines or discard_lines; words are sparse contiguous overrides."
        ),
        "properties": {
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "line_id": {"type": "integer"},
                        "segment_key": {"type": "string"},
                    },
                    "required": ["line_id", "segment_key"],
                },
            },
            "words": {
                "type": "array",
                "items": {
                    **_resegment_word_ref_schema(),
                    "properties": {
                        **_resegment_word_ref_schema()["properties"],
                        "segment_key": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["line_id", "segment_key", "reason"],
                },
            },
            "discard_lines": {
                "type": "array",
                "items": {"type": "integer"},
            },
            "discard_words": {
                "type": "array",
                "items": _resegment_word_ref_schema(),
            },
            "discard_reason": {"type": "string"},
            "allow_labeled_discard": {"type": "boolean", "default": False},
        },
        "required": ["lines"],
    }


def _resegment_visualization_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "strategy": {
                "type": "string",
                "enum": ["AUTO", "RECTANGULAR", "LAYERED_MULTI_REGION"],
                "default": "AUTO",
            },
            "padding_px": {
                "type": "number",
                "minimum": 0,
                "maximum": 256,
                "default": 12,
            },
            "confirm_stacked_scan": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Required before using layered geometry on a stored SCAN. "
                    "The stored image_type cannot be overridden by the caller."
                ),
            },
        },
    }


@server.list_tools()
async def list_tools() -> list[Tool]:
    """List available receipt tools."""
    return [
        Tool(
            name="search_receipts",
            description="""Search for receipts by semantic similarity over their line text.

Examples:
- search_receipts("coffee purchases") - receipts with coffee-like lines
- search_receipts("breakfast items") - semantic search

For exact merchant lookups use list_merchants / get_receipts_by_merchant;
for label-driven questions use list_words_by_label.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Natural-language description of the receipts to find",
                    },
                    "search_type": {
                        "type": "string",
                        "enum": ["semantic"],
                        "default": "semantic",
                        "description": "Search method (semantic only)",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "description": "Maximum results",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="get_receipt",
            description="""Get full receipt details with formatted text showing all words and their labels.

Returns formatted receipt like:
  (line 1): TRADER[MERCHANT_NAME] JOE'S[MERCHANT_NAME]
  (lines 12-13): ORGANIC[PRODUCT_NAME] COFFEE[PRODUCT_NAME] 12.99[LINE_TOTAL]
  (lines 18-19): TAX 0.84[TAX]
  (line 20): TOTAL 13.83[GRAND_TOTAL]

Each line shows the DynamoDB line_id range in parentheses. Words on the same
visual row (similar Y-coordinates) are grouped together, so a single display
line may span multiple DynamoDB line_ids. Use these line_ids directly with
get_receipt_words, create_word_label, and update_word_label.

Labels mean:
- [MERCHANT_NAME]: Store name
- [PRODUCT_NAME]: Item description
- [LINE_TOTAL]: Price of that item
- [TAX]: Tax amount
- [GRAND_TOTAL]: Receipt total
- [SUBTOTAL]: Subtotal before tax""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID from search results",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID from search results",
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="list_merchants",
            description="""List all merchants with receipt counts.

Returns a list of merchants sorted by receipt count (descending).
Use this to see which stores you shop at most frequently.

Example output:
  {"merchants": [
    {"merchant": "Sprouts Farmers Market", "receipt_count": 45},
    {"merchant": "Costco Wholesale", "receipt_count": 12},
    ...
  ]}""",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_receipts_by_merchant",
            description="""Get all receipt IDs for a specific merchant.

Returns image_id and receipt_id for each receipt from the specified merchant.
Use this after list_merchants to drill down into a specific store's receipts.

Example:
  get_receipts_by_merchant("Sprouts Farmers Market") -> returns all Sprouts receipts

Returns compact format: {"merchant": "...", "count": 191, "receipts": [[image_id, receipt_id], ...]}""",
            inputSchema={
                "type": "object",
                "properties": {
                    "merchant_name": {
                        "type": "string",
                        "description": "Merchant name (use exact name from list_merchants)",
                    }
                },
                "required": ["merchant_name"],
            },
        ),
        Tool(
            name="search_product_lines",
            description="""Search for product lines and return prices for spending analysis.

Meaning-based similarity (e.g., query="snack foods", "cleaning supplies")
finds conceptually similar items.

Use this to answer spending questions like "how much did I spend on X?"

Returns lines with:
- text: The full line text (e.g., "RAW WHOLE MILK 17.99")
- price: The price if found (regex extracted)
- similarity: Match score
- merchant: Store name
- image_id/receipt_id: For drilling into specific receipts

Examples:
  search_product_lines("dairy products") -> milk, cheese, yogurt, etc.
  search_product_lines("cleaning supplies") -> soap, detergent, wipes, etc.

The LLM should filter false positives before summing prices.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Product term or natural language description",
                    },
                    "search_type": {
                        "type": "string",
                        "enum": ["semantic"],
                        "default": "semantic",
                        "description": "Search method (semantic only)",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 100,
                        "description": "Maximum results",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="get_receipt_summaries",
            description="""Get pre-computed summaries for all receipts with totals, tax, dates, tips.

Use this to answer aggregation questions like:
- "What was my total spending at Costco?" (merchant_filter="Costco")
- "How much did I spend on groceries?" (category_filter="grocery")
- "How much tax did I pay last month?" (use date filters)
- "What's my average grocery bill?"
- "What was my largest purchase this month?"
- "What's my average tip at restaurants?" (category_filter="restaurant")
- "How much did I spend in 2024?"
- "How much did I spend on gas?" (category_filter="gas_station")

DATE FILTERING EXAMPLES (use ISO format YYYY-MM-DD):
- Last month: start_date="2025-12-01", end_date="2025-12-31"
- Last quarter (Q4 2025): start_date="2025-10-01", end_date="2025-12-31"
- Past 7 days: start_date="2025-01-16" (calculate from today)
- Year 2024: start_date="2024-01-01", end_date="2024-12-31"
- This month: start_date="2025-01-01", end_date="2025-01-31"

Returns aggregates AND individual receipt summaries:
- count: Number of receipts
- total_spending: Sum of all grand_totals
- total_tax: Sum of all tax
- total_tip: Sum of all tips
- average_receipt: Average spending per receipt
- summaries: List of individual receipts with merchant_name, merchant_category, date, grand_total, tax, tip, item_count

Filter by merchant name, category (from Google Places), and/or date range.
Date bounds are inclusive calendar dates as printed on the receipt.
Receipts with unknown dates are excluded when a date bound is supplied.

Common categories: grocery_store, supermarket, restaurant, gas_station, pharmacy, convenience_store, coffee_shop""",
            inputSchema={
                "type": "object",
                "properties": {
                    "merchant_filter": {
                        "type": "string",
                        "description": "Filter by merchant name (partial match, case-insensitive)",
                    },
                    "category_filter": {
                        "type": "string",
                        "description": "Filter by merchant category from Google Places (e.g., 'grocery', 'restaurant', 'gas_station'). Partial match supported.",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Filter receipts on or after this date (ISO format: YYYY-MM-DD)",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "Filter receipts on or before this date (ISO format: YYYY-MM-DD)",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 1000,
                        "description": "Maximum receipts to return",
                    },
                },
            },
        ),
        Tool(
            name="list_receipts_missing_fields",
            description="""List receipts whose summary lacks a date or merchant, or whose line items lack a merchant.

A read-only worklist over the receipt summaries. Each page examines
`limit` summaries (in DynamoDB order) and reports only those missing at
least one of the requested fields:
- "date": the summary has no effective date (no printed/owner date and
  no eligible bank date)
- "merchant_name": the summary has no merchant
- "line_merchant": one or more RECEIPT_LINE_ITEM rows carry no
  merchant_name (so they are absent from the MERCHANT#<slug> index);
  the report says how many

Pagination is by the summary listing's own cursor, so a page may report
zero receipts. Keep calling with cursor = the previous next_cursor until
it is null. `scanned` is how many summaries the page examined.

Per receipt: image_id, receipt_id, merchant_name, date (the effective
date), date_source, grand_total, item_count, missing_fields, and (when
"line_merchant" is requested) line_count and lines_missing_merchant.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "fields": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["date", "merchant_name", "line_merchant"],
                        },
                        "minItems": 1,
                        "description": "Which gaps to report",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 50,
                        "minimum": 1,
                        "maximum": 1000,
                        "description": (
                            "Summaries examined per page (not receipts "
                            "reported)"
                        ),
                    },
                    "cursor": {
                        "type": ["string", "null"],
                        "description": (
                            "next_cursor from the previous page; omit or "
                            "null to start from the beginning"
                        ),
                    },
                },
                "required": ["fields"],
            },
        ),
        Tool(
            name="list_categories",
            description="""List all merchant categories with receipt counts.

Returns categories from Google Places data, sorted by receipt count.
Use this to discover available categories for filtering with get_receipt_summaries.

Example output:
  {"categories": [
    {"category": "grocery_store", "receipt_count": 241},
    {"category": "restaurant", "receipt_count": 47},
    {"category": "gas_station", "receipt_count": 4},
    ...
  ]}""",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="label_validation_summary",
            description="""Get validation status counts for all core receipt labels.

Returns a compact summary showing how many words have each validation status
(VALID, INVALID, PENDING, NEEDS_REVIEW) for each of the 21 core labels.
This is the same data that powers the Label Validation bar chart.

Use this as the FIRST step to understand label quality, then drill into
specific labels with list_words_by_label.

Example output:
  {"labels": {
    "GRAND_TOTAL": {"VALID": 450, "INVALID": 12, "PENDING": 3, "NEEDS_REVIEW": 1, "total": 466},
    "PRODUCT_NAME": {"VALID": 8200, "INVALID": 45, "PENDING": 120, ...},
    ...
  }}""",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="list_words_by_label",
            description="""List a sample of words for a specific label, filtered by validation status.

Returns up to `sample_size` words (default 50) for a given label and optional
validation status filter. Use this AFTER label_validation_summary to drill
into a specific label's words.

Each word includes: text, validation_status, image_id, receipt_id, line_id,
word_id, merchant_name, and timestamp.

To avoid context rot, this returns a bounded sample plus the total count.
Use status_filter to focus on actionable words (e.g., "PENDING" or "NEEDS_REVIEW").

Example:
  list_words_by_label("GRAND_TOTAL", status_filter="NEEDS_REVIEW")
  -> {"label": "GRAND_TOTAL", "status_filter": "NEEDS_REVIEW", "total": 5, "sample_size": 5, "words": [...]}""",
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {
                        "type": "string",
                        "description": "Core label name (e.g., GRAND_TOTAL, PRODUCT_NAME, TAX)",
                    },
                    "status_filter": {
                        "type": "string",
                        "enum": [
                            "VALID",
                            "INVALID",
                            "PENDING",
                            "NEEDS_REVIEW",
                            "NONE",
                        ],
                        "description": "Optional: filter by validation status. Omit to get all statuses.",
                    },
                    "sample_size": {
                        "type": "integer",
                        "default": 50,
                        "description": "Max words to return (default 50). Use smaller values to reduce context.",
                    },
                },
                "required": ["label"],
            },
        ),
        Tool(
            name="validate_word_similarity",
            description="""[DEPRECATED] Use similar_labeled_words instead.

This tool's positive/negative queries filtered the words collection on
label_{NAME} metadata keys the embedding writer never wrote, so every
call returned empty evidence with confidence 0.0. It now returns a
pointer to similar_labeled_words, which performs the working
search-then-join over validated word embeddings and ReceiptWordLabel
rows.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the word to validate",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID of the word",
                    },
                    "line_id": {
                        "type": "integer",
                        "description": "Line ID of the word",
                    },
                    "word_id": {
                        "type": "integer",
                        "description": "Word ID within the line",
                    },
                    "label": {
                        "type": "string",
                        "description": "The label to validate (e.g., GRAND_TOTAL)",
                    },
                },
                "required": [
                    "image_id",
                    "receipt_id",
                    "line_id",
                    "word_id",
                    "label",
                ],
            },
        ),
        Tool(
            name="similar_labeled_words",
            description="""Similarity evidence for a word's candidate label (search-then-join).

Replaces the retired validate_word_similarity tool. Given a specific word
(image_id, receipt_id, line_id, word_id) and a candidate label:

1. Reads the word's stored embedding vector (no OpenAI call)
2. Searches validated word embeddings for nearest neighbors
3. Applies the old validator's effective similarity cut (0.60 on the
   corrected cosine scale; its 0.80 was on a halved scale)
4. Joins each surviving neighbor's ReceiptWordLabel rows
5. Returns evidence FOR (VALID rows) and AGAINST (INVALID rows) the
   candidate label -- each neighbor carrying its original reasoning and
   provenance -- plus alternative-label candidates and a weighted
   consensus recommendation.

Use this to review words found via list_words_by_label before
update_word_label. If the word has no stored vector yet, the response
says so instead of erroring.

NOTE: This tool is READ-ONLY. It does NOT write to DynamoDB.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the word",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID of the word",
                    },
                    "line_id": {
                        "type": "integer",
                        "description": "Line ID of the word",
                    },
                    "word_id": {
                        "type": "integer",
                        "description": "Word ID within the line",
                    },
                    "label": {
                        "type": "string",
                        "description": "The candidate label (e.g., GRAND_TOTAL)",
                    },
                },
                "required": [
                    "image_id",
                    "receipt_id",
                    "line_id",
                    "word_id",
                    "label",
                ],
            },
        ),
        Tool(
            name="update_word_label",
            description="""Update the validation_status of a ReceiptWordLabel record in DynamoDB.

This tool fetches the existing label record, updates the validation_status,
and writes it back. The ValidationStatus enum enforces only valid values:
NONE, PENDING, VALID, INVALID, NEEDS_REVIEW.

The label_proposed_by field is set to "mcp-claude-review" for audit trail.

Use this AFTER reviewing a word with get_receipt (for context) and
similar_labeled_words (for similarity evidence). Only update when you are
confident in the decision.

WARNING: This WRITES to DynamoDB. Double-check the word context before calling.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the word",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID of the word",
                    },
                    "line_id": {
                        "type": "integer",
                        "description": "Line ID of the word",
                    },
                    "word_id": {
                        "type": "integer",
                        "description": "Word ID within the line",
                    },
                    "label": {
                        "type": "string",
                        "description": "The label name (e.g., PRODUCT_NAME, GRAND_TOTAL)",
                    },
                    "new_status": {
                        "type": "string",
                        "enum": [
                            "VALID",
                            "INVALID",
                            "PENDING",
                            "NEEDS_REVIEW",
                            "NONE",
                        ],
                        "description": "The new validation status to set",
                    },
                    "reasoning": {
                        "type": "string",
                        "description": "Why this status was chosen (e.g., 'tax flag indicator, not a product name'). Overwrites existing reasoning.",
                    },
                },
                "required": [
                    "image_id",
                    "receipt_id",
                    "line_id",
                    "word_id",
                    "label",
                    "new_status",
                ],
            },
        ),
        Tool(
            name="batch_update_word_labels",
            description="""Batch-update existing ReceiptWordLabel validation statuses.

This operation is dev-table-only and permits only whitelisted status
transitions. Every live batch gets a durable DynamoDB audit partition;
each successful label mutation and its UPDATED audit outcome commit atomically.
dry_run defaults to true, and each batch is capped at 500 rows.

This capability is motivated by the 2026-07-18 triage campaign, which
processed 1,369 rows with zero bad writes.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "updates": {
                        "type": "array",
                        "maxItems": 500,
                        "items": {
                            "type": "object",
                            "properties": {
                                "image_id": {
                                    "type": "string",
                                    "description": "Image ID of the word",
                                },
                                "receipt_id": {
                                    "type": "integer",
                                    "description": "Receipt ID of the word",
                                },
                                "line_id": {
                                    "type": "integer",
                                    "description": "Line ID of the word",
                                },
                                "word_id": {
                                    "type": "integer",
                                    "description": "Word ID within the line",
                                },
                                "label": {
                                    "type": "string",
                                    "description": "The existing label name",
                                },
                                "new_status": {
                                    "type": "string",
                                    "enum": [
                                        "VALID",
                                        "INVALID",
                                        "NEEDS_REVIEW",
                                    ],
                                    "description": "Whitelisted destination status",
                                },
                                "reasoning": {
                                    "type": "string",
                                    "description": "Reason for the status transition",
                                },
                            },
                            "required": [
                                "image_id",
                                "receipt_id",
                                "line_id",
                                "word_id",
                                "label",
                                "new_status",
                                "reasoning",
                            ],
                        },
                    },
                    "label_proposed_by": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Required audit identity for the reviewer",
                    },
                    "expected_old_status": {
                        "type": "string",
                        "enum": [
                            "VALID",
                            "INVALID",
                            "NEEDS_REVIEW",
                        ],
                        "default": "VALID",
                        "description": "Required current status for every row",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "Pre-check without audit or writes",
                    },
                },
                "required": [
                    "updates",
                    "label_proposed_by",
                ],
            },
        ),
        Tool(
            name="create_word_label",
            description="""Create a NEW ReceiptWordLabel record in DynamoDB.

Use this to add a label to a word that doesn't have one yet. For example,
labeling a "40.00" word as CASH_BACK when no CASH_BACK label exists for it.

By default validation_status is VALID and label_proposed_by is "mcp-claude-review".
Pass validation_status="PENDING" for machine-propagated rows (e.g. SECTION_*
sections) that still need QA before they count as ground truth.

consolidated_from: Use this when the new label is a CORRECTION of an existing
wrong label on the same word. Set it to the old label name so we have an audit
trail (e.g., if a word was labeled PRODUCT_NAME but should be CASH_BACK, set
consolidated_from="PRODUCT_NAME"). Leave it out when adding a label to a word
that simply had no label for this concept before.

WARNING: This WRITES to DynamoDB. Will FAIL if a label with the same
image_id/receipt_id/line_id/word_id/label already exists.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the word",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID of the word",
                    },
                    "line_id": {
                        "type": "integer",
                        "description": "Line ID of the word",
                    },
                    "word_id": {
                        "type": "integer",
                        "description": "Word ID within the line",
                    },
                    "label": {
                        "type": "string",
                        "enum": list(CORE_LABEL_NAMES),
                        "description": (
                            "The label to assign. Must be one of the "
                            "canonical CORE_LABELS values listed in `enum` "
                            "(e.g., CASH_BACK, GRAND_TOTAL). This string "
                            "becomes part of the DynamoDB sort key, so free "
                            "text is REFUSED -- never pass a sentence, an "
                            "amount, or a correction note."
                        ),
                    },
                    "reasoning": {
                        "type": "string",
                        "description": "Why this label is being assigned",
                    },
                    "consolidated_from": {
                        "type": "string",
                        "description": "The old label name this corrects. Set when replacing a wrong label (e.g., 'PRODUCT_NAME' if that was the incorrect label). Omit when adding a brand new label with no predecessor.",
                    },
                    "validation_status": {
                        "type": "string",
                        "enum": [
                            "PENDING",
                            "VALID",
                            "INVALID",
                            "NEEDS_REVIEW",
                        ],
                        "description": "Validation status for the new row. Defaults to VALID (human-reviewed). Use PENDING for machine-propagated rows (e.g. SECTION_* sections) that still need QA.",
                    },
                },
                "required": [
                    "image_id",
                    "receipt_id",
                    "line_id",
                    "word_id",
                    "label",
                    "reasoning",
                ],
            },
        ),
        Tool(
            name="merge_receipts",
            description="""Merge two receipt fragments into a single new receipt.

Invokes the merge-receipt Lambda to combine two over-segmented receipt
fragments on the same image into one receipt with proper perspective warping,
new embeddings, and cleanup of the originals.

Steps performed by the Lambda:
1. Read receipt details via GSI4
2. Transform all words to image space and calculate new bounding rect
3. Download original image and create warped receipt image
4. Upload warped image to S3 (raw + CDN variants)
5. Create new Receipt/Line/Word/Letter entities in warped space
6. Migrate labels and place data
7. Write to DynamoDB
8. Create embeddings and wait for compaction
9. Delete original receipts

Use dry_run=true first to preview what will happen without making changes.

WARNING: With dry_run=false, this WRITES to DynamoDB and S3, creates embeddings,
and DELETES the original receipts. Only proceed after verifying with dry_run.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID containing the receipt fragments",
                    },
                    "receipt_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "Exactly 2 distinct receipt IDs to merge",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "If true (default), preview the merge without making changes",
                    },
                },
                "required": ["image_id", "receipt_ids"],
            },
        ),
        Tool(
            name="plan_receipt_resegmentation",
            description="""Plan a safe split of one receipt into one or more outputs.

Use schema_version=2 for line-first ownership. Every source line receives one
default destination; sparse contiguous word overrides handle mixed OCR lines.
The stored image_type selects PHOTO/SCAN behavior and cannot be overridden.
The tool creates an assignment overlay, contact sheet, masks, visible crops,
metrics, and one-hour signed URLs without changing receipt data.

Review the returned image, findings, metrics, totals, and label counts. Revise
the plan until clean before applying. Layered PHOTO plans are review-only until
masked output rendering is explicitly enabled.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {"type": "string"},
                    "source_receipt_id": {"type": "integer"},
                    "schema_version": {
                        "type": "integer",
                        "enum": [1, 2],
                        "default": 1,
                        "description": (
                            "Use 2 with assignments for line-first planning. "
                            "Version 1 remains available for legacy word selectors."
                        ),
                    },
                    "segments": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 23,
                        "items": _resegment_segment_schema(),
                    },
                    "assignments": _resegment_assignments_schema(),
                    "visualization": _resegment_visualization_schema(),
                    "discard_line_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                    },
                    "discard_word_refs": {
                        "type": "array",
                        "items": _resegment_word_ref_schema(),
                    },
                    "discard_reason": {"type": "string"},
                    "allow_labeled_discard": {
                        "type": "boolean",
                        "default": False,
                    },
                    "padding_px": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 256,
                        "default": 12,
                    },
                },
                "required": ["image_id", "source_receipt_id", "segments"],
            },
        ),
        Tool(
            name="get_receipt_resegmentation_plan",
            description="""Retrieve a receipt re-segmentation plan revision.

Returns the immutable assignment evidence, metrics, findings, artifact hashes,
and freshly signed visualization URLs. Use this whenever preview URLs expire or
before revising/applying to verify that a revision is still latest and applicable.

Pass job_id (returned by apply_receipt_resegmentation) to poll an async apply
instead: the response then reports the job status (PENDING/APPLIED/
CLEANUP_PENDING/FAILED) and the current plan head status.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "plan_id": {"type": "string"},
                    "revision": {"type": "integer", "minimum": 1},
                    "job_id": {
                        "type": "string",
                        "description": (
                            "Async apply job id to poll; when set, returns "
                            "the job status instead of the plan document"
                        ),
                    },
                },
                "required": ["plan_id"],
            },
        ),
        Tool(
            name="revise_receipt_resegmentation_plan",
            description="""Create an immutable replacement plan revision.

Submit complete segment definitions and line-first assignments. base_revision
and base_plan_hash provide optimistic concurrency protection; stale revisions
are rejected. The new revision receives new overlay, mask, crop, and contact-
sheet artifacts while the previous revision remains reviewable.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "plan_id": {"type": "string"},
                    "base_revision": {"type": "integer", "minimum": 1},
                    "base_plan_hash": {"type": "string"},
                    "segments": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 23,
                        "items": _resegment_segment_schema(
                            legacy_selectors=False
                        ),
                    },
                    "assignments": _resegment_assignments_schema(),
                    "visualization": _resegment_visualization_schema(),
                    "revision_reason": {"type": "string", "minLength": 1},
                },
                "required": [
                    "plan_id",
                    "base_revision",
                    "base_plan_hash",
                    "segments",
                    "assignments",
                    "revision_reason",
                ],
            },
        ),
        Tool(
            name="apply_receipt_resegmentation",
            description="""Apply a previously reviewed receipt re-segmentation plan.

The apply is guarded by the plan hash and source fingerprint. New receipt IDs
are reserved invisibly, children and embeddings are staged and verified, and
the output parents replace the source parent atomically. Cleanup is resumable.

WARNING: This creates new receipt records and deletes the source receipt after
the staged outputs are ready. Superseded revisions and plans with blocking
findings—including layered PHOTO plans—are rejected.

By default the apply runs asynchronously: this returns immediately with a
job_id, and the apply continues in the background (an apply outlives the
gateway timeout, so a synchronous call would report an error while the apply
keeps working). Poll progress with get_receipt_resegmentation_plan(plan_id,
job_id=...). Set synchronous=true only for fast direct invocations.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "plan_id": {"type": "string"},
                    "plan_hash": {"type": "string"},
                    "synchronous": {
                        "type": "boolean",
                        "description": (
                            "Wait for the apply to finish instead of "
                            "returning a pollable job_id (default false)"
                        ),
                    },
                },
                "required": ["plan_id", "plan_hash"],
            },
        ),
        Tool(
            name="get_receipt_words",
            description="""Get all words for a receipt with their DynamoDB coordinates and labels.

Returns every word on the receipt with its line_id, word_id, text, and any
existing labels (with validation_status). Words are sorted by line_id then
word_id.

The line_id values here are the DynamoDB keys required by create_word_label
and update_word_label. They match the line_id ranges shown in parentheses by
get_receipt (e.g., "(lines 12-13)"), so you can use get_receipt to identify
the line_id range, then filter here with that line_id for the exact word_id.

Optionally filter to a single line_id to reduce output.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "line_id": {
                        "type": "integer",
                        "description": "Optional: filter to a specific line_id",
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="find_places",
            description="""Search Google Places directly and return candidates.

Runs phone, address, and free-text searches (each returns its best match)
and returns the deduplicated candidates. Use this to identify the correct
business for a receipt, then write it with set_receipt_place.

Never modifies receipt data. Note: Places lookups are cached as
PlacesCache rows in the receipts table (cache writes on miss, hit
counters on hit) - the same cache the rest of the pipeline uses.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Free-text search, e.g. 'Trader Joe's 2716 N Green Valley Pkwy Henderson NV'",
                    },
                    "phone": {
                        "type": "string",
                        "description": "Phone number from the receipt (any format, 10+ digits)",
                    },
                    "address": {
                        "type": "string",
                        "description": "Street address from the receipt",
                    },
                },
            },
        ),
        Tool(
            name="set_receipt_place",
            description="""Set a receipt's merchant/place directly (no Lambda, no inner LLM).

Updates the ReceiptPlace record (creating it if missing) and keeps the
denormalized ReceiptSummary merchant_name in sync. Use after verifying the
correct business via get_receipt + find_places.

WARNING: This WRITES to DynamoDB.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {"type": "string", "description": "Image ID"},
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "merchant_name": {
                        "type": "string",
                        "description": "Correct business name (matches corpus casing, e.g. 'Trader Joe's')",
                    },
                    "place_id": {
                        "type": "string",
                        "description": "Google place_id (from find_places), if known",
                    },
                    "formatted_address": {
                        "type": "string",
                        "description": "Formatted address, if known",
                    },
                    "phone_number": {
                        "type": "string",
                        "description": "Phone number, if known",
                    },
                    "reasoning": {
                        "type": "string",
                        "description": "Why this place is correct (audit trail)",
                    },
                    "confidence": {
                        "type": "number",
                        "description": "Match confidence 0.0-1.0 (default 1.0)",
                    },
                    "validation_status": {
                        "type": "string",
                        "enum": ["MATCHED", "UNSURE", "NO_MATCH"],
                        "description": "Match quality status (default MATCHED)",
                    },
                },
                "required": ["image_id", "receipt_id", "merchant_name"],
            },
        ),
        Tool(
            name="fix_place",
            description="""Fix an incorrect merchant/place assignment on a receipt (runs locally).

Extracts merchant/address/phone hints from the receipt's labeled words,
searches Google Places directly, and:
- applies the match immediately when it is unambiguous (phone digits or
  street number confirm exactly one candidate), returning status "fixed";
- otherwise returns status "needs_decision" with the hints and candidates
  so YOU decide, then call set_receipt_place with the right values.

No Lambda, no inner LLM: you are the deciding agent.

WARNING: This can WRITE to DynamoDB (the unambiguous case). Verify the
receipt is misidentified first using get_receipt.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt to fix",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID to fix",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why the current merchant is wrong (e.g., 'Receipt says WHOLE FOODS but merchant is Mouthful Eatery')",
                    },
                },
                "required": ["image_id", "receipt_id", "reason"],
            },
        ),
        Tool(
            name="compute_reocr_region",
            description="""Compute a full-width re-OCR region from receipt line IDs.

Given line_ids, computes a full-width crop that covers the vertical range of
all words on those lines (with padding), and returns a normalized Vision-space
region {x, y, width, height} ready to pass to the trigger_reocr Lambda.

Always uses full image width (x=0, width=1) because Vision OCR produces
significantly better results with more horizontal context.

Use this after inspecting a receipt with get_receipt to identify lines with
bad OCR (e.g., garbled prices). Pass those line_ids here to get the crop region.

Example:
  compute_reocr_region("abc-123", 1, [15, 16, 17])
  -> {"region": {"x": 0.0, "y": 0.31, "width": 1.0, "height": 0.12}}""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "line_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Line IDs to include in the region",
                        "minItems": 1,
                    },
                    "padding": {
                        "type": "number",
                        "description": "Padding (0-1) around the region. Default 0.05",
                        "default": 0.05,
                    },
                },
                "required": ["image_id", "receipt_id", "line_ids"],
            },
        ),
        Tool(
            name="trigger_reocr",
            description="""Trigger regional re-OCR for a receipt.

Creates an OCR job and sends it to the processing queue. The Swift worker
will crop the specified region, run Vision OCR, and the overlay Lambda
will update the receipt words with corrected text.

Use compute_reocr_region first to get the region from line IDs.

WARNING: This WRITES to DynamoDB and triggers async processing.
Back up the receipt with export_image before triggering.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "reocr_region": {
                        "type": "object",
                        "description": "Normalized region {x, y, width, height}",
                        "properties": {
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "width": {"type": "number"},
                            "height": {"type": "number"},
                        },
                        "required": ["x", "y", "width", "height"],
                    },
                    "reocr_reason": {
                        "type": "string",
                        "description": "Reason for re-OCR. Default: manual_trigger",
                        "default": "manual_trigger",
                    },
                    "strategy": {
                        "type": "string",
                        "enum": ["plain", "invert", "deskew", "upscale2x"],
                        "description": (
                            "Optional capture strategy for the Swift "
                            "worker (SMART re-OCR ladder). Omit to let "
                            "the worker use its default (plain)."
                        ),
                    },
                    "mechanism": {
                        "type": "string",
                        "description": (
                            "Optional diagnosed OCR-failure mechanism "
                            "(free string, e.g. reverse-video-total, "
                            "tilted-0deg-quads, small-print, "
                            "pen-stroke). Read it from the triage "
                            "dossier when one exists; recorded on the "
                            "OCRJob for outcome harvesting."
                        ),
                    },
                },
                "required": ["image_id", "receipt_id", "reocr_region"],
            },
        ),
        Tool(
            name="list_recent_uploads",
            description="""List the most recently uploaded images, sorted newest first.

Shows image ID, upload timestamp, image type (SCAN/PHOTO/NATIVE),
receipt count, dimensions, and merchant names for each receipt.

Use this to find recently uploaded images or check processing status.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "default": 10,
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Number of recent uploads to return (max 50)",
                    },
                },
            },
        ),
        Tool(
            name="get_receipt_image_url",
            description="""Get the CDN URL for a receipt image.

Queries the Receipt record in DynamoDB and builds the URL from its cdn_s3_key.
Returns the primary JPG URL plus any available variants (WebP, AVIF, thumbnail,
small, medium).

Example response:
  {"url": "https://dev.tylernorlund.com/assets/{image_id}_RECEIPT_00002.jpg",
   "variants": {"webp": "...", "thumbnail": "..."}}

Use this to visually inspect a receipt when reviewing OCR quality or labels.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID (UUID)",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="delete_image",
            description="""Delete an image and ALL its child records from DynamoDB.

Queries every item under PK = IMAGE#{image_id} and batch-deletes them.
This removes the Image entity plus every child: receipts, lines, words,
letters, labels, places, summaries, OCR jobs, routing decisions, etc.

Returns a breakdown of entity types and counts before deleting.

By default runs in dry-run mode — set dry_run=false to actually delete.

WARNING: This is IRREVERSIBLE. Verify the image is truly unwanted first
using list_recent_uploads or get_receipt.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID (UUID) to delete",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "If true (default), preview what would be deleted without making changes",
                    },
                },
                "required": ["image_id"],
            },
        ),
        Tool(
            name="delete_receipt",
            description="""Delete a single receipt (and its child records) from an image, keeping the rest of the image.

Use this to remove a spurious or over-segmented receipt fragment — e.g. a
detector false-positive on bag/packaging text or signage — while leaving the
other receipts on the same image intact.

Choosing the right tool:
- delete_receipt: remove ONE bogus receipt, keep the image and its other receipts.
- merge_receipts: combine TWO fragments that are halves of the SAME receipt.
- delete_image: remove the whole image and every receipt on it.

How it works: sweeps the whole RECEIPT#{receipt_id} sort-key prefix, so the
Receipt and every child row go together — ReceiptLine, ReceiptWord,
ReceiptLetter, ReceiptWordLabel, ReceiptPlace, ReceiptRow, ReceiptSection,
ReceiptLineItem, ReceiptSummary and the embedding items. The child rows are
deleted individually on purpose so stream consumers get the removal events.

Returns the receipt's merchant, a per-type breakdown counted off the key
prefix, and total_rows. By default runs in dry-run mode — set dry_run=false
to actually delete.

WARNING: This is IRREVERSIBLE. Verify the receipt is truly unwanted first
using get_receipt or get_receipt_image_url.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID (UUID) containing the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID to delete",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": "If true (default), preview what would be deleted without making changes",
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="analytics_traffic",
            description="""Per-day production web traffic (CloudFront logs via Athena).

One row per day (Pacific time): total requests, outside-human requests (bots
AND your own Cloudflare WARP traffic excluded), WARP requests, bot/crawler
requests, distinct human sessions, and human pageviews.

Use for "how much real traffic did the site get" over a range. Dates are
YYYY-MM-DD, inclusive, in America/Los_Angeles.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Start date YYYY-MM-DD (PT, inclusive)",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date YYYY-MM-DD (PT, inclusive)",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        ),
        Tool(
            name="analytics_sessions",
            description="""Reconstructed visitor sessions from the analytics beacon (real JS browsers).

Each row is one session (grouped by beacon session id): first/last seen (PT),
client IP, distinct pages, pageview/scroll/reader-summary counts, total beacon
hits. By default excludes bots and your own WARP traffic, so what remains is
real outside humans. Ordered by activity.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Start date YYYY-MM-DD (PT)",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date YYYY-MM-DD (PT)",
                    },
                    "humans_only": {
                        "type": "boolean",
                        "default": True,
                        "description": "Exclude bots + WARP (default true)",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 50,
                        "description": "Max sessions to return",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        ),
        Tool(
            name="analytics_recent",
            description="""Most recent human page views across the site, newest first (one call).

Reads the curated web_events table, so freshness tracks the transform cadence
(hourly). Returns recent page_view beacons with PT time, IP, org/city/country,
page, and referrer; bots and your own WARP traffic are excluded by default.
Use to answer "who just visited" without hand-writing SQL against raw logs.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "hours": {
                        "type": "integer",
                        "default": 6,
                        "description": "Look-back window in hours (default 6, max 48)",
                    },
                    "humans_only": {
                        "type": "boolean",
                        "default": True,
                        "description": "Exclude bots + WARP (default true)",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 50,
                        "description": "Max rows (default 50, max 200)",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="analytics_top",
            description="""Top values for a dimension over a date range (CloudFront logs via Athena).

dimension: 'page' (most-viewed pages from page_view beacons), 'referrer'
(external referrers, self-referrals excluded), or 'ip' (busiest client IPs).
Returns value + hit count + distinct sessions. Bots + WARP excluded by default.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "dimension": {
                        "type": "string",
                        "enum": ["page", "referrer", "ip", "country", "org"],
                        "description": "What to rank",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Start date YYYY-MM-DD (PT)",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date YYYY-MM-DD (PT)",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 15,
                        "description": "Max rows",
                    },
                    "humans_only": {
                        "type": "boolean",
                        "default": True,
                        "description": "Exclude bots + WARP (default true)",
                    },
                },
                "required": ["dimension", "start_date", "end_date"],
            },
        ),
        Tool(
            name="analytics_ip",
            description="""All meaningful requests from a single client IP over a date range.

Page-level timeline (static assets excluded): PT time, uri, status, referrer,
parsed beacon event/path, plus is_warp/is_bot flags. Use after analytics_top or
analytics_sessions to inspect one visitor. Org/geo is NOT included here — look
that up separately (e.g. an IP-info service).""",
            inputSchema={
                "type": "object",
                "properties": {
                    "ip": {
                        "type": "string",
                        "description": "Client IP (v4 or v6)",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Start date YYYY-MM-DD (PT)",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date YYYY-MM-DD (PT)",
                    },
                },
                "required": ["ip", "start_date", "end_date"],
            },
        ),
        Tool(
            name="analytics_query",
            description="""Run a read-only Athena SQL query against the analytics database.

Escape hatch for ad-hoc analysis. Only a single SELECT/WITH statement (no
DDL/DML, no multiple statements). Table: portfolio_analytics.cloudfront_logs_prod
(raw CloudFront access logs; the analytics beacon is uri='/analytics/pixel.txt'
with event/sid/path in the url-encoded query_string). Prefer the other
analytics_* tools; use this only when they don't fit.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "A single read-only SELECT/WITH query",
                    },
                },
                "required": ["sql"],
            },
        ),
        Tool(
            name="analytics_ga",
            description="""Daily Google Analytics (GA4) metrics for the production site.

Reads the ga_daily table (extracted from the GA4 Data API): sessions, total/new
users, pageviews, engaged sessions per day (GA property timezone = Pacific).
GA applies Google's own bot filtering but is blocked by adblockers / Safari ITP,
so it UNDER-counts real humans; pair with analytics_traffic (first-party beacon)
via analytics_reconcile. Dates YYYY-MM-DD, inclusive.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Start date YYYY-MM-DD",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date YYYY-MM-DD",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        ),
        Tool(
            name="analytics_reconcile",
            description="""Reconcile GA4 vs the first-party CloudFront beacon, per day.

Side-by-side daily counts: GA sessions/engaged/pageviews vs beacon human
sessions/pageviews. GA = Google's bot-filtered but adblock-leaky view; the
beacon = complete first-party signal with bots + your own WARP traffic removed.
Gaps are meaningful: beacon > GA usually means adblock loss; large GA-only days
can mean bot leakage. Dates YYYY-MM-DD, inclusive (Pacific).""",
            inputSchema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Start date YYYY-MM-DD",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date YYYY-MM-DD",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        ),
        Tool(
            name="analytics_github",
            description="""GitHub repo traffic: daily views/clones + top referrers/paths.

Snapshotted daily from the GitHub Traffic API, whose native window is only the
last 14 days — this tool reads the accumulated history. Use it to explain
GitHub-sourced site visits (referrers) and to see repo interest over time.
Daily views/uniques are the human signal; clones are mostly CI/bot noise.
Referrers/paths reflect the most recent 14-day snapshot. Dates YYYY-MM-DD.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Start date YYYY-MM-DD",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date YYYY-MM-DD",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        ),
        Tool(
            name="list_training_jobs",
            description="""List LayoutLM training jobs with F1 scores, hyperparameters, and status.

Returns jobs sorted newest-first with:
- name, status, created_at
- best_f1, best_epoch (from results)
- learning_rate, epochs, batch_size, merge_amounts, early_stopping_patience (from config)
- num_train_samples, num_val_samples

Use status_filter to narrow results (e.g., "succeeded", "running", "failed").""",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "description": "Maximum number of jobs to return",
                    },
                    "status_filter": {
                        "type": "string",
                        "enum": [
                            "succeeded",
                            "running",
                            "failed",
                            "pending",
                            "cancelled",
                            "interrupted",
                        ],
                        "description": "Filter jobs by status (optional)",
                    },
                },
            },
        ),
        Tool(
            name="get_training_metrics",
            description="""Get epoch-by-epoch training metrics for a specific training job.

Returns metrics grouped by epoch including:
- eval_f1, eval_precision, eval_recall, eval_loss
- loss, learning_rate

Use this to understand how a model's performance evolved during training.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "job_name": {
                        "type": "string",
                        "description": "Name of the training job (e.g., 'layoutlm-my-experiment')",
                    },
                },
                "required": ["job_name"],
            },
        ),
        Tool(
            name="get_active_model",
            description="""Show which LayoutLM model is currently marked as active for inference.

Returns the active model's name, job_id, best_f1, best_checkpoint_s3_path, and tags.
The active model is used by the CoreML export pipeline and inference services.""",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="set_active_model",
            description="""Mark a training job as the active model for inference services.

WARNING: This WRITES to DynamoDB. It clears the active_model tag from the
currently active job and sets it on the specified job. This affects which
model is used by the CoreML export pipeline and inference services.

Only use this after confirming the job has good F1 scores and is ready for production.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "job_name": {
                        "type": "string",
                        "description": "Name of the training job to mark as active",
                    },
                },
                "required": ["job_name"],
            },
        ),
        Tool(
            name="get_label_distribution",
            description="""Show the distribution of word labels in the training dataset.

Returns how many words have each label type (MERCHANT_NAME, PRODUCT_NAME, etc.)
broken down by validation status (VALID, INVALID, PENDING, NEEDS_REVIEW, NONE).

Use this to understand training data balance and identify under-represented labels.""",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_receipt_sections",
            description="""List a receipt's classified sections for QA review.

Returns every ReceiptSection on the receipt with its section_type, line_ids,
confidence, model_source, and validation_status. For each section it also
includes the text of every line it covers, so you can QA a section without a
second get_receipt call.

model_source distinguishes generations of rows (e.g. "section-seed-v0" for
hand/heuristic seeds, "section-knn-v1" for KNN-propagated rows). KNN-propagated
rows land with validation_status=PENDING and need review before they count as
ground truth.

Use this to inspect sections, then update_section_status to mark each one
VALID / INVALID / NEEDS_REVIEW.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="update_section_status",
            description="""Update the validation_status of an existing ReceiptSection.

Sets validation_status on a section already present on the receipt. The
ValidationStatus enum enforces only valid values: NONE, PENDING, VALID,
INVALID, NEEDS_REVIEW. Errors clearly if the section does not exist.

Use this AFTER reviewing a section with get_receipt_sections. This is the QA
loop for machine-propagated (e.g. section-knn-v1) PENDING rows: promote correct
ones to VALID and reject wrong ones as INVALID.

WARNING: This WRITES to DynamoDB.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "section_type": {
                        "type": "string",
                        "description": "The section_type to update (e.g. ITEMS, TOTAL_LINE, PAYMENT)",
                    },
                    "validation_status": {
                        "type": "string",
                        "enum": [
                            "VALID",
                            "INVALID",
                            "NEEDS_REVIEW",
                            "PENDING",
                            "NONE",
                        ],
                        "description": "The new validation status to set",
                    },
                },
                "required": [
                    "image_id",
                    "receipt_id",
                    "section_type",
                    "validation_status",
                ],
            },
        ),
        Tool(
            name="create_receipt_section",
            description="""Create a NEW ReceiptSection on a receipt.

Use this to add a section that a reviewer identified but no model seeded, e.g.
marking lines 20-24 as PAYMENT. section_type must be one of the canonical
SectionType values (STOREFRONT, ADDRESS, ITEMS, SECTION_HEADER, SUMMARY,
TOTAL_LINE, PAYMENT, SURVEY, FOOTER, BARCODE, TRANSACTION_INFO).

By default validation_status is VALID (human-reviewed) and model_source is
"mcp-claude-review".

WARNING: This WRITES to DynamoDB. Will FAIL if a section with the same
section_type already exists on the receipt — use update_section_status to
change an existing section instead. Also fails if the receipt does not exist
or any line_id is not on the receipt.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "section_type": {
                        "type": "string",
                        "description": "The canonical section type (e.g. ITEMS, PAYMENT, FOOTER)",
                    },
                    "line_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 1,
                        "description": "The line IDs that make up this section",
                    },
                    "validation_status": {
                        "type": "string",
                        "enum": [
                            "VALID",
                            "INVALID",
                            "NEEDS_REVIEW",
                            "PENDING",
                            "NONE",
                        ],
                        "description": "Validation status for the new section. Defaults to VALID.",
                    },
                    "model_source": {
                        "type": "string",
                        "description": "Source tag for the row. Defaults to 'mcp-claude-review'.",
                    },
                },
                "required": [
                    "image_id",
                    "receipt_id",
                    "section_type",
                    "line_ids",
                ],
            },
        ),
        Tool(
            name="delete_receipt_section",
            description="""Delete a single ReceiptSection row from a receipt.

Removes one section (identified by section_type) from the receipt, leaving the
rest of the receipt and its other sections intact. Use this to drop a spurious
or mis-typed section.

Errors clearly if the section does not exist.

WARNING: This WRITES to DynamoDB and is irreversible for that row.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "section_type": {
                        "type": "string",
                        "description": "The section_type to delete (e.g. BARCODE, SURVEY)",
                    },
                },
                "required": ["image_id", "receipt_id", "section_type"],
            },
        ),
        Tool(
            name="get_receipt_line_items",
            description="""Diagnostic view of a receipt's decoded line items.

Returns the RECEIPT_LINE_ITEM rows the deterministic geometric extractor
wrote for this receipt (name, price, quantity, unit_price, is_discount,
line_ids, name_quality, reconciliation_status, extractor_version), the
summary baseline figures (subtotal / tax / grand_total / merchant_name),
items_sum (sum of non-discount item prices, matching reconcile()), and
delta = items_sum - baseline, where baseline is the printed subtotal,
else grand_total - tax. Also returns the ITEMS section's line_ids so
you can see which lines the extractor was allowed to read.

Use this FIRST when investigating a reconciliation mismatch: it shows
what was decoded versus what the printed baseline says. Follow up with
get_receipt (line text) to find priced lines outside the zone, then
extend_items_section to repair the boundary.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="confirm_product_alias",
            description="""Record the owner's decision that a merchant alias maps to one product revision.

Writes PRODUCT_ALIAS#{merchant_slug} / {kind}#{text} as status "matched",
method "user", confirmed_by_user true, no expiry, pinned to
FOOD_PRODUCT#{product_id} / REV#{product_revision}. That product revision
must already exist: the tool checks first and refuses (writing nothing)
when it does not.

The write is a compare-and-swap on the alias revision. Pass the revision
you read as expected_alias_revision (null when the alias does not exist
yet). A stale revision returns {"conflict": true, "current_revision": N}
with the current row; re-read, decide again, and call again with N. The
tool never retries on its own. Automatic resolvers can never overwrite a
user decision afterwards.

`text` is the exact alias key text: for TEXT the normalized line text as
stored on the pending alias, for ITEM the merchant's item identifier.

WARNING: this WRITES to DynamoDB (the configured table).""",
            inputSchema={
                "type": "object",
                "properties": {
                    "merchant_slug": {
                        "type": "string",
                        "description": "Merchant slug the alias is scoped to (e.g. costco-wholesale)",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["TEXT", "ITEM"],
                        "description": "Alias key kind: TEXT (normalized line text) or ITEM (merchant item identifier)",
                    },
                    "text": {
                        "type": "string",
                        "description": "Exact alias key text",
                    },
                    "product_id": {
                        "type": "string",
                        "description": "Product identity to pin (e.g. tj:084621, fdc:171287)",
                    },
                    "product_revision": {
                        "type": "string",
                        "description": "Content-hash revision (64 hex chars) of the product; must already exist",
                    },
                    "expected_alias_revision": {
                        "type": ["integer", "null"],
                        "description": "Alias revision you read before deciding; null when the alias must not exist yet",
                    },
                },
                "required": [
                    "merchant_slug",
                    "kind",
                    "text",
                    "product_id",
                    "product_revision",
                    "expected_alias_revision",
                ],
            },
        ),
        Tool(
            name="reject_product_alias",
            description="""Record the owner's decision that a merchant alias must NOT resolve to a product.

Writes PRODUCT_ALIAS#{merchant_slug} / {kind}#{text} as status "rejected"
(or "not_food" for lines that are not food at all), method "user",
confirmed_by_user true, no expiry, and no product pin (only matched
aliases carry product_id / product_revision).

Same compare-and-swap as confirm_product_alias: expected_alias_revision
must equal the revision you read (null when the alias does not exist
yet); a stale revision returns {"conflict": true, "current_revision": N}
and nothing is written. Automatic resolvers can never overwrite a user
decision afterwards.

WARNING: this WRITES to DynamoDB (the configured table).""",
            inputSchema={
                "type": "object",
                "properties": {
                    "merchant_slug": {
                        "type": "string",
                        "description": "Merchant slug the alias is scoped to (e.g. costco-wholesale)",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["TEXT", "ITEM"],
                        "description": "Alias key kind: TEXT (normalized line text) or ITEM (merchant item identifier)",
                    },
                    "text": {
                        "type": "string",
                        "description": "Exact alias key text",
                    },
                    "expected_alias_revision": {
                        "type": ["integer", "null"],
                        "description": "Alias revision you read before deciding; null when the alias must not exist yet",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["rejected", "not_food"],
                        "description": "rejected (default): the proposed product is wrong; not_food: the line is not a food item",
                    },
                },
                "required": [
                    "merchant_slug",
                    "kind",
                    "text",
                    "expected_alias_revision",
                ],
            },
        ),
        Tool(
            name="set_receipt_fact",
            description="""State an owner-known receipt fact the image cannot supply.

Some receipts have no date (or merchant line) on the photographed part.
The summary is recomputed from word labels whenever a label changes, so
a hand-edited summary field is lost. This tool instead writes a
RECEIPT_FACT_OVERRIDE row (one per receipt). Every stated fact carries
its own reference (how you know it), the row carries source=owner,
changed_at and a revision; every summary recompute (the Lambda updater
and scripts/backfill_receipt_summaries.py) applies the stated facts on
top of the extracted summary and records them in overrides_applied.

Compare-and-swap: pass expected_revision=null to create the receipt's
first override, or the revision returned by get_receipt_fact_override
to change it. A stale revision is refused; re-read and retry. Passing
value=null retracts that fact; the row (and its revision) is kept even
when no fact remains, so a stale revision never becomes valid again.
Setting one fact leaves the other fact and its reference untouched.

field="grand_total", "subtotal", "tax" or "tip" states a printed AMOUNT
the labels cannot express: OCR split the figure across words ("0."
"92"), misread a digit, or never saw a handwritten tip. value is the
amount in dollars as printed ("0.92" or 0.92; at most two decimals; a
refund total may be negative). Fix a wrong label first when a label can
say it; state the amount when none can.

Two more fields speak for the receipt's LINE ITEMS instead of its
summary:

- field="line_items_review", value="needs_review": flag the extracted
  line items as known bad. reference says what is wrong. Flagged
  receipts lead list_reconciliation_worklist until the flag is
  retracted (value=null), so an agent or the owner can repair them.
- field="line_items", value=[{name, price, line_ids, quantity?,
  unit_price?, is_discount?}, ...]: state the correct items outright.
  They replace the extractor's rows now and on every later
  regeneration (label edits, re-OCR, backfills), written with
  extractor_version "owner-stated-v1". line_ids are the OCR lines the
  item is printed on (from get_receipt). value=null hands the receipt
  back to the extractor.

Writes go to the server's configured table only; tables whose name
marks them as protected are refused before any read or write. The
summary is not recomputed by this call: call recompute_receipt_summary
(or change any label on the receipt) to see a summary fact land.
Stating or retracting line_items rewrites the summary's
timestamp_computed so the stream stage rewrites the rows.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "field": {
                        "type": "string",
                        "enum": [
                            "date",
                            "merchant_name",
                            "grand_total",
                            "subtotal",
                            "tax",
                            "tip",
                            "line_items",
                            "line_items_review",
                        ],
                        "description": "Which fact to state",
                    },
                    "value": {
                        "type": ["string", "number", "array", "null"],
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "price": {"type": ["number", "string"]},
                                "line_ids": {
                                    "type": "array",
                                    "items": {"type": "integer"},
                                    "minItems": 1,
                                },
                                "quantity": {"type": ["number", "null"]},
                                "unit_price": {"type": ["number", "null"]},
                                "is_discount": {"type": "boolean"},
                            },
                            "required": ["name", "price", "line_ids"],
                        },
                        "description": (
                            "The fact: an ISO date (YYYY-MM-DD) for "
                            "field=date, the merchant name, a dollar "
                            "amount ('0.92' or 0.92) for field="
                            "grand_total/subtotal/tax/tip, "
                            "'needs_review' for field=line_items_review, "
                            "or the list of items for field=line_items. "
                            "null retracts the fact."
                        ),
                    },
                    "reference": {
                        "type": "string",
                        "description": (
                            "Why the owner knows this fact (e.g. 'Chase "
                            "statement 2026-09-01 $47.18'); stored with "
                            "the fact. Ignored when retracting."
                        ),
                    },
                    "expected_revision": {
                        "type": ["integer", "null"],
                        "description": (
                            "null to create; otherwise the current "
                            "revision from get_receipt_fact_override"
                        ),
                    },
                },
                "required": [
                    "image_id",
                    "receipt_id",
                    "field",
                    "value",
                    "reference",
                    "expected_revision",
                ],
            },
        ),
        Tool(
            name="get_receipt_fact_override",
            description="""Read the owner-stated fact override for a receipt.

Returns the RECEIPT_FACT_OVERRIDE row (date, date_reference,
merchant_name, merchant_name_reference, the stated amounts grand_total,
subtotal, tax and tip, line_items, line_items_review and their
references, source, changed_at, revision)
or override=null when the owner has never stated a fact. A row whose
facts are all null is a retracted override. Use the returned revision
as expected_revision when calling set_receipt_fact.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="recompute_receipt_summary",
            description="""Recompute one receipt's summary now, through the updater's own code.

The stream-driven summary updater recomputes a RECEIPT_SUMMARY after a
label changes, but with a delay, and not at all after a write that
touches no label (set_receipt_fact, a section edit). This tool runs the
updater's compute_receipt_summary for one receipt and reports the stored
summary next to the recomputed one, with changed_fields naming every
field that differs.

Defaults to dry_run=true (report only). With dry_run=false a changed
summary is written through the updater's update_receipt_summary, so
owner fact overrides, the tender fields and the deleted-receipt guard
behave exactly as they do on the stream. A summary whose only difference
is item_count is never written: the line-item worker owns that field
(item_count_drift=true). An unchanged summary is not rewritten.

Refused for a receipt that does not exist, and for tables whose name
marks them as protected.

WARNING: with dry_run=false this WRITES to DynamoDB; the fresh
timestamp_computed makes the stream regenerate the receipt's line
items.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": (
                            "true (default): report stored vs recomputed "
                            "only. false: write the summary when it "
                            "changed."
                        ),
                        "default": True,
                    },
                },
                "required": ["image_id", "receipt_id"],
            },
        ),
        Tool(
            name="extend_items_section",
            description="""Arithmetic-VERIFIED extension of the ITEMS section.

Simulates adding add_line_ids to the receipt's ITEMS section by running
the real geometric extractor (receipt_upload.line_items.geometry) over
both the current zone and the extended zone, reconciling each against
the summary baseline. The extension is applied ONLY when BOTH hold:
  1. |delta| strictly shrinks (delta = non-discount item sum minus
     baseline), and
  2. reconciliation status improves (mismatch -> near/match, or
     near -> match).
Otherwise the tool refuses and returns both evaluations.

Defaults to dry_run=true (report only). With dry_run=false it updates
the ITEMS ReceiptSection line_ids, PRESERVING its validation_status (a
reconciliation-verified extension never demotes VALID), then rewrites
the receipt summary with a fresh timestamp_computed so the stream stage
regenerates the RECEIPT_LINE_ITEM rows automatically.

This is the guarded repair path for zone-gap shortfall mismatches:
real priced lines exist but the ITEMS zone does not reach them.

WARNING: with dry_run=false this WRITES to DynamoDB (section update +
summary rewrite) and triggers async line-item regeneration.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "image_id": {
                        "type": "string",
                        "description": "Image ID of the receipt",
                    },
                    "receipt_id": {
                        "type": "integer",
                        "description": "Receipt ID",
                    },
                    "add_line_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 1,
                        "description": (
                            "Line IDs to add to the ITEMS section"
                        ),
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "true (default): evaluate only. false: apply "
                            "when the arithmetic guard passes."
                        ),
                    },
                },
                "required": ["image_id", "receipt_id", "add_line_ids"],
            },
        ),
        Tool(
            name="list_reconciliation_worklist",
            description="""Queue of receipts whose line items fail reconciliation.

Scans RECEIPT_LINE_ITEM rows, groups them by receipt, and keeps the
receipts whose receipt-level status matches `status` (a receipt is
"mismatch" when any of its items is mismatch, etc.). Optionally filters
by case-insensitive merchant substring. For each receipt it returns
image_id, receipt_id, merchant, item count, items_sum (non-discount),
subtotal (the reconcile baseline: printed subtotal, else
grand_total - tax) and delta — sorted by |delta| descending, so the
worst arithmetic failures come first.

status="mismatch" (the default) is the repair queue, so it also lists,
each with a queue_reason:
- "flagged": receipts whose line items were flagged known bad with
  set_receipt_fact(field="line_items_review"), whatever their
  arithmetic, with the review_reason; these come first.
- "near-wide": near receipts whose gap exceeds max($0.10, 5% of the
  baseline) — a whole missing item on a small receipt still grades
  "near".

Use this to build a repair queue, then get_receipt_line_items on each
receipt to diagnose, extend_items_section to fix zone-gap cases, and
set_receipt_fact(field="line_items") to state items the extractor
cannot read. Retract the flag (value=null) once a receipt is fixed.""",
            inputSchema={
                "type": "object",
                "properties": {
                    "merchant_name": {
                        "type": "string",
                        "description": (
                            "Optional case-insensitive merchant substring "
                            "filter"
                        ),
                    },
                    "status": {
                        "type": "string",
                        "enum": [
                            "mismatch",
                            "near",
                            "match",
                            "no-baseline",
                        ],
                        "default": "mismatch",
                        "description": (
                            "Receipt-level reconciliation status to list"
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "default": 25,
                        "minimum": 1,
                        "maximum": 100,
                        "description": "Max receipts to return",
                    },
                },
            },
        ),
    ]


def _resegment_contact_sheet(result: Any) -> tuple[str, str] | None:
    if not isinstance(result, dict):
        return None
    url = (result.get("preview_urls") or {}).get("contact_sheet")
    artifact = (result.get("visualizations") or {}).get("contact_sheet") or {}
    if not url:
        return None
    return url, artifact.get("mime_type", "image/jpeg")


def _fetch_mcp_preview(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=15) as response:  # nosec B310
        data = response.read(2_500_001)
    if len(data) > 2_500_000:
        raise ValueError("MCP contact sheet exceeds 2.5 MB")
    return data


@server.call_tool()
async def call_tool(
    name: str,
    arguments: dict,
    *,
    model_activator: ModelActivator | None = None,
) -> list[TextContent | ImageContent]:
    """Handle tool calls."""
    try:
        dynamo_client = get_dynamo_client()
        embed_fn = get_embed_fn() if name in VECTOR_TOOLS else None

        if name == "search_receipts":
            result = await search_receipts_impl(
                embed_fn,
                query=arguments["query"],
                search_type=arguments.get("search_type", "semantic"),
                limit=arguments.get("limit", 20),
            )
        elif name == "get_receipt":
            result = await get_receipt_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
            )
        elif name == "list_merchants":
            result = await list_merchants_impl(dynamo_client)
        elif name == "get_receipts_by_merchant":
            result = await get_receipts_by_merchant_impl(
                dynamo_client,
                merchant_name=arguments["merchant_name"],
            )
        elif name == "search_product_lines":
            result = await search_product_lines_impl(
                embed_fn,
                query=arguments["query"],
                search_type=arguments.get("search_type", "semantic"),
                limit=arguments.get("limit", 100),
            )
        elif name == "get_receipt_summaries":
            result = await get_receipt_summaries_impl(
                dynamo_client,
                merchant_filter=arguments.get("merchant_filter"),
                category_filter=arguments.get("category_filter"),
                start_date=arguments.get("start_date"),
                end_date=arguments.get("end_date"),
                limit=arguments.get("limit", 1000),
            )
        elif name == "list_receipts_missing_fields":
            result = await list_receipts_missing_fields_impl(
                dynamo_client,
                fields=arguments.get("fields"),
                limit=arguments.get("limit", 50),
                cursor=arguments.get("cursor"),
            )
        elif name == "list_categories":
            result = await list_categories_impl(dynamo_client)
        elif name == "label_validation_summary":
            result = await label_validation_summary_impl(dynamo_client)
        elif name == "list_words_by_label":
            result = await list_words_by_label_impl(
                dynamo_client,
                label=arguments["label"],
                status_filter=arguments.get("status_filter"),
                sample_size=arguments.get("sample_size", 50),
            )
        elif name == "validate_word_similarity":
            result = await validate_word_similarity_impl(
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                line_id=arguments["line_id"],
                word_id=arguments["word_id"],
                label=arguments["label"],
            )
        elif name == "similar_labeled_words":
            result = await similar_labeled_words_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                line_id=arguments["line_id"],
                word_id=arguments["word_id"],
                label=arguments["label"],
            )
        elif name == "update_word_label":
            result = await update_word_label_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                line_id=arguments["line_id"],
                word_id=arguments["word_id"],
                label=arguments["label"],
                new_status=arguments["new_status"],
                reasoning=arguments.get("reasoning"),
            )
        elif name == "batch_update_word_labels":
            result = await batch_update_word_labels_impl(
                dynamo_client,
                updates=arguments["updates"],
                label_proposed_by=arguments["label_proposed_by"],
                expected_old_status=arguments.get(
                    "expected_old_status", "VALID"
                ),
                dry_run=arguments.get("dry_run", True),
            )
        elif name == "merge_receipts":
            result = await merge_receipts_impl(
                image_id=arguments["image_id"],
                receipt_ids=arguments["receipt_ids"],
                dry_run=arguments.get("dry_run", True),
            )
        elif name == "plan_receipt_resegmentation":
            result = await plan_receipt_resegmentation_impl(arguments)
        elif name == "get_receipt_resegmentation_plan":
            result = await get_receipt_resegmentation_plan_impl(
                plan_id=arguments["plan_id"],
                revision=arguments.get("revision"),
                job_id=arguments.get("job_id"),
            )
        elif name == "revise_receipt_resegmentation_plan":
            result = await revise_receipt_resegmentation_plan_impl(arguments)
        elif name == "apply_receipt_resegmentation":
            result = await apply_receipt_resegmentation_impl(
                plan_id=arguments["plan_id"],
                plan_hash=arguments["plan_hash"],
                synchronous=arguments.get("synchronous", False),
            )
        elif name == "get_receipt_words":
            result = await get_receipt_words_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                line_id=arguments.get("line_id"),
            )
        elif name == "find_places":
            result = await find_places_impl(
                query=arguments.get("query"),
                phone=arguments.get("phone"),
                address=arguments.get("address"),
            )
        elif name == "set_receipt_place":
            result = await set_receipt_place_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                merchant_name=arguments["merchant_name"],
                place_id=arguments.get("place_id"),
                formatted_address=arguments.get("formatted_address"),
                phone_number=arguments.get("phone_number"),
                reasoning=arguments.get("reasoning"),
                confidence=arguments.get("confidence", 1.0),
                validation_status=arguments.get(
                    "validation_status", "MATCHED"
                ),
            )
        elif name == "fix_place":
            result = await fix_place_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                reason=arguments["reason"],
            )
        elif name == "create_word_label":
            result = await create_word_label_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                line_id=arguments["line_id"],
                word_id=arguments["word_id"],
                label=arguments["label"],
                reasoning=arguments["reasoning"],
                consolidated_from=arguments.get("consolidated_from"),
                validation_status=arguments.get("validation_status", "VALID"),
            )
        elif name == "compute_reocr_region":
            result = await compute_reocr_region_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                line_ids=arguments["line_ids"],
                padding=arguments.get("padding", 0.05),
            )
        elif name == "trigger_reocr":
            result = await trigger_reocr_impl(
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                reocr_region=arguments["reocr_region"],
                reocr_reason=arguments.get("reocr_reason", "manual_trigger"),
                strategy=arguments.get("strategy"),
                mechanism=arguments.get("mechanism"),
            )
        elif name == "list_recent_uploads":
            result = await list_recent_uploads_impl(
                dynamo_client,
                limit=arguments.get("limit", 10),
            )
        elif name == "get_receipt_image_url":
            result = await get_receipt_image_url_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
            )
        elif name == "delete_image":
            result = await delete_image_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                dry_run=arguments.get("dry_run", True),
            )
        elif name == "delete_receipt":
            result = await delete_receipt_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                dry_run=arguments.get("dry_run", True),
            )
        elif name == "get_receipt_sections":
            result = await get_receipt_sections_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
            )
        elif name == "update_section_status":
            result = await update_section_status_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                section_type=arguments["section_type"],
                validation_status=arguments["validation_status"],
            )
        elif name == "create_receipt_section":
            result = await create_receipt_section_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                section_type=arguments["section_type"],
                line_ids=arguments["line_ids"],
                validation_status=arguments.get("validation_status", "VALID"),
                model_source=arguments.get(
                    "model_source", "mcp-claude-review"
                ),
            )
        elif name == "delete_receipt_section":
            result = await delete_receipt_section_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                section_type=arguments["section_type"],
            )
        elif name == "get_receipt_line_items":
            result = await get_receipt_line_items_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
            )
        elif name == "confirm_product_alias":
            result = await confirm_product_alias_impl(
                dynamo_client,
                merchant_slug=arguments["merchant_slug"],
                kind=arguments["kind"],
                text=arguments["text"],
                product_id=arguments["product_id"],
                product_revision=arguments["product_revision"],
                expected_alias_revision=arguments.get(
                    "expected_alias_revision"
                ),
            )
        elif name == "reject_product_alias":
            result = await reject_product_alias_impl(
                dynamo_client,
                merchant_slug=arguments["merchant_slug"],
                kind=arguments["kind"],
                text=arguments["text"],
                expected_alias_revision=arguments.get(
                    "expected_alias_revision"
                ),
                status=arguments.get("status", "rejected"),
            )
        elif name == "set_receipt_fact":
            result = await set_receipt_fact_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                field=arguments["field"],
                value=arguments["value"],
                reference=arguments["reference"],
                expected_revision=arguments["expected_revision"],
            )
        elif name == "get_receipt_fact_override":
            result = await get_receipt_fact_override_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
            )
        elif name == "recompute_receipt_summary":
            result = await recompute_receipt_summary_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                dry_run=arguments.get("dry_run", True),
            )
        elif name == "extend_items_section":
            result = await extend_items_section_impl(
                dynamo_client,
                image_id=arguments["image_id"],
                receipt_id=arguments["receipt_id"],
                add_line_ids=arguments["add_line_ids"],
                dry_run=arguments.get("dry_run", True),
            )
        elif name == "list_reconciliation_worklist":
            result = await list_reconciliation_worklist_impl(
                dynamo_client,
                merchant_name=arguments.get("merchant_name"),
                status=arguments.get("status", "mismatch"),
                limit=arguments.get("limit", 25),
            )
        elif name == "list_training_jobs":
            result = await list_training_jobs_impl(
                dynamo_client,
                limit=arguments.get("limit", 20),
                status_filter=arguments.get("status_filter"),
            )
        elif name == "get_training_metrics":
            result = await get_training_metrics_impl(
                dynamo_client,
                job_name=arguments["job_name"],
            )
        elif name == "get_active_model":
            result = await get_active_model_impl(dynamo_client)
        elif name == "set_active_model":
            activate_model = model_activator or set_active_model_impl
            result = await activate_model(dynamo_client, arguments["job_name"])
        elif name == "get_label_distribution":
            result = await get_label_distribution_impl(dynamo_client)
        elif name == "analytics_traffic":
            result = await analytics_traffic_impl(
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
            )
        elif name == "analytics_sessions":
            result = await analytics_sessions_impl(
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
                humans_only=arguments.get("humans_only", True),
                limit=arguments.get("limit", 50),
            )
        elif name == "analytics_recent":
            result = await analytics_recent_impl(
                hours=arguments.get("hours", 6),
                humans_only=arguments.get("humans_only", True),
                limit=arguments.get("limit", 50),
            )
        elif name == "analytics_top":
            result = await analytics_top_impl(
                dimension=arguments["dimension"],
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
                limit=arguments.get("limit", 15),
                humans_only=arguments.get("humans_only", True),
            )
        elif name == "analytics_ip":
            result = await analytics_ip_impl(
                ip=arguments["ip"],
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
            )
        elif name == "analytics_query":
            result = await analytics_query_impl(sql=arguments["sql"])
        elif name == "analytics_ga":
            result = await analytics_ga_impl(
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
            )
        elif name == "analytics_reconcile":
            result = await analytics_reconcile_impl(
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
            )
        elif name == "analytics_github":
            result = await analytics_github_impl(
                start_date=arguments["start_date"],
                end_date=arguments["end_date"],
            )
        else:
            result = {"error": f"Unknown tool: {name}"}

        content: list[TextContent | ImageContent] = [
            TextContent(type="text", text=json.dumps(result, indent=2))
        ]
        if name in {
            "plan_receipt_resegmentation",
            "get_receipt_resegmentation_plan",
            "revise_receipt_resegmentation_plan",
        }:
            contact_sheet = _resegment_contact_sheet(result)
            if contact_sheet:
                try:
                    image_bytes = await asyncio.to_thread(
                        _fetch_mcp_preview, contact_sheet[0]
                    )
                    content.append(
                        ImageContent(
                            type="image",
                            data=base64.b64encode(image_bytes).decode("ascii"),
                            mimeType=contact_sheet[1],
                        )
                    )
                except Exception:
                    logger.warning(
                        "Unable to attach re-segmentation contact sheet",
                        exc_info=True,
                    )
        return content

    except Exception as e:
        logger.exception("Tool error")
        return [TextContent(type="text", text=json.dumps({"error": str(e)}))]


async def search_receipts_impl(
    embed_fn,
    query: str,
    search_type: str,
    limit: int,
    vector_client=None,
) -> dict:
    """Search for receipts.

    The semantic mode retrieves through the VectorSearchClient seam
    (``vector_client`` is a test-injection override). The retired
    substring/label modes answer with a structured "unavailable" result.
    """
    try:
        if search_type == "semantic":
            query_embeddings = embed_fn([query])

            if not query_embeddings or not query_embeddings[0]:
                return {"error": "Failed to generate embedding"}

            # Imported lazily: the server must stay importable without
            # the embeddings stack.
            from receipt_embeddings.service_limits import (
                LINE_INDEX,
                MAX_SEARCH_RESULTS,
            )

            client = (
                vector_client
                if vector_client is not None
                else get_vector_search_client()
            )
            # limit*2 is trimmed to the 100-result SearchVectors cap
            # (spec section 3.5b).
            neighbors = client.search(
                query_embeddings[0],
                index=LINE_INDEX,
                top_k=max(1, min(limit * 2, MAX_SEARCH_RESULTS)),
            )

            unique_receipts = {}
            for neighbor in neighbors:
                meta = neighbor.metadata
                key = (meta.get("image_id"), meta.get("receipt_id"))
                similarity = max(0.0, 1.0 - neighbor.distance)

                if key not in unique_receipts:
                    unique_receipts[key] = {
                        "image_id": meta.get("image_id"),
                        "receipt_id": meta.get("receipt_id"),
                        "matched_text": str(meta.get("text", ""))[:100],
                        "similarity": round(similarity, 3),
                    }

            sorted_results = sorted(
                unique_receipts.values(),
                key=lambda x: x.get("similarity", 0),
                reverse=True,
            )[:limit]

            return {
                "search_type": "semantic",
                "query": query,
                "unique_receipts": len(sorted_results),
                "results": sorted_results,
            }

        return _mode_unavailable(search_type, query)

    except Exception as e:
        return {"error": str(e)}


async def get_receipt_impl(
    dynamo_client, image_id: str, receipt_id: int
) -> dict:
    """Get full receipt details."""
    import statistics

    try:
        details = dynamo_client.get_receipt_details(image_id, receipt_id)

        # Get merchant
        merchant = "Unknown"
        if details.place:
            merchant = details.place.merchant_name or "Unknown"

        # Build label lookup
        labels_by_word: dict[tuple[int, int], list] = defaultdict(list)
        for label in details.labels:
            key = (label.line_id, label.word_id)
            labels_by_word[key].append(label)

        def get_valid_label(line_id: int, word_id: int) -> Optional[str]:
            history = labels_by_word.get((line_id, word_id), [])
            valid = [lb for lb in history if lb.validation_status == "VALID"]
            if valid:
                valid.sort(
                    key=lambda lb: str(lb.timestamp_added), reverse=True
                )
                return valid[0].label
            return None

        # Build word contexts
        word_contexts = []
        for word in details.words:
            centroid = word.calculate_centroid()
            label = get_valid_label(word.line_id, word.word_id)
            word_contexts.append(
                {
                    "word": word,
                    "label": label,
                    "y": centroid[1],
                    "x": centroid[0],
                    "text": word.text,
                }
            )

        if not word_contexts:
            return {
                "image_id": image_id,
                "receipt_id": receipt_id,
                "merchant": merchant,
                "formatted_receipt": "(empty receipt)",
                "amounts": [],
            }

        # Sort by y descending (top first)
        sorted_words = sorted(word_contexts, key=lambda w: -w["y"])

        # Group into visual lines
        heights = [
            w["word"].bounding_box.get("height", 0.02)
            for w in sorted_words
            if w["word"].bounding_box.get("height")
        ]
        y_tolerance = (
            max(0.01, statistics.median(heights) * 0.75) if heights else 0.015
        )

        visual_lines = []
        current_line = [sorted_words[0]]
        current_y = sorted_words[0]["y"]

        for w in sorted_words[1:]:
            if abs(w["y"] - current_y) <= y_tolerance:
                current_line.append(w)
                current_y = sum(c["y"] for c in current_line) / len(
                    current_line
                )
            else:
                current_line.sort(key=lambda c: c["x"])
                visual_lines.append(current_line)
                current_line = [w]
                current_y = w["y"]

        current_line.sort(key=lambda c: c["x"])
        visual_lines.append(current_line)

        # Format as text with inline labels, showing DynamoDB line_id ranges
        formatted_lines = []
        for line in visual_lines:
            line_parts = []
            for w in line:
                if w["label"]:
                    line_parts.append(f"{w['text']}[{w['label']}]")
                else:
                    line_parts.append(w["text"])
            # Show DynamoDB line_id range for this visual line
            line_ids = sorted({w["word"].line_id for w in line})
            if len(line_ids) == 1:
                prefix = f"(line {line_ids[0]})"
            elif line_ids[-1] - line_ids[0] + 1 == len(line_ids):
                prefix = f"(lines {line_ids[0]}-{line_ids[-1]})"
            else:
                prefix = f"(lines {','.join(str(lid) for lid in line_ids)})"
            formatted_lines.append(f"{prefix}: {' '.join(line_parts)}")

        formatted_receipt = "\n".join(formatted_lines)

        # Extract amounts. parse_receipt_amount accepts the accounting
        # negatives return receipts print ("$16.25-" trailing minus,
        # parenthesized, leading minus) that a bare float() rejects, so
        # refunds stay visible to spend aggregation. TIP is a money
        # label like the others and must surface here too.
        from receipt_dynamo.amounts import parse_receipt_amount

        amounts = []
        currency_labels = [
            "TAX",
            "SUBTOTAL",
            "GRAND_TOTAL",
            "LINE_TOTAL",
            "UNIT_PRICE",
            "TIP",
        ]
        for w in sorted_words:
            if w["label"] in currency_labels:
                amount = parse_receipt_amount(w["text"])
                if amount is not None:
                    amounts.append(
                        {
                            "label": w["label"],
                            "text": w["text"],
                            "amount": amount,
                        }
                    )

        return {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "merchant": merchant,
            "formatted_receipt": formatted_receipt,
            "amounts": amounts,
        }

    except Exception as e:
        return {"error": str(e)}


async def list_merchants_impl(dynamo_client) -> dict:
    """List all merchants with receipt counts."""
    try:
        # Paginate through all ReceiptPlace records
        merchant_counts: dict[str, int] = defaultdict(int)
        last_key = None

        while True:
            places, last_key = dynamo_client.list_receipt_places(
                limit=1000,
                last_evaluated_key=last_key,
            )

            for place in places:
                merchant_counts[place.merchant_name] += 1

            if last_key is None:
                break

        # Sort by count descending
        sorted_merchants = sorted(
            merchant_counts.items(),
            key=lambda x: x[1],
            reverse=True,
        )

        return {
            "total_merchants": len(sorted_merchants),
            "merchants": [
                {"merchant": name, "receipt_count": count}
                for name, count in sorted_merchants
            ],
        }

    except Exception as e:
        logger.exception("Error listing merchants")
        return {"error": str(e)}


async def get_receipts_by_merchant_impl(
    dynamo_client,
    merchant_name: str,
) -> dict:
    """Get all receipt IDs for a specific merchant."""
    try:
        # Paginate through all receipts for this merchant
        all_places = []
        last_key = None

        while True:
            places, last_key = dynamo_client.get_receipt_places_by_merchant(
                merchant_name=merchant_name,
                limit=1000,
                last_evaluated_key=last_key,
            )
            all_places.extend(places)

            if last_key is None:
                break

        # Return compact list - just the IDs needed to call get_receipt
        receipts = [[place.image_id, place.receipt_id] for place in all_places]

        return {
            "merchant": merchant_name,
            "count": len(receipts),
            "receipts": receipts,  # [[image_id, receipt_id], ...]
        }

    except Exception as e:
        logger.exception("Error getting receipts by merchant")
        return {"error": str(e)}


async def search_product_lines_impl(
    embed_fn,
    query: str,
    search_type: str,
    limit: int,
    vector_client=None,
) -> dict:
    """Search for product lines and extract prices for spending analysis.

    Semantic (embedding-based) search only; the retired substring mode
    answers with a structured "unavailable" result. Results exclude
    sections that never hold products (totals, payment, footer, ...);
    rows with no section_label are kept, because on under-sectioned
    receipts those are the product lines.
    """
    import re

    from receipt_embeddings.section_labels import NON_ITEM_SECTION_LABELS

    try:
        # Extract price from text (e.g., "RAW WHOLE MILK 17.99" -> 17.99)
        def extract_price(text: str) -> Optional[float]:
            matches = re.findall(r"\d+\.\d{2}", text)
            if matches:
                return float(matches[-1])  # Last match is usually the price
            return None

        if search_type == "semantic":
            # Semantic search using embeddings via the vector seam
            query_embeddings = embed_fn([query])

            if not query_embeddings or not query_embeddings[0]:
                return {"error": "Failed to generate embedding"}

            # Imported lazily: the server must stay importable without
            # the embeddings stack.
            from receipt_embeddings.service_limits import (
                LINE_INDEX,
                MAX_SEARCH_RESULTS,
            )

            client = (
                vector_client
                if vector_client is not None
                else get_vector_search_client()
            )
            # limit*3 is trimmed to the 100-result SearchVectors cap
            # (spec section 3.5b).
            neighbors = client.search(
                query_embeddings[0],
                index=LINE_INDEX,
                top_k=max(1, min(limit * 3, MAX_SEARCH_RESULTS)),
            )

            if not neighbors:
                return {
                    "query": query,
                    "search_type": "semantic",
                    "total_matches": 0,
                    "items": [],
                }

            # Process semantic results with similarity scores
            items = []
            seen = set()
            # The seam takes equality filters only, so non-item sections
            # are excluded after retrieval. Rows with no section label
            # stay (under-sectioned receipts).
            non_item_sections = set(NON_ITEM_SECTION_LABELS)

            for neighbor in neighbors:
                meta = neighbor.metadata
                section = meta.get("section_label") or meta.get("section_type")
                if section in non_item_sections:
                    continue
                text = str(meta.get("text", ""))
                image_id = meta.get("image_id")
                receipt_id = meta.get("receipt_id")

                # Dedupe
                key = (image_id, receipt_id, text)
                if key in seen:
                    continue
                seen.add(key)

                similarity = max(0.0, 1.0 - neighbor.distance)

                # Skip low similarity results
                if similarity < 0.25:
                    continue

                # DynamoDB line-embedding items never carry a
                # label_LINE_TOTAL flag, so the field is honestly
                # "unknown" when the metadata lacks it rather than a
                # false False (E3 review P2-5).
                has_line_total = meta.get("label_LINE_TOTAL", "unknown")
                price = extract_price(text)

                items.append(
                    {
                        "text": text,
                        "price": price,
                        "similarity": round(similarity, 3),
                        "has_price_label": has_line_total,
                        "merchant": meta.get("merchant_name", "Unknown"),
                        "image_id": image_id,
                        "receipt_id": receipt_id,
                    }
                )

            # Sort by similarity descending
            items.sort(key=lambda x: -x.get("similarity", 0))
            items = items[:limit]

            # Calculate total for items that have prices
            total = sum(
                item["price"] for item in items if item["price"] is not None
            )

            return {
                "query": query,
                "search_type": "semantic",
                "total_matches": len(neighbors),
                "unique_items": len(items),
                "items": items,
                "raw_total": round(total, 2),
                "note": "Semantic search finds conceptually similar items. Review relevance before summing prices.",
            }

        return _mode_unavailable(search_type, query)

    except Exception as e:
        logger.exception("Error searching product lines")
        return {"error": str(e)}


async def get_receipt_summaries_impl(
    dynamo_client,
    merchant_filter: Optional[str] = None,
    category_filter: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 1000,
) -> dict:
    """Get pre-computed summaries for all receipts from DynamoDB.

    Reads ReceiptSummaryRecord from DynamoDB (pre-computed totals, tax, dates).
    Supports filtering by merchant name, category (from Google Places), and date range.
    """
    from datetime import datetime

    try:
        # Parse date filters
        start_dt = None
        end_dt = None
        if start_date:
            try:
                start_dt = datetime.fromisoformat(
                    start_date.replace("Z", "+00:00")
                ).date()
            except ValueError:
                return {
                    "error": f"Invalid start_date format: '{start_date}'. Use ISO format (e.g., 2024-01-15)."
                }
        if end_date:
            try:
                end_dt = datetime.fromisoformat(
                    end_date.replace("Z", "+00:00")
                ).date()
            except ValueError:
                return {
                    "error": f"Invalid end_date format: '{end_date}'. Use ISO format (e.g., 2024-01-15)."
                }

        if start_dt and end_dt and start_dt > end_dt:
            return {"error": "start_date must be on or before end_date"}

        # Load all summaries from DynamoDB (pre-computed)
        all_summaries = []
        last_key = None
        while True:
            records, last_key = dynamo_client.list_receipt_summaries(
                limit=1000,
                last_evaluated_key=last_key,
            )
            all_summaries.extend(records)
            if last_key is None:
                break

        # Load ReceiptPlace records to get merchant categories (always needed for output)
        places_by_key: dict[str, Any] = {}
        last_key = None
        while True:
            places, last_key = dynamo_client.list_receipt_places(
                limit=1000,
                last_evaluated_key=last_key,
            )
            for place in places:
                key = f"{place.image_id}_{place.receipt_id}"
                places_by_key[key] = place
            if last_key is None:
                break

        # Filter in memory
        filtered = []
        for record in all_summaries:
            # Get place info for this receipt
            key = f"{record.image_id}_{record.receipt_id}"
            place = places_by_key.get(key)
            merchant_category = place.merchant_category if place else ""

            # Merchant filter
            if merchant_filter:
                if not record.merchant_name:
                    continue
                if merchant_filter.lower() not in record.merchant_name.lower():
                    continue

            # Category filter (partial match on category or types)
            if category_filter:
                category_match = False
                if (
                    merchant_category
                    and category_filter.lower() in merchant_category.lower()
                ):
                    category_match = True
                # Also check merchant_types list
                if place and place.merchant_types:
                    for t in place.merchant_types:
                        if category_filter.lower() in t.lower():
                            category_match = True
                            break
                if not category_match:
                    continue

            # Date filters use the receipt's calendar date, inclusively:
            # the printed date, else the matched bank transaction date.
            # Unknown dates cannot establish membership in a requested range.
            if start_dt or end_dt:
                if record.effective_date is None:
                    continue
                receipt_date = record.effective_date.date()
                if start_dt and receipt_date < start_dt:
                    continue
                if end_dt and receipt_date > end_dt:
                    continue

            # Build output dict with category info
            summary_dict = record.to_dict()
            summary_dict["merchant_category"] = merchant_category
            filtered.append(summary_dict)

            if len(filtered) >= limit:
                break

        # Calculate aggregates
        total_spending = sum(s["grand_total"] or 0 for s in filtered)
        total_tax = sum(s["tax"] or 0 for s in filtered)
        total_tip = sum(s["tip"] or 0 for s in filtered)
        receipts_with_totals = sum(1 for s in filtered if s["grand_total"])

        return {
            "count": len(filtered),
            "total_spending": round(total_spending, 2),
            "total_tax": round(total_tax, 2),
            "total_tip": round(total_tip, 2),
            "receipts_with_totals": receipts_with_totals,
            "average_receipt": (
                round(total_spending / receipts_with_totals, 2)
                if receipts_with_totals > 0
                else None
            ),
            "filters": {
                "merchant": merchant_filter,
                "category": category_filter,
                "start_date": start_date,
                "end_date": end_date,
            },
            "summaries": filtered,
        }

    except Exception as e:
        logger.exception("Error getting receipt summaries")
        return {"error": str(e)}


MISSING_FIELD_CHOICES = ("date", "merchant_name", "line_merchant")


def _encode_summary_cursor(
    last_evaluated_key: Optional[dict],
) -> Optional[str]:
    """Opaque page token wrapping the summary listing's own cursor."""
    if not last_evaluated_key:
        return None
    payload = json.dumps(last_evaluated_key, sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _decode_summary_cursor(cursor: Optional[str]) -> Optional[dict]:
    """Inverse of _encode_summary_cursor; ValueError on a foreign token."""
    if cursor is None or cursor == "":
        return None
    if not isinstance(cursor, str):
        raise ValueError("cursor must be a string")
    try:
        key = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
    except ValueError as exc:
        raise ValueError(
            "cursor is not a next_cursor token from this tool"
        ) from exc
    if not isinstance(key, dict) or not key:
        raise ValueError("cursor is not a next_cursor token from this tool")
    return key


async def list_receipts_missing_fields_impl(
    dynamo_client,
    fields: Optional[list[str]],
    limit: int = 50,
    cursor: Optional[str] = None,
) -> dict:
    """Read-only worklist of receipts missing a date, a merchant, or line
    merchants.

    Walks ReceiptSummaryRecord pages through
    ``DynamoClient.list_receipt_summaries`` and carries its
    ``last_evaluated_key`` as the page token, so no receipt is skipped or
    repeated across pages. ``limit`` bounds the summaries examined per
    page, not the receipts reported. Never writes.
    """
    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError

    try:
        if isinstance(fields, str):
            fields = [fields]
        if not isinstance(fields, list) or not fields:
            return {
                "error": (
                    "fields must be a non-empty list drawn from "
                    f"{list(MISSING_FIELD_CHOICES)}"
                )
            }
        unknown = [f for f in fields if f not in MISSING_FIELD_CHOICES]
        if unknown:
            return {
                "error": (
                    f"Unknown fields {unknown}; choose from "
                    f"{list(MISSING_FIELD_CHOICES)}"
                )
            }
        wanted = [f for f in MISSING_FIELD_CHOICES if f in fields]
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 1000
        ):
            return {"error": "limit must be an integer between 1 and 1000"}
        try:
            start_key = _decode_summary_cursor(cursor)
        except ValueError as exc:
            return {"error": str(exc)}

        records, last_key = dynamo_client.list_receipt_summaries(
            limit=limit, last_evaluated_key=start_key
        )

        receipts = []
        for record in records:
            merchant = record.merchant_name
            has_merchant = isinstance(merchant, str) and bool(merchant.strip())
            missing = []
            effective_date = record.effective_date
            if "date" in wanted and effective_date is None:
                missing.append("date")
            if "merchant_name" in wanted and not has_merchant:
                missing.append("merchant_name")
            line_count = None
            lines_missing_merchant = None
            if "line_merchant" in wanted:
                try:
                    rows = dynamo_client.get_receipt_line_items_from_receipt(
                        record.image_id, record.receipt_id
                    )
                except EntityNotFoundError:
                    rows = []
                line_count = len(rows)
                lines_missing_merchant = sum(
                    1
                    for row in rows
                    if not str(
                        getattr(row, "merchant_name", None) or ""
                    ).strip()
                )
                if lines_missing_merchant:
                    missing.append("line_merchant")
            if not missing:
                continue
            entry = {
                "image_id": record.image_id,
                "receipt_id": record.receipt_id,
                "merchant_name": merchant,
                "date": (
                    effective_date.isoformat() if effective_date else None
                ),
                "date_source": record.date_source,
                "grand_total": record.grand_total,
                "item_count": record.item_count,
                "missing_fields": missing,
            }
            if "line_merchant" in wanted:
                entry["line_count"] = line_count
                entry["lines_missing_merchant"] = lines_missing_merchant
            receipts.append(entry)

        return {
            "fields": wanted,
            "scanned": len(records),
            "count": len(receipts),
            "receipts": receipts,
            "next_cursor": _encode_summary_cursor(last_key),
        }

    except Exception as e:
        logger.exception("Error listing receipts missing fields")
        return {"error": str(e)}


async def list_categories_impl(dynamo_client) -> dict:
    """List all merchant categories with receipt counts."""
    try:
        # Paginate through all ReceiptPlace records
        category_counts: dict[str, int] = defaultdict(int)
        last_key = None

        while True:
            places, last_key = dynamo_client.list_receipt_places(
                limit=1000,
                last_evaluated_key=last_key,
            )

            for place in places:
                if place.merchant_category:
                    category_counts[place.merchant_category] += 1

            if last_key is None:
                break

        # Sort by count descending
        sorted_categories = sorted(
            category_counts.items(),
            key=lambda x: x[1],
            reverse=True,
        )

        return {
            "total_categories": len(sorted_categories),
            "categories": [
                {"category": cat, "receipt_count": count}
                for cat, count in sorted_categories
            ],
        }

    except Exception as e:
        logger.exception("Error listing categories")
        return {"error": str(e)}


async def label_validation_summary_impl(dynamo_client) -> dict:
    """Get validation status counts for all core labels."""
    from receipt_dynamo.constants import CORE_LABELS

    try:
        summary: dict[str, dict[str, int]] = {}

        for label in CORE_LABELS:
            counts: dict[str, int] = defaultdict(int)
            last_key = None

            while True:
                records, last_key = (
                    dynamo_client.get_receipt_word_labels_by_label(
                        label=label,
                        limit=1000,
                        last_evaluated_key=last_key,
                    )
                )

                for record in records:
                    status = (
                        getattr(record, "validation_status", None) or "NONE"
                    )
                    counts[status] += 1

                if last_key is None:
                    break

            total = sum(counts.values())
            summary[label] = {
                "VALID": counts.get("VALID", 0),
                "INVALID": counts.get("INVALID", 0),
                "PENDING": counts.get("PENDING", 0),
                "NEEDS_REVIEW": counts.get("NEEDS_REVIEW", 0),
                "NONE": counts.get("NONE", 0),
                "total": total,
            }

        return {"labels": summary}

    except Exception as e:
        logger.exception("Error getting label validation summary")
        return {"error": str(e)}


async def list_words_by_label_impl(
    dynamo_client,
    label: str,
    status_filter: Optional[str] = None,
    sample_size: int = 50,
) -> dict:
    """List a sample of words for a specific label, optionally filtered by status."""
    try:
        all_words = []
        total = 0
        last_key = None

        while True:
            records, last_key = dynamo_client.get_receipt_word_labels_by_label(
                label=label,
                limit=1000,
                last_evaluated_key=last_key,
            )

            for record in records:
                status = getattr(record, "validation_status", None) or "NONE"
                if status_filter and status != status_filter:
                    continue
                total += 1
                if len(all_words) < sample_size:
                    all_words.append(record)

            if last_key is None:
                break

        sample = all_words

        words = []
        for record in sample:
            words.append(
                {
                    "text": getattr(record, "text", ""),
                    "validation_status": getattr(
                        record, "validation_status", None
                    )
                    or "NONE",
                    "image_id": record.image_id,
                    "receipt_id": record.receipt_id,
                    "line_id": record.line_id,
                    "word_id": record.word_id,
                    "label_proposed_by": getattr(
                        record, "label_proposed_by", None
                    ),
                }
            )

        return {
            "label": label,
            "status_filter": status_filter,
            "total": total,
            "sample_size": len(words),
            "words": words,
        }

    except Exception as e:
        logger.exception("Error listing words by label")
        return {"error": str(e)}


async def validate_word_similarity_impl(
    image_id: str,
    receipt_id: int,
    line_id: int,
    word_id: int,
    label: str,
) -> dict:
    """Deprecated: point callers at similar_labeled_words.

    The old implementation filtered the words collection on label_{NAME}
    metadata keys the embedding writer never wrote (see the read-path
    inventory), so both polarity queries matched zero records and every
    call returned empty evidence with confidence 0.0. Rather than keep
    returning silently-empty results, answer with a deprecation pointer
    to the working search-then-join replacement.
    """
    return {
        "deprecated": True,
        "error_type": "deprecated_tool",
        "replacement": "similar_labeled_words",
        "message": (
            "validate_word_similarity is retired: its label_{X} metadata "
            "filters matched zero records (the words index never carried "
            "those keys), so it always returned empty evidence. Call "
            "similar_labeled_words with the same ids plus the candidate "
            "label for working similarity evidence."
        ),
        "word": {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "line_id": line_id,
            "word_id": word_id,
            "label": label,
        },
    }


async def similar_labeled_words_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    line_id: int,
    word_id: int,
    label: str,
    vector_client=None,
) -> dict:
    """Search-then-join similarity evidence for a candidate word label.

    Reads the word's stored vector (GetItem; no OpenAI call), searches
    validated word embeddings, joins the neighbors' ReceiptWordLabel
    rows, and returns evidence for/against with each neighbor's
    reasoning and provenance (spec section 3.7). Degrades to structured
    answers on a missing vector or backend failure.
    """
    # Imported lazily so the server stays importable without the
    # embeddings stack (tests stub only what a test exercises).
    from receipt_embeddings.label_consensus import similar_labeled_words

    try:
        if vector_client is None:
            vector_client = get_vector_search_client()
        target_merchant = None
        try:
            place = dynamo_client.get_receipt_place(image_id, receipt_id)
            target_merchant = getattr(place, "merchant_name", None)
        except Exception:  # noqa: BLE001 - merchant boost is optional
            target_merchant = None
        return similar_labeled_words(
            vector_client,
            dynamo_client.get_receipt_word_labels,
            image_id=image_id,
            receipt_id=receipt_id,
            line_id=line_id,
            word_id=word_id,
            label=label,
            target_merchant=target_merchant,
        )
    except Exception as e:
        logger.exception("Error collecting similar labeled words")
        return {"error": str(e)}


async def update_word_label_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    line_id: int,
    word_id: int,
    label: str,
    new_status: str,
    reasoning: Optional[str] = None,
) -> dict:
    """Update the validation_status of a ReceiptWordLabel record."""
    from receipt_dynamo.constants import ValidationStatus
    from receipt_dynamo.entities.receipt_word_label import ReceiptWordLabel

    try:
        # Validate new_status against the enum
        try:
            ValidationStatus(new_status)
        except ValueError:
            valid = [s.value for s in ValidationStatus]
            return {
                "error": f"Invalid status '{new_status}'. Must be one of: {valid}"
            }

        # Fetch existing record
        existing = dynamo_client.get_receipt_word_label(
            image_id=image_id,
            receipt_id=receipt_id,
            line_id=line_id,
            word_id=word_id,
            label=label,
        )

        # Use provided reasoning or keep existing
        final_reasoning = (
            reasoning if reasoning is not None else existing.reasoning
        )

        # Build updated entity (triggers __post_init__ validation)
        updated = ReceiptWordLabel(
            image_id=existing.image_id,
            receipt_id=existing.receipt_id,
            line_id=existing.line_id,
            word_id=existing.word_id,
            label=existing.label,
            reasoning=final_reasoning,
            timestamp_added=existing.timestamp_added,
            validation_status=new_status,
            label_proposed_by="mcp-claude-review",
            label_consolidated_from=existing.label_consolidated_from,
        )

        # Write back (condition: record must already exist)
        dynamo_client.update_receipt_word_label(updated)

        return {
            "success": True,
            "image_id": image_id,
            "receipt_id": receipt_id,
            "line_id": line_id,
            "word_id": word_id,
            "label": label,
            "old_status": getattr(existing, "validation_status", None)
            or "NONE",
            "new_status": new_status,
            "reasoning": final_reasoning,
            "label_proposed_by": "mcp-claude-review",
        }

    except Exception as e:
        logger.exception("Error updating word label")
        return {"error": str(e)}


async def batch_update_word_labels_impl(
    dynamo_client,
    updates: list[dict[str, Any]],
    label_proposed_by: str,
    expected_old_status: str = "VALID",
    dry_run: bool = True,
) -> dict:
    """Apply guarded batch label transitions through the shared helper."""
    from receipt_dynamo.data.batch_label_update import (
        batch_update_word_labels,
    )

    try:
        return batch_update_word_labels(
            dynamo_client,
            updates,
            label_proposed_by=label_proposed_by,
            expected_old_status=expected_old_status,
            dry_run=dry_run,
        )
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        logger.exception("Error batch-updating word labels")
        return {"error": str(e)}


async def get_receipt_words_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    line_id: Optional[int] = None,
) -> dict:
    """Get all words for a receipt with their coordinates and labels."""
    try:
        details = dynamo_client.get_receipt_details(image_id, receipt_id)

        # Build label lookup: (line_id, word_id) -> list of labels
        labels_by_word: dict[tuple[int, int], list] = defaultdict(list)
        for label in details.labels:
            labels_by_word[(label.line_id, label.word_id)].append(
                {
                    "label": label.label,
                    "validation_status": getattr(
                        label, "validation_status", None
                    )
                    or "NONE",
                    "label_proposed_by": getattr(
                        label, "label_proposed_by", None
                    ),
                }
            )

        # Build word list
        words = []
        for word in sorted(
            details.words, key=lambda w: (w.line_id, w.word_id)
        ):
            if line_id is not None and word.line_id != line_id:
                continue
            word_labels = labels_by_word.get((word.line_id, word.word_id), [])
            words.append(
                {
                    "line_id": word.line_id,
                    "word_id": word.word_id,
                    "text": word.text,
                    "labels": word_labels if word_labels else None,
                }
            )

        return {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "line_id_filter": line_id,
            "word_count": len(words),
            "words": words,
        }

    except Exception as e:
        logger.exception("Error getting receipt words")
        return {"error": str(e)}


async def create_word_label_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    line_id: int,
    word_id: int,
    label: str,
    reasoning: str,
    consolidated_from: Optional[str] = None,
    validation_status: str = "VALID",
) -> dict:
    """Create a new ReceiptWordLabel record in DynamoDB.

    validation_status defaults to VALID (a human-reviewed label via MCP). Pass
    PENDING for machine-propagated rows (e.g. SECTION_* sections) that still
    need QA before they count as ground truth.
    """
    from datetime import datetime, timezone

    from receipt_dynamo.entities.receipt_word_label import ReceiptWordLabel

    try:
        # The label becomes part of the DynamoDB sort key, so every distinct
        # string mints a pseudo-label-type. Refuse anything outside
        # CORE_LABELS here, at the tool boundary, so the caller gets
        # "label must be one of ..." instead of a stack trace from the
        # add_receipt_word_label guard -- and so nothing is written at all.
        # Known soft aliases (ADDRESS -> ADDRESS_LINE) are rewritten; nothing
        # else is guessed at.
        normalized_label = normalize_label_alias(label)
        if normalized_label is None:
            return {"error": invalid_label_message(label)}
        # Only the four workflow statuses are valid on create; a null/omitted
        # arg falls back to VALID. NONE is deliberately excluded so a stray
        # null can't silently persist a non-ground-truth row.
        normalized_status = str(validation_status or "VALID").upper()
        allowed = {"PENDING", "VALID", "INVALID", "NEEDS_REVIEW"}
        if normalized_status not in allowed:
            return {
                "error": (
                    f"Invalid validation_status {validation_status!r}; "
                    f"expected one of {sorted(allowed)}"
                )
            }
        new_label = ReceiptWordLabel(
            image_id=image_id,
            receipt_id=receipt_id,
            line_id=line_id,
            word_id=word_id,
            label=normalized_label,
            reasoning=reasoning,
            timestamp_added=datetime.now(timezone.utc).isoformat(),
            validation_status=normalized_status,
            label_proposed_by="mcp-claude-review",
            label_consolidated_from=consolidated_from,
        )

        dynamo_client.add_receipt_word_label(new_label)

        return {
            "success": True,
            "image_id": image_id,
            "receipt_id": receipt_id,
            "line_id": line_id,
            "word_id": word_id,
            "label": normalized_label,
            "validation_status": normalized_status,
            "reasoning": reasoning,
            "label_proposed_by": "mcp-claude-review",
        }

    except Exception as e:
        logger.exception("Error creating word label")
        return {"error": str(e)}


async def list_recent_uploads_impl(dynamo_client, limit: int = 10) -> dict:
    """List the most recently uploaded images, sorted newest first."""
    from datetime import datetime, timezone

    def _to_utc_dt(ts) -> datetime:
        """Coerce timestamp to aware UTC datetime."""
        if isinstance(ts, str):
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        else:
            dt = ts
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    try:
        limit = min(limit, 50)

        # Paginate through all Image entities
        all_images = []
        last_key = None
        while True:
            images, last_key = dynamo_client.list_images(
                limit=1000,
                last_evaluated_key=last_key,
            )
            all_images.extend(images)
            if last_key is None:
                break

        # Sort by timestamp_added descending
        all_images.sort(
            key=lambda img: _to_utc_dt(img.timestamp_added),
            reverse=True,
        )

        # Slice to limit
        recent = all_images[:limit]

        # For each recent image, get actual receipt IDs via GSI query
        all_indices = []
        receipts_by_image: dict[str, list[int]] = {}
        for img in recent:
            receipts = dynamo_client.get_receipts_from_image(img.image_id)
            receipt_ids = [r.receipt_id for r in receipts]
            receipts_by_image[img.image_id] = receipt_ids
            for rid in receipt_ids:
                all_indices.append((img.image_id, rid))

        # Batch-get all ReceiptPlace records in one call
        places_by_key: dict[str, str] = {}
        if all_indices:
            places = dynamo_client.get_receipt_places_by_indices(all_indices)
            for place in places:
                key = f"{place.image_id}_{place.receipt_id}"
                places_by_key[key] = place.merchant_name

        # Build results
        results = []
        for img in recent:
            receipt_ids = receipts_by_image.get(img.image_id, [])
            receipts_info = []
            for rid in receipt_ids:
                key = f"{img.image_id}_{rid}"
                receipts_info.append(
                    {
                        "receipt_id": rid,
                        "merchant_name": places_by_key.get(key),
                    }
                )

            results.append(
                {
                    "image_id": img.image_id,
                    "timestamp_added": _to_utc_dt(
                        img.timestamp_added
                    ).isoformat(timespec="milliseconds"),
                    "image_type": img.image_type,
                    "receipt_count": len(receipts_info),
                    "width": img.width,
                    "height": img.height,
                    "receipts": receipts_info,
                }
            )

        return {
            "total_images": len(all_images),
            "showing": len(results),
            "uploads": results,
        }

    except Exception as e:
        logger.exception("Error listing recent uploads")
        return {"error": str(e)}


async def _invoke_lambda(function_name: str, payload: dict) -> dict:
    """Invoke a Lambda function and return the parsed response payload."""
    import boto3

    logger.info(
        "Invoking %s with payload: %s",
        function_name,
        json.dumps(payload),
    )

    def _invoke():
        client = boto3.client("lambda", region_name="us-east-1")
        return client.invoke(
            FunctionName=function_name,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload),
        )

    response = await asyncio.to_thread(_invoke)
    response_payload = json.loads(response["Payload"].read())

    if "FunctionError" in response:
        return {
            "error": "Lambda execution failed",
            "function_error": response["FunctionError"],
            "details": response_payload,
        }

    return response_payload


# ---------------------------------------------------------------------------
# Local place fixing (no Lambda). The old fix-place Lambda wrapped its own
# LLM agent; since the MCP caller is already an LLM with the receipt in
# context, these tools just supply data (Places search) and a write
# primitive, and hand ambiguous decisions back to the caller.
# ---------------------------------------------------------------------------

_places_client = None


def _get_places_client():
    """Lazily construct a Google Places client from the environment."""
    global _places_client
    if _places_client is None:
        api_key = os.environ.get(
            "GOOGLE_PLACES_API_KEY"
        ) or _load_config().get("google_places_api_key")
        if not api_key:
            raise RuntimeError(
                "GOOGLE_PLACES_API_KEY is not set in the MCP server "
                "environment. Add it to the receipt-tools entry in "
                "~/.claude.json (value: "
                "`pulumi config get portfolio:GOOGLE_PLACES_API_KEY`)."
            )
        from receipt_places import PlacesClient, PlacesConfig

        # Point the Places cache at the same receipts table this server
        # uses (PlacesConfig defaults to a nonexistent "receipts" table).
        config = _load_config()
        _places_client = PlacesClient(
            config=PlacesConfig(
                api_key=api_key,
                table_name=config["dynamodb_table_name"],
            )
        )
    return _places_client


def _digits(value: str | None) -> str:
    return "".join(c for c in (value or "") if c.isdigit())


def _place_to_candidate(place, source: str) -> dict:
    return {
        "source": source,
        "place_id": place.place_id,
        "name": place.name,
        "formatted_address": place.formatted_address,
        "phone_number": place.formatted_phone_number,
        "types": (place.types or [])[:5],
        "business_status": place.business_status,
    }


def _search_place_candidates(
    query: str | None = None,
    phone: str | None = None,
    address: str | None = None,
) -> list[dict]:
    """Run the available Places searches and return deduplicated candidates."""
    places = _get_places_client()
    candidates: list[dict] = []
    seen: set[str] = set()

    searches = []
    if phone and len(_digits(phone)) >= 10:
        searches.append(("phone", lambda: places.search_by_phone(phone)))
    if address:
        searches.append(("address", lambda: places.search_by_address(address)))
    if query:
        searches.append(("text", lambda: places.search_by_text(query)))

    for source, run in searches:
        try:
            place = run()
        except Exception:
            logger.exception("Places %s search failed", source)
            continue
        if place and place.place_id and place.place_id not in seen:
            seen.add(place.place_id)
            candidates.append(_place_to_candidate(place, source))
    return candidates


def _collect_receipt_hints(
    dynamo_client, image_id: str, receipt_id: int
) -> dict:
    """Pull merchant/address/phone hints from the receipt's labeled words."""
    words = dynamo_client.list_receipt_words_from_receipt(image_id, receipt_id)
    text_by_key = {(w.line_id, w.word_id): w.text for w in words}

    labels = []
    last_key = None
    while True:
        page, last_key = dynamo_client.list_receipt_word_labels_for_receipt(
            image_id, receipt_id, last_evaluated_key=last_key
        )
        labels.extend(page)
        if last_key is None:
            break

    hints: dict[str, list[tuple[tuple[int, int], str]]] = {
        "MERCHANT_NAME": [],
        "ADDRESS_LINE": [],
        "PHONE_NUMBER": [],
    }
    for label in labels:
        if label.label in hints and label.validation_status != "INVALID":
            key = (label.line_id, label.word_id)
            text = text_by_key.get(key)
            if text:
                hints[label.label].append((key, text))

    def joined(name: str) -> str:
        return " ".join(t for _, t in sorted(hints[name]))

    # Phones: group per line and keep only plausible numbers (10-11 digits,
    # not a run of a single repeated digit - LayoutLM sometimes labels EMV
    # fields like "TVR: 0000000000" as PHONE_NUMBER).
    phone_by_line: dict[int, list[tuple[tuple[int, int], str]]] = {}
    for key, text in hints["PHONE_NUMBER"]:
        phone_by_line.setdefault(key[0], []).append((key, text))
    phones = []
    for line_id in sorted(phone_by_line):
        candidate = " ".join(t for _, t in sorted(phone_by_line[line_id]))
        digits = _digits(candidate)
        if 10 <= len(digits) <= 11 and len(set(digits)) > 2:
            phones.append(candidate)

    # Fragments for matching: labeled phone text often misses the area
    # code ("433-6773"), which still suffix-matches a candidate's number.
    fragments = []
    for line_id in sorted(phone_by_line):
        digits = _digits(
            " ".join(t for _, t in sorted(phone_by_line[line_id]))
        )
        if len(digits) >= 7 and len(set(digits)) > 2:
            fragments.append(digits[-10:])

    return {
        "merchant": joined("MERCHANT_NAME"),
        "address": joined("ADDRESS_LINE"),
        "phone": phones[0] if phones else "",
        "phones": phones,
        "phone_fragments": fragments,
    }


async def find_places_impl(
    query: str | None = None,
    phone: str | None = None,
    address: str | None = None,
) -> dict:
    """Search Google Places directly and return candidates."""
    try:
        if not any([query, phone, address]):
            return {"error": "Provide at least one of query, phone, address"}
        candidates = await asyncio.to_thread(
            _search_place_candidates, query, phone, address
        )
        return {"candidates": candidates, "count": len(candidates)}
    except Exception as e:
        logger.exception("Error searching places")
        return {"error": str(e)}


async def set_receipt_place_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    merchant_name: str,
    place_id: str | None = None,
    formatted_address: str | None = None,
    phone_number: str | None = None,
    reasoning: str | None = None,
    validated_by: str = "INFERENCE",
    confidence: float = 1.0,
    validation_status: str = "MATCHED",
    matched_fields: list[str] | None = None,
) -> dict:
    """Write the ReceiptPlace (and denormalized summary merchant) directly.

    validated_by must be a ValidationMethod value (PHONE_LOOKUP,
    ADDRESS_LOOKUP, NEARBY_LOOKUP, TEXT_SEARCH, INFERENCE); agent/manual
    decisions record as INFERENCE."""
    try:
        from datetime import datetime, timezone

        from receipt_dynamo.data.shared_exceptions import EntityNotFoundError
        from receipt_dynamo.entities.receipt_place import ReceiptPlace

        # Friendly input validation (the entity revalidates at
        # serialization time via to_item/__post_init__, but these produce
        # clear errors instead of stack traces).
        if not (merchant_name or "").strip():
            return {"error": "merchant_name cannot be empty"}
        if not 0.0 <= float(confidence) <= 1.0:
            return {"error": "confidence must be between 0.0 and 1.0"}
        if validation_status not in ("MATCHED", "UNSURE", "NO_MATCH"):
            return {
                "error": (
                    "validation_status must be MATCHED, UNSURE, or NO_MATCH"
                )
            }

        def _write():
            # Refuse writes for nonexistent receipts: a typo'd id would
            # otherwise create a durable orphan PLACE row (nothing cleans
            # those up - the summary tombstone guard only covers
            # summaries).
            dynamo_client.get_receipt(image_id, receipt_id)

            before = None
            try:
                place = dynamo_client.get_receipt_place(image_id, receipt_id)
                before = {
                    "merchant_name": place.merchant_name,
                    "place_id": place.place_id,
                }
                merchant_changed = (
                    merchant_name.strip().lower()
                    != (place.merchant_name or "").strip().lower()
                )
                identity_changed = (
                    place_id is not None and place_id != place.place_id
                ) or (place_id is None and merchant_changed)
                if identity_changed:
                    # The business itself changed: clear place-derived
                    # metadata so stale category/coords/hours from the
                    # wrong business don't survive the correction.
                    place.merchant_category = ""
                    place.merchant_types = []
                    place.formatted_address = ""
                    place.short_address = ""
                    place.address_components = {}
                    place.latitude = None
                    place.longitude = None
                    place.viewport_ne_lat = None
                    place.viewport_ne_lng = None
                    place.viewport_sw_lat = None
                    place.viewport_sw_lng = None
                    place.plus_code = ""
                    place.phone_number = ""
                    place.phone_intl = ""
                    place.website = ""
                    place.maps_url = ""
                    place.business_status = ""
                    place.open_now = None
                    place.hours_summary = []
                    place.hours_data = {}
                    place.photo_references = []
                    place.matched_fields = []
                    place.confidence = 0.0
                    if place_id is None:
                        # merchant replaced with no new Google identity:
                        # drop the stale place_id rather than keep the
                        # wrong business's ID attached
                        place.place_id = ""
                place.merchant_name = merchant_name
                if place_id is not None:
                    place.place_id = place_id
                if formatted_address is not None:
                    place.formatted_address = formatted_address
                if phone_number is not None:
                    place.phone_number = phone_number
                place.validated_by = validated_by
                place.confidence = confidence
                place.validation_status = validation_status
                place.matched_fields = list(matched_fields or [])
                if reasoning:
                    place.reasoning = reasoning
                # get_best_receipt_place breaks ties by recency when
                # combining fragments; a correction must win over older
                # wrong records.
                place.timestamp = datetime.now(timezone.utc)
                dynamo_client.update_receipt_place(place)
            except EntityNotFoundError:
                place = ReceiptPlace(
                    image_id=image_id,
                    receipt_id=receipt_id,
                    place_id=place_id or "",
                    merchant_name=merchant_name,
                    formatted_address=formatted_address or "",
                    phone_number=phone_number or "",
                    validated_by=validated_by,
                    reasoning=reasoning or "",
                    confidence=confidence,
                    validation_status=validation_status,
                    matched_fields=list(matched_fields or []),
                )
                dynamo_client.add_receipt_place(place)

            # Keep the denormalized summary merchant in sync (the milk
            # table and other summary-driven views read it). The summary
            # entity is read-only, so patch the row directly; a missing
            # row is fine - the stream recomputes it from the place.
            import boto3
            import botocore.exceptions

            table = boto3.resource("dynamodb").Table(dynamo_client.table_name)
            try:
                table.update_item(
                    Key={
                        "PK": f"IMAGE#{image_id}",
                        "SK": f"RECEIPT#{receipt_id:05d}#SUMMARY",
                    },
                    UpdateExpression="SET merchant_name = :m",
                    ConditionExpression="attribute_exists(PK)",
                    ExpressionAttributeValues={":m": merchant_name},
                )
                summary_updated = True
            except botocore.exceptions.ClientError as ce:
                if (
                    ce.response["Error"]["Code"]
                    != "ConditionalCheckFailedException"
                ):
                    raise
                summary_updated = False
            return before, summary_updated

        try:
            before, summary_updated = await asyncio.to_thread(_write)
        except EntityNotFoundError:
            return {
                "error": (
                    f"Receipt {receipt_id} on image {image_id} does not "
                    "exist; refusing to create an orphan place row"
                )
            }
        return {
            "success": True,
            "image_id": image_id,
            "receipt_id": receipt_id,
            "before": before,
            "after": {"merchant_name": merchant_name, "place_id": place_id},
            "summary_updated": summary_updated,
        }
    except Exception as e:
        logger.exception("Error setting receipt place")
        return {"error": str(e)}


async def fix_place_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    reason: str,
) -> dict:
    """Fix a receipt's place locally: extract hints, search Places, and
    either apply an unambiguous match or return candidates for the
    calling agent to decide (then call set_receipt_place)."""
    try:
        hints = await asyncio.to_thread(
            _collect_receipt_hints, dynamo_client, image_id, receipt_id
        )
        current = None
        try:
            place = await asyncio.to_thread(
                dynamo_client.get_receipt_place, image_id, receipt_id
            )
            current = {
                "merchant_name": place.merchant_name,
                "place_id": place.place_id,
                "formatted_address": place.formatted_address,
                "phone_number": place.phone_number,
            }
        except Exception:
            pass

        query = " ".join(v for v in (hints["merchant"], hints["address"]) if v)
        candidates = await asyncio.to_thread(
            _search_place_candidates,
            query or None,
            hints["phone"] or None,
            hints["address"] or None,
        )

        # Text-search results omit phone numbers (field mask); enrich
        # candidates from place details so phone matching can work.
        def _enrich(cands):
            places = _get_places_client()
            for c in cands:
                if c.get("phone_number") or not c.get("place_id"):
                    continue
                try:
                    details = places.get_place_details(c["place_id"])
                except Exception:
                    continue
                if details:
                    c["phone_number"] = details.formatted_phone_number
                    c["formatted_address"] = (
                        c.get("formatted_address") or details.formatted_address
                    )
            return cands

        candidates = await asyncio.to_thread(_enrich, candidates)

        # An unambiguous match: the receipt's phone digits equal the
        # candidate's, or the receipt's street number appears in the
        # candidate address. Apply it directly.
        def _usable(c):
            # Mirrors receipt_agent place_finder tiered._place_is_usable:
            # reject "places" that are really just addresses - the class
            # of Places result that caused address-as-merchant records.
            if not c.get("place_id") or not c.get("name"):
                return False
            types = {str(t).lower() for t in (c.get("types") or [])}
            address_types = {"premise", "street_address", "subpremise"}
            business_types = {"establishment", "point_of_interest"}
            return not (types & address_types and not types & business_types)

        def _tokens(value):
            return {
                t
                for t in re.sub(
                    r"[^a-z0-9 ]", " ", (value or "").lower()
                ).split()
                if len(t) >= 3
            }

        merchant_tokens = _tokens(hints["merchant"])

        def _names_agree(candidate_name):
            # Meaningful agreement, not a single shared token: the overlap
            # must cover most of the shorter name ("Trader Joe's" vs
            # "Joe's Seafood" shares only "joe" and must NOT pass).
            cand_tokens = _tokens(candidate_name)
            if not merchant_tokens or not cand_tokens:
                return False
            overlap = len(merchant_tokens & cand_tokens)
            shorter = min(len(merchant_tokens), len(cand_tokens))
            if overlap / shorter < 0.6:
                return False
            # A single generic token ("Market") is not agreement: with a
            # one-token hint, require the candidate name to be that
            # token exactly.
            if len(merchant_tokens) == 1:
                return cand_tokens == merchant_tokens
            return True

        def _street_number(address):
            # First plausible house number anywhere in the hint: stray
            # city/header words can precede the street line in
            # ADDRESS_LINE labels.
            for token in (address or "").split():
                t = token.strip(".,#")
                if t.isdigit() and 1 <= len(t) <= 6:
                    return t
            return ""

        _US_STATES = {
            "AL",
            "AK",
            "AZ",
            "AR",
            "CA",
            "CO",
            "CT",
            "DE",
            "FL",
            "GA",
            "HI",
            "ID",
            "IL",
            "IN",
            "IA",
            "KS",
            "KY",
            "LA",
            "ME",
            "MD",
            "MA",
            "MI",
            "MN",
            "MS",
            "MO",
            "MT",
            "NE",
            "NV",
            "NH",
            "NJ",
            "NM",
            "NY",
            "NC",
            "ND",
            "OH",
            "OK",
            "OR",
            "PA",
            "RI",
            "SC",
            "SD",
            "TN",
            "TX",
            "UT",
            "VT",
            "VA",
            "WA",
            "WV",
            "WI",
            "WY",
            "DC",
        }

        def _state(address):
            tokens = re.sub(
                r"[^A-Za-z ]", " ", (address or "").upper()
            ).split()
            for t in reversed(tokens):
                if t in _US_STATES:
                    return t
            return ""

        fragments = hints.get("phone_fragments", [])
        receipt_street = _street_number(hints["address"])
        receipt_state = _state(hints["address"])
        strong = []
        for c in candidates:
            # Auto-apply is deliberately strict (mirrors the tiered
            # resolver's invariants): usable business listing, meaningful
            # merchant-name agreement, at least one exact corroboration
            # (phone or street number), and NO active clue conflict -
            # a chain's corporate phone can match while the address
            # identifies a different location.
            if not _usable(c):
                continue
            if not _names_agree(c.get("name")):
                continue
            cand_phone = _digits(c.get("phone_number"))[-10:]
            phone_match = bool(cand_phone) and any(
                cand_phone.endswith(f) or f.endswith(cand_phone)
                for f in fragments
            )
            phone_conflict = (
                bool(cand_phone) and bool(fragments) and not phone_match
            )
            cand_street = _street_number(c.get("formatted_address"))
            addr_match = (
                bool(receipt_street)
                and bool(cand_street)
                and receipt_street == cand_street
            )
            addr_conflict = (
                bool(receipt_street)
                and bool(cand_street)
                and receipt_street != cand_street
            )
            cand_state = _state(c.get("formatted_address"))
            state_conflict = (
                bool(receipt_state)
                and bool(cand_state)
                and receipt_state != cand_state
            )
            if phone_conflict or addr_conflict or state_conflict:
                continue
            if phone_match or addr_match:
                strong.append((c, phone_match, addr_match))

        if len(strong) == 1:
            c, phone_match, addr_match = strong[0]
            result = await set_receipt_place_impl(
                dynamo_client,
                image_id,
                receipt_id,
                merchant_name=c["name"],
                place_id=c["place_id"],
                formatted_address=c["formatted_address"],
                phone_number=c["phone_number"],
                reasoning=(
                    f"{reason} | matched via "
                    f"{'phone' if phone_match else 'street number'}"
                ),
                validated_by=(
                    "PHONE_LOOKUP" if phone_match else "ADDRESS_LOOKUP"
                ),
                confidence=0.9 if phone_match else 0.85,
                validation_status="MATCHED",
                matched_fields=(["phone"] if phone_match else ["address"])
                + ["merchant_name"],
            )
            if result.get("success"):
                result["status"] = "fixed"
                result["candidate"] = c
                result["hints"] = hints
                return result
            return {
                "status": "needs_decision",
                "hints": hints,
                "current": current,
                "candidates": candidates,
                "write_error": result.get("error"),
                "next_step": (
                    "Automatic apply failed; review candidates and call "
                    "set_receipt_place directly."
                ),
            }

        return {
            "status": "needs_decision",
            "hints": hints,
            "current": current,
            "candidates": candidates,
            "next_step": (
                "Review the candidates against the receipt content and call "
                "set_receipt_place with the correct merchant_name/place_id "
                "(or with receipt-derived values if none match)."
            ),
        }
    except Exception as e:
        logger.exception("Error fixing place locally")
        return {"error": str(e)}


async def merge_receipts_impl(
    image_id: str,
    receipt_ids: list[int],
    dry_run: bool = True,
) -> dict:
    """Invoke the merge-receipt Lambda to combine two receipt fragments."""
    try:
        env = os.environ.get("PORTFOLIO_ENV", "dev")
        return await _invoke_lambda(
            f"merge-receipt-{env}-merge-receipt",
            {
                "image_id": image_id,
                "receipt_ids": receipt_ids,
                "dry_run": dry_run,
            },
        )
    except Exception as e:
        logger.exception("Error invoking merge-receipt Lambda")
        return {"error": str(e)}


async def plan_receipt_resegmentation_impl(arguments: dict) -> dict:
    """Invoke the receipt re-segmentation Lambda in planning mode."""
    try:
        env = os.environ.get("PORTFOLIO_ENV", "dev")
        return await _invoke_lambda(
            f"resegment-receipt-{env}-resegment-receipt",
            {**arguments, "mode": "plan"},
        )
    except Exception as e:
        logger.exception("Error planning receipt re-segmentation")
        return {"error": str(e)}


async def get_receipt_resegmentation_plan_impl(
    plan_id: str,
    revision: int | None = None,
    job_id: str | None = None,
) -> dict:
    """Retrieve a plan (or poll an async apply job) via the Lambda.

    With ``job_id`` this polls the status of an asynchronous apply started
    by ``apply_receipt_resegmentation`` instead of fetching the plan
    document.
    """
    try:
        env = os.environ.get("PORTFOLIO_ENV", "dev")
        if job_id is not None:
            payload = {
                "mode": "status",
                "plan_id": plan_id,
                "job_id": job_id,
            }
        else:
            payload = {"mode": "get", "plan_id": plan_id}
            if revision is not None:
                payload["revision"] = revision
        return await _invoke_lambda(
            f"resegment-receipt-{env}-resegment-receipt", payload
        )
    except Exception as e:
        logger.exception("Error retrieving receipt re-segmentation plan")
        return {"error": str(e)}


async def revise_receipt_resegmentation_plan_impl(arguments: dict) -> dict:
    """Create a replacement receipt re-segmentation plan revision."""
    try:
        env = os.environ.get("PORTFOLIO_ENV", "dev")
        return await _invoke_lambda(
            f"resegment-receipt-{env}-resegment-receipt",
            {**arguments, "mode": "revise"},
        )
    except Exception as e:
        logger.exception("Error revising receipt re-segmentation plan")
        return {"error": str(e)}


async def apply_receipt_resegmentation_impl(
    plan_id: str, plan_hash: str, synchronous: bool = False
) -> dict:
    """Invoke the receipt re-segmentation Lambda in apply mode.

    An apply outlives the MCP gateway timeout, so by default it dispatches
    asynchronously: the Lambda returns a job_id immediately and keeps
    working in the background. Poll with
    ``get_receipt_resegmentation_plan(plan_id, job_id=...)``.
    """
    try:
        env = os.environ.get("PORTFOLIO_ENV", "dev")
        payload = {
            "mode": "apply",
            "plan_id": plan_id,
            "plan_hash": plan_hash,
        }
        if not synchronous:
            payload["async"] = True
        return await _invoke_lambda(
            f"resegment-receipt-{env}-resegment-receipt", payload
        )
    except Exception as e:
        logger.exception("Error applying receipt re-segmentation")
        return {"error": str(e)}


def _receipt_point_to_image(
    rx: float,
    ry: float,
    coeffs: list[float],
    receipt_width: int,
    receipt_height: int,
    image_width: int,
    image_height: int,
) -> tuple[float, float]:
    """Projective forward transform: receipt-relative → full-image Vision.

    Uses the perspective coefficients (receipt-PIL → image-PIL) computed by
    ``find_perspective_coeffs``, matching the exact transform that the
    FIRST_PASS warp used.
    """
    # Receipt OCR normalised → PIL pixel
    x_rct = rx * (receipt_width - 1)
    y_rct = (1.0 - ry) * (receipt_height - 1)

    a, b, c, d, e, f, g, h = coeffs
    denom = 1.0 + g * x_rct + h * y_rct
    if abs(denom) < 1e-12:
        return 0.5, 0.5

    x_img = (a * x_rct + b * y_rct + c) / denom
    y_img = (d * x_rct + e * y_rct + f) / denom

    # Image PIL pixel → OCR normalised
    ix = x_img / image_width
    iy = 1.0 - (y_img / image_height)
    return max(0.0, min(1.0, ix)), max(0.0, min(1.0, iy))


async def compute_reocr_region_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    line_ids: list[int],
    padding: float = 0.05,
) -> dict:
    """Compute axis-aligned bounding box from receipt line IDs.

    Word bounding boxes are in receipt-relative space (normalised to the
    warped receipt paper).  The Swift crop needs full-image Vision
    coordinates, so we transform via the Receipt entity's four-corner
    perspective bounds.
    """
    try:
        if not isinstance(padding, (int, float)) or padding < 0 or padding > 1:
            return {"error": f"padding must be between 0 and 1, got {padding}"}

        details = dynamo_client.get_receipt_details(image_id, receipt_id)

        # Filter words to only those on the requested lines
        target_line_ids = set(line_ids)
        words_in_region = [
            w for w in details.words if w.line_id in target_line_ids
        ]

        if not words_in_region:
            return {
                "error": f"No words found on line_ids {line_ids}",
                "available_line_ids": sorted(
                    {w.line_id for w in details.words}
                ),
            }

        # Compute axis-aligned bounding box in receipt-relative space
        min_x = min(w.bounding_box["x"] for w in words_in_region)
        min_y = min(w.bounding_box["y"] for w in words_in_region)
        max_x = max(
            w.bounding_box["x"] + w.bounding_box["width"]
            for w in words_in_region
        )
        max_y = max(
            w.bounding_box["y"] + w.bounding_box["height"]
            for w in words_in_region
        )

        # Always use full width — Vision OCR produces better results with
        # more horizontal context. Only constrain the vertical range.
        padded_x = 0.0
        padded_y = max(0.0, min_y - padding)
        padded_right = 1.0
        padded_top = min(1.0, max_y + padding)

        # Transform the four corners of the padded region from
        # receipt-relative space to full-image Vision coordinates using
        # the same projective (homography) transform that the FIRST_PASS
        # warp used.
        from receipt_upload.geometry.transformations import (
            find_perspective_coeffs,
        )

        receipt = details.receipt
        image = dynamo_client.get_image(image_id)

        src_points = [
            (
                receipt.top_left["x"] * image.width,
                (1.0 - receipt.top_left["y"]) * image.height,
            ),
            (
                receipt.top_right["x"] * image.width,
                (1.0 - receipt.top_right["y"]) * image.height,
            ),
            (
                receipt.bottom_right["x"] * image.width,
                (1.0 - receipt.bottom_right["y"]) * image.height,
            ),
            (
                receipt.bottom_left["x"] * image.width,
                (1.0 - receipt.bottom_left["y"]) * image.height,
            ),
        ]
        dst_points = [
            (0.0, 0.0),
            (float(receipt.width - 1), 0.0),
            (float(receipt.width - 1), float(receipt.height - 1)),
            (0.0, float(receipt.height - 1)),
        ]
        coeffs = find_perspective_coeffs(src_points, dst_points)

        _pt = _receipt_point_to_image
        img_corners = [
            _pt(
                padded_x,
                padded_y,
                coeffs,
                receipt.width,
                receipt.height,
                image.width,
                image.height,
            ),
            _pt(
                padded_right,
                padded_y,
                coeffs,
                receipt.width,
                receipt.height,
                image.width,
                image.height,
            ),
            _pt(
                padded_x,
                padded_top,
                coeffs,
                receipt.width,
                receipt.height,
                image.width,
                image.height,
            ),
            _pt(
                padded_right,
                padded_top,
                coeffs,
                receipt.width,
                receipt.height,
                image.width,
                image.height,
            ),
        ]

        img_min_x = max(0.0, min(c[0] for c in img_corners))
        img_min_y = max(0.0, min(c[1] for c in img_corners))
        img_max_x = min(1.0, max(c[0] for c in img_corners))
        img_max_y = min(1.0, max(c[1] for c in img_corners))

        if img_max_x <= img_min_x or img_max_y <= img_min_y:
            return {
                "error": "Computed re-OCR region is empty after transform",
                "image_id": image_id,
                "receipt_id": receipt_id,
            }

        region = {
            "x": round(img_min_x, 6),
            "y": round(img_min_y, 6),
            "width": round(img_max_x - img_min_x, 6),
            "height": round(img_max_y - img_min_y, 6),
        }

        # Include context: which lines were found, word count
        found_line_ids = sorted(
            target_line_ids & {w.line_id for w in details.words}
        )
        missing_line_ids = sorted(
            target_line_ids - {w.line_id for w in details.words}
        )

        return {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "region": region,
            "lines_included": found_line_ids,
            "lines_missing": missing_line_ids,
            "word_count": len(words_in_region),
        }

    except Exception as e:
        logger.exception("Error computing re-OCR region")
        return {"error": str(e)}


async def trigger_reocr_impl(
    image_id: str,
    receipt_id: int,
    reocr_region: dict,
    reocr_reason: str = "manual_trigger",
    strategy: str | None = None,
    mechanism: str | None = None,
) -> dict:
    """Invoke the trigger-reocr Lambda to start regional re-OCR."""
    try:
        env = os.environ.get("PORTFOLIO_ENV", "dev")
        return await _invoke_lambda(
            f"trigger-reocr-{env}-trigger-reocr",
            {
                "image_id": image_id,
                "receipt_id": receipt_id,
                "reocr_region": reocr_region,
                "reocr_reason": reocr_reason,
                "reocr_strategy": strategy,
                "reocr_mechanism": mechanism,
            },
        )
    except Exception as e:
        logger.exception("Error invoking trigger-reocr Lambda")
        return {"error": str(e)}


async def get_receipt_image_url_impl(
    dynamo_client, image_id: str, receipt_id: int
) -> dict:
    """Build the CDN URL for a receipt image from DynamoDB record."""
    try:
        details = dynamo_client.get_receipt_details(image_id, receipt_id)
        receipt = details.receipt

        env = os.environ.get("PORTFOLIO_ENV", "dev")
        domain = "dev.tylernorlund.com" if env == "dev" else "tylernorlund.com"

        result: dict[str, Any] = {
            "image_id": image_id,
            "receipt_id": receipt_id,
        }

        if receipt.cdn_s3_key:
            result["url"] = f"https://{domain}/{receipt.cdn_s3_key}"
        else:
            result["url"] = None
            result["note"] = "No cdn_s3_key on receipt record"

        # Include all available CDN variants
        variants = {}
        if receipt.cdn_webp_s3_key:
            variants["webp"] = f"https://{domain}/{receipt.cdn_webp_s3_key}"
        if receipt.cdn_avif_s3_key:
            variants["avif"] = f"https://{domain}/{receipt.cdn_avif_s3_key}"
        if receipt.cdn_thumbnail_s3_key:
            variants["thumbnail"] = (
                f"https://{domain}/{receipt.cdn_thumbnail_s3_key}"
            )
        if receipt.cdn_small_s3_key:
            variants["small"] = f"https://{domain}/{receipt.cdn_small_s3_key}"
        if receipt.cdn_medium_s3_key:
            variants["medium"] = (
                f"https://{domain}/{receipt.cdn_medium_s3_key}"
            )
        if variants:
            result["variants"] = variants

        return result

    except Exception as e:
        return {"error": str(e)}


async def delete_image_impl(
    dynamo_client, image_id: str, dry_run: bool = True
) -> dict:
    """Delete all DynamoDB records under an image partition key."""
    try:
        details = dynamo_client.get_image_details(image_id)

        # Build type counts from the structured details
        type_counts: dict[str, int] = {}
        for attr in (
            "images",
            "lines",
            "words",
            "letters",
            "receipts",
            "receipt_lines",
            "receipt_words",
            "receipt_letters",
            "receipt_word_labels",
            "receipt_places",
            "ocr_jobs",
            "ocr_routing_decisions",
        ):
            items = getattr(details, attr, [])
            if items:
                type_counts[attr.upper()] = len(items)

        total = sum(type_counts.values())

        if total == 0:
            return {"error": f"No items found for image {image_id}"}

        breakdown = [
            {"entity_type": t, "count": c}
            for t, c in sorted(type_counts.items(), key=lambda x: -x[1])
        ]

        if dry_run:
            return {
                "image_id": image_id,
                "dry_run": True,
                "total_items": total,
                "breakdown": breakdown,
                "message": "Re-run with dry_run=false to delete",
            }

        # Delegate to the DynamoClient method which handles batch delete
        counts = dynamo_client.delete_image_details(image_id)
        deleted = sum(counts.values())

        # Use the actual counts from the delete for the breakdown
        breakdown = [
            {"entity_type": t, "count": c}
            for t, c in sorted(counts.items(), key=lambda x: -x[1])
        ]

        return {
            "image_id": image_id,
            "dry_run": False,
            "deleted": deleted,
            "breakdown": breakdown,
        }

    except Exception as e:
        logger.exception("Error deleting image")
        return {"error": str(e)}


async def delete_receipt_impl(
    dynamo_client, image_id: str, receipt_id: int, dry_run: bool = True
) -> dict:
    """Delete a single receipt and its children, keeping the rest of the image.

    Sweeps the whole ``RECEIPT#{receipt_id}`` sort-key prefix, so lines,
    words, letters, labels, place, rows, sections, line items, summary and
    embedding items all go with the receipt. Deleting the concrete child
    rows is deliberate: stream consumers need the per-row removal events.
    """
    try:
        from receipt_dynamo.data.shared_exceptions import EntityNotFoundError

        # Count straight off the key prefix rather than from
        # get_receipt_details, whose GSI4 query omits ReceiptLetters and every
        # derived type. Undercounting here is what made an earlier version of
        # this tool report 63 of 314 rows.
        breakdown = dynamo_client.get_receipt_item_type_counts(
            image_id, receipt_id
        )

        merchant_name = None
        try:
            details = dynamo_client.get_receipt_details(image_id, receipt_id)
            place = getattr(details, "place", None)
            merchant_name = (
                getattr(place, "merchant_name", None) if place else None
            )
        except EntityNotFoundError:
            # A previous cascade may have deleted the parent row and then
            # exhausted retries on a later chunk, leaving children behind.
            # The sweep is idempotent, so let a retry finish the job when
            # child rows are still under the prefix -- but never when the
            # parent key holds a RESEGMENT_RESERVATION: that is an in-flight
            # resegmentation between reserve_receipt_ids and its commit,
            # not an orphan, and sweeping it would fail the commit's
            # conditional write.
            if "RESEGMENT_RESERVATION" in breakdown:
                return {
                    "error": (
                        f"Receipt {receipt_id} on image {image_id} is an "
                        "active resegmentation reservation; refusing to "
                        "delete it"
                    ),
                    "breakdown": breakdown,
                }
            if not breakdown:
                return {
                    "error": (
                        f"Receipt {receipt_id} not found for image "
                        f"{image_id}"
                    )
                }
            merchant_name = "(parent already deleted; orphaned children)"

        if dry_run:
            return {
                "image_id": image_id,
                "receipt_id": receipt_id,
                "merchant_name": merchant_name,
                "dry_run": True,
                "breakdown": breakdown,
                "total_rows": sum(breakdown.values()),
                "message": (
                    "Deletes the receipt and every row beneath its key "
                    "prefix. Re-run with dry_run=false to delete."
                ),
            }

        deleted = dynamo_client.delete_receipt_items(
            image_id, receipt_id, include_parent=True
        )

        return {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "merchant_name": merchant_name,
            "dry_run": False,
            "deleted": True,
            "breakdown": breakdown,
            "total_rows": deleted,
            "message": (
                f"Deleted {deleted} rows: the receipt and every child row "
                "beneath its key prefix."
            ),
        }

    except Exception as e:
        logger.exception("Error deleting receipt")
        return {"error": str(e)}


async def get_receipt_sections_impl(
    dynamo_client, image_id: str, receipt_id: int
) -> dict:
    """List a receipt's sections with the text of each section's lines."""
    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError

    try:
        try:
            details = dynamo_client.get_receipt_details(image_id, receipt_id)
        except EntityNotFoundError:
            return {
                "error": (
                    f"Receipt {receipt_id} not found for image {image_id}"
                )
            }

        # line_id -> text so a reviewer can QA sections without a second call
        line_text = {line.line_id: line.text for line in details.lines or []}

        sections = dynamo_client.get_receipt_sections_from_receipt(
            image_id, receipt_id
        )

        section_dicts = []
        for section in sorted(
            sections,
            key=lambda s: (
                min(s.line_ids) if s.line_ids else 0,
                s.section_type,
            ),
        ):
            lines = [
                {"line_id": lid, "text": line_text.get(lid, "")}
                for lid in section.line_ids
            ]
            section_dicts.append(
                {
                    "section_type": section.section_type,
                    "line_ids": section.line_ids,
                    "confidence": section.confidence,
                    "model_source": section.model_source,
                    "validation_status": section.validation_status or "NONE",
                    "lines": lines,
                }
            )

        return {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "section_count": len(section_dicts),
            "sections": section_dicts,
        }

    except Exception as e:
        logger.exception("Error getting receipt sections")
        return {"error": str(e)}


# Legacy SectionType values from the superseded 2025-05 experiment. Kept in
# the enum so old rows still parse, but new MCP-created sections must use the
# canonical vocabulary. update/delete still accept them so QA can demote or
# remove stray legacy rows.
_DEPRECATED_SECTION_TYPES = {"HEADER", "ITEMS_VALUE", "ITEMS_DESCRIPTION"}


def _normalize_section_type(section_type, canonical_only=False):
    """Strip/uppercase a section_type and validate it against SectionType.

    Returns (normalized_type, None) on success, or (None, error_dict) when
    the value is not in the SectionType enum — catching typos like "ITMES"
    before they become noncanonical SKs or misleading "not found" errors.
    With canonical_only=True the deprecated legacy values are also rejected,
    so new rows can't be created with a superseded vocabulary.
    """
    from receipt_dynamo.constants import SectionType

    normalized = str(section_type or "").strip().upper()
    valid_types = {t.value for t in SectionType}
    if canonical_only:
        valid_types -= _DEPRECATED_SECTION_TYPES
        if normalized in _DEPRECATED_SECTION_TYPES:
            return None, {
                "error": (
                    f"section_type {normalized!r} is deprecated (superseded "
                    "2025-05 experiment); use one of "
                    f"{sorted(valid_types)}"
                )
            }
    if normalized not in valid_types:
        return None, {
            "error": (
                f"Invalid section_type {section_type!r}; "
                f"expected one of {sorted(valid_types)}"
            )
        }
    return normalized, None


async def update_section_status_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    section_type: str,
    validation_status: str,
) -> dict:
    """Set the validation_status of an existing ReceiptSection."""
    from receipt_dynamo.constants import ValidationStatus
    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError
    from receipt_dynamo.entities.receipt_section import ReceiptSection

    try:
        normalized_type, type_error = _normalize_section_type(section_type)
        if type_error:
            return type_error
        normalized_status = str(validation_status or "").upper()
        allowed = {s.value for s in ValidationStatus}
        if normalized_status not in allowed:
            return {
                "error": (
                    f"Invalid validation_status {validation_status!r}; "
                    f"expected one of {sorted(allowed)}"
                )
            }

        try:
            existing = dynamo_client.get_receipt_section(
                receipt_id=receipt_id,
                image_id=image_id,
                section_type=normalized_type,
            )
        except EntityNotFoundError:
            return {
                "error": (
                    f"Section {normalized_type!r} not found on receipt "
                    f"{receipt_id} (image {image_id}). Use "
                    "get_receipt_sections to list existing sections."
                )
            }

        old_status = existing.validation_status or "NONE"
        # Mutate the fetched entity instead of rebuilding it so a
        # status-only update preserves every other field (e.g. the
        # optional row_ids row anchor) through the full-item put.
        updated = ReceiptSection(
            receipt_id=existing.receipt_id,
            image_id=existing.image_id,
            section_type=existing.section_type,
            line_ids=existing.line_ids,
            created_at=existing.created_at,
            confidence=existing.confidence,
            model_source=existing.model_source,
            validation_status=normalized_status,
            row_ids=existing.row_ids,
        )
        dynamo_client.update_receipt_section(updated)

        return {
            "success": True,
            "image_id": image_id,
            "receipt_id": receipt_id,
            "section_type": normalized_type,
            "old_status": old_status,
            "new_status": normalized_status,
        }

    except Exception as e:
        logger.exception("Error updating section status")
        return {"error": str(e)}


async def create_receipt_section_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    section_type: str,
    line_ids: list,
    validation_status: str = "VALID",
    model_source: str = "mcp-claude-review",
) -> dict:
    """Create a new ReceiptSection; fail if the section_type already exists."""
    from datetime import datetime, timezone

    from receipt_dynamo.constants import ValidationStatus
    from receipt_dynamo.data.shared_exceptions import (
        EntityAlreadyExistsError,
        EntityNotFoundError,
    )
    from receipt_dynamo.entities.receipt_section import ReceiptSection

    try:
        normalized_type, type_error = _normalize_section_type(
            section_type, canonical_only=True
        )
        if type_error:
            return type_error
        normalized_status = str(validation_status or "VALID").upper()
        allowed = {s.value for s in ValidationStatus}
        if normalized_status not in allowed:
            return {
                "error": (
                    f"Invalid validation_status {validation_status!r}; "
                    f"expected one of {sorted(allowed)}"
                )
            }

        try:
            normalized_line_ids = [int(lid) for lid in (line_ids or [])]
        except (TypeError, ValueError):
            return {"error": "line_ids must be a list of integers"}
        if not normalized_line_ids:
            return {"error": "line_ids must be a non-empty list of integers"}

        # Verify the receipt exists and every line_id belongs to it, so a
        # typo'd image_id/receipt_id/line_id can't persist an orphan section
        # or a section pointing at lines the receipt doesn't have.
        try:
            details = dynamo_client.get_receipt_details(image_id, receipt_id)
        except EntityNotFoundError:
            return {
                "error": (
                    f"Receipt {receipt_id} not found for image {image_id}; "
                    "refusing to create a section for a nonexistent receipt"
                )
            }
        receipt_line_ids = {line.line_id for line in details.lines or []}
        unknown_line_ids = sorted(set(normalized_line_ids) - receipt_line_ids)
        if unknown_line_ids:
            return {
                "error": (
                    f"line_ids {unknown_line_ids} do not exist on receipt "
                    f"{receipt_id} (image {image_id}). Valid line_ids: "
                    f"{sorted(receipt_line_ids)}"
                )
            }

        new_section = ReceiptSection(
            receipt_id=receipt_id,
            image_id=image_id,
            section_type=normalized_type,
            line_ids=normalized_line_ids,
            created_at=datetime.now(timezone.utc),
            model_source=model_source,
            validation_status=normalized_status,
        )

        try:
            dynamo_client.add_receipt_section(new_section)
        except EntityAlreadyExistsError:
            return {
                "error": (
                    f"Section {normalized_type!r} already exists on receipt "
                    f"{receipt_id} (image {image_id}). Use "
                    "update_section_status to change it, or "
                    "delete_receipt_section first."
                )
            }

        return {
            "success": True,
            "image_id": image_id,
            "receipt_id": receipt_id,
            "section_type": normalized_type,
            "line_ids": normalized_line_ids,
            "validation_status": normalized_status,
            "model_source": model_source,
        }

    except Exception as e:
        logger.exception("Error creating receipt section")
        return {"error": str(e)}


async def delete_receipt_section_impl(
    dynamo_client, image_id: str, receipt_id: int, section_type: str
) -> dict:
    """Delete a single ReceiptSection row from a receipt."""
    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError

    try:
        normalized_type, type_error = _normalize_section_type(section_type)
        if type_error:
            return type_error
        try:
            dynamo_client.delete_receipt_section(
                receipt_id=receipt_id,
                image_id=image_id,
                section_type=normalized_type,
            )
        except EntityNotFoundError:
            return {
                "error": (
                    f"Section {normalized_type!r} not found on receipt "
                    f"{receipt_id} (image {image_id}). Use "
                    "get_receipt_sections to list existing sections."
                )
            }

        return {
            "success": True,
            "image_id": image_id,
            "receipt_id": receipt_id,
            "section_type": normalized_type,
            "deleted": True,
        }

    except Exception as e:
        logger.exception("Error deleting receipt section")
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Line-item reconciliation tools — deterministic extraction diagnostics
# plus arithmetic-verified ITEMS-section repair. The extraction/reconcile
# logic is imported from receipt_upload.line_items.geometry (the same code
# the ingest stream runs), so what these tools simulate is exactly what
# production recomputes after a summary rewrite.
# ---------------------------------------------------------------------------

# Receipt-level severity used to roll item statuses up to one receipt
# status (worst wins) in the worklist.
_RECON_SEVERITY = {"match": 0, "near": 1, "no-baseline": 2, "mismatch": 3}

# A "near" receipt is within max($1.00, 10%) of its baseline. On a small
# receipt that tolerance hides a whole missing item (items 5.00 against
# a 5.88 subtotal is "near"), so the mismatch queue also carries near
# receipts whose gap exceeds this share of the baseline.
NEAR_WIDE_FRACTION = 0.05
NEAR_WIDE_MIN_DELTA = 0.10


def _is_near_wide(delta: float | None, baseline: float | None) -> bool:
    """True when a near receipt's gap is too wide to leave unreviewed."""
    if delta is None or baseline is None:
        return False
    return abs(delta) > max(
        NEAR_WIDE_MIN_DELTA, NEAR_WIDE_FRACTION * abs(baseline)
    )


def _line_item_review_flags(dynamo_client) -> dict[tuple, Any]:
    """Receipts whose fact override flags the line items needs_review."""
    flagged: dict[tuple, Any] = {}
    last_key = None
    while True:
        overrides, last_key = dynamo_client.list_receipt_fact_overrides(
            limit=1000, last_evaluated_key=last_key
        )
        for override in overrides:
            if override.line_items_need_review:
                flagged[(override.image_id, override.receipt_id)] = override
        if last_key is None:
            return flagged


def _extraction_words(details) -> list[dict]:
    """ReceiptWord entities -> word dicts the geometric extractor eats.

    Mirrors scripts/extract_line_items.fetch_receipt_records: line_id,
    word_id, text, x, y_mid (= bbox y + height/2), h — all in the stored
    receipt-normalized coordinate space.
    """
    words: list[dict] = []
    for word in details.words or []:
        bb = word.bounding_box or {}
        try:
            words.append(
                {
                    "line_id": int(word.line_id),
                    "word_id": int(word.word_id),
                    "text": str(word.text or ""),
                    "x": float(bb.get("x", 0)),
                    "y_mid": float(bb.get("y", 0))
                    + float(bb.get("height", 0)) / 2,
                    "h": float(bb.get("height", 0)),
                }
            )
        except (TypeError, ValueError):
            continue
    return words


def _summary_baseline(record) -> tuple[dict, Optional[float]]:
    """ReceiptSummaryRecord -> (reconcile() summary dict, baseline).

    Baseline mirrors receipt_upload.line_items.geometry.reconcile: the
    printed subtotal, else grand_total - tax; None when unusable.
    """
    summary = {
        "subtotal": record.subtotal,
        "grand_total": record.grand_total,
        "tax": record.tax,
    }
    baseline = record.subtotal
    if baseline is None and record.grand_total is not None:
        baseline = record.grand_total - (record.tax or 0.0)
    if baseline is not None and baseline <= 0:
        baseline = None
    return summary, baseline


def _evaluate_items_zone(words: list[dict], summary: dict, line_ids) -> dict:
    """Run the real extractor over a line set and reconcile.

    Uses ``evaluate_items_zone`` so discount-inclusion and unnamed-band
    drops stay in lockstep with ingest.
    """
    from receipt_upload.line_items.geometry import evaluate_items_zone

    return evaluate_items_zone(words, summary, set(line_ids))


OWNER_STATED_EXTRACTOR_VERSION = "owner-stated-v1"


def _rows_are_owner_stated(line_items) -> bool:
    """True when every stored row came from the owner's statement."""
    versions = {getattr(li, "extractor_version", None) for li in line_items}
    return versions == {OWNER_STATED_EXTRACTOR_VERSION}


def _stored_items_sum(items: list[dict], owner_stated: bool) -> float:
    """Sum used when reconciliation has no figure of its own."""
    return round(
        sum(
            item["price"]
            for item in items
            if owner_stated or not item["is_discount"]
        ),
        2,
    )


def _reconcile_stored_items(
    items: list[dict], summary: Optional[dict], owner_stated: bool = False
):
    """Discount-aware sum for stored rows; same helper as ingest.

    Owner-stated rows reconcile on their complete signed sum, as the
    stream stage wrote them: the discount-subset search forgives a
    decoder that may have double-counted a discount line, and applied
    to a statement it would hide items that do not add up.

    Deferred import matches ``_evaluate_items_zone``: this module loads
    in tests with a stub ``mcp`` package before upload extras are
    guaranteed at import time.
    """
    from receipt_upload.line_items.geometry import (
        reconcile_detailed,
        reconcile_extracted_items,
    )

    if owner_stated:
        return reconcile_detailed(
            [{"price": item["price"]} for item in items], summary
        )
    return reconcile_extracted_items(items, summary)


USER_REJECT_STATUSES = ("rejected", "not_food")
# Nutrition rows are never written to production this sprint: no flag, no
# environment variable, no deployed-caller exception. Lifting this is a
# reviewed change to this tuple, not a switch. Same fragment test as
# scripts/seed_nutrition_pilot.py.
PROD_TABLE_FRAGMENTS = ("d7ff76a",)


def _product_alias_payload(alias) -> dict:
    """JSON view of a saved alias row: revision, status, method, pin."""
    return {
        "merchant_slug": alias.merchant_slug,
        "kind": alias.kind,
        "text": alias.text,
        "alias_id": alias.alias_id,
        "revision": alias.revision,
        "status": alias.status,
        "method": alias.method,
        "confirmed_by_user": alias.confirmed_by_user,
        "expires_at": alias.expires_at,
        "product_id": alias.product_id,
        "product_revision": alias.product_revision,
        "changed_at": alias.changed_at,
    }


def _product_alias_conflict(message: str, current) -> dict:
    """Stale-revision result: names the current revision, never retries."""
    result = {
        "error": message,
        "conflict": True,
        "current_revision": current.revision if current else 0,
    }
    if current is not None:
        result["current"] = _product_alias_payload(current)
    return result


def _save_user_alias_decision(
    dynamo_client,
    *,
    tool: str,
    merchant_slug: str,
    kind: str,
    text: str,
    status: str,
    product_id: Optional[str],
    product_revision: Optional[str],
    expected_alias_revision: Optional[int],
) -> dict:
    """Shared confirm/reject path: user method, no expiry, CAS on revision.

    Reads go through the DynamoClient accessors and the single write is
    ``save_product_alias`` with the client's own table name, so the DAL's
    table guard and its conditions (revision compare-and-swap, product
    revision must exist, automatic writes never replace a user decision)
    are the authority. The pre-reads only turn the most common failures
    into messages that say what to do next.
    """
    from datetime import datetime, timezone

    from receipt_dynamo.data.shared_exceptions import (
        EntityValidationError,
        NutritionConflictError,
    )
    from receipt_dynamo.entities.product_alias import (
        ProductAlias,
        product_alias_key,
    )

    table_name = getattr(dynamo_client, "table_name", None)
    if not isinstance(table_name, str) or any(
        fragment in table_name for fragment in PROD_TABLE_FRAGMENTS
    ):
        return {
            "error": (
                f"refusing to write nutrition rows to table {table_name!r}: "
                "user alias decisions are dev-only this sprint"
            )
        }
    if kind not in ("TEXT", "ITEM"):
        return {"error": f"kind must be TEXT or ITEM, got {kind!r}"}
    if expected_alias_revision is None:
        expected = 0
    elif type(expected_alias_revision) is int and expected_alias_revision >= 0:
        expected = expected_alias_revision
    else:
        return {
            "error": (
                "expected_alias_revision must be a non-negative integer "
                "(the revision you read) or null (alias must not exist yet)"
            )
        }
    try:
        product_alias_key(merchant_slug, kind, text)
    except EntityValidationError as error:
        return {"error": f"invalid alias key: {error}"}

    if status == "matched":
        pin = f"FOOD_PRODUCT#{product_id} / REV#{product_revision}"
        try:
            product = dynamo_client.get_food_product(
                product_id, product_revision
            )
        except EntityValidationError as error:
            return {"error": f"invalid product pin {pin}: {error}"}
        if product is None:
            return {
                "error": (
                    f"{pin} does not exist; confirm only pins an existing "
                    "product revision. List the product's revisions and "
                    "pass one of them as product_revision."
                ),
                "product_id": product_id,
                "product_revision": product_revision,
            }

    existing = dynamo_client.get_product_alias(merchant_slug, kind, text)
    current_revision = existing.revision if existing else 0
    if current_revision != expected:
        return _product_alias_conflict(
            f"alias revision is {current_revision}, not {expected}; "
            "re-read the alias and call again with "
            f"expected_alias_revision={current_revision}",
            existing,
        )

    now = datetime.now(timezone.utc)
    if existing is not None:
        applicability_json = existing.applicability_json
    else:
        applicability_json = json.dumps(
            {"merchant_slug": merchant_slug, "kind": kind, "text": text}
        )
    decision = {
        "tool": tool,
        "decided_by": "user",
        "previous_revision": current_revision,
        "previous_status": existing.status if existing else None,
        "previous_method": existing.method if existing else None,
        "previous_product_id": existing.product_id if existing else None,
        "previous_product_revision": (
            existing.product_revision if existing else None
        ),
    }
    try:
        alias = ProductAlias(
            merchant_slug=merchant_slug,
            kind=kind,
            text=text,
            revision=expected + 1,
            status=status,
            method="user",
            changed_at=now.isoformat(timespec="milliseconds"),
            applicability_json=applicability_json,
            decision_json=json.dumps(decision),
            product_id=product_id if status == "matched" else None,
            product_revision=(
                product_revision if status == "matched" else None
            ),
            confirmed_by_user=True,
            expires_at=None,
        )
    except EntityValidationError as error:
        return {"error": f"invalid alias decision: {error}"}

    try:
        saved = dynamo_client.save_product_alias(
            alias,
            expected_revision=expected,
            expected_table_name=dynamo_client.table_name,
        )
    except NutritionConflictError:
        current = dynamo_client.get_product_alias(merchant_slug, kind, text)
        now_revision = current.revision if current else 0
        return _product_alias_conflict(
            "alias changed between read and write: revision is now "
            f"{now_revision} (expected {expected}); re-read the alias and "
            f"call again with expected_alias_revision={now_revision}",
            current,
        )
    return {
        "success": True,
        "tool": tool,
        "previous_revision": current_revision,
        "previous_status": existing.status if existing else None,
        "alias": _product_alias_payload(saved),
    }


async def confirm_product_alias_impl(
    dynamo_client,
    merchant_slug: str,
    kind: str,
    text: str,
    product_id: str,
    product_revision: str,
    expected_alias_revision: Optional[int],
) -> dict:
    """Pin an alias to an existing product revision as a user decision."""
    try:
        return _save_user_alias_decision(
            dynamo_client,
            tool="confirm_product_alias",
            merchant_slug=merchant_slug,
            kind=kind,
            text=text,
            status="matched",
            product_id=product_id,
            product_revision=product_revision,
            expected_alias_revision=expected_alias_revision,
        )
    except Exception as e:
        logger.exception("Error confirming product alias")
        return {"error": str(e)}


async def reject_product_alias_impl(
    dynamo_client,
    merchant_slug: str,
    kind: str,
    text: str,
    expected_alias_revision: Optional[int],
    status: str = "rejected",
) -> dict:
    """Mark an alias rejected / not_food as a user decision (no pin)."""
    if status not in USER_REJECT_STATUSES:
        return {
            "error": (
                f"status must be one of {list(USER_REJECT_STATUSES)}, "
                f"got {status!r}"
            )
        }
    try:
        return _save_user_alias_decision(
            dynamo_client,
            tool="reject_product_alias",
            merchant_slug=merchant_slug,
            kind=kind,
            text=text,
            status=status,
            product_id=None,
            product_revision=None,
            expected_alias_revision=expected_alias_revision,
        )
    except Exception as e:
        logger.exception("Error rejecting product alias")
        return {"error": str(e)}


async def get_receipt_line_items_impl(
    dynamo_client, image_id: str, receipt_id: int
) -> dict:
    """Diagnostic view: decoded line items vs the summary baseline."""
    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError

    try:
        line_items = dynamo_client.get_receipt_line_items_from_receipt(
            image_id, receipt_id
        )

        try:
            record = dynamo_client.get_receipt_summary(image_id, receipt_id)
        except EntityNotFoundError:
            record = None

        items_section_line_ids = None
        items_section_status = None
        try:
            sections = dynamo_client.get_receipt_sections_from_receipt(
                image_id, receipt_id
            )
        except EntityNotFoundError:
            sections = []
        for section in sections or []:
            if section.section_type == "ITEMS":
                items_section_line_ids = sorted(
                    int(x) for x in section.line_ids or []
                )
                items_section_status = section.validation_status or "NONE"
                break

        items = [
            {
                "item_index": li.item_index,
                "name": li.name,
                "price": float(li.price),
                "quantity": li.quantity,
                "unit_price": li.unit_price,
                "is_discount": li.is_discount,
                "line_ids": li.line_ids,
                "name_quality": li.name_quality,
                "reconciliation_status": li.reconciliation_status,
                "extractor_version": li.extractor_version,
            }
            for li in line_items
        ]
        priced = [
            {
                "price": float(li.price),
                "is_discount": bool(li.is_discount),
            }
            for li in line_items
        ]

        figures = None
        baseline = None
        summary = None
        if record is not None:
            figures, baseline = _summary_baseline(record)
            summary = {**figures, "merchant_name": record.merchant_name}
        rows_stated = _rows_are_owner_stated(line_items)
        recon = _reconcile_stored_items(priced, figures, rows_stated)
        items_sum = recon.item_sum
        if items_sum is None:
            items_sum = _stored_items_sum(priced, rows_stated)
        if recon.baseline is not None:
            baseline = recon.baseline
        delta = (
            round(items_sum - baseline, 2) if baseline is not None else None
        )

        statuses = {
            li.reconciliation_status
            for li in line_items
            if li.reconciliation_status
        }
        receipt_status = (
            max(statuses, key=lambda s: _RECON_SEVERITY.get(s, -1))
            if statuses
            else None
        )

        override = dynamo_client.get_receipt_fact_override(
            image_id, receipt_id
        )
        review = None
        if override is not None and override.line_items_need_review:
            review = {
                "state": override.line_items_review,
                "reason": override.line_items_review_reference,
                "changed_at": override.changed_at,
            }

        return {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "item_count": len(items),
            "items": items,
            "summary": summary,
            "items_sum": items_sum,
            "delta": delta,
            "reconciliation_status": receipt_status,
            "items_section_line_ids": items_section_line_ids,
            "items_section_status": items_section_status,
            # Owner's word on these rows (set_receipt_fact): stated
            # items lock the rows; a review flag marks them known bad.
            "owner_stated": bool(
                override is not None and override.line_items is not None
            ),
            "line_items_review": review,
        }

    except Exception as e:
        logger.exception("Error getting receipt line items")
        return {"error": str(e)}


# Table-name markers that set_receipt_fact refuses before any read or
# write. Mirrors receipt_dynamo's PROTECTED_FACT_TABLE_MARKERS (the
# accessors refuse the write as well); owner fact overrides are stated on
# the dev table only.
FACT_OVERRIDE_TABLE_DENYLIST = ("d7ff76a",)

_FACT_NEXT_STEP = (
    "The summary updater applies this on its next recompute of the "
    "receipt (recompute_receipt_summary, any label change, or "
    "scripts/backfill_receipt_summaries.py); the summary then lists the "
    "field in overrides_applied."
)


def _refuse_protected_fact_table(dynamo_client) -> str | None:
    """Return a refusal message when the client's table is protected."""
    table_name = str(getattr(dynamo_client, "table_name", "") or "")
    for marker in FACT_OVERRIDE_TABLE_DENYLIST:
        if marker in table_name:
            return (
                "set_receipt_fact refuses the configured table: owner "
                "fact overrides are written to the dev table only"
            )
    return None


def _fact_override_payload(override) -> dict:
    return {
        **override.to_dict(),
        "facts": override.facts,
        "references": override.references,
        "line_item_facts": override.line_item_facts,
        "line_item_references": override.line_item_references,
    }


async def set_receipt_fact_impl(
    dynamo_client,
    *,
    image_id: str,
    receipt_id: int,
    field: str,
    value: str | int | float | list | None,
    reference: str | None,
    expected_revision: int | None,
) -> dict:
    """State or retract one owner fact with a revision compare-and-swap."""
    from receipt_dynamo.data.shared_exceptions import (
        EntityAlreadyExistsError,
        EntityValidationError,
        FactOverrideConflictError,
    )
    from receipt_dynamo.entities.receipt_fact_override import (
        ALL_FACT_FIELDS,
        AMOUNT_FACT_FIELDS,
        ReceiptFactOverride,
    )

    refusal = _refuse_protected_fact_table(dynamo_client)
    if refusal:
        return {"error": refusal}
    if field not in ALL_FACT_FIELDS:
        return {
            "error": (
                f"field must be one of {list(ALL_FACT_FIELDS)}, "
                f"got {field!r}"
            )
        }
    if field == "line_items":
        if value is not None and not isinstance(value, list):
            return {"error": "value must be a list of items or null"}
    elif field in AMOUNT_FACT_FIELDS:
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (str, int, float))
        ):
            return {"error": "value must be a decimal amount or null"}
    elif value is not None and not isinstance(value, str):
        return {"error": "value must be a string or null"}
    if expected_revision is not None and (
        type(expected_revision) is not int or expected_revision < 1
    ):
        return {"error": "expected_revision must be null or a positive int"}

    try:
        if expected_revision is None:
            if value is None:
                return {
                    "error": (
                        "value is required when creating an override "
                        "(expected_revision=null)"
                    )
                }
            override = ReceiptFactOverride(
                image_id=image_id,
                receipt_id=receipt_id,
                revision=1,
                **{field: value, f"{field}_reference": reference},
            )
            try:
                dynamo_client.add_receipt_fact_override(override)
                action = "created"
            except EntityAlreadyExistsError:
                replayed = (
                    _replayed_line_items_statement(
                        dynamo_client, image_id, receipt_id, 1, override
                    )
                    if field == "line_items"
                    else None
                )
                if replayed is None:
                    raise
                override, action = replayed, "unchanged"
        else:
            existing = dynamo_client.get_receipt_fact_override(
                image_id, receipt_id
            )
            if existing is None:
                return {
                    "error": (
                        "no override exists for this receipt; pass "
                        "expected_revision=null to create one"
                    )
                }
            replayed = (
                _replayed_line_items_statement(
                    dynamo_client,
                    image_id,
                    receipt_id,
                    expected_revision + 1,
                    existing.with_fact(
                        field, value, reference, revision=existing.revision
                    ),
                )
                if field == "line_items"
                and existing.revision == expected_revision + 1
                else None
            )
            if replayed is not None:
                override, action = replayed, "unchanged"
            elif existing.revision != expected_revision:
                return {
                    "error": (
                        f"revision conflict: expected {expected_revision}, "
                        f"stored {existing.revision}; re-read with "
                        "get_receipt_fact_override and retry"
                    ),
                    "current_revision": existing.revision,
                    "override": _fact_override_payload(existing),
                }
            else:
                # Only the named fact (and its reference) changes; the
                # row is kept even when no fact remains so the revision
                # never resets.
                override = existing.with_fact(
                    field, value, reference, revision=expected_revision + 1
                )
                dynamo_client.update_receipt_fact_override(
                    override, expected_revision=expected_revision
                )
                action = "retracted" if value is None else "updated"
    except EntityValidationError as exc:
        return {"error": f"invalid fact: {exc}"}
    except EntityAlreadyExistsError:
        return {
            "error": (
                "an override already exists for this receipt; read it "
                "with get_receipt_fact_override and pass its revision as "
                "expected_revision"
            )
        }
    except FactOverrideConflictError as exc:
        return {"error": str(exc)}

    result = {
        "action": action,
        "override": _fact_override_payload(override),
        "next_step": _FACT_NEXT_STEP,
    }
    if field == "line_items":
        # The fact is stored; the rows follow once the summary timestamp
        # moves. If that second write fails the statement must not be
        # reported as a failure (it is saved) nor left without a way to
        # finish: sending the same request again is recognised as a
        # replay above and reaches this trigger again.
        try:
            result.update(
                _refresh_summary_for_line_items(
                    dynamo_client, image_id, receipt_id
                )
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("line-item refresh trigger failed")
            result.update(
                {
                    "summary_rewritten": False,
                    "refresh_error": str(exc),
                    "next_step": (
                        "The fact is saved but the line-item rewrite was "
                        "not triggered. Send this same request again "
                        "(same expected_revision): it is recognised as a "
                        "replay and only retries the trigger."
                    ),
                }
            )
    elif field == "line_items_review":
        result["next_step"] = _LINE_ITEMS_REVIEW_NEXT_STEP
    return result


def _replayed_line_items_statement(
    dynamo_client, image_id: str, receipt_id: int, revision: int, wanted
):
    """The stored override, when it already IS the requested statement.

    Stating line items is two writes: the override, then the summary
    timestamp that makes the stream rewrite the rows. A caller whose
    second write failed retries the same request, which would otherwise
    stop at the revision guard with the trigger never sent. A stored
    row at exactly the revision that request would have produced, whose
    line_items fact and reference equal the requested ones, is that
    request already applied: return it so the caller reaches the trigger
    again. Anything else is a genuine conflict (None).
    """
    stored = dynamo_client.get_receipt_fact_override(image_id, receipt_id)
    if (
        stored is None
        or stored.revision != revision
        or stored.line_items != wanted.line_items
        or stored.line_items_reference != wanted.line_items_reference
    ):
        return None
    return stored


_LINE_ITEMS_REVIEW_NEXT_STEP = (
    "The flag changes no rows. The receipt now leads "
    "list_reconciliation_worklist (queue_reason 'flagged') until the "
    "flag is retracted with value=null; repair it by fixing the labels "
    "or section, or by stating the items with field='line_items'."
)


def _refresh_summary_for_line_items(
    dynamo_client, image_id: str, receipt_id: int
) -> dict:
    """Move the summary's timestamp so the stream rewrites the rows.

    The line-item stage runs on a summary change and reads the fact
    override first, so a fresh ``timestamp_computed`` is what makes a
    newly stated (or retracted) ``line_items`` fact reach the
    RECEIPT_LINE_ITEM rows. Only that field is written: a whole-record
    put from a read here could revert a concurrent summary update.
    """
    from datetime import datetime, timezone

    touched = dynamo_client.touch_receipt_summary_timestamp(
        image_id, receipt_id, datetime.now(timezone.utc).isoformat()
    )
    if not touched:
        return {
            "summary_rewritten": False,
            "next_step": (
                "The receipt has no summary yet, so nothing triggered "
                "the line-item stage; it will read this fact when the "
                "summary is first computed (recompute_receipt_summary)."
            ),
        }
    return {
        "summary_rewritten": True,
        "next_step": (
            "The summary's timestamp_computed was moved; the stream "
            "stage rewrites the receipt's line items within a minute. "
            "Check with get_receipt_line_items."
        ),
    }


async def get_receipt_fact_override_impl(
    dynamo_client, *, image_id: str, receipt_id: int
) -> dict:
    """Read the receipt's owner-stated fact override, if any."""
    from receipt_dynamo.data.shared_exceptions import EntityValidationError

    try:
        override = dynamo_client.get_receipt_fact_override(
            image_id, receipt_id
        )
    except EntityValidationError as exc:
        return {"error": str(exc)}
    return {
        "image_id": image_id,
        "receipt_id": receipt_id,
        "override": (
            _fact_override_payload(override) if override is not None else None
        ),
    }


_SUMMARY_PROCESSOR: Any = None


def _load_summary_processor() -> Any:
    """The summary updater Lambda's ``summary_processor`` module.

    The Lambda image ships it as a flat module on the task root (see the
    MCP Dockerfile); the local stdio server loads the same file from the
    repo checkout it runs in. Either way the recompute is the updater's
    code, never a copy.
    """
    global _SUMMARY_PROCESSOR  # pylint: disable=global-statement
    if _SUMMARY_PROCESSOR is not None:
        return _SUMMARY_PROCESSOR

    # The module builds a table client at import time from this variable.
    # Every call here passes the server's own client, so keep the import
    # from opening a second connection.
    table_env = os.environ.pop("DYNAMODB_TABLE_NAME", None)
    try:
        try:
            module = importlib.import_module("summary_processor")
        except ModuleNotFoundError as exc:
            if exc.name != "summary_processor":
                raise
            source = (
                Path(__file__).resolve().parents[1]
                / "infra/receipt_summary_updater/summary_processor.py"
            )
            spec = importlib.util.spec_from_file_location(
                "receipt_mcp_summary_processor", source
            )
            if spec is None or spec.loader is None or not source.is_file():
                raise ModuleNotFoundError(
                    f"summary_processor not found at {source}",
                    name="summary_processor",
                ) from exc
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
    finally:
        if table_env is not None:
            os.environ["DYNAMODB_TABLE_NAME"] = table_env
    _SUMMARY_PROCESSOR = module
    return module


def _summary_fields(summary, overrides_applied) -> dict:
    """A summary as the fields a recompute is compared on."""
    fields = dict(summary.to_dict())
    fields["overrides_applied"] = list(overrides_applied or [])
    return fields


async def recompute_receipt_summary_impl(
    dynamo_client,
    *,
    image_id: str,
    receipt_id: int,
    dry_run: bool = True,
) -> dict:
    """Recompute one summary with the updater's code; write on request."""
    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError

    refusal = _refuse_protected_fact_table(dynamo_client)
    if refusal:
        return {
            "error": (
                "recompute_receipt_summary refuses the configured table: "
                "summaries are recomputed by hand on the dev table only"
            )
        }
    if type(receipt_id) is not int or receipt_id < 1:
        return {"error": "receipt_id must be a positive integer"}
    if not isinstance(dry_run, bool):
        return {"error": "dry_run must be a boolean"}

    try:
        # The updater deletes an orphan summary when the parent receipt is
        # gone. That cleanup belongs to the stream; a hand recompute of a
        # missing receipt is a mistake to report, not a delete to perform.
        try:
            dynamo_client.get_receipt(image_id, receipt_id)
        except EntityNotFoundError:
            return {
                "error": (
                    f"Receipt {receipt_id} not found for image {image_id}"
                )
            }

        processor = _load_summary_processor()
        try:
            stored_record = dynamo_client.get_receipt_summary(
                image_id, receipt_id
            )
        except EntityNotFoundError:
            stored_record = None

        computed, _category, overrides_applied = (
            processor.compute_receipt_summary(
                image_id, receipt_id, dynamo_client
            )
        )
        recomputed = _summary_fields(computed, overrides_applied)
        stored = (
            _summary_fields(
                stored_record.summary, stored_record.overrides_applied
            )
            if stored_record is not None
            else None
        )
        changed_fields = sorted(
            name
            for name in set(recomputed) | set(stored or {})
            if stored is None or stored.get(name) != recomputed.get(name)
        )

        result: dict[str, Any] = {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "dry_run": dry_run,
            "stored": stored,
            "recomputed": recomputed,
            "changed_fields": changed_fields,
            "applied": False,
        }
        if stored is not None and not changed_fields:
            result["note"] = "Stored summary already matches; not rewritten."
            return result
        if stored is not None and changed_fields == ["item_count"]:
            # A summary write routes the receipt back to the line-item
            # worker, which finalizes item_count from its own rows;
            # writing a recount here would restart that cycle.
            result["item_count_drift"] = True
            result["note"] = (
                "Only item_count differs; the line-item worker owns that "
                "field, so the summary is not rewritten."
            )
            return result
        if dry_run:
            result["note"] = "Re-run with dry_run=false to write the summary."
            return result

        outcome = processor.update_receipt_summary(
            image_id, receipt_id, dynamo_client
        )
        if outcome.get("skipped"):
            result["skipped"] = outcome["skipped"]
            return result
        result["applied"] = True
        return result

    except Exception as e:
        logger.exception("Error recomputing receipt summary")
        return {"error": str(e)}


async def extend_items_section_impl(
    dynamo_client,
    image_id: str,
    receipt_id: int,
    add_line_ids: list,
    dry_run: bool = True,
) -> dict:
    """Extend the ITEMS section, gated on reconciliation arithmetic.

    Apply happens ONLY when the extended zone strictly shrinks |delta|
    AND improves the reconciliation status (mismatch -> near/match, or
    near -> match). On apply, the section keeps its validation_status (a
    verified extension never demotes VALID — the repair_item_sections
    lesson) and the receipt summary is rewritten with a fresh
    timestamp_computed so the stream stage regenerates line items.
    """
    from datetime import datetime, timezone

    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError
    from receipt_dynamo.entities.receipt_section import ReceiptSection
    from receipt_dynamo.entities.receipt_summary_record import (
        ReceiptSummaryRecord,
    )

    try:
        try:
            added = sorted({int(lid) for lid in (add_line_ids or [])})
        except (TypeError, ValueError):
            return {"error": "add_line_ids must be a list of integers"}
        if not added:
            return {
                "error": "add_line_ids must be a non-empty list of integers"
            }

        try:
            details = dynamo_client.get_receipt_details(image_id, receipt_id)
        except EntityNotFoundError:
            return {
                "error": (
                    f"Receipt {receipt_id} not found for image {image_id}"
                )
            }

        receipt_line_ids = {line.line_id for line in details.lines or []}
        unknown = sorted(set(added) - receipt_line_ids)
        if unknown:
            return {
                "error": (
                    f"line_ids {unknown} do not exist on receipt "
                    f"{receipt_id} (image {image_id})"
                )
            }

        try:
            sections = dynamo_client.get_receipt_sections_from_receipt(
                image_id, receipt_id
            )
        except EntityNotFoundError:
            sections = []
        items_section = next(
            (s for s in sections or [] if s.section_type == "ITEMS"), None
        )
        if items_section is None:
            return {
                "error": (
                    f"Receipt {receipt_id} (image {image_id}) has no ITEMS "
                    "section to extend. Use create_receipt_section instead."
                )
            }

        current_lids = sorted(int(x) for x in items_section.line_ids or [])
        already = sorted(set(added) & set(current_lids))
        if already:
            return {
                "error": (
                    f"line_ids {already} are already in the ITEMS section"
                )
            }

        # Lines claimed by another section are exactly how summary/payment
        # rows leak into ITEMS — refuse rather than double-claim them.
        for section in sections or []:
            if section.section_type == "ITEMS":
                continue
            overlap = sorted(
                set(added) & {int(x) for x in section.line_ids or []}
            )
            if overlap:
                return {
                    "error": (
                        f"line_ids {overlap} already belong to section "
                        f"{section.section_type}; refusing to double-claim"
                    )
                }

        try:
            record = dynamo_client.get_receipt_summary(image_id, receipt_id)
        except EntityNotFoundError:
            return {
                "error": (
                    "No RECEIPT_SUMMARY baseline for this receipt; an "
                    "extension cannot be arithmetic-verified. Refusing."
                )
            }
        summary, baseline = _summary_baseline(record)
        if baseline is None:
            return {
                "error": (
                    "Summary has no usable baseline (no subtotal and no "
                    "grand_total); an extension cannot be verified."
                )
            }

        # When the section is row-anchored, keep the anchor consistent:
        # every line must be covered by a ReceiptRow, and rows are the
        # authoritative grouping (widen line_ids to the covering union).
        extended_lids = sorted(set(current_lids) | set(added))
        final_lids = extended_lids
        new_row_ids = items_section.row_ids
        if items_section.row_ids is not None:
            rows = (
                dynamo_client.get_receipt_rows_from_receipt(
                    image_id, receipt_id
                )
                or []
            )
            covering = [
                r
                for r in rows
                if set(int(x) for x in r.line_ids) & set(extended_lids)
            ]
            union: set[int] = set()
            for r in covering:
                union |= {int(x) for x in r.line_ids}
            uncovered = sorted(set(extended_lids) - union)
            if uncovered:
                return {
                    "error": (
                        f"line_ids {uncovered} map to no ReceiptRow; "
                        "refusing to break the section's row anchor"
                    )
                }
            new_row_ids = sorted({int(r.row_id) for r in covering})
            if union != set(extended_lids):
                final_lids = sorted(union)

        words = _extraction_words(details)
        before = _evaluate_items_zone(words, summary, current_lids)
        after = _evaluate_items_zone(words, summary, final_lids)

        result: dict[str, Any] = {
            "image_id": image_id,
            "receipt_id": receipt_id,
            "added_line_ids": added,
            "current_line_ids": current_lids,
            "extended_line_ids": final_lids,
            "before": before,
            "after": after,
            "dry_run": dry_run,
            "applied": False,
        }

        from receipt_upload.line_items.geometry import (
            items_boundary_extension_guard,
        )

        verified, refusal = items_boundary_extension_guard(before, after)
        if not verified:
            result["verified"] = False
            result["refusal"] = refusal
            return result

        result["verified"] = True
        if dry_run:
            result["note"] = (
                "Arithmetic guard passed; re-run with dry_run=false to "
                "apply."
            )
            return result

        model_source = items_section.model_source or ""
        if "mcp-extend-items-v1" not in model_source:
            model_source = (
                f"{model_source}+mcp-extend-items-v1"
                if model_source
                else "mcp-extend-items-v1"
            )
        updated = ReceiptSection(
            receipt_id=items_section.receipt_id,
            image_id=items_section.image_id,
            section_type="ITEMS",
            line_ids=final_lids,
            created_at=items_section.created_at,
            confidence=items_section.confidence,
            model_source=model_source,
            # Preserve the prior status: the extension is reconciliation-
            # verified, and demoting VALID would hide the section from the
            # extractor's VALID gate (the repair_item_sections lesson).
            validation_status=items_section.validation_status,
            row_ids=new_row_ids,
        )
        dynamo_client.update_receipt_section(updated)

        # Rewrite the summary with a fresh timestamp_computed so the
        # stream stage regenerates the receipt's line items over the
        # extended section.
        refreshed = ReceiptSummaryRecord(
            summary=record.summary,
            timestamp_computed=datetime.now(timezone.utc).isoformat(),
        )
        dynamo_client.update_receipt_summary(refreshed)

        result["applied"] = True
        result["summary_rewritten"] = True
        result["validation_status"] = items_section.validation_status or "NONE"
        result["model_source"] = model_source
        return result

    except Exception as e:
        logger.exception("Error extending items section")
        return {"error": str(e)}


async def list_reconciliation_worklist_impl(
    dynamo_client,
    merchant_name: Optional[str] = None,
    status: str = "mismatch",
    limit: int = 25,
) -> dict:
    """Queue of receipts failing reconciliation, worst |delta| first."""
    from receipt_dynamo.data.shared_exceptions import EntityNotFoundError

    page_size = 1000
    max_pages = 25  # scan cap: 25k RECEIPT_LINE_ITEM rows
    max_summary_fetches = 300

    try:
        normalized_status = str(status or "mismatch").strip().lower()
        if normalized_status not in _RECON_SEVERITY:
            return {
                "error": (
                    f"Invalid status {status!r}; expected one of "
                    f"{sorted(_RECON_SEVERITY)}"
                )
            }
        try:
            limit = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            return {"error": "limit must be an integer"}

        receipts: dict[tuple, dict] = {}
        last_key = None
        pages = 0
        scan_truncated = False
        while True:
            batch, last_key = dynamo_client.list_receipt_line_items(
                limit=page_size, last_evaluated_key=last_key
            )
            pages += 1
            for li in batch:
                bucket = receipts.setdefault(
                    (li.image_id, li.receipt_id),
                    {
                        "merchant": None,
                        "items": 0,
                        "priced": [],
                        "statuses": set(),
                        "rows": [],
                    },
                )
                bucket["items"] += 1
                bucket["rows"].append(li)
                bucket["priced"].append(
                    {
                        "price": float(li.price),
                        "is_discount": bool(li.is_discount),
                    }
                )
                if li.merchant_name and not bucket["merchant"]:
                    bucket["merchant"] = li.merchant_name
                if li.reconciliation_status:
                    bucket["statuses"].add(li.reconciliation_status)
            if last_key is None:
                break
            if pages >= max_pages:
                scan_truncated = True
                break

        # The mismatch queue is the repair queue, so it also carries
        # receipts flagged needs_review (whatever their arithmetic) and
        # near receipts whose gap is too wide (decided below, once the
        # delta is known). Mismatches are appended first so the summary
        # fetch cap never starves them.
        review_queue = normalized_status == "mismatch"
        flagged = (
            _line_item_review_flags(dynamo_client) if review_queue else {}
        )
        for key in flagged:
            if key in receipts:
                continue
            # Not seen by the scan above: either the receipt has no rows
            # (it still needs repair) or the scan was cut short before
            # reaching them. Read its rows directly, so a capped scan
            # never reports a flagged receipt as empty.
            bucket = receipts.setdefault(
                key,
                {
                    "merchant": None,
                    "items": 0,
                    "priced": [],
                    "statuses": set(),
                    "rows": [],
                },
            )
            try:
                rows = dynamo_client.get_receipt_line_items_from_receipt(*key)
            except EntityNotFoundError:
                rows = []
            for li in rows:
                bucket["items"] += 1
                bucket["rows"].append(li)
                bucket["priced"].append(
                    {
                        "price": float(li.price),
                        "is_discount": bool(li.is_discount),
                    }
                )
                if li.merchant_name and not bucket["merchant"]:
                    bucket["merchant"] = li.merchant_name
                if li.reconciliation_status:
                    bucket["statuses"].add(li.reconciliation_status)

        needle = (merchant_name or "").strip().lower()
        candidates = []
        near_candidates = []
        for (img, rid), bucket in receipts.items():
            statuses = bucket["statuses"]
            receipt_status = (
                max(statuses, key=lambda s: _RECON_SEVERITY[s])
                if statuses
                else "no-baseline"
            )
            is_flagged = (img, rid) in flagged
            maybe_wide = review_queue and receipt_status == "near"
            if (
                receipt_status != normalized_status
                and not is_flagged
                and not maybe_wide
            ):
                continue
            merchant = bucket["merchant"]
            if needle and is_flagged and not merchant:
                # A flagged receipt may have no rows to carry a merchant
                # ("extractor found nothing"); ask its summary before the
                # merchant filter drops it.
                try:
                    merchant = dynamo_client.get_receipt_summary(
                        img, rid
                    ).merchant_name
                except EntityNotFoundError:
                    merchant = None
                bucket["merchant"] = merchant
            if needle and needle not in (merchant or "").lower():
                continue
            cand = {
                "image_id": img,
                "receipt_id": rid,
                "merchant": bucket["merchant"],
                "items": bucket["items"],
                "priced": bucket["priced"],
                "owner_stated": _rows_are_owner_stated(bucket["rows"]),
                "reconciliation_status": receipt_status,
            }
            if is_flagged:
                cand["queue_reason"] = "flagged"
                cand["review_reason"] = flagged[
                    (img, rid)
                ].line_items_review_reference
            elif receipt_status == normalized_status:
                cand["queue_reason"] = receipt_status
            else:
                cand["queue_reason"] = "near-wide"
            (
                near_candidates
                if cand["queue_reason"] == "near-wide"
                else candidates
            ).append(cand)
        # Flagged receipts, then mismatches, then near ones: the summary
        # fetch below is capped, and the cap must fall on the receipts
        # least likely to need repair.
        candidates.sort(key=lambda c: c["queue_reason"] != "flagged")
        candidates.extend(near_candidates)

        for i, cand in enumerate(candidates):
            priced = cand.pop("priced")
            rows_stated = cand["owner_stated"]
            excluded_sum = _stored_items_sum(priced, rows_stated)
            figures = None
            baseline = None
            if i < max_summary_fetches:
                try:
                    record = dynamo_client.get_receipt_summary(
                        cand["image_id"], cand["receipt_id"]
                    )
                    figures, baseline = _summary_baseline(record)
                except EntityNotFoundError:
                    figures, baseline = None, None
            recon = _reconcile_stored_items(priced, figures, rows_stated)
            items_sum = (
                recon.item_sum if recon.item_sum is not None else excluded_sum
            )
            if recon.baseline is not None:
                baseline = recon.baseline
            cand["items_sum"] = items_sum
            cand["subtotal"] = baseline
            cand["delta"] = (
                round(items_sum - baseline, 2)
                if baseline is not None
                else None
            )

        # Decided before the filter below drops unjudged near receipts,
        # so a queue cut short by the fetch budget never reads as complete.
        summaries_truncated = len(candidates) > max_summary_fetches

        # A near receipt belongs in the repair queue only when its gap
        # is wide; one whose summary was not fetched cannot be judged.
        candidates = [
            cand
            for cand in candidates
            if cand["queue_reason"] != "near-wide"
            or _is_near_wide(cand["delta"], cand["subtotal"])
        ]

        # Flagged receipts first (someone said they are wrong), then
        # the worst arithmetic.
        candidates.sort(
            key=lambda c: (
                c["queue_reason"] != "flagged",
                c["delta"] is None,
                -abs(c["delta"]) if c["delta"] is not None else 0.0,
            )
        )

        return {
            "status": normalized_status,
            "merchant_filter": merchant_name,
            "receipts_scanned": len(receipts),
            "matching": len(candidates),
            "worklist": candidates[:limit],
            "scan_truncated": scan_truncated,
            "summaries_truncated": summaries_truncated,
        }

    except Exception as e:
        logger.exception("Error listing reconciliation worklist")
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Web analytics — Athena over CloudFront access logs.
# Glue table + workgroup are created by infra/components/web_analytics.
# All beacon parsing / WARP+bot classification / PT bucketing lives here in
# SQL so the logic stays version-controlled rather than in a Glue view.
# ---------------------------------------------------------------------------
ANALYTICS_DB = "portfolio_analytics"
ANALYTICS_WORKGROUP = "portfolio_analytics"
ANALYTICS_REGION = "us-east-1"


def _analytics_check_date(d: str) -> str:
    # Athena's ExecutionParameters bind predicate placeholders as integer
    # (varchar/date params fail), so the structured tools validate inputs
    # strictly and interpolate. Constraining the shape (YYYY-MM-DD) keeps
    # interpolation injection-safe.
    import re

    if not re.match(r"^\d{4}-\d{2}-\d{2}$", d or ""):
        raise ValueError(f"date must be YYYY-MM-DD, got {d!r}")
    return d


def _athena_run(sql: str, max_wait: int = 90, max_rows: int = 5000) -> list:
    """Run a query in the analytics workgroup; return rows as list[dict]."""
    import time

    import boto3

    ath = boto3.client("athena", region_name=ANALYTICS_REGION)
    qid = ath.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": ANALYTICS_DB},
        WorkGroup=ANALYTICS_WORKGROUP,
    )["QueryExecutionId"]
    waited = 0.0
    while True:
        status = ath.get_query_execution(QueryExecutionId=qid)[
            "QueryExecution"
        ]["Status"]
        state = status["State"]
        if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        time.sleep(1.0)
        waited += 1.0
        if waited > max_wait:
            ath.stop_query_execution(QueryExecutionId=qid)
            raise TimeoutError(f"Athena query timed out after {max_wait}s")
    if state != "SUCCEEDED":
        raise RuntimeError(status.get("StateChangeReason", "query failed"))
    rows, header, token = [], None, None
    while True:
        kwargs = {"QueryExecutionId": qid, "MaxResults": 1000}
        if token:
            kwargs["NextToken"] = token
        resp = ath.get_query_results(**kwargs)
        for row in resp["ResultSet"]["Rows"]:
            vals = [cell.get("VarCharValue") for cell in row["Data"]]
            if header is None:
                header = vals
                continue
            rows.append(dict(zip(header, vals)))
        if len(rows) >= max_rows:
            break
        token = resp.get("NextToken")
        if not token:
            break
    return rows


def _analytics_base_cte(start_date: str, end_date: str) -> str:
    """Shared CTE over the curated web_events table (already parsed/classified
    by the transform Lambda). Partition-pruned by the UTC `dt` column; widened a
    day on each side so PT-day bucketing at the edges stays correct.
    """
    s = _analytics_check_date(start_date)
    e = _analytics_check_date(end_date)
    pt = "(ts_utc AT TIME ZONE 'UTC') AT TIME ZONE 'America/Los_Angeles'"
    return f"""
WITH base AS (
  SELECT
    date_format({pt}, '%Y-%m-%d') AS pt_date,
    date_format({pt}, '%Y-%m-%d %H:%i:%s') AS pt_time,
    request_ip, uri, status, referrer AS ref,
    is_beacon, event, evt_path, sid, is_warp, is_bot,
    org, city, country, is_hosting
  FROM {ANALYTICS_DB}.web_events
  WHERE dt BETWEEN date_format(date_add('day', -1, DATE '{s}'), '%Y-%m-%d')
              AND date_format(date_add('day',  1, DATE '{e}'), '%Y-%m-%d')
)"""


async def analytics_traffic_impl(start_date: str, end_date: str) -> dict:
    try:
        s = _analytics_check_date(start_date)
        e = _analytics_check_date(end_date)
        sql = _analytics_base_cte(s, e) + f"""
SELECT pt_date,
  count(*) AS requests_total,
  count_if(NOT is_bot AND NOT is_warp) AS requests_outside_human,
  count_if(is_warp) AS requests_warp,
  count_if(is_bot) AS requests_bot,
  count(DISTINCT IF(is_beacon AND NOT is_bot AND NOT is_warp AND sid <> '', sid, NULL)) AS human_sessions,
  count_if(is_beacon AND event = 'page_view' AND NOT is_bot AND NOT is_warp) AS human_pageviews
FROM base
WHERE pt_date BETWEEN '{s}' AND '{e}'
GROUP BY pt_date
ORDER BY pt_date
"""
        return {
            "start": s,
            "end": e,
            "timezone": "America/Los_Angeles",
            "days": _athena_run(sql),
        }
    except Exception as exc:
        logger.exception("analytics_traffic failed")
        return {"error": str(exc)}


async def analytics_sessions_impl(
    start_date, end_date, humans_only=True, limit=50
) -> dict:
    try:
        s = _analytics_check_date(start_date)
        e = _analytics_check_date(end_date)
        limit = max(1, min(int(limit), 500))
        flt = "AND NOT is_bot AND NOT is_warp" if humans_only else ""
        sql = _analytics_base_cte(s, e) + f"""
SELECT sid,
  min(pt_time) AS first_seen,
  max(pt_time) AS last_seen,
  arbitrary(request_ip) AS ip,
  arbitrary(org) AS org,
  arbitrary(city) AS city,
  arbitrary(country) AS country,
  bool_or(is_hosting) AS is_hosting,
  array_join(array_agg(DISTINCT evt_path) FILTER (WHERE evt_path <> ''), ', ') AS pages,
  count_if(event = 'page_view') AS pageviews,
  count_if(event = 'scroll_depth') AS scroll_events,
  count_if(event = 'reader_summary') AS reader_summaries,
  count(*) AS beacons
FROM base
WHERE is_beacon AND sid <> '' AND pt_date BETWEEN '{s}' AND '{e}' {flt}
GROUP BY sid
ORDER BY beacons DESC
LIMIT {limit}
"""
        return {
            "start": s,
            "end": e,
            "humans_only": humans_only,
            "sessions": _athena_run(sql),
        }
    except Exception as exc:
        logger.exception("analytics_sessions failed")
        return {"error": str(exc)}


async def analytics_recent_impl(hours=6, humans_only=True, limit=50) -> dict:
    """Most recent human page views (newest first) from curated web_events.

    A time-window query (last N hours) rather than a date range, so it answers
    "who just visited" in one call. Freshness tracks the transform cadence.
    """
    try:
        hours = max(1, min(int(hours), 48))
        limit = max(1, min(int(limit), 200))
        flt = "AND NOT is_bot AND NOT is_warp" if humans_only else ""
        pt = "(ts_utc AT TIME ZONE 'UTC') AT TIME ZONE 'America/Los_Angeles'"
        # Widen the dt floor to cover the whole look-back plus a 1-day UTC edge
        # buffer, so a 48h window early in the UTC day doesn't drop the
        # two-days-ago partition before the ts_utc filter can see it.
        day_span = hours // 24 + 2
        sql = f"""
SELECT
  date_format({pt}, '%Y-%m-%d %H:%i:%s') AS pt_time,
  request_ip AS ip,
  org, city, country, is_hosting,
  evt_path AS page,
  referrer AS ref,
  sid
FROM {ANALYTICS_DB}.web_events
WHERE dt >= date_format(date_add('day', -{day_span}, current_date), '%Y-%m-%d')
  AND ts_utc >= date_add('hour', -{hours}, CAST((now() AT TIME ZONE 'UTC') AS timestamp))
  AND is_beacon AND event = 'page_view'
  {flt}
ORDER BY ts_utc DESC
LIMIT {limit}
"""
        return {
            "hours": hours,
            "humans_only": humans_only,
            "rows": _athena_run(sql),
        }
    except Exception as exc:
        logger.exception("analytics_recent failed")
        return {"error": str(exc)}


async def analytics_top_impl(
    dimension, start_date, end_date, limit=15, humans_only=True
) -> dict:
    try:
        s = _analytics_check_date(start_date)
        e = _analytics_check_date(end_date)
        limit = max(1, min(int(limit), 200))
        flt = "AND NOT is_bot AND NOT is_warp" if humans_only else ""
        if dimension == "page":
            col = "evt_path"
            extra = "AND is_beacon AND event = 'page_view' AND evt_path <> ''"
        elif dimension == "referrer":
            col = "ref"
            extra = "AND ref <> '' AND ref <> '-' AND ref NOT LIKE '%tylernorlund%'"
        elif dimension == "ip":
            col = "request_ip"
            extra = ""
        elif dimension == "country":
            col = "country"
            extra = "AND country IS NOT NULL"
        elif dimension == "org":
            col = "org"
            extra = "AND org IS NOT NULL"
        else:
            return {
                "error": "dimension must be: page, referrer, ip, country, org"
            }
        sql = _analytics_base_cte(s, e) + f"""
SELECT {col} AS value, count(*) AS hits, count(DISTINCT IF(sid <> '', sid, NULL)) AS sessions
FROM base
WHERE pt_date BETWEEN '{s}' AND '{e}' {extra} {flt}
GROUP BY {col}
ORDER BY hits DESC
LIMIT {limit}
"""
        return {
            "dimension": dimension,
            "start": s,
            "end": e,
            "top": _athena_run(sql),
        }
    except Exception as exc:
        logger.exception("analytics_top failed")
        return {"error": str(exc)}


async def analytics_ip_impl(ip, start_date, end_date) -> dict:
    try:
        import re

        if not re.match(r"^[0-9a-fA-F:.]+$", ip or ""):
            return {"error": f"invalid ip: {ip!r}"}
        s = _analytics_check_date(start_date)
        e = _analytics_check_date(end_date)
        sql = _analytics_base_cte(s, e) + f"""
SELECT pt_time, uri, status, ref,
  IF(is_beacon, event, NULL) AS event,
  IF(is_beacon, evt_path, NULL) AS evt_path,
  is_warp, is_bot
FROM base
WHERE request_ip = '{ip}' AND pt_date BETWEEN '{s}' AND '{e}'
  AND uri NOT LIKE '/_next/%' AND uri NOT LIKE '/assets/%'
  AND NOT regexp_like(uri, '[.](js|css|woff2?|png|jpe?g|svg|ico|avif|webp|map)$')
ORDER BY pt_time
LIMIT 300
"""
        return {
            "ip": ip,
            "start": s,
            "end": e,
            "note": "org/geo not included; look up separately",
            "requests": _athena_run(sql),
        }
    except Exception as exc:
        logger.exception("analytics_ip failed")
        return {"error": str(exc)}


async def analytics_query_impl(sql: str) -> dict:
    """Run an ad-hoc read-only analytics query.

    Allowlist: a single SELECT/WITH statement. The real guarantee is least
    privilege, not string matching — the MCP role grants only read-only Athena +
    Glue on the analytics database and S3 read on the analytics buckets, so a
    query physically cannot write, run DDL, or read data outside this database
    regardless of its text.
    """
    try:
        stmt = (sql or "").strip().rstrip(";").strip()
        if ";" in stmt:
            return {"error": "only a single statement is allowed"}
        if not stmt.lower().startswith(("select", "with")):
            return {"error": "only read-only SELECT/WITH queries are allowed"}
        return {"rows": _athena_run(stmt), "sql": stmt}
    except Exception as exc:
        logger.exception("analytics_query failed")
        return {"error": str(exc)}


async def analytics_ga_impl(start_date: str, end_date: str) -> dict:
    try:
        s = _analytics_check_date(start_date)
        e = _analytics_check_date(end_date)
        sql = f"""
SELECT dt, sessions, total_users, new_users, pageviews, engaged_sessions
FROM {ANALYTICS_DB}.ga_daily
WHERE dt BETWEEN '{s}' AND '{e}'
ORDER BY dt
"""
        return {
            "start": s,
            "end": e,
            "timezone": "America/Los_Angeles (GA property TZ)",
            "days": _athena_run(sql),
        }
    except Exception as exc:
        logger.exception("analytics_ga failed")
        return {"error": str(exc)}


async def analytics_reconcile_impl(start_date: str, end_date: str) -> dict:
    try:
        s = _analytics_check_date(start_date)
        e = _analytics_check_date(end_date)
        pt = "(ts_utc AT TIME ZONE 'UTC') AT TIME ZONE 'America/Los_Angeles'"
        sql = f"""
WITH beacon AS (
  SELECT
    date_format({pt}, '%Y-%m-%d') AS pt_date,
    count(DISTINCT IF(
      is_beacon AND NOT is_bot AND NOT is_warp AND sid <> '', sid, NULL
    )) AS beacon_human_sessions,
    count_if(
      is_beacon AND event = 'page_view' AND NOT is_bot AND NOT is_warp
    ) AS beacon_pageviews
  FROM {ANALYTICS_DB}.web_events
  WHERE dt BETWEEN date_format(date_add('day', -1, DATE '{s}'), '%Y-%m-%d')
              AND date_format(date_add('day',  1, DATE '{e}'), '%Y-%m-%d')
  GROUP BY 1
)
SELECT
  coalesce(g.dt, b.pt_date) AS dt,
  g.sessions AS ga_sessions,
  g.engaged_sessions AS ga_engaged,
  g.pageviews AS ga_pageviews,
  b.beacon_human_sessions,
  b.beacon_pageviews
FROM {ANALYTICS_DB}.ga_daily g
FULL OUTER JOIN beacon b ON g.dt = b.pt_date
WHERE coalesce(g.dt, b.pt_date) BETWEEN '{s}' AND '{e}'
ORDER BY 1
"""
        return {
            "start": s,
            "end": e,
            "note": (
                "GA = Google bot-filtered but adblock-leaky; beacon = "
                "first-party humans (bots + WARP excluded)."
            ),
            "days": _athena_run(sql),
        }
    except Exception as exc:
        logger.exception("analytics_reconcile failed")
        return {"error": str(exc)}


async def analytics_github_impl(start_date: str, end_date: str) -> dict:
    """GitHub repo traffic (snapshotted past the API's 14-day window)."""
    try:
        s = _analytics_check_date(start_date)
        e = _analytics_check_date(end_date)
        daily_sql = f"""
SELECT event_day AS dt, repo,
  sum(IF(metric = 'views', cnt, 0)) AS views,
  sum(IF(metric = 'views', uniques, 0)) AS view_uniques,
  sum(IF(metric = 'clones', cnt, 0)) AS clones,
  sum(IF(metric = 'clones', uniques, 0)) AS clone_uniques
FROM {ANALYTICS_DB}.github_traffic
WHERE metric IN ('views', 'clones') AND event_day BETWEEN '{s}' AND '{e}'
GROUP BY event_day, repo
ORDER BY event_day
"""
        # Referrers/paths are 14-day aggregates; show the most recent snapshot.
        agg_sql = f"""
WITH latest AS (
  SELECT repo, metric, max(snapshot_date) AS snap
  FROM {ANALYTICS_DB}.github_traffic
  WHERE metric IN ('referrer', 'path')
  GROUP BY repo, metric
)
SELECT g.repo, g.metric, g.item, g.cnt, g.uniques, g.snapshot_date
FROM {ANALYTICS_DB}.github_traffic g
JOIN latest l
  ON g.repo = l.repo AND g.metric = l.metric AND g.snapshot_date = l.snap
WHERE g.item <> ''
ORDER BY g.metric, g.cnt DESC
"""
        agg = _athena_run(agg_sql)
        return {
            "start": s,
            "end": e,
            "note": (
                "Clones are mostly CI/bot noise; referrers + views are the "
                "human-traffic signal. Referrers/paths reflect the latest "
                "14-day snapshot."
            ),
            "daily": _athena_run(daily_sql),
            "referrers": [r for r in agg if r.get("metric") == "referrer"],
            "paths": [r for r in agg if r.get("metric") == "path"],
        }
    except Exception as exc:
        logger.exception("analytics_github failed")
        return {"error": str(exc)}


async def list_training_jobs_impl(
    dynamo_client,
    limit: int = 20,
    status_filter: Optional[str] = None,
) -> dict:
    """List LayoutLM training jobs with F1 scores, hyperparameters, and status."""
    try:
        if status_filter:
            jobs, _ = dynamo_client.list_jobs_by_status(
                status=status_filter,
            )
        else:
            jobs, _ = dynamo_client.list_jobs()

        results = []
        for job in sorted(
            jobs,
            key=lambda j: str(j.created_at) if j.created_at else "",
            reverse=True,
        ):
            r = job.results or {}
            if isinstance(r, str):
                r = json.loads(r)
            config = job.job_config or {}
            if isinstance(config, str):
                config = json.loads(config)
            results.append(
                {
                    "name": job.name,
                    "status": job.status,
                    "created_at": (
                        str(job.created_at) if job.created_at else None
                    ),
                    "best_f1": r.get("best_f1"),
                    "best_epoch": r.get("best_epoch"),
                    "num_train_samples": r.get("num_train_samples"),
                    "num_val_samples": r.get("num_val_samples"),
                    "learning_rate": config.get("learning_rate"),
                    "epochs": config.get("epochs"),
                    "batch_size": config.get("batch_size"),
                    "merge_amounts": config.get("merge_amounts"),
                    "early_stopping_patience": config.get(
                        "early_stopping_patience"
                    ),
                }
            )

        return {
            "total": len(results),
            "jobs": results[:limit],
        }

    except Exception as e:
        logger.exception("Error listing training jobs")
        return {"error": str(e)}


async def get_training_metrics_impl(
    dynamo_client,
    job_name: str,
) -> dict:
    """Get epoch-by-epoch training metrics for a specific training job."""
    try:
        jobs, _ = dynamo_client.get_job_by_name(job_name)
        if not jobs:
            return {"error": f"No job found with name: {job_name}"}
        job = jobs[0]

        metrics, _ = dynamo_client.list_job_metrics(job.job_id)

        # Group by epoch, filter to eval and training metrics
        by_epoch: dict[int, dict[str, Any]] = {}
        for m in metrics:
            if m.metric_name.startswith("eval_") or m.metric_name in (
                "loss",
                "learning_rate",
            ):
                epoch = m.epoch if m.epoch is not None else 0
                if epoch not in by_epoch:
                    by_epoch[epoch] = {}
                by_epoch[epoch][m.metric_name] = m.value

        return {
            "job_name": job.name,
            "job_id": job.job_id,
            "status": job.status,
            "total_metrics": len(metrics),
            "epochs": dict(sorted(by_epoch.items())),
        }

    except Exception as e:
        logger.exception("Error getting training metrics")
        return {"error": str(e)}


async def get_active_model_impl(dynamo_client) -> dict:
    """Show which model is marked as active for inference."""
    try:
        active = dynamo_client.get_active_model_job()
        if active:
            r = active.results or {}
            if isinstance(r, str):
                r = json.loads(r)
            return {
                "name": active.name,
                "job_id": active.job_id,
                "best_f1": r.get("best_f1"),
                "best_checkpoint_s3_path": r.get("best_checkpoint_s3_path"),
                "tags": active.tags,
            }
        else:
            return {"error": "No active model job found"}

    except Exception as e:
        logger.exception("Error getting active model")
        return {"error": str(e)}


def coreml_bundle_reference(job) -> tuple[str, str]:
    """Resolve a Job's immutable export identity without accessing services."""
    from urllib.parse import urlparse

    results = job.results or {}
    if isinstance(results, str):
        results = json.loads(results)
    export_id = results.get("coreml_export_id")
    uri = results.get("coreml_versioned_bundle_s3_uri")
    if uri:
        parsed = urlparse(uri)
        match = re.fullmatch(
            r"/coreml/versions/([A-Za-z0-9_-]+)/layoutlm-coreml-bundle\.zip",
            parsed.path,
        )
        if parsed.scheme != "s3" or not parsed.netloc or not match:
            raise ValueError("job has an invalid versioned CoreML bundle URI")
        if export_id and export_id != match[1]:
            raise ValueError("job CoreML export ID does not match bundle URI")
        export_id = match[1]
    if not export_id:
        raise ValueError(
            "job has no exported CoreML bundle; export before promoting"
        )
    if not isinstance(export_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_-]+", export_id
    ):
        raise ValueError("job has an invalid CoreML export ID")
    return export_id, (
        f"coreml/versions/{export_id}/layoutlm-coreml-bundle.zip"
    )


async def set_active_model_impl(
    dynamo_client,
    job_name: str,
    training_bucket: str | None = None,
    s3_client=None,
    resolved_job=None,
) -> dict:
    """Promote an exported bundle and align the active Job tag and S3 pointer.

    Preflight the target bucket before changing tags. If publishing the pointer
    fails, restore the previous tags and report any failed compensation. S3 and
    DynamoDB cannot participate in one atomic transaction.
    """
    from datetime import datetime, timezone

    import boto3
    import botocore.exceptions

    try:
        if resolved_job is not None:
            # Reuse the Job just copied by the CLI. Both a name-index query
            # and the client's default primary-key read may lag that write.
            job = resolved_job
            if job.name != job_name:
                raise ValueError(
                    "resolved job does not match the requested job name"
                )
        else:
            jobs, _ = dynamo_client.get_job_by_name(job_name)
            if not jobs:
                return {
                    "success": False,
                    "error": f"No job found with name: {job_name}",
                }
            job = jobs[0]
        export_id, bundle_key = coreml_bundle_reference(job)
        training_bucket = training_bucket or _load_config().get(
            "layoutlm_training_bucket"
        )
        if not training_bucket:
            raise ValueError("layoutlm_training_bucket is not configured")
        s3 = s3_client or boto3.client("s3")
        head = s3.head_object(Bucket=training_bucket, Key=bundle_key)
        # Capture the pointer's current ETag so the write below can be
        # conditional. Two overlapping promotions would otherwise both read
        # the same old_active, both flip tags, and race on active.json; the
        # table could end with two active Jobs while workers load whichever
        # pointer landed last. S3 is the arbiter: the loser's write fails
        # with 412 and falls into the rollback path.
        try:
            prior_pointer_etag = s3.head_object(
                Bucket=training_bucket, Key="coreml/active.json"
            )["ETag"]
        except botocore.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") not in (
                "404",
                "NoSuchKey",
                "NotFound",
            ):
                raise
            prior_pointer_etag = None
        pointer = {
            "schema_version": 1,
            "export_id": export_id,
            "training_job_id": job.job_id,
            "training_job_name": job.name,
            "bundle_key": bundle_key,
            "bundle_etag": head["ETag"],
            "bundle_size_bytes": head["ContentLength"],
            "promoted_at": datetime.now(timezone.utc).isoformat(),
            "promoted_by": "set_active_model",
        }
        if not pointer["bundle_etag"] or pointer["bundle_size_bytes"] <= 0:
            raise ValueError("exported CoreML bundle is empty or has no ETag")

        old_active = dynamo_client.get_active_model_job()
        originals = [(job, dict(job.tags or {}))]
        if old_active and old_active.job_id != job.job_id:
            originals.insert(0, (old_active, dict(old_active.tags or {})))
        try:
            if len(originals) == 2:
                old_active.tags = {
                    k: v
                    for k, v in (old_active.tags or {}).items()
                    if k != "active_model"
                }
                dynamo_client.update_job(old_active)
            job.tags = {**(job.tags or {}), "active_model": "true"}
            dynamo_client.update_job(job)
            # Conditional on the ETag read during preflight (or on absence):
            # a concurrent promotion that landed in between makes this raise
            # PreconditionFailed, which the except below turns into a tag
            # rollback instead of a split-brain pointer.
            write_condition = (
                {"IfMatch": prior_pointer_etag}
                if prior_pointer_etag
                else {"IfNoneMatch": "*"}
            )
            s3.put_object(
                Bucket=training_bucket,
                Key="coreml/active.json",
                Body=json.dumps(pointer).encode("utf-8"),
                ContentType="application/json",
                CacheControl="no-cache",
                **write_condition,
            )
        except Exception as error:
            rollback_errors = []
            for original, tags in reversed(originals):
                original.tags = tags
                try:
                    dynamo_client.update_job(original)
                except Exception as rollback_error:
                    rollback_errors.append(str(rollback_error))
            if rollback_errors:
                raise RuntimeError(
                    f"{error}; tag rollback failed: {rollback_errors}"
                ) from error
            raise

        results = job.results or {}
        if isinstance(results, str):
            results = json.loads(results)
        return {
            "success": True,
            "name": job.name,
            "job_id": job.job_id,
            "best_f1": results.get("best_f1"),
            "pointer": pointer,
            "message": f"Set {job.name} as the active model",
        }
    except Exception as error:
        logger.exception("Error setting active model")
        return {"success": False, "error": str(error)}


async def get_label_distribution_impl(dynamo_client) -> dict:
    """Show the distribution of word labels in the training dataset."""
    try:
        from receipt_dynamo.constants import CORE_LABELS

        summary: dict[str, dict[str, int]] = {}

        for label in CORE_LABELS:
            counts: dict[str, int] = defaultdict(int)
            last_key = None

            while True:
                records, last_key = (
                    dynamo_client.get_receipt_word_labels_by_label(
                        label=label,
                        limit=1000,
                        last_evaluated_key=last_key,
                    )
                )

                for record in records:
                    status = (
                        getattr(record, "validation_status", None) or "NONE"
                    )
                    counts[status] += 1

                if last_key is None:
                    break

            total = sum(counts.values())
            summary[label] = {
                "VALID": counts.get("VALID", 0),
                "INVALID": counts.get("INVALID", 0),
                "PENDING": counts.get("PENDING", 0),
                "NEEDS_REVIEW": counts.get("NEEDS_REVIEW", 0),
                "NONE": counts.get("NONE", 0),
                "total": total,
            }

        # Compute grand totals
        grand_total = sum(s["total"] for s in summary.values())
        grand_valid = sum(s["VALID"] for s in summary.values())

        return {
            "labels": summary,
            "grand_total": grand_total,
            "grand_valid": grand_valid,
            "label_count": len(summary),
        }

    except Exception as e:
        logger.exception("Error getting label distribution")
        return {"error": str(e)}


async def main(
    *,
    config: dict[str, Any] | None = None,
    model_activator: ModelActivator | None = None,
) -> None:
    """Run stdio with the entry point's config and model activation policy."""
    if config is not None:
        _load_config(config)
    server.call_tool()(partial(call_tool, model_activator=model_activator))
    logger.info("Starting Receipt MCP Server...")

    # Pre-initialize the DynamoDB client (embeddings are built lazily)
    try:
        get_dynamo_client()
    except Exception as e:
        logger.error("Failed to initialize DynamoDB client: %s", e)
        # Continue anyway - will retry on first tool call

    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


if __name__ == "__main__":
    asyncio.run(main())
