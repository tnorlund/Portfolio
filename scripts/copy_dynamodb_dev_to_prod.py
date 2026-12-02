#!/usr/bin/env python3
"""
Copy DynamoDB records from dev to prod, updating bucket names and resetting embedding status.

This script:
1. Reads exported JSON files from dev.export directory
2. Checks if each image already exists in prod
3. Updates bucket names (raw_s3_bucket, cdn_s3_bucket) for Image and Receipt entities
4. Resets embedding_status to NONE for ReceiptLine and ReceiptWord entities
5. Copies all related entities (lines, words, labels, metadata, OCR jobs, etc.)
6. Uses batch writes for efficiency

Legacy ReceiptMetadata rows are intentionally replayed when present. A mirror
REPLACE deletes the complete image partition, so omitting exported legacy rows
would silently make prod differ from dev even though ReceiptPlace is the active
merchant source of truth.

Usage:
    # Dry run first
    python scripts/copy_dynamodb_dev_to_prod.py --dry-run

    # Actually copy
    python scripts/copy_dynamodb_dev_to_prod.py --no-dry-run
"""

import argparse
import json
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

# Add parent directories to path for imports
script_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(script_dir)

sys.path.insert(0, parent_dir)
sys.path.insert(0, os.path.join(parent_dir, "receipt_dynamo"))

from receipt_dynamo.constants import EmbeddingStatus
from receipt_dynamo.data._pulumi import load_env
from receipt_dynamo.data.dynamo_client import DynamoClient
from receipt_dynamo.data.export_image import (
    receipt_summary_record_from_export,
)
from receipt_dynamo.data.import_image import _parse_datetimes
from receipt_dynamo.entities.image import Image
from receipt_dynamo.entities.letter import Letter
from receipt_dynamo.entities.line import Line
from receipt_dynamo.entities.ocr_job import OCRJob
from receipt_dynamo.entities.ocr_routing_decision import OCRRoutingDecision
from receipt_dynamo.entities.receipt import Receipt
from receipt_dynamo.entities.receipt_barcode import ReceiptBarcode
from receipt_dynamo.entities.receipt_embedding import (
    ReceiptLineEmbedding,
    ReceiptWordEmbedding,
)
from receipt_dynamo.entities.receipt_fact_override import ReceiptFactOverride
from receipt_dynamo.entities.receipt_letter import ReceiptLetter
from receipt_dynamo.entities.receipt_line import ReceiptLine
from receipt_dynamo.entities.receipt_line_item import ReceiptLineItem
from receipt_dynamo.entities.receipt_metadata import ReceiptMetadata
from receipt_dynamo.entities.receipt_place import ReceiptPlace
from receipt_dynamo.entities.receipt_row import ReceiptRow
from receipt_dynamo.entities.receipt_section import ReceiptSection
from receipt_dynamo.entities.receipt_word import ReceiptWord
from receipt_dynamo.entities.receipt_word_label import ReceiptWordLabel
from receipt_dynamo.entities.word import Word

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def get_table_and_bucket_names(stack: str) -> Dict[str, str]:
    """Get DynamoDB table and S3 bucket names from Pulumi stack."""
    logger.info(f"Getting {stack.upper()} configuration from Pulumi...")

    env = load_env(env=stack)
    table_name = env.get("dynamodb_table_name")
    raw_bucket = env.get("raw_bucket_name")
    cdn_bucket = env.get("cdn_bucket_name")

    if not table_name or not raw_bucket or not cdn_bucket:
        raise ValueError(
            f"Could not find required config in Pulumi {stack} stack outputs"
        )

    logger.info(
        f"{stack.upper()}: table={table_name}, raw={raw_bucket}, cdn={cdn_bucket}"
    )
    return {
        "table": table_name,
        "raw_bucket": raw_bucket,
        "cdn_bucket": cdn_bucket,
    }


def convert_datetime_strings(obj: Any) -> Any:
    """Recursively convert ISO datetime strings back to datetime objects."""
    if isinstance(obj, dict):
        result = {}
        for key, value in obj.items():
            if isinstance(value, str) and (
                value.endswith("Z") or "T" in value and len(value) > 10
            ):
                try:
                    result[key] = datetime.fromisoformat(
                        value.replace("Z", "+00:00")
                    )
                except (ValueError, AttributeError):
                    result[key] = value
            else:
                result[key] = convert_datetime_strings(value)
        return result
    elif isinstance(obj, list):
        return [convert_datetime_strings(item) for item in obj]
    else:
        return obj


