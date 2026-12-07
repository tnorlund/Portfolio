"""Owner-stated receipt facts the photographed receipt cannot supply.

Some receipts carry no printed date (or a merchant line) on the part of
the receipt that was photographed. The summary is recomputed from word
labels whenever a label changes, so a hand-edited summary field is lost
on the next recompute. A ``ReceiptFactOverride`` is the durable place
for such a fact: every stated fact carries its own provenance (a
``*_reference`` saying how the owner knows it), the row carries
``source`` / ``changed_at`` and a ``revision`` for compare-and-swap
updates, and every summary recompute (the Lambda updater and the
backfill script) applies the stated facts through
:func:`apply_fact_override`.

The row is never deleted by the editing tools: retracting the last fact
leaves a row with no facts so the revision keeps increasing and a stale
``expected_revision`` can never become valid again.

The same row also carries the owner's word on the receipt's LINE ITEMS,
which no summary recompute touches:

* ``line_items_review`` flags the extracted line items as known bad
  (``needs_review``), with the reason in its reference, so a review
  queue can list the receipt for an agent or the owner to repair;
* ``line_items`` states the correct items outright. Every writer that
  regenerates RECEIPT_LINE_ITEM rows must write the stated items
  (:func:`owner_stated_line_items`) instead of the extractor's.

Both attributes are written only when stated, so rows that never state
them stay byte-identical to the pre-line-item format.

The owner may also state the receipt's printed AMOUNTS (``grand_total``,
``subtotal``, ``tax``, ``tip``) for the cases no label can express: OCR
split the figure across words ("0." "92"), misread a digit, or never saw
a handwritten tip. They are summary facts like ``date``: stored as
two-decimal strings, applied by :func:`apply_fact_override` to the
summary's ``totals`` and recorded in ``overrides_applied``. Like the
line-item facts they are written only when stated.

Primary key (mirrors the summary row's receipt partition):
    PK: IMAGE#{image_id}
    SK: RECEIPT#{receipt_id:05d}#FACT_OVERRIDE
    TYPE: RECEIPT_FACT_OVERRIDE (GSITYPE only; no other GSI keys)
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from datetime import date as _date
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from receipt_dynamo.data.shared_exceptions import EntityValidationError
from receipt_dynamo.entities.base import DynamoDBEntity
from receipt_dynamo.entities.identifier_mixins import ReceiptIdentifierMixin
from receipt_dynamo.entities.receipt_line_item import ReceiptLineItem
from receipt_dynamo.entities.receipt_summary import ReceiptSummary
from receipt_dynamo.entities.util import _repr_str, assert_valid_uuid

# Summary fields an owner may state. Order is the deterministic order in
# which recomputes apply (and record) them.
# The first two are written on every row (NULL when unstated); the
# amounts are written only when stated, so existing rows keep their bytes.
_ALWAYS_WRITTEN_FACT_FIELDS: tuple[str, ...] = ("date", "merchant_name")
AMOUNT_FACT_FIELDS: tuple[str, ...] = (
    "grand_total",
    "subtotal",
    "tax",
    "tip",
)
OVERRIDABLE_FACT_FIELDS: tuple[str, ...] = (
    _ALWAYS_WRITTEN_FACT_FIELDS + AMOUNT_FACT_FIELDS
)
# Larger than any receipt; keeps a typo ("9200" for "92.00" is fine, a
# pasted card number is not) out of the totals.
MAX_FACT_AMOUNT = Decimal("1000000")
_CENT = Decimal("0.01")
# Line-item facts live on the same row but are applied by the line-item
# writers, never by apply_fact_override (they are not summary fields).
LINE_ITEM_FACT_FIELDS: tuple[str, ...] = ("line_items", "line_items_review")
ALL_FACT_FIELDS: tuple[str, ...] = (
    OVERRIDABLE_FACT_FIELDS + LINE_ITEM_FACT_FIELDS
)
LINE_ITEMS_REVIEW_STATES = frozenset({"needs_review"})
OWNER_STATED_EXTRACTOR_VERSION = "owner-stated-v1"
MAX_STATED_LINE_ITEMS = 500
MAX_STATED_ITEM_NAME_LENGTH = 200
_STATED_ITEM_KEYS = frozenset(
    {"name", "price", "quantity", "unit_price", "is_discount", "line_ids"}
)
FACT_OVERRIDE_SOURCES = frozenset({"owner"})
FACT_OVERRIDE_TYPE = "RECEIPT_FACT_OVERRIDE"
FACT_OVERRIDE_SK_SUFFIX = "FACT_OVERRIDE"
MAX_REVISION = 2**53 - 1

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def fact_reference_field(name: str) -> str:
    """Name of the provenance field that accompanies fact ``name``."""
    if name not in ALL_FACT_FIELDS:
        raise EntityValidationError(
            f"fact must be one of {list(ALL_FACT_FIELDS)}"
        )
    return f"{name}_reference"


def receipt_fact_override_key(
    image_id: str, receipt_id: int
) -> dict[str, Any]:
    """Primary key of the override row for one receipt."""
    try:
        assert_valid_uuid(image_id)
    except ValueError as exc:
        raise EntityValidationError(str(exc)) from exc
    if type(receipt_id) is not int or receipt_id <= 0:
        raise EntityValidationError("receipt_id must be a positive integer")
    return {
        "PK": {"S": f"IMAGE#{image_id}"},
        "SK": {"S": f"RECEIPT#{receipt_id:05d}#{FACT_OVERRIDE_SK_SUFFIX}"},
    }


def check_fact_revision(value: Any) -> None:
    """Revisions are positive ints that DynamoDB numbers hold exactly."""
    if type(value) is not int or not 1 <= value <= MAX_REVISION:
        raise EntityValidationError(
            "revision must be a positive integer (1 .. 2**53 - 1)"
        )


def normalize_fact_date(value: Any) -> str:
    """Return a strict ``YYYY-MM-DD`` calendar date string."""
    if isinstance(value, datetime):
        value = value.date().isoformat()
    elif isinstance(value, _date):
        value = value.isoformat()
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        raise EntityValidationError("date must be an ISO date (YYYY-MM-DD)")
    try:
        _date.fromisoformat(value)
    except ValueError as exc:
        raise EntityValidationError(
            "date must be a valid calendar date (YYYY-MM-DD)"
        ) from exc
    return value


def normalize_fact_amount(value: Any, field_name: str) -> str:
    """Return an owner-stated amount as a two-decimal string.

    Accepts a decimal string or a number, in dollars as printed on the
    receipt ("0.92", 22.01, "$1,234.50"). A refund's negative total is
    allowed; a tip is never negative. An amount with a fraction of a
    cent is refused rather than rounded: the owner states what is
    printed.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise EntityValidationError(f"{field_name} must be a decimal amount")
    text = (
        value.strip().replace("$", "").replace(",", "")
        if isinstance(value, str)
        else repr(value)
    )
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise EntityValidationError(
            f"{field_name} must be a decimal amount"
        ) from exc
    if not amount.is_finite():
        raise EntityValidationError(f"{field_name} must be finite")
    if amount != amount.quantize(_CENT):
        raise EntityValidationError(
            f"{field_name} must have at most two decimal places"
        )
    if abs(amount) >= MAX_FACT_AMOUNT:
        raise EntityValidationError(
            f"{field_name} must be smaller than {MAX_FACT_AMOUNT}"
        )
    if field_name == "tip" and amount < 0:
        raise EntityValidationError("tip must not be negative")
    # "+ 0" turns a negative zero into zero before formatting.
    return f"{amount.quantize(_CENT) + 0:.2f}"