def load_export_file(export_path: Path) -> Dict[str, Any]:
    """Load a single export JSON file and convert datetime strings."""
    try:
        with open(export_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Convert datetime strings to datetime objects
        return convert_datetime_strings(data)
    except Exception as e:
        logger.error(f"Failed to load {export_path}: {e}")
        raise


def update_bucket_names(
    item: Dict[str, Any],
    dev_raw_bucket: str,
    prod_raw_bucket: str,
    dev_cdn_bucket: str,
    prod_cdn_bucket: str,
) -> Dict[str, Any]:
    """Update bucket names in an entity dict."""
    updated = item.copy()

    # Update raw_s3_bucket
    if (
        "raw_s3_bucket" in updated
        and updated["raw_s3_bucket"] == dev_raw_bucket
    ):
        updated["raw_s3_bucket"] = prod_raw_bucket

    # Update cdn_s3_bucket
    if (
        "cdn_s3_bucket" in updated
        and updated["cdn_s3_bucket"] == dev_cdn_bucket
    ):
        updated["cdn_s3_bucket"] = prod_cdn_bucket

    return updated


def reset_embedding_status(item: Dict[str, Any]) -> Dict[str, Any]:
    """Reset embedding_status to NONE for ReceiptLine and ReceiptWord entities."""
    updated = item.copy()
    if "embedding_status" in updated:
        updated["embedding_status"] = EmbeddingStatus.NONE.value
    return updated


def image_exists_in_prod(prod_client: DynamoClient, image_id: str) -> bool:
    """Check if an image already exists in prod."""
    try:
        details = prod_client.get_image_details(image_id)
        return len(details.images) > 0
    except Exception:
        return False


def copy_image_entities(
    export_data: Dict[str, Any],
    prod_client: DynamoClient,
    dev_raw_bucket: str,
    prod_raw_bucket: str,
    dev_cdn_bucket: str,
    prod_cdn_bucket: str,
    dry_run: bool = True,
) -> Dict[str, int]:
    """
    Copy all entities for an image from export data to prod.

    Returns statistics about the copy operation.
    """
    stats = {
        "images": 0,
        "receipts": 0,
        "lines": 0,
        "words": 0,
        "letters": 0,
        "receipt_lines": 0,
        "receipt_words": 0,
        "receipt_letters": 0,
        "receipt_word_labels": 0,
        "receipt_metadatas": 0,
        "receipt_places": 0,
        "receipt_barcodes": 0,
        "receipt_rows": 0,
        "receipt_sections": 0,
        "receipt_line_items": 0,
        "receipt_summaries": 0,
        "receipt_fact_overrides": 0,
        "receipt_embeddings": 0,
        "ocr_jobs": 0,
        "ocr_routing_decisions": 0,
        "errors": [],
    }

    try:
        # Process Images (update bucket names)
        if export_data.get("images"):
            images = [
                Image(
                    **update_bucket_names(
                        img,
                        dev_raw_bucket,
                        prod_raw_bucket,
                        dev_cdn_bucket,
                        prod_cdn_bucket,
                    )
                )
                for img in export_data["images"]
            ]
            if not dry_run:
                prod_client.add_images(images)
            stats["images"] = len(images)

        # Process OCRJobs FIRST, before any row that can wake prod's
        # line-item updater (summaries / ITEMS sections). The updater's
        # re-OCR cap (REOCR_MAX_ATTEMPTS) is counted from the REGIONAL_REOCR
        # jobs already in the *destination* table, so a partition copied
        # without its ledger looks never-attempted: on 2026-09-13 prod burned
        # two fresh re-OCRs on ~31 permanently-mismatched receipts within
        # minutes of the copy, rewrote their words and re-minted the reviewed
        # labels as PENDING. Only s3_bucket is rewritten; the ocr_results/
        # S3 artifact is still copied by sync_ocr_jobs_dev_to_prod.py.
        if export_data.get("ocr_jobs"):
            ocr_jobs = []
            for raw in export_data["ocr_jobs"]:
                job = dict(raw)
                if job.get("s3_bucket") == dev_raw_bucket:
                    job["s3_bucket"] = prod_raw_bucket
                ocr_jobs.append(
                    OCRJob(
                        **_parse_datetimes(job, ["created_at", "updated_at"])
                    )
                )
            if not dry_run:
                prod_client.add_ocr_jobs(ocr_jobs)
            stats["ocr_jobs"] = len(ocr_jobs)

        # Process Receipts (update bucket names)
        if export_data.get("receipts"):
            receipts = [
                Receipt(
                    **update_bucket_names(
                        r,
                        dev_raw_bucket,
                        prod_raw_bucket,
                        dev_cdn_bucket,
                        prod_cdn_bucket,
                    )
                )
                for r in export_data["receipts"]
            ]
            if not dry_run:
                prod_client.add_receipts(receipts)
            stats["receipts"] = len(receipts)

        # Fact overrides, after their parent receipts and BEFORE any row
        # that can wake prod's updaters.
        #
        # After the parents: the line-item stage purges every child of a
        # receipt whose parent row is missing (a delayed event from the
        # partition this REPLACE just deleted can still be in flight), and
        # an override written ahead of its receipt would be swept with
        # them and never written again.
        #
        # Before the wake-ups: the override row is the only record that the
        # owner stated a receipt's line items (or its date / merchant);
        # prod's line-item and summary stages read it on every pass. If
        # it landed after the sections or summaries that fire those
        # stages, a pass could run in the gap, find no statement and
        # replace the copied rows with its own extraction. Written with
        # the mirror-only accessor: every other override write is refused
        # on a protected table, because facts are stated on dev alone.
        overrides = [
            ReceiptFactOverride(**raw)
            for raw in export_data.get("receipt_fact_overrides") or []
        ]
        if overrides and not dry_run:
            for override in overrides:
                prod_client.mirror_receipt_fact_override(override)
        stats["receipt_fact_overrides"] = len(overrides)

        # Process Lines
        if export_data.get("lines"):
            lines = [Line(**line) for line in export_data["lines"]]
            if not dry_run:
                prod_client.add_lines(lines)
            stats["lines"] = len(lines)

        # Process Words
        if export_data.get("words"):
            words = [Word(**word) for word in export_data["words"]]
            if not dry_run:
                prod_client.add_words(words)
            stats["words"] = len(words)

        # Process Letters
        if export_data.get("letters"):
            letters = [Letter(**letter) for letter in export_data["letters"]]
            if not dry_run:
                prod_client.add_letters(letters)
            stats["letters"] = len(letters)

        # Process ReceiptLines (reset embedding_status)
        if export_data.get("receipt_lines"):
            receipt_lines = [
                ReceiptLine(**reset_embedding_status(line))
                for line in export_data["receipt_lines"]
            ]
            if not dry_run:
                prod_client.add_receipt_lines(receipt_lines)
            stats["receipt_lines"] = len(receipt_lines)

        # Process ReceiptWords (reset embedding_status)
        if export_data.get("receipt_words"):
            receipt_words = [
                ReceiptWord(**reset_embedding_status(word))
                for word in export_data["receipt_words"]
            ]
            if not dry_run:
                prod_client.add_receipt_words(receipt_words)
            stats["receipt_words"] = len(receipt_words)

        # Process ReceiptLetters
        if export_data.get("receipt_letters"):
            receipt_letters = [
                ReceiptLetter(**letter)
                for letter in export_data["receipt_letters"]
            ]
            if not dry_run:
                prod_client.add_receipt_letters(receipt_letters)
            stats["receipt_letters"] = len(receipt_letters)

        # Process ReceiptWordLabels (batch into chunks of 25 to avoid DynamoDB limits)
        if export_data.get("receipt_word_labels"):
            receipt_word_labels = [
                ReceiptWordLabel(**label)
                for label in export_data["receipt_word_labels"]
            ]
            if not dry_run:
                # Split into batches of 25 (DynamoDB batch_write_item limit)
                batch_size = 25
                for i in range(0, len(receipt_word_labels), batch_size):
                    batch = receipt_word_labels[i : i + batch_size]
                    # This mirror restores labels that already exist on dev,
                    # including legacy values retired from CORE_LABELS
                    # (OTHER, PHONE, BUSINESS_NAME, ADDRESS, AMOUNT,
                    # WEIGHT, TENDER, ITEM_QUANTITY, REGISTER, ...). The
                    # core-label guard exists to stop NEW non-core labels
                    # being minted; refusing them here instead drops real
                    # dev labels on the floor, and because the guard raises
                    # for the whole image it also aborts every entity the
                    # copy would have written after this point. This is the
                    # "controlled legacy restoration" the guard carves out.
                    prod_client.add_receipt_word_labels(
                        batch, allow_non_core_labels=True
                    )
            stats["receipt_word_labels"] = len(receipt_word_labels)

        # Preserve legacy ReceiptMetadata rows during whole-image mirroring.
        # Active merchant reads use ReceiptPlace, processed immediately below.
        if export_data.get("receipt_metadatas"):
            receipt_metadatas = [
                ReceiptMetadata(**metadata)
                for metadata in export_data["receipt_metadatas"]
            ]
            if not dry_run:
                prod_client.add_receipt_metadatas(receipt_metadatas)
            stats["receipt_metadatas"] = len(receipt_metadatas)

        # Process ReceiptPlaces
        if export_data.get("receipt_places"):
            receipt_places = [
                ReceiptPlace(**place)
                for place in export_data["receipt_places"]
            ]
            if not dry_run:
                prod_client.add_receipt_places(receipt_places)
            stats["receipt_places"] = len(receipt_places)

        # Process ReceiptBarcodes (exported but previously dropped — a REPLACE
        # deletes the whole image partition, so these must be restored)
        if export_data.get("receipt_barcodes"):
            receipt_barcodes = [
                ReceiptBarcode(**bc) for bc in export_data["receipt_barcodes"]
            ]
            if not dry_run:
                prod_client.add_receipt_barcodes(receipt_barcodes)
            stats["receipt_barcodes"] = len(receipt_barcodes)

        # Derived rows, owner facts and vectors. A REPLACE deletes the whole
        # image partition, and nothing in the destination environment
        # regenerates these after a cross-environment copy, so they must be
        # restored here or prod silently loses them (and reconcile's
        # guard_replaces then refuses to ever REPLACE the image again).
        #
        # Copied in dependency order: rows -> sections (reference row_ids) ->
        # line items (reference sections/summaries).
        if export_data.get("receipt_rows"):
            receipt_rows = [
                ReceiptRow(**row) for row in export_data["receipt_rows"]
            ]
            if not dry_run:
                prod_client.add_receipt_rows(receipt_rows)
            stats["receipt_rows"] = len(receipt_rows)

        if export_data.get("receipt_sections"):
            receipt_sections = [
                ReceiptSection(**section)
                for section in export_data["receipt_sections"]
            ]
            if not dry_run:
                prod_client.add_receipt_sections(receipt_sections)
            stats["receipt_sections"] = len(receipt_sections)

        if export_data.get("receipt_line_items"):
            receipt_line_items = [
                ReceiptLineItem(**li)
                for li in export_data["receipt_line_items"]
            ]
            if not dry_run:
                prod_client.add_receipt_line_items(receipt_line_items)
            stats["receipt_line_items"] = len(receipt_line_items)

        # ReceiptSummary carries the offline bank-match fields (ledger,
        # bank_amount, bank_match_confidence, bank_date) written by
        # scripts/backfill_tender_bank.py. The summary updater preserves them
        # by reading the STORED row, so if prod has no summary row a recompute
        # has nothing to preserve and those fields are lost until the backfill
        # is re-run against prod. Everything else on the row is recomputed
        # from the destination's own words within ~30s of the copy.
        if export_data.get("receipt_summaries"):
            # The stored row is a ReceiptSummaryRecord, which WRAPS a
            # ReceiptSummary in `summary` alongside timestamp_computed and
            # overrides_applied. Reconstructing the inner ReceiptSummary
            # here instead of the record is a type mismatch against what
            # get_image_details read and what add_receipt_summaries takes.
            # Rebuilt by the helper that lives next to the exporter, so
            # this copier and its contract tests exercise one
            # implementation. ReceiptSummaryRecord wraps a ReceiptSummary
            # which holds a MonetaryTotals, and asdict() flattens both.
            receipt_summaries = [
                receipt_summary_record_from_export(s)
                for s in export_data["receipt_summaries"]
            ]
            if not dry_run:
                prod_client.add_receipt_summaries(receipt_summaries)
            stats["receipt_summaries"] = len(receipt_summaries)

        # Vectors are copied, not regenerated: OpenAI embeddings are not
        # bit-stable across calls or model revisions, so copying is the only
        # way a receipt shared by dev and prod behaves identically in both
        # (docs/chroma-removal/SPEC.md 3.1).
        if export_data.get("receipt_embeddings"):
            receipt_embeddings = [
                (
                    ReceiptWordEmbedding(**e)
                    if "word_vector" in e
                    else ReceiptLineEmbedding(**e)
                )
                for e in export_data["receipt_embeddings"]
            ]
            if not dry_run:
                prod_client.add_receipt_embeddings(receipt_embeddings)
            stats["receipt_embeddings"] = len(receipt_embeddings)

        # Process OCRRoutingDecisions
        if export_data.get("ocr_routing_decisions"):
            ocr_routing_decisions = [
                OCRRoutingDecision(**decision)
                for decision in export_data["ocr_routing_decisions"]
            ]
            if not dry_run:
                prod_client.add_ocr_routing_decisions(ocr_routing_decisions)
            stats["ocr_routing_decisions"] = len(ocr_routing_decisions)

    except Exception as e:
        error_msg = f"Failed to copy entities: {e}"
        stats["errors"].append(error_msg)
        logger.error(error_msg, exc_info=True)

    return stats


def copy_all_images(
    export_dir: Path,
    prod_client: DynamoClient,
    dev_config: Dict[str, str],
    prod_config: Dict[str, str],
    dry_run: bool = True,
    skip_existing: bool = True,
    skip_empty: bool = True,
    max_workers: int = 10,
) -> Dict[str, Any]:
    """
    Copy all images from export directory to prod.

    Returns overall statistics.
    """
    # Get all export files
    export_files = list(export_dir.glob("*.json"))
    logger.info(f"Found {len(export_files)} export files")

    overall_stats = {
        "total_images": len(export_files),
        "copied": 0,
        "skipped": 0,
        "skipped_empty": 0,
        "failed": 0,
        "entity_stats": {},
        "errors": [],
    }

    def process_one_file(
        export_file: Path,
    ) -> tuple[str, Dict[str, Any], Optional[str]]:
        """Process a single export file. Returns (image_id, stats, error)."""
        try:
            # Load export data
            export_data = load_export_file(export_file)

            # Get image_id from first image
            images = export_data.get("images", [])
            if not images:
                return export_file.stem, {}, "No images in export file"

            image_id = images[0].get("image_id") or export_file.stem

            # Skip images with no receipts (empty / failed-OCR shells).
            # Promoting a bare Image with no receipts adds junk to prod.
            if skip_empty and not export_data.get("receipts"):
                return image_id, {"skipped_empty": True}, None

            # Check if image already exists
            if skip_existing and image_exists_in_prod(prod_client, image_id):
                return image_id, {"skipped": True}, None

            # Copy entities
            stats = copy_image_entities(
                export_data,
                prod_client,
                dev_config["raw_bucket"],
                prod_config["raw_bucket"],
                dev_config["cdn_bucket"],
                prod_config["cdn_bucket"],
                dry_run=dry_run,
            )

            return image_id, stats, None

        except Exception as e:
            error_msg = f"Failed to process {export_file}: {e}"
            logger.error(error_msg, exc_info=True)
            return export_file.stem, {}, error_msg

    # Process files in parallel
    completed = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_file = {
            executor.submit(process_one_file, f): f for f in export_files
        }

        for future in as_completed(future_to_file):
            completed += 1
            image_id, stats, error = future.result()

            if error:
                overall_stats["failed"] += 1
                overall_stats["errors"].append(error)
            elif stats.get("errors"):
                # copy_image_entities caught a per-entity error but still
                # returned; treat that image as a failure so callers that gate
                # on `failed`/`copied` (e.g. the reconcile completeness check)
                # do not report success after a partial copy.
                overall_stats["failed"] += 1
                overall_stats["errors"].extend(stats["errors"])
            elif stats.get("skipped_empty"):
                overall_stats["skipped_empty"] += 1
            elif stats.get("skipped"):
                overall_stats["skipped"] += 1
            else:
                overall_stats["copied"] += 1
                # Merge entity stats
                for key, value in stats.items():
                    if key not in ["errors", "written", "failed"]:
                        overall_stats["entity_stats"][key] = (
                            overall_stats["entity_stats"].get(key, 0) + value
                        )

            if completed % 10 == 0:
                logger.info(
                    f"Progress: {completed}/{len(export_files)} "
                    f"(copied: {overall_stats['copied']}, "
                    f"skipped: {overall_stats['skipped']}, "
                    f"failed: {overall_stats['failed']})"
                )

    return overall_stats


def main():
    parser = argparse.ArgumentParser(
        description="Copy DynamoDB records from dev to prod"
    )
    parser.add_argument(
        "--export-dir",
        type=str,
        default="dev.export",
        help="Directory containing exported JSON files (default: dev.export)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Dry run mode (default: True)",
    )
    parser.add_argument(
        "--no-dry-run",
        action="store_false",
        dest="dry_run",
        help="Actually copy records (disables dry-run)",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        default=True,
        help="Skip images that already exist in prod (default: True)",
    )
    parser.add_argument(
        "--skip-empty",
        action="store_true",
        default=True,
        help="Skip images with no receipts (empty/failed-OCR shells) "
        "(default: True)",
    )
    parser.add_argument(
        "--include-empty",
        action="store_false",
        dest="skip_empty",
        help="Promote images even if they have no receipts",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=10,
        help="Number of parallel workers (default: 10)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    mode = "DRY RUN" if args.dry_run else "LIVE COPY"
    logger.info(f"Mode: {mode}")
    if args.dry_run:
        logger.info(
            "No records will be copied. Use --no-dry-run to actually copy."
        )

    try:
        # Get configurations
        dev_config = get_table_and_bucket_names("dev")
        prod_config = get_table_and_bucket_names("prod")

        # Initialize prod client
        prod_client = DynamoClient(prod_config["table"])

        # Check export directory
        export_dir = Path(args.export_dir)
        if not export_dir.exists():
            logger.error(f"Export directory does not exist: {export_dir}")
            sys.exit(1)

        # Copy all images
        logger.info(f"Starting copy from {export_dir}...")
        stats = copy_all_images(
            export_dir,
            prod_client,
            dev_config,
            prod_config,
            dry_run=args.dry_run,
            skip_existing=args.skip_existing,
            skip_empty=args.skip_empty,
            max_workers=args.max_workers,
        )

        # Print summary
        logger.info("\n" + "=" * 60)
        logger.info("COPY SUMMARY")
        logger.info("=" * 60)
        logger.info(f"Total images in export: {stats['total_images']}")
        logger.info(
            f"{'Would copy' if args.dry_run else 'Copied'}: {stats['copied']}"
        )
        logger.info(f"Skipped (already exist): {stats['skipped']}")
        logger.info(f"Skipped (no receipts/empty): {stats['skipped_empty']}")
        logger.info(f"Failed: {stats['failed']}")

        if stats["entity_stats"]:
            logger.info("\nEntity counts:")
            for entity_type, count in sorted(stats["entity_stats"].items()):
                logger.info(f"  {entity_type}: {count}")

        if stats["errors"]:
            logger.warning(f"\n{len(stats['errors'])} errors occurred:")
            for error in stats["errors"][:10]:
                logger.warning(f"  - {error}")
            if len(stats["errors"]) > 10:
                logger.warning(
                    f"  ... and {len(stats['errors']) - 10} more errors"
                )

        if args.dry_run:
            logger.info(
                "\n✅ Dry run completed. Use --no-dry-run to actually copy."
            )
        else:
            if stats["failed"] > 0:
                logger.error("\n❌ Copy completed with errors")
                sys.exit(1)
            else:
                logger.info("\n✅ Copy completed successfully")

    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