def normalize_changed_at(value: Any) -> str:
    """Return an aware UTC ISO timestamp with the ``+00:00`` suffix."""
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise EntityValidationError(
                "changed_at must be an ISO 8601 timestamp"
            ) from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise EntityValidationError(
            "changed_at must be a timezone-aware datetime or ISO string"
        )
    return value.astimezone(timezone.utc).isoformat()


def _clean_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EntityValidationError(f"{field_name} must be a non-empty string")
    return value.strip()


def _optional_number(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EntityValidationError(f"{field_name} must be a number or None")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise EntityValidationError(
            f"{field_name} must be finite and non-negative"
        )
    return number


def normalize_stated_line_items(value: Any) -> list[dict[str, Any]]:
    """Validate owner-stated line items into their canonical form.

    Each item is a mapping with ``name`` (non-empty) and ``price`` (a
    decimal, negative for a discount) and optionally ``quantity``,
    ``unit_price`` and ``is_discount``, plus ``line_ids`` (the OCR lines
    the item is printed on; required, as on every line-item row). The
    result holds every key, with ``price`` as a two-decimal string, so
    equal statements compare (and serialise) equal.
    """
    if not isinstance(value, list) or not value:
        raise EntityValidationError(
            "line_items must be a non-empty list of items"
        )
    if len(value) > MAX_STATED_LINE_ITEMS:
        raise EntityValidationError(
            f"line_items holds at most {MAX_STATED_LINE_ITEMS} items"
        )
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(value):
        where = f"line_items[{index}]"
        if not isinstance(raw, dict):
            raise EntityValidationError(f"{where} must be an object")
        unknown = sorted(set(raw) - _STATED_ITEM_KEYS)
        if unknown:
            raise EntityValidationError(f"{where} has unknown keys {unknown}")
        name = _clean_text(raw.get("name"), f"{where}.name")
        if len(name) > MAX_STATED_ITEM_NAME_LENGTH:
            # The name becomes part of the row's GSI1 sort key, which
            # DynamoDB caps at 1024 bytes; refuse here, before a
            # regeneration deletes the stored rows and then fails.
            raise EntityValidationError(
                f"{where}.name is longer than "
                f"{MAX_STATED_ITEM_NAME_LENGTH} characters"
            )
        price_raw = raw.get("price")
        if isinstance(price_raw, bool) or not isinstance(
            price_raw, (int, float, str)
        ):
            raise EntityValidationError(f"{where}.price must be a decimal")
        try:
            price = float(price_raw)
        except ValueError as exc:
            raise EntityValidationError(
                f"{where}.price must be a decimal"
            ) from exc
        if not math.isfinite(price):
            raise EntityValidationError(f"{where}.price must be finite")
        is_discount = raw.get("is_discount", False)
        if not isinstance(is_discount, bool):
            raise EntityValidationError(
                f"{where}.is_discount must be a boolean"
            )
        line_ids = raw.get("line_ids")
        if (
            not isinstance(line_ids, list)
            or not line_ids
            or any(
                type(line_id) is not int or line_id < 0 for line_id in line_ids
            )
        ):
            raise EntityValidationError(
                f"{where}.line_ids must be a non-empty list of "
                "non-negative integers (the OCR lines the item is on)"
            )
        items.append(
            {
                "name": name,
                "price": f"{price:.2f}",
                "quantity": _optional_number(
                    raw.get("quantity"), f"{where}.quantity"
                ),
                "unit_price": _optional_number(
                    raw.get("unit_price"), f"{where}.unit_price"
                ),
                "is_discount": is_discount,
                "line_ids": list(line_ids),
            }
        )
    return items


def _stated_item_to_attr(item: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": {"S": item["name"]},
        "price": {"S": item["price"]},
        "is_discount": {"BOOL": item["is_discount"]},
        "line_ids": {"L": [{"N": str(x)} for x in item["line_ids"]]},
    }
    for key in ("quantity", "unit_price"):
        if item[key] is not None:
            entry[key] = {"N": repr(item[key])}
    return {"M": entry}


def _stated_item_from_attr(attr: Any) -> dict[str, Any]:
    try:
        entry = attr["M"]
        raw: dict[str, Any] = {
            "name": entry["name"]["S"],
            "price": entry["price"]["S"],
            "is_discount": bool(entry.get("is_discount", {}).get("BOOL")),
            "line_ids": [
                int(x["N"]) for x in entry.get("line_ids", {}).get("L", [])
            ],
        }
        for key in ("quantity", "unit_price"):
            if key in entry and "N" in entry[key]:
                raw[key] = float(entry[key]["N"])
    except (KeyError, TypeError, ValueError) as exc:
        raise EntityValidationError(
            "line_items must be a list of item maps"
        ) from exc
    return raw


@dataclass(eq=True)
class ReceiptFactOverride(ReceiptIdentifierMixin, DynamoDBEntity):
    """One owner-stated fact row per receipt.

    Attributes:
        image_id: UUID of the image containing the receipt.
        receipt_id: ID of the receipt within the image.
        revision: Positive int, incremented by one on every update and
            checked by compare-and-swap writes. Never resets: retracting
            every fact keeps the row.
        date: ISO calendar date (``YYYY-MM-DD``) or None.
        date_reference: Why the owner knows ``date``; required exactly
            when ``date`` is stated.
        merchant_name: Merchant name or None.
        merchant_name_reference: Why the owner knows ``merchant_name``;
            required exactly when ``merchant_name`` is stated.
        line_items: Owner-stated line items (canonical dicts, see
            :func:`normalize_stated_line_items`) or None. When stated
            they replace the extractor's rows on every regeneration.
        line_items_reference: Why the owner knows ``line_items``.
        line_items_review: ``needs_review`` when the extracted line
            items are known bad and wait for a repair pass, else None.
        line_items_review_reference: What is wrong with them.
        grand_total, subtotal, tax, tip: Owner-stated printed amounts
            as two-decimal strings (see :func:`normalize_fact_amount`)
            or None; each has a ``*_reference`` required exactly when
            it is stated.
        source: Who stated the facts; only ``owner`` today.
        changed_at: Aware UTC ISO timestamp (``+00:00`` convention).
    """

    REQUIRED_KEYS: ClassVar[set[str]] = {
        "PK",
        "SK",
        "TYPE",
        "revision",
        "source",
        "changed_at",
    }

    image_id: str
    receipt_id: int
    revision: int = 1
    date: str | None = None
    date_reference: str | None = None
    merchant_name: str | None = None
    merchant_name_reference: str | None = None
    source: str = "owner"
    changed_at: str | None = None
    line_items: list[dict[str, Any]] | None = None
    line_items_reference: str | None = None
    line_items_review: str | None = None
    line_items_review_reference: str | None = None
    grand_total: str | None = None
    grand_total_reference: str | None = None
    subtotal: str | None = None
    subtotal_reference: str | None = None
    tax: str | None = None
    tax_reference: str | None = None
    tip: str | None = None
    tip_reference: str | None = None

    def __post_init__(self) -> None:
        """Validate and normalise every field."""
        self._validate_receipt_identifiers()
        check_fact_revision(self.revision)
        if self.source not in FACT_OVERRIDE_SOURCES:
            raise EntityValidationError(
                f"source must be one of {sorted(FACT_OVERRIDE_SOURCES)}"
            )
        if self.date is not None:
            self.date = normalize_fact_date(self.date)
        if self.merchant_name is not None:
            self.merchant_name = _clean_text(
                self.merchant_name, "merchant_name"
            )
        for name in AMOUNT_FACT_FIELDS:
            amount = getattr(self, name)
            if amount is not None:
                setattr(self, name, normalize_fact_amount(amount, name))
        if self.line_items is not None:
            self.line_items = normalize_stated_line_items(self.line_items)
        if (
            self.line_items_review is not None
            and self.line_items_review not in LINE_ITEMS_REVIEW_STATES
        ):
            raise EntityValidationError(
                "line_items_review must be None or one of "
                f"{sorted(LINE_ITEMS_REVIEW_STATES)}"
            )
        for name in ALL_FACT_FIELDS:
            reference_name = fact_reference_field(name)
            reference = getattr(self, reference_name)
            if getattr(self, name) is None:
                if reference is not None:
                    raise EntityValidationError(
                        f"{reference_name} must be None when {name} is not "
                        "stated"
                    )
            else:
                setattr(
                    self,
                    reference_name,
                    _clean_text(reference, reference_name),
                )
        self.changed_at = normalize_changed_at(self.changed_at)

    @property
    def facts(self) -> dict[str, str]:
        """The stated (non-None) facts, in application order."""
        return {
            name: value
            for name in OVERRIDABLE_FACT_FIELDS
            if (value := getattr(self, name)) is not None
        }

    @property
    def references(self) -> dict[str, str]:
        """Provenance of each stated fact, keyed by fact name."""
        return {
            name: getattr(self, fact_reference_field(name))
            for name in self.facts
        }

    @property
    def line_item_facts(self) -> dict[str, Any]:
        """The stated line-item facts (never applied to the summary)."""
        return {
            name: value
            for name in LINE_ITEM_FACT_FIELDS
            if (value := getattr(self, name)) is not None
        }

    @property
    def line_item_references(self) -> dict[str, str]:
        """Provenance of each stated line-item fact."""
        return {
            name: getattr(self, fact_reference_field(name))
            for name in self.line_item_facts
        }

    @property
    def line_items_need_review(self) -> bool:
        """True while the extracted line items are flagged known bad."""
        return self.line_items_review == "needs_review"

    def with_fact(
        self,
        name: str,
        value: Any,
        reference: str | None,
        *,
        revision: int,
        changed_at: str | None = None,
    ) -> "ReceiptFactOverride":
        """Return a copy stating (or retracting, when ``value`` is None)
        one fact at ``revision``; the other facts keep their provenance."""
        changes: dict[str, Any] = {
            "revision": revision,
            "changed_at": changed_at,
            name: value,
            fact_reference_field(name): (
                reference if value is not None else None
            ),
        }
        return replace(self, **changes)

    @property
    def key(self) -> dict[str, Any]:
        """Primary key for this override."""
        return receipt_fact_override_key(self.image_id, self.receipt_id)

    def to_item(self) -> dict[str, Any]:
        """Convert to DynamoDB item format (no GSI keys beyond TYPE)."""
        item: dict[str, Any] = {
            **self.key,
            "TYPE": {"S": FACT_OVERRIDE_TYPE},
            "revision": {"N": str(self.revision)},
            "source": {"S": self.source},
            "changed_at": {"S": self.changed_at},
        }
        for name in _ALWAYS_WRITTEN_FACT_FIELDS:
            for attr in (name, fact_reference_field(name)):
                value = getattr(self, attr)
                item[attr] = (
                    {"S": value} if value is not None else {"NULL": True}
                )
        # Amount facts are written only when stated (see module doc).
        for name in AMOUNT_FACT_FIELDS:
            if getattr(self, name) is not None:
                reference_name = fact_reference_field(name)
                item[name] = {"S": getattr(self, name)}
                item[reference_name] = {"S": getattr(self, reference_name)}
        # Line-item facts are written only when stated (see module doc).
        if self.line_items is not None:
            item["line_items"] = {
                "L": [_stated_item_to_attr(it) for it in self.line_items]
            }
            item["line_items_reference"] = {"S": self.line_items_reference}
        if self.line_items_review is not None:
            item["line_items_review"] = {"S": self.line_items_review}
            item["line_items_review_reference"] = {
                "S": self.line_items_review_reference
            }
        return item

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> "ReceiptFactOverride":
        """Create from a DynamoDB item."""
        missing = cls.validate_keys(item, cls.REQUIRED_KEYS)
        if missing:
            raise EntityValidationError(
                f"Missing required keys: {sorted(missing)}"
            )
        if item["TYPE"].get("S") != FACT_OVERRIDE_TYPE:
            raise EntityValidationError(f"TYPE must be {FACT_OVERRIDE_TYPE}")
        pk_parts = item["PK"].get("S", "").split("#")
        sk_parts = item["SK"].get("S", "").split("#")
        if len(pk_parts) != 2 or pk_parts[0] != "IMAGE":
            raise EntityValidationError("PK must match IMAGE#<image_id>")
        if (
            len(sk_parts) != 3
            or sk_parts[0] != "RECEIPT"
            or sk_parts[2] != FACT_OVERRIDE_SK_SUFFIX
        ):
            raise EntityValidationError(
                f"SK must match RECEIPT#<receipt_id>#{FACT_OVERRIDE_SK_SUFFIX}"
            )
        try:
            receipt_id = int(sk_parts[1])
            revision = int(item["revision"]["N"])
        except (KeyError, TypeError, ValueError) as exc:
            raise EntityValidationError(
                "receipt_id and revision must be integers"
            ) from exc

        def optional_string(name: str) -> str | None:
            attr = item.get(name)
            if isinstance(attr, dict) and "S" in attr:
                return str(attr["S"])
            return None

        line_items = None
        line_items_attr = item.get("line_items")
        if isinstance(line_items_attr, dict) and "L" in line_items_attr:
            line_items = [
                _stated_item_from_attr(entry) for entry in line_items_attr["L"]
            ]

        return cls(
            image_id=pk_parts[1],
            receipt_id=receipt_id,
            revision=revision,
            date=optional_string("date"),
            date_reference=optional_string("date_reference"),
            merchant_name=optional_string("merchant_name"),
            merchant_name_reference=optional_string("merchant_name_reference"),
            source=item["source"].get("S", ""),
            changed_at=item["changed_at"].get("S"),
            line_items=line_items,
            line_items_reference=optional_string("line_items_reference"),
            line_items_review=optional_string("line_items_review"),
            line_items_review_reference=optional_string(
                "line_items_review_reference"
            ),
            **{
                attr: optional_string(attr)
                for name in AMOUNT_FACT_FIELDS
                for attr in (name, fact_reference_field(name))
            },
        )

    def __repr__(self) -> str:
        """Return string representation."""
        return (
            "ReceiptFactOverride("
            f"image_id={_repr_str(self.image_id[:8] + '...')}, "
            f"receipt_id={self.receipt_id}, "
            f"revision={self.revision}, "
            f"date={_repr_str(self.date)}, "
            f"merchant_name={_repr_str(self.merchant_name)}"
            ")"
        )

    def __hash__(self) -> int:
        """Hash on the receipt identity (one override per receipt)."""
        return hash((self.image_id, self.receipt_id))


def item_to_receipt_fact_override(item: dict[str, Any]) -> ReceiptFactOverride:
    """Convert a DynamoDB item to a ReceiptFactOverride."""
    return ReceiptFactOverride.from_item(item)


def summary_with_fact_values(
    summary: ReceiptSummary, values: dict[str, Any]
) -> ReceiptSummary:
    """Return ``summary`` with the named fact fields replaced.

    ``values`` maps OVERRIDABLE_FACT_FIELDS names to values in the
    summary's own types (a datetime date, float amounts). The amounts
    live on the nested ``totals``, so a plain ``dataclasses.replace`` on
    the summary cannot set them; every caller that writes fact fields
    onto a summary (this module, and the updater's carry-forward on a
    read-only table) goes through here.
    """
    unknown = sorted(set(values) - set(OVERRIDABLE_FACT_FIELDS))
    if unknown:
        raise EntityValidationError(f"unknown fact fields {unknown}")
    amounts = {
        name: value
        for name, value in values.items()
        if name in AMOUNT_FACT_FIELDS
    }
    changes: dict[str, Any] = {
        name: value for name, value in values.items() if name not in amounts
    }
    if amounts:
        changes["totals"] = replace(summary.totals, **amounts)
    return replace(summary, **changes) if changes else summary


def apply_fact_override(
    summary: ReceiptSummary, override: ReceiptFactOverride | None
) -> tuple[ReceiptSummary, list[str]]:
    """Let the owner's stated facts win over the extracted ones.

    Every stated fact of ``override`` replaces the corresponding summary
    field, in OVERRIDABLE_FACT_FIELDS order, so the result is the same
    on every recompute. Returns the (possibly new) summary and the names
    of the fields that were overridden. Every writer that recomputes a
    summary from labels must call this.
    """
    if override is None:
        return summary, []
    changes: dict[str, Any] = {}
    for name, value in override.facts.items():
        if name == "date":
            # The override stores a calendar date; summaries carry the
            # naive midnight datetime parse_date produces for labels.
            changes[name] = datetime.fromisoformat(value)
        elif name in AMOUNT_FACT_FIELDS:
            # Stored as a two-decimal string; summaries carry floats.
            changes[name] = float(value)
        else:
            changes[name] = value
    if not changes:
        return summary, []
    return summary_with_fact_values(summary, changes), list(changes)


def owner_stated_line_items(
    override: ReceiptFactOverride | None,
    *,
    merchant_name: str | None = None,
    reconciliation_status: str | None = None,
    baseline_figures_agreeing: int | None = None,
    extracted_at: datetime | None = None,
) -> list[ReceiptLineItem] | None:
    """The RECEIPT_LINE_ITEM rows the owner stated, or None.

    None means the owner stated no line items and the caller keeps its
    extracted rows. Otherwise every writer that regenerates a receipt's
    line items must write exactly these rows: they carry
    ``extractor_version == OWNER_STATED_EXTRACTOR_VERSION`` so readers
    can tell a stated row from an extracted one. The caller supplies the
    context only it knows (merchant, reconciliation against the summary
    it read).
    """
    if override is None or override.line_items is None:
        return None
    when = extracted_at or datetime.now(timezone.utc)
    return [
        ReceiptLineItem(
            receipt_id=override.receipt_id,
            image_id=override.image_id,
            item_index=index,
            name=stated["name"],
            price=stated["price"],
            line_ids=list(stated["line_ids"]),
            extractor_version=OWNER_STATED_EXTRACTOR_VERSION,
            extracted_at=when,
            quantity=stated["quantity"],
            unit_price=stated["unit_price"],
            is_discount=stated["is_discount"],
            raw_text="",
            name_quality="ok",
            merchant_name=merchant_name,
            source_section_status=None,
            source_model_source="owner",
            reconciliation_status=reconciliation_status,
            baseline_figures_agreeing=baseline_figures_agreeing,
        )
        for index, stated in enumerate(override.line_items)
    ]
