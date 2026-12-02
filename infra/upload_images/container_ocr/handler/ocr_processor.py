"""
OCR processing logic extracted from process_ocr_results.py.

Handles:
- Downloading OCR JSON and images from S3
- Parsing OCR data into LINE/WORD/LETTER entities
- Classifying image type (NATIVE/PHOTO/SCAN)
- Processing receipts based on type
- Storing entities in DynamoDB
"""

import json
import logging
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from math import atan2, degrees
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional, Union, cast
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError
from PIL import Image as PIL_Image
from PIL import UnidentifiedImageError
from PIL.Image import Resampling, Transform
from receipt_dynamo import DynamoClient
from receipt_dynamo.amounts import (
    looks_like_receipt_amount,
    parse_receipt_amount,
)
from receipt_dynamo.constants import (
    ImageType,
    OCRJobType,
    OCRStatus,
    ValidationStatus,
)
from receipt_dynamo.data.shared_exceptions import DynamoRetryableException
from receipt_dynamo.entities import (
    Image,
    Letter,
    Line,
    Receipt,
    ReceiptBarcode,
    ReceiptLetter,
    ReceiptLine,
    ReceiptLineItem,
    ReceiptSection,
    ReceiptWord,
    Word,
)
from receipt_embeddings import report_incomplete
from receipt_upload.geometry.transformations import find_perspective_coeffs
from receipt_upload.line_items.geometry import NOISY_MONEY_RE, extract_items
from receipt_upload.line_items.provenance import (
    SWIFT_WORKER_EXTRACTOR_VERSION,
    SWIFT_WORKER_MODEL_SOURCE,
    is_worker_extractor_version,
    is_worker_model_source,
)
from receipt_upload.merchant_resolution import dynamo_embedding_write
from receipt_upload.ocr import process_ocr_dict_as_image
from receipt_upload.receipt_processing.native import process_native
from receipt_upload.receipt_processing.photo import process_photo
from receipt_upload.receipt_processing.rows import persist_receipt_rows
from receipt_upload.receipt_processing.scan import process_scan
from receipt_upload.route_images import classify_image_layout
from receipt_upload.utils import (
    download_file_from_s3,
    download_image_from_s3,
    get_ocr_job,
    get_ocr_routing_decision,
    image_ocr_to_receipt_ocr,
    is_noise_text,
    upload_all_cdn_formats,
)

from .metrics import emf_metrics

if TYPE_CHECKING:
    from receipt_embeddings.protocols import EmbeddingTableHandle

logger = logging.getLogger(__name__)


class RetryableOCRError(RuntimeError):
    """A failure whose effects are not durable yet, so SQS must redeliver."""


def _failure_is_retryable(ocr_job: Any, exc: BaseException) -> bool:
    """Decide whether a failed OCR job should be redriven by SQS.

    Regional corrections release their claim on failure, so nothing durable
    records the attempt and a redelivery completes it. First-pass, Swift
    single-pass, and refinement jobs keep the pre-redrive contract: their
    routing decision is marked FAILED and the message is acknowledged.
    Transient DynamoDB errors are retried regardless of job type.
    """
    if isinstance(exc, (RetryableOCRError, DynamoRetryableException)):
        return True
    return (
        ocr_job is not None
        and getattr(ocr_job, "job_type", None)
        == OCRJobType.REGIONAL_REOCR.value
    )


# C0 control characters + DEL, stripped from barcode payload ends (Vision
# prepends a mode/ECI control byte to some QR/byte-mode payloads).
_BARCODE_CTRL_CHARS = "".join(chr(i) for i in range(0x20)) + "\x7f"


@dataclass
class OCRData:
    """Container for OCR processing results."""

    lines: list[Line]
    words: list[Word]
    letters: list[Letter]


class OCRProcessor:
    """Handles OCR parsing and storage."""

    def __init__(  # pylint: disable=too-many-positional-arguments
        self,
        table_name: str,
        raw_bucket: str,
        site_bucket: str,
        ocr_job_queue_url: str,
        ocr_results_queue_url: str,
    ):
        self.table_name = table_name
        self.raw_bucket = raw_bucket
        self.site_bucket = site_bucket
        self.ocr_job_queue_url = ocr_job_queue_url
        self.ocr_results_queue_url = ocr_results_queue_url
        self.dynamo = DynamoClient(table_name)

    def process_ocr_job(self, image_id: str, job_id: str) -> Dict[str, Any]:
        """
        Process an OCR job: download, parse, classify, and store.

        Returns:
            Dict with success status, image_type, and receipt_id. Failures
            carry ``retryable``: the handler reports only retryable records
            to SQS for redelivery and acknowledges the rest.
        """
        ocr_job: Any = None
        ocr_routing_decision: Any = None
        try:
            # Get job and routing decision
            ocr_job = get_ocr_job(self.table_name, image_id, job_id)
            ocr_routing_decision = get_ocr_routing_decision(
                self.table_name, image_id, job_id
            )

            # Handle refinement jobs differently
            if ocr_job.job_type == OCRJobType.REFINEMENT.value:
                return self._process_refinement_job(
                    ocr_job, ocr_routing_decision
                )
            if ocr_job.job_type == OCRJobType.REGIONAL_REOCR.value:
                return self._process_regional_reocr_job(
                    ocr_job, ocr_routing_decision
                )

            # Download and parse OCR JSON
            ocr_json_path = download_file_from_s3(
                ocr_routing_decision.s3_bucket,
                ocr_routing_decision.s3_key,
                Path("/tmp"),
            )

            with open(ocr_json_path, "r", encoding="utf-8") as f:
                ocr_json = json.load(f)

            # Check if this is a Swift single-pass result (has receipts with
            # OCR). Swift uploads JSON with 'receipts' array and
            # 'classification' dict.
            if ocr_json.get("receipts") and ocr_json.get("classification"):
                logger.info(
                    "Detected Swift single-pass OCR for image %s",
                    image_id,
                )
                return self._process_swift_single_pass(
                    ocr_json, ocr_job, ocr_routing_decision
                )

            # Legacy multi-pass flow: parse OCR and process with geometry
            ocr_lines, ocr_words, ocr_letters = process_ocr_dict_as_image(
                ocr_json, image_id
            )

            ocr_data = OCRData(
                lines=ocr_lines, words=ocr_words, letters=ocr_letters
            )

            # Download image
            raw_image_path = download_image_from_s3(
                ocr_job.s3_bucket, ocr_job.s3_key, image_id
            )
            image = PIL_Image.open(raw_image_path)

            # Process first-pass job. Swift's NATIVE path emits full-image
            # barcode detections at the top level (no per-receipt ``receipts``
            # array), so pass them through for the native receipt below.
            return self._process_first_pass_job(
                image,
                ocr_data,
                ocr_job,
                ocr_routing_decision,
                top_level_barcodes=ocr_json.get("barcodes") or [],
            )

        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.error("OCR processing failed: %s", exc, exc_info=True)
            retryable = _failure_is_retryable(ocr_job, exc)
            if (
                not retryable
                and ocr_routing_decision is not None
                and ocr_routing_decision.status != OCRStatus.COMPLETED.value
            ):
                # Acknowledged failures must leave a durable FAILED marker;
                # nothing else will revisit this routing decision. A decision
                # already published as COMPLETED keeps its receipts' status.
                try:
                    self._update_routing_decision_with_error(
                        ocr_routing_decision
                    )
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.exception(
                        "Failed to mark routing decision FAILED for %s",
                        job_id,
                    )
            return {
                "success": False,
                "error": str(exc),
                "retryable": retryable,
            }

    def _process_refinement_job(
        self, ocr_job: Any, ocr_routing_decision: Any
    ) -> Dict[str, Any]:
        """Process a refinement OCR job."""
        logger.info("Refining receipt %s", ocr_job.image_id)

        if ocr_job.receipt_id is None:
            logger.error(
                "Receipt ID is None for refinement job %s",
                ocr_job.job_id,
            )
            return {"success": False, "error": "Receipt ID is None"}

        # Download and parse OCR JSON
        ocr_json_path = download_file_from_s3(
            ocr_routing_decision.s3_bucket,
            ocr_routing_decision.s3_key,
            Path("/tmp"),
        )

        with open(ocr_json_path, "r", encoding="utf-8") as f:
            ocr_json = json.load(f)

        ocr_lines, ocr_words, ocr_letters = process_ocr_dict_as_image(
            ocr_json, ocr_job.image_id
        )

        receipt_lines, receipt_words, receipt_letters = (
            image_ocr_to_receipt_ocr(
                lines=ocr_lines,
                words=ocr_words,
                letters=ocr_letters,
                receipt_id=ocr_job.receipt_id,
            )
        )

        from receipt_upload.receipt_processing.receipt import (  # pylint: disable=import-outside-toplevel
            refine_receipt,
        )

        refine_receipt(
            dynamo_table_name=self.table_name,
            receipt_id=ocr_job.receipt_id,
            receipt_lines=receipt_lines,
            receipt_words=receipt_words,
            receipt_letters=receipt_letters,
            ocr_routing_decision=ocr_routing_decision,
        )

        return {
            "success": True,
            "image_id": ocr_job.image_id,
            "receipt_id": ocr_job.receipt_id,
            "image_type": "REFINEMENT",
            "line_count": len(receipt_lines),
            "word_count": len(receipt_words),
        }

    @staticmethod
    def _clamp01(value: float) -> float:
        return max(0.0, min(1.0, value))

    def _map_point_to_region(
        self, point: dict[str, float], region: dict[str, float]
    ) -> dict[str, float]:
        return {
            "x": self._clamp01(
                region["x"] + float(point.get("x", 0.0)) * region["width"]
            ),
            "y": self._clamp01(
                region["y"] + float(point.get("y", 0.0)) * region["height"]
            ),
        }

    def _map_bbox_to_region(
        self, bbox: dict[str, float], region: dict[str, float]
    ) -> dict[str, float]:
        return {
            "x": self._clamp01(
                region["x"] + float(bbox.get("x", 0.0)) * region["width"]
            ),
            "y": self._clamp01(
                region["y"] + float(bbox.get("y", 0.0)) * region["height"]
            ),
            "width": max(
                0.0, min(1.0, float(bbox.get("width", 0.0)) * region["width"])
            ),
            "height": max(
                0.0,
                min(1.0, float(bbox.get("height", 0.0)) * region["height"]),
            ),
        }

    @staticmethod
    def _get_perspective_coeffs(
        receipt: Receipt,
        image_width: int,
        image_height: int,
    ) -> list[float]:
        """Compute perspective coefficients mapping receipt-PIL → image-PIL.

        Returns 8 coefficients [a,b,c,d,e,f,g,h] such that::

            x_image_pil = (a*x_rct + b*y_rct + c) / (1 + g*x_rct + h*y_rct)

        Uses the same formulation as records_builder._get_receipt_to_image_transform
        so the coordinate mapping is consistent with the original FIRST_PASS warp.
        """
        src_points = [
            (
                receipt.top_left["x"] * image_width,
                (1.0 - receipt.top_left["y"]) * image_height,
            ),
            (
                receipt.top_right["x"] * image_width,
                (1.0 - receipt.top_right["y"]) * image_height,
            ),
            (
                receipt.bottom_right["x"] * image_width,
                (1.0 - receipt.bottom_right["y"]) * image_height,
            ),
            (
                receipt.bottom_left["x"] * image_width,
                (1.0 - receipt.bottom_left["y"]) * image_height,
            ),
        ]
        dst_points = [
            (0.0, 0.0),
            (float(receipt.width - 1), 0.0),
            (float(receipt.width - 1), float(receipt.height - 1)),
            (0.0, float(receipt.height - 1)),
        ]
        return find_perspective_coeffs(src_points, dst_points)

    @staticmethod
    def _image_point_to_receipt_perspective(
        ix_norm: float,
        iy_norm: float,
        coeffs: list[float],
        image_width: int,
        image_height: int,
        receipt_width: int,
        receipt_height: int,
    ) -> tuple[float, float]:
        """Transform a point from image-Vision normalised → receipt-relative.

        Solves the inverse of the perspective equation (same algebra as
        TextGeometryEntity.inverse_perspective_transform).
        """
        # Image OCR normalised → PIL pixel
        x_img = ix_norm * image_width
        y_img = (1.0 - iy_norm) * image_height

        a, b, c, d, e, f, g, h = coeffs
        # x_img = (a*X + b*Y + c) / (1 + g*X + h*Y)  → solve for (X, Y)
        a11 = g * x_img - a
        a12 = h * x_img - b
        b1 = c - x_img
        a21 = g * y_img - d
        a22 = h * y_img - e
        b2 = f - y_img

        det = a11 * a22 - a12 * a21
        if abs(det) < 1e-12:
            return 0.5, 0.5

        x_rct = (b1 * a22 - b2 * a12) / det
        y_rct = (a11 * b2 - a21 * b1) / det

        # Receipt PIL pixel → OCR normalised
        rx = x_rct / receipt_width
        ry = 1.0 - (y_rct / receipt_height)
        return max(0.0, min(1.0, rx)), max(0.0, min(1.0, ry))

    # ------------------------------------------------------------------
    # CDN generation helpers
    # ------------------------------------------------------------------

    # Maps a CDN entity field to the key returned by upload_all_cdn_formats.
    # Both Image and Receipt expose these fields via CDNFieldsMixin.
    _CDN_KEY_FIELDS: tuple[tuple[str, str], ...] = (
        ("cdn_s3_key", "jpeg_full"),
        ("cdn_webp_s3_key", "webp_full"),
        ("cdn_avif_s3_key", "avif_full"),
        ("cdn_thumbnail_s3_key", "jpeg_thumbnail"),
        ("cdn_thumbnail_webp_s3_key", "webp_thumbnail"),
        ("cdn_thumbnail_avif_s3_key", "avif_thumbnail"),
        ("cdn_small_s3_key", "jpeg_small"),
        ("cdn_small_webp_s3_key", "webp_small"),
        ("cdn_small_avif_s3_key", "avif_small"),
        ("cdn_medium_s3_key", "jpeg_medium"),
        ("cdn_medium_webp_s3_key", "webp_medium"),
        ("cdn_medium_avif_s3_key", "avif_medium"),
    )

    @classmethod
    def _apply_cdn_keys(
        cls,
        entity: Union[Image, Receipt],
        cdn_keys: Mapping[str, Optional[str]],
        bucket: str,
    ) -> None:
        """Copy keys from upload_all_cdn_formats onto an Image/Receipt.

        Also records the CDN bucket so the entity carries complete CDN
        metadata (not just the object keys).
        """
        entity.cdn_s3_bucket = bucket
        for field_name, dict_key in cls._CDN_KEY_FIELDS:
            setattr(entity, field_name, cdn_keys.get(dict_key))

    @staticmethod
    def _emit_cdn_failure(
        kind: str,
        image_id: str,
        reason: str,
        receipt_id: Optional[int] = None,
    ) -> None:
        """Log and emit an alarmable EMF metric for a CDN failure.

        A CDN failure used to be swallowed as a warning, leaving the entity
        persisted with null CDN keys (a permanently blank image). Surfacing
        it at ERROR with a CloudWatch metric makes the condition visible and
        repairable instead of silent.
        """
        target = image_id if receipt_id is None else f"{image_id}/{receipt_id}"
        logger.error(
            "CDN generation failed for %s %s: %s", kind, target, reason
        )
        emf_metrics.log_metrics(
            {"CdnGenerationFailed": 1},
            dimensions={"EntityKind": kind},
            properties={
                "image_id": image_id,
                "receipt_id": receipt_id,
                "reason": reason,
            },
        )

    def _download_original_image(
        self, source_bucket: str, source_key: str, image_id: str
    ) -> Optional[PIL_Image.Image]:
        """Download and open the original uploaded image, or None on failure."""
        try:
            original_path = download_image_from_s3(
                source_bucket, source_key, image_id, unique_suffix="original"
            )
            original = PIL_Image.open(original_path)
            # Force decode now so a truncated/corrupt download raises here
            # (caught below) instead of mid-CDN-upload.
            original.load()
            return original
        except (ClientError, OSError, UnidentifiedImageError) as exc:
            self._emit_cdn_failure(
                "image", image_id, f"original_download_failed: {exc}"
            )
            return None

    def _obtain_receipt_crop(
        self,
        receipt: Receipt,
        source_bucket: str,
        raw_s3_key: str,
        image_id: str,
        receipt_id: int,
        original_image: Optional[PIL_Image.Image],
        image_width: int,
        image_height: int,
    ) -> Optional[PIL_Image.Image]:
        """Return the warped receipt crop as a PIL image.

        The primary source is the warped crop the OCR worker uploads to S3.
        If that object is missing or unreadable, the crop is regenerated
        in-process from the original image using the receipt's corner
        geometry, so a missing upload no longer yields a blank receipt.
        """
        try:
            warped_path = download_image_from_s3(
                source_bucket,
                raw_s3_key,
                image_id,
                unique_suffix=f"receipt_{receipt_id}",
            )
            warped = PIL_Image.open(warped_path)
            # Force decode now so a truncated/corrupt crop falls through to
            # in-process regeneration instead of failing the CDN upload.
            warped.load()
            return warped
        except (ClientError, OSError, UnidentifiedImageError) as exc:
            logger.warning(
                "Warped crop unavailable for %s/%s (%s); regenerating from "
                "the original image",
                image_id,
                receipt_id,
                exc,
            )

        if original_image is None or image_width <= 0 or image_height <= 0:
            return None
        try:
            coeffs = self._get_perspective_coeffs(
                receipt, image_width, image_height
            )
            return original_image.transform(
                (receipt.width, receipt.height),
                Transform.PERSPECTIVE,
                coeffs,
                resample=Resampling.BICUBIC,
            )
        except (ValueError, OSError) as exc:
            logger.warning(
                "In-process crop generation failed for %s/%s: %s",
                image_id,
                receipt_id,
                exc,
            )
            return None

    def _apply_region_mapping(
        self,
        receipt_lines: list[ReceiptLine],
        receipt_words: list[ReceiptWord],
        receipt_letters: list[ReceiptLetter],
        region: dict[str, float],
    ) -> None:
        """Map crop-space OCR geometry back to full-image Vision space."""

        for entity in receipt_lines + receipt_words + receipt_letters:
            entity.bounding_box = self._map_bbox_to_region(
                entity.bounding_box, region
            )
            entity.top_left = self._map_point_to_region(
                entity.top_left, region
            )
            entity.top_right = self._map_point_to_region(
                entity.top_right, region
            )
            entity.bottom_left = self._map_point_to_region(
                entity.bottom_left, region
            )
            entity.bottom_right = self._map_point_to_region(
                entity.bottom_right, region
            )

    @staticmethod
    def _bbox_center_x(bbox: dict[str, float]) -> float:
        return float(bbox.get("x", 0.0)) + (
            float(bbox.get("width", 0.0)) / 2.0
        )

    @staticmethod
    def _bbox_center_y(bbox: dict[str, float]) -> float:
        return float(bbox.get("y", 0.0)) + (
            float(bbox.get("height", 0.0)) / 2.0
        )

    @staticmethod
    def _bbox_containment_ratio(
        bbox: dict[str, float],
        region_x1: float,
        region_y1: float,
        region_x2: float,
        region_y2: float,
    ) -> float:
        """Fraction of *bbox* area that falls inside the region rectangle.

        Returns 0.0 when no overlap or zero-area bbox, up to 1.0 when fully
        contained.
        """
        wx1 = float(bbox.get("x", 0.0))
        wy1 = float(bbox.get("y", 0.0))
        wx2 = wx1 + float(bbox.get("width", 0.0))
        wy2 = wy1 + float(bbox.get("height", 0.0))

        ix1 = max(wx1, region_x1)
        iy1 = max(wy1, region_y1)
        ix2 = min(wx2, region_x2)
        iy2 = min(wy2, region_y2)

        if ix2 <= ix1 or iy2 <= iy1:
            return 0.0

        word_area = (wx2 - wx1) * (wy2 - wy1)
        if word_area <= 0:
            return 0.0

        return (ix2 - ix1) * (iy2 - iy1) / word_area

    @staticmethod
    def _y_overlap_ratio(
        a_bbox: dict[str, float], b_bbox: dict[str, float]
    ) -> float:
        a_y1 = float(a_bbox.get("y", 0.0))
        a_y2 = a_y1 + float(a_bbox.get("height", 0.0))
        b_y1 = float(b_bbox.get("y", 0.0))
        b_y2 = b_y1 + float(b_bbox.get("height", 0.0))
        overlap = max(0.0, min(a_y2, b_y2) - max(a_y1, b_y1))
        denom = max(
            min(
                float(a_bbox.get("height", 0.0)),
                float(b_bbox.get("height", 0.0)),
            ),
            1e-6,
        )
        return overlap / denom

    def _match_regional_words(
        self,
        new_words: list[ReceiptWord],
        candidate_words: list[ReceiptWord],
    ) -> list[tuple[ReceiptWord, ReceiptWord]]:
        """Return only spatially and lexically compatible one-to-one pairs."""
        matches, _ = self._regional_match_plan(new_words, candidate_words)
        return matches

    @staticmethod
    def _regional_word_kind(text: str) -> str:
        # Use the decoder's tax-flag alphabet, including flags around the
        # signed/accounting forms supported by the shared amount parser.
        # The amount shape check keeps sizes, SKUs and product words as text.
        amount_text = (
            re.sub(r"\s*[TFNOAB]X?(?=[()+\-\s]*$)", "", text.strip())
            .removeprefix("+")
            .removesuffix("+")
        )
        # Currency can precede or follow the number; whitespace inside
        # accounting wrappers and omitted leading zeroes are valid OCR.
        compact = re.sub(r"\s+", "", amount_text)
        # Vision commonly reads the dollar sign as S/s. Use the decoder's
        # narrow money-token shape, not arbitrary currency-looking text.
        noisy_shape = re.fullmatch(
            r"[+-]?(?:[Ss][+-]?[\d,.]+|\([Ss][+-]?[\d,.]+\)|"
            r"[Ss]\([+-]?[\d,.]+\))[+-]?",
            compact,
        )
        noisy_core = re.sub(r"[()+-]", "", compact)
        if noisy_shape and NOISY_MONEY_RE.fullmatch(noisy_core):
            return "amount"
        currency = (
            r"(?:(?:USD|US|CAD|CA|AUD|AU|NZD|NZ|EUR|GBP|JPY|JP|"
            r"CNY|CN|RMB|INR|IN)?[$€£¥₹]+[Ss]?)"
        )
        number = r"[+-]?(?:\d[\d.,]*|[.,]\d+)"
        whole_amount = re.fullmatch(
            rf"[+-]?(?:{currency}?(?:{number}|\({number}\))|"
            rf"\({currency}?{number}{currency}?\)){currency}?[+-]?",
            compact,
        )
        if (
            whole_amount
            and looks_like_receipt_amount(amount_text.replace("+", ""))
            and parse_receipt_amount(amount_text) is not None
        ):
            return "amount"
        if whole_amount and re.search(r"[.,]", compact):
            # Bare .99 and other incomplete decimal readings are numeric
            # fragments, never names or interchangeable with a full price.
            return "numeric_fragment"
        bare = text.strip().lstrip("+-")
        if bare.isdecimal():
            # Small standalone integers are quantity-like, not prices.
            # Preserve digit/decimal OCR corrections such as 579199→579.99.
            return "quantity" if len(bare) <= 2 else "number"
        return "text"

    @classmethod
    def _regional_types_compatible(cls, left: str, right: str) -> bool:
        kinds = {cls._regional_word_kind(left), cls._regional_word_kind(right)}
        return len(kinds) == 1 or kinds == {"amount", "number"}

    @staticmethod
    def _x_overlap_ratio(
        a_bbox: dict[str, float], b_bbox: dict[str, float]
    ) -> float:
        left = max(float(a_bbox["x"]), float(b_bbox["x"]))
        right = min(
            float(a_bbox["x"]) + float(a_bbox["width"]),
            float(b_bbox["x"]) + float(b_bbox["width"]),
        )
        denominator = max(
            min(float(a_bbox["width"]), float(b_bbox["width"])), 1e-6
        )
        return max(0.0, right - left) / denominator

    @staticmethod
    def _same_regional_observation(
        left: ReceiptWord, right: ReceiptWord
    ) -> bool:
        """Near-identical boxes are duplicate observations, not split words."""
        a, b = left.bounding_box, right.bounding_box
        overlap_x = max(
            0.0,
            min(a["x"] + a["width"], b["x"] + b["width"])
            - max(a["x"], b["x"]),
        )
        overlap_y = max(
            0.0,
            min(a["y"] + a["height"], b["y"] + b["height"])
            - max(a["y"], b["y"]),
        )
        intersection = overlap_x * overlap_y
        union = (
            a["width"] * a["height"] + b["width"] * b["height"] - intersection
        )
        return union > 0 and intersection / union >= 0.8

    def _regional_usable_words(
        self,
        receipt_words: list[ReceiptWord],
        candidate_words: list[ReceiptWord],
    ) -> tuple[list[ReceiptWord], set[tuple[int, int]], int, str | None]:
        """Pure eligibility planning, shared with the post-write retry check."""
        # Observations rejected by the existing quality guards
        # must not veto valid matches. Still preserve every old word they
        # overlap: a rejected observation is not evidence of an orphan.
        usable_words: list[ReceiptWord] = []
        protected_old_ids: set[tuple[int, int]] = set()
        rejected_observation_count = 0
        for word in receipt_words:
            overlaps = [
                old
                for old in candidate_words
                if self._y_overlap_ratio(word.bounding_box, old.bounding_box)
                >= 0.15
                and self._x_overlap_ratio(word.bounding_box, old.bounding_box)
                >= 0.15
            ]
            # Noise was historically allowed to update a matched text word,
            # but never admitted as an unmatched addition (Guard 4b).
            rejected_noise = is_noise_text(word.text) and not any(
                self._regional_types_compatible(word.text, old.text)
                for old in overlaps
            )
            compatible = [
                (
                    old,
                    self._y_overlap_ratio(word.bounding_box, old.bounding_box)
                    - 0.5
                    * abs(
                        self._bbox_center_x(word.bounding_box)
                        - self._bbox_center_x(old.bounding_box)
                    ),
                )
                for old in overlaps
                if self._regional_types_compatible(word.text, old.text)
            ]
            best_score = max((score for _, score in compatible), default=-1.0)
            # Apply target-relative guards before a weak duplicate can
            # consume the best target. Never borrow a weaker neighbor to
            # bypass rejection at the strongest compatible location.
            relative_reject = bool(compatible) and all(
                (word.text == old.text and word.confidence < old.confidence)
                or (
                    word.text != old.text
                    and old.confidence - word.confidence > 0.15
                )
                for old, score in compatible
                if score >= best_score - 1e-9
            )
            # Near-identical geometry describes one OCR observation. Pick
            # its stronger compatible reading from the immutable fresh
            # payload, so a partial write cannot reverse this decision on
            # retry. Equal-confidence conflicting readings still abstain.
            if (
                word.confidence >= 0.5
                and not is_noise_text(word.text)
                and any(
                    peer is not word
                    and peer.confidence == word.confidence
                    and not is_noise_text(peer.text)
                    and self._regional_types_compatible(word.text, peer.text)
                    and self._same_regional_observation(word, peer)
                    for peer in receipt_words
                )
            ):
                return (
                    [],
                    protected_old_ids,
                    rejected_observation_count,
                    "Ambiguous equal-confidence regional OCR observations; receipt unchanged",
                )
            duplicate_reject = any(
                peer is not word
                and self._same_regional_observation(word, peer)
                and not is_noise_text(peer.text)
                and self._regional_types_compatible(word.text, peer.text)
                and peer.confidence > word.confidence
                for peer in receipt_words
            )
            if (
                word.confidence < 0.5
                or rejected_noise
                or relative_reject
                or duplicate_reject
            ):
                protected_old_ids.update(
                    (old.line_id, old.word_id) for old in overlaps
                )
                rejected_observation_count += 1
            else:
                usable_words.append(word)

        return (
            usable_words,
            protected_old_ids,
            rejected_observation_count,
            None,
        )

    def _regional_partial_states_safe(
        self,
        fresh_words: list[ReceiptWord],
        old_words: list[ReceiptWord],
        final_words: list[ReceiptWord],
        pairs: list[tuple[ReceiptWord, ReceiptWord]],
        region: tuple[float, float, float, float],
    ) -> bool:
        """Conservatively prove eligibility and target choice across partial writes."""
        x1, y1, x2, y2 = region
        old_by_id = {(word.line_id, word.word_id): word for word in old_words}
        final_by_id = {
            (word.line_id, word.word_id): word for word in final_words
        }
        variants: dict[tuple[int, int], list[ReceiptWord]] = {}
        for word in old_words + final_words:
            variants.setdefault((word.line_id, word.word_id), []).append(word)

        def candidate(word: ReceiptWord) -> bool:
            return (
                x1 <= self._bbox_center_x(word.bounding_box) <= x2
                and y1 <= self._bbox_center_y(word.bounding_box) <= y2
            )

        def overlaps(fresh: ReceiptWord, target: ReceiptWord) -> bool:
            return (
                candidate(target)
                and self._y_overlap_ratio(
                    fresh.bounding_box, target.bounding_box
                )
                >= 0.15
                and self._x_overlap_ratio(
                    fresh.bounding_box, target.bounding_box
                )
                >= 0.15
            )

        def quality_ok(fresh: ReceiptWord, target: ReceiptWord) -> bool:
            return not (
                fresh.text == target.text
                and fresh.confidence < target.confidence
            ) and not (
                fresh.text != target.text
                and target.confidence - fresh.confidence > 0.15
            )

        def score(fresh: ReceiptWord, target: ReceiptWord) -> float:
            return self._y_overlap_ratio(
                fresh.bounding_box, target.bounding_box
            ) - 0.5 * abs(
                self._bbox_center_x(fresh.bounding_box)
                - self._bbox_center_x(target.bounding_box)
            )

        # A word outside every possible line envelope stays unplaced after
        # any subset of updates, additions, or orphan deletions.
        line_envelopes: dict[int, tuple[float, float]] = {}
        for word in old_words + final_words:
            bottom = float(word.bounding_box["y"])
            top = bottom + float(word.bounding_box["height"])
            previous = line_envelopes.get(word.line_id, (bottom, top))
            line_envelopes[word.line_id] = (
                min(previous[0], bottom),
                max(previous[1], top),
            )
        selected = {
            (fresh.line_id, fresh.word_id): (target.line_id, target.word_id)
            for fresh, target in pairs
        }
        for fresh in fresh_words:
            target_id = selected.get((fresh.line_id, fresh.word_id))
            if target_id is not None:
                own = variants[target_id]
                if any(
                    not overlaps(fresh, target)
                    or not self._regional_types_compatible(
                        fresh.text, target.text
                    )
                    or not quality_ok(fresh, target)
                    for target in own
                ):
                    return False
                minimum = min(score(fresh, target) for target in own)
                if any(
                    overlaps(fresh, target)
                    and score(fresh, target) >= minimum - 1e-9
                    for key, choices in variants.items()
                    if key != target_id
                    for target in choices
                ):
                    return False
                continue
            # These exclusions depend only on the immutable OCR payload.
            if fresh.confidence < 0.5 or any(
                peer is not fresh
                and not is_noise_text(peer.text)
                and self._same_regional_observation(fresh, peer)
                and self._regional_types_compatible(fresh.text, peer.text)
                and peer.confidence > fresh.confidence
                for peer in fresh_words
            ):
                continue
            bottom = float(fresh.bounding_box["y"])
            top = bottom + float(fresh.bounding_box["height"])
            if not any(
                min(top, line_top) > max(bottom, line_bottom)
                for line_bottom, line_top in line_envelopes.values()
            ):
                continue
            possible = [
                target
                for choices in variants.values()
                for target in choices
                if overlaps(fresh, target)
                and self._regional_types_compatible(fresh.text, target.text)
            ]
            if any(quality_ok(fresh, target) for target in possible):
                return False
            # Noise remains rejected with no target. Other relative rejects
            # need a compatible target that remains present in every state.
            if not is_noise_text(fresh.text) and not any(
                key in old_by_id
                and key in final_by_id
                and all(
                    overlaps(fresh, target)
                    and self._regional_types_compatible(
                        fresh.text, target.text
                    )
                    for target in choices
                )
                for key, choices in variants.items()
            ):
                return False
        return True

    def _regional_match_plan(
        self,
        new_words: list[ReceiptWord],
        candidate_words: list[ReceiptWord],
        protected_old_ids: set[tuple[int, int]] | None = None,
    ) -> tuple[list[tuple[ReceiptWord, ReceiptWord]], bool]:
        """Plan matching before any writes, flagging unsafe correspondence.

        A y-overlap alone cannot pair a price column with a quantity/name.
        Unmatched words with rejected candidates must not silently fall into
        the overlay's add-new/delete-orphan paths either.
        """
        remaining = list(candidate_words)
        matches: list[tuple[ReceiptWord, ReceiptWord]] = []
        ambiguous = False
        deferred_rejections: set[tuple[int, int]] = set()
        protected_old_ids = protected_old_ids or set()

        for new_word in sorted(
            new_words,
            key=lambda w: (
                float(w.bounding_box.get("y", 0.0)),
                float(w.bounding_box.get("x", 0.0)),
            ),
        ):
            best_idx: int | None = None
            best_score = -1.0
            candidate_scores: list[float] = []
            rejected_scores: list[float] = []
            disjoint_scores: list[tuple[ReceiptWord, float]] = []
            rejected_words: list[ReceiptWord] = []
            overlapping_conflict = False
            for idx, old_word in enumerate(remaining):
                overlap = self._y_overlap_ratio(
                    new_word.bounding_box, old_word.bounding_box
                )
                if overlap < 0.15:
                    continue
                x_distance = abs(
                    self._bbox_center_x(new_word.bounding_box)
                    - self._bbox_center_x(old_word.bounding_box)
                )
                score = overlap - (0.5 * x_distance)
                x_overlap = self._x_overlap_ratio(
                    new_word.bounding_box, old_word.bounding_box
                )
                if x_overlap < 0.15 or not self._regional_types_compatible(
                    new_word.text, old_word.text
                ):
                    if x_overlap >= 0.15:
                        rejected_scores.append(score)
                    else:
                        disjoint_scores.append((old_word, score))
                    rejected_words.append(old_word)
                    overlapping_conflict = (
                        overlapping_conflict or x_overlap >= 0.15
                    )
                    continue
                candidate_scores.append(score)
                if score > best_score:
                    best_score = score
                    best_idx = idx

            # A distant same-row word can score above a valid counterpart
            # because OCR shifts their Y positions differently. It blocks
            # only if the complete plan leaves it without its own match.
            if best_idx is not None:
                deferred_rejections.update(
                    (word.line_id, word.word_id)
                    for word, score in disjoint_scores
                    if score >= best_score - 1e-9
                )
            # An overlapping type conflict at the strongest location cannot
            # be bypassed by borrowing a weaker compatible neighbor. Reject
            # ties too, independently of candidate iteration order.
            if best_idx is not None and any(
                score >= best_score - 1e-9 for score in rejected_scores
            ):
                ambiguous = True
                continue
            if (
                sum(
                    abs(score - best_score) <= 1e-9
                    for score in candidate_scores
                )
                > 1
            ):
                ambiguous = True
                continue
            # Compare consumed targets even when an unused candidate exists:
            # a duplicate must not steal a weaker neighboring match. Use
            # geometry alone here, since a split can change lexical class
            # (e.g. an amount's trailing "15" becomes quantity-like).
            reuses_target = False
            for _, old in matches:
                overlap = self._y_overlap_ratio(
                    new_word.bounding_box, old.bounding_box
                )
                if (
                    overlap < 0.15
                    or self._x_overlap_ratio(
                        new_word.bounding_box, old.bounding_box
                    )
                    < 0.15
                ):
                    continue
                x_distance = abs(
                    self._bbox_center_x(new_word.bounding_box)
                    - self._bbox_center_x(old.bounding_box)
                )
                score = overlap - (0.5 * x_distance)
                if best_idx is None or score >= best_score - 1e-9:
                    reuses_target = True
                    break
            if reuses_target:
                ambiguous = True
                continue
            if best_idx is None:
                # An overlapping type conflict is unsafe regardless of
                # subsequent matches. A disjoint new leading word can be
                # safe once later observations cover its same-row peers.
                if overlapping_conflict:
                    ambiguous = True
                else:
                    deferred_rejections.update(
                        (word.line_id, word.word_id) for word in rejected_words
                    )
                continue

            old_word = remaining.pop(best_idx)
            matches.append((new_word, old_word))

        ambiguous = ambiguous or any(
            (word.line_id, word.word_id) in deferred_rejections
            and (word.line_id, word.word_id) not in protected_old_ids
            for word in remaining
        )
        return matches, ambiguous

    def _items_zone_baseline(
        self, image_id: str, receipt_id: int
    ) -> Dict[str, Any] | None:
        """ITEMS-zone line ids + summary figures for delta metrics.

        Returns {"line_ids", "summary"} or None when the receipt has
        no usable ITEMS section or printed subtotal -- the SMART
        re-OCR completion deltas are then null (metrics are recorded
        only where cheaply available).
        """
        try:
            sections = self.dynamo.get_receipt_sections_from_receipt(
                image_id, receipt_id
            )
            items_section = None
            for section in sections:
                s_type = str(
                    getattr(section, "section_type", "") or ""
                ).upper()
                if s_type != "ITEMS":
                    continue
                status = str(
                    getattr(section, "validation_status", "") or ""
                ).upper()
                if status == "INVALID":
                    continue
                if items_section is None or status == "VALID":
                    items_section = section
                if status == "VALID":
                    break
            if items_section is None:
                return None
            record = self.dynamo.get_receipt_summary(image_id, receipt_id)
            inner = getattr(record, "summary", None)
            subtotal = getattr(inner, "subtotal", None)
            if subtotal is None:
                return None
            return {
                "line_ids": {int(x) for x in (items_section.line_ids or [])},
                "summary": {
                    "subtotal": float(subtotal),
                    "grand_total": getattr(inner, "grand_total", None),
                    "tax": getattr(inner, "tax", None),
                },
            }
        except Exception:  # pylint: disable=broad-exception-caught
            logger.info(
                "items-zone baseline unavailable for %s#%s "
                "(re-OCR deltas will be null)",
                image_id,
                receipt_id,
            )
            return None

    def _items_zone_delta(
        self, words: list, baseline: Dict[str, Any] | None
    ) -> float | None:
        """Signed items-sum minus printed subtotal for a word set.

        Same decode the line-item updater uses, so before/after deltas
        are comparable to reconciliation deltas downstream.
        """
        if baseline is None:
            return None
        try:
            word_dicts = [
                {
                    "line_id": w.line_id,
                    "word_id": w.word_id,
                    "text": w.text,
                    "x": w.bounding_box.get("x", 0.0),
                    "y_mid": w.bounding_box.get("y", 0.0)
                    + w.bounding_box.get("height", 0.0) / 2,
                    "h": w.bounding_box.get("height", 0.0),
                }
                for w in words
                if w.line_id in baseline["line_ids"]
            ]
            items, _ = extract_items(
                word_dicts,
                baseline["line_ids"],
                summary=baseline["summary"],
            )
            total = sum(
                item["price"]
                for item in items
                if not item.get("is_discount")
                and isinstance(item.get("price"), (int, float))
            )
            return round(total - baseline["summary"]["subtotal"], 2)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.info("items-zone delta computation failed (non-fatal)")
            return None

    def _record_reocr_completion_metrics(
        self,
        ocr_job: Any,
        words_accepted: int,
        words_rejected: int,
        delta_before: float | None,
        delta_after: float | None,
    ) -> None:
        """Persist SMART re-OCR completion metrics onto the OCRJob.

        The harvest (scripts/harvest_reocr_outcomes.py) aggregates
        these per mechanism x strategy to tune the strategy ladder.
        Best-effort: a metrics failure never fails the overlay.
        """
        try:
            ocr_job.reocr_words_accepted = words_accepted
            ocr_job.reocr_words_rejected = words_rejected
            ocr_job.reocr_delta_before = delta_before
            ocr_job.reocr_delta_after = delta_after
            ocr_job.status = OCRStatus.COMPLETED.value
            ocr_job.updated_at = datetime.now(timezone.utc)
            self.dynamo.update_ocr_job(ocr_job)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(
                "Failed to record re-OCR completion metrics (non-fatal)"
            )

    def _process_regional_reocr_job(
        self, ocr_job: Any, ocr_routing_decision: Any
    ) -> Dict[str, Any]:
        """Serialize duplicate deliveries of one regional correction job.

        The claim exceeds Lambda's 900-second absolute runtime limit. A busy
        delivery must retry; it cannot acknowledge another attempt's work.
        """
        owner = str(uuid4())
        claim = self.dynamo.claim_ocr_routing_decision(
            ocr_job.image_id,
            ocr_job.job_id,
            owner,
            now=datetime.now(timezone.utc),
        )
        if claim == "completed":
            return {
                "success": True,
                "skipped": True,
                "reason": "already_completed",
                "image_id": ocr_job.image_id,
                "receipt_id": ocr_job.receipt_id,
            }
        if claim != "claimed":
            raise RetryableOCRError(
                "Regional re-OCR is already being processed"
            )

        completed = False
        try:
            result = self._apply_regional_reocr_overlay(
                ocr_job, ocr_routing_decision, owner
            )
            completed = bool(result.get("success"))
            return result
        finally:
            if not completed:
                self.dynamo.release_ocr_routing_decision(
                    ocr_job.image_id, ocr_job.job_id, owner
                )

    def _fail_regional_reocr(
        self, ocr_job: Any, ocr_routing_decision: Any, reason: str
    ) -> Dict[str, Any]:
        """Record a permanent regional failure so SQS acknowledges it.

        Redelivering cannot change a job without a receipt, region, or
        receipt content, so the routing decision is marked FAILED while this
        invocation still owns the claim. That write replaces the whole item
        and drops the lease attributes; the caller's release then has nothing
        left to release.
        """
        logger.error(
            "Regional re-OCR for %s#%s cannot run: %s",
            ocr_job.image_id,
            ocr_job.receipt_id,
            reason,
        )
        self._update_routing_decision_with_error(ocr_routing_decision)
        return {
            "success": False,
            "retryable": False,
            "error": reason,
            "image_id": ocr_job.image_id,
            "receipt_id": ocr_job.receipt_id,
            "image_type": "REGIONAL_REOCR",
        }

    def _apply_regional_reocr_overlay(
        self, ocr_job: Any, ocr_routing_decision: Any, owner: str
    ) -> Dict[str, Any]:
        """Apply an overlay while this invocation owns the routing claim."""
        logger.info("Regional re-OCR overlay for receipt %s", ocr_job.image_id)
        if ocr_job.receipt_id is None:
            return self._fail_regional_reocr(
                ocr_job, ocr_routing_decision, "Receipt ID is None"
            )
        if not ocr_job.reocr_region:
            return self._fail_regional_reocr(
                ocr_job, ocr_routing_decision, "reocr_region is missing"
            )

        region = {
            "x": float(ocr_job.reocr_region.get("x", 0.70)),
            "y": float(ocr_job.reocr_region.get("y", 0.0)),
            "width": float(ocr_job.reocr_region.get("width", 0.30)),
            "height": float(ocr_job.reocr_region.get("height", 1.0)),
        }

        ocr_json_path = download_file_from_s3(
            ocr_routing_decision.s3_bucket,
            ocr_routing_decision.s3_key,
            Path("/tmp"),
        )
        with open(ocr_json_path, "r", encoding="utf-8") as f:
            ocr_json = json.load(f)

        lines_data = ocr_json.get("lines", [])
        if not lines_data and ocr_json.get("receipts"):
            first_receipt = ocr_json["receipts"][0]
            lines_data = first_receipt.get("lines", [])

        ocr_lines, ocr_words, ocr_letters = process_ocr_dict_as_image(
            {"lines": lines_data}, ocr_job.image_id
        )
        receipt_lines, receipt_words, receipt_letters = (
            image_ocr_to_receipt_ocr(
                lines=ocr_lines,
                words=ocr_words,
                letters=ocr_letters,
                receipt_id=ocr_job.receipt_id,
            )
        )
        # Step 1: crop-relative → full-image Vision coords
        self._apply_region_mapping(
            receipt_lines, receipt_words, receipt_letters, region
        )

        # Step 2: full-image Vision → receipt-relative coords.
        # Existing receipt words are stored in receipt-relative space
        # (normalised to the warped receipt paper), so the new words
        # must be in the same space for matching and storage.
        # Use the same projective (homography) transform that the
        # FIRST_PASS warp used, so coordinates are exactly consistent.
        # Replays must see writes from prior attempts, including letters and
        # label invalidations. GSI reads may still show the original OCR.
        details = self.dynamo.get_receipt_details(
            ocr_job.image_id, ocr_job.receipt_id, consistent_read=True
        )
        receipt = details.receipt
        image = self.dynamo.get_image(ocr_job.image_id)
        coeffs = self._get_perspective_coeffs(
            receipt, image.width, image.height
        )
        c_a, c_b, c_c, c_d, c_e, c_f, c_g, c_h = coeffs
        for entity in receipt_lines + receipt_words + receipt_letters:
            entity.inverse_perspective_transform(
                c_a,
                c_b,
                c_c,
                c_d,
                c_e,
                c_f,
                c_g,
                c_h,
                src_width=receipt.width,
                src_height=receipt.height,
                dst_width=image.width,
                dst_height=image.height,
                flip_y=True,
            )

        # Compute receipt-relative region bounds for candidate filtering
        _pt = self._image_point_to_receipt_perspective
        r_pts = [
            _pt(
                region["x"],
                region["y"],
                coeffs,
                image.width,
                image.height,
                receipt.width,
                receipt.height,
            ),
            _pt(
                region["x"] + region["width"],
                region["y"],
                coeffs,
                image.width,
                image.height,
                receipt.width,
                receipt.height,
            ),
            _pt(
                region["x"],
                region["y"] + region["height"],
                coeffs,
                image.width,
                image.height,
                receipt.width,
                receipt.height,
            ),
            _pt(
                region["x"] + region["width"],
                region["y"] + region["height"],
                coeffs,
                image.width,
                image.height,
                receipt.width,
                receipt.height,
            ),
        ]
        r_xs, r_ys = zip(*r_pts)
        region_x1, region_x2 = min(r_xs), max(r_xs)
        region_y1, region_y2 = min(r_ys), max(r_ys)

        existing_words = details.words
        if not existing_words and not details.lines:
            return self._fail_regional_reocr(
                ocr_job,
                ocr_routing_decision,
                "No existing receipt words found for overlay",
            )

        labels = details.labels
        existing_letters_by_word: dict[
            tuple[int, int], list[ReceiptLetter]
        ] = {}
        for letter in details.letters:
            existing_letters_by_word.setdefault(
                (letter.line_id, letter.word_id), []
            ).append(letter)

        # SMART re-OCR completion metrics: measure the items-zone delta
        # against the printed subtotal BEFORE any word mutation. Null
        # when the receipt has no ITEMS section / subtotal (cheap-only).
        zone_baseline = self._items_zone_baseline(
            ocr_job.image_id, ocr_job.receipt_id
        )
        reocr_delta_before = self._items_zone_delta(
            existing_words, zone_baseline
        )

        candidate_words = [
            word
            for word in existing_words
            if region_x1 <= self._bbox_center_x(word.bounding_box) <= region_x2
            and region_y1
            <= self._bbox_center_y(word.bounding_box)
            <= region_y2
        ]

        usable_words, protected_old_ids, rejected_observation_count, error = (
            self._regional_usable_words(receipt_words, candidate_words)
        )
        if error:
            return self._fail_regional_reocr(
                ocr_job, ocr_routing_decision, error
            )

        matches, ambiguous = self._regional_match_plan(
            usable_words, candidate_words, protected_old_ids
        )
        if ambiguous:
            return self._fail_regional_reocr(
                ocr_job,
                ocr_routing_decision,
                "Ambiguous regional OCR word correspondence; receipt unchanged",
            )
        if not matches:
            logger.warning(
                "Regional re-OCR produced no overlay matches for %s#%s",
                ocr_job.image_id,
                ocr_job.receipt_id,
            )

        # Identify new OCR words that didn't match any existing word.
        matched_new_keys = {(nw.line_id, nw.word_id) for nw, _ in matches}
        unmatched_new_words = [
            w
            for w in usable_words
            if (w.line_id, w.word_id) not in matched_new_keys
        ]

        # New observations with no old target must also be one-to-one.
        # A split or conflicting duplicate cannot become two persisted words.
        for index, word in enumerate(unmatched_new_words):
            for peer in unmatched_new_words[index + 1 :]:
                if (
                    self._y_overlap_ratio(word.bounding_box, peer.bounding_box)
                    >= 0.15
                    and self._x_overlap_ratio(
                        word.bounding_box, peer.bounding_box
                    )
                    >= 0.15
                ):
                    return self._fail_regional_reocr(
                        ocr_job,
                        ocr_routing_decision,
                        "Ambiguous overlapping regional OCR additions; receipt unchanged",
                    )

        # Additions must not overlap proposed replacements or old words
        # preserved outside the candidate region. Old geometry alone misses
        # fragments contained by an expanded fresh price box.
        occupied_boxes = [word.bounding_box for word in existing_words]
        occupied_boxes.extend(new.bounding_box for new, _ in matches)
        if any(
            self._y_overlap_ratio(word.bounding_box, box) >= 0.15
            and self._x_overlap_ratio(word.bounding_box, box) >= 0.15
            for word in unmatched_new_words
            if not is_noise_text(word.text)
            for box in occupied_boxes
        ):
            return self._fail_regional_reocr(
                ocr_job,
                ocr_routing_decision,
                "Ambiguous regional OCR addition overlaps surviving word geometry; receipt unchanged",
            )

        # New words get IDs after the existing maximum. Inserting before
        # a surviving word would disagree with consumers that read by ID.
        # Abstain before mutation instead of renumbering labeled entities.
        # Include old and proposed geometry to conservatively cover every
        # line the later addition pass could choose after replacements.
        insertion_lines: dict[int, tuple[float, float, float]] = {}
        line_boxes = [
            (old.line_id, old.bounding_box) for old in existing_words
        ]
        line_boxes.extend(
            (old.line_id, new.bounding_box) for new, old in matches
        )
        for line_id, box in line_boxes:
            x, y, height = (float(box[key]) for key in ("x", "y", "height"))
            previous = insertion_lines.get(line_id, (y, y + height, x))
            insertion_lines[line_id] = (
                min(previous[0], y),
                max(previous[1], y + height),
                max(previous[2], x),
            )
        for word in unmatched_new_words:
            if is_noise_text(word.text):
                continue
            x, y, height = (
                float(word.bounding_box[key]) for key in ("x", "y", "height")
            )
            if any(
                min(y + height, top) > max(y, bottom) and x < rightmost - 1e-9
                for bottom, top, rightmost in insertion_lines.values()
            ):
                return self._fail_regional_reocr(
                    ocr_job,
                    ocr_routing_decision,
                    "Regional OCR insertion would reorder stable word IDs; receipt unchanged",
                )

        # Identify existing candidate words that weren't matched by any
        # new re-OCR word.  These are orphans that the re-OCR region no
        # longer contains — they must be deleted so they don't
        # contaminate the rebuilt ReceiptLine.text.
        #
        # Guard: Only delete words whose bounding box is substantially
        # inside the re-OCR region (>= 80% containment).  Words that
        # straddle the region boundary may not have been fully visible
        # to Vision, so we leave them alone to avoid data loss.
        _ORPHAN_CONTAINMENT_THRESHOLD = 0.80
        matched_old_ids = {(ew.line_id, ew.word_id) for _, ew in matches}
        orphaned_words = [
            w
            for w in candidate_words
            if (w.line_id, w.word_id) not in matched_old_ids
            and (w.line_id, w.word_id) not in protected_old_ids
            and self._bbox_containment_ratio(
                w.bounding_box,
                region_x1,
                region_y1,
                region_x2,
                region_y2,
            )
            >= _ORPHAN_CONTAINMENT_THRESHOLD
        ]

        # Plan the entire persisted receipt before any entity mutation.
        # Eligibility on retry must include additions as well as replacements.
        orphan_ids = {(word.line_id, word.word_id) for word in orphaned_words}
        replacements = {
            (old.line_id, old.word_id): new
            for new, old in matches
            if new.confidence >= 0.5
            and not (new.text == old.text and new.confidence < old.confidence)
            and not (
                new.text != old.text and old.confidence - new.confidence > 0.15
            )
        }
        future_words: list[ReceiptWord] = []
        for old in existing_words:
            if (old.line_id, old.word_id) in orphan_ids:
                continue
            future = deepcopy(old)
            replacement = replacements.get((old.line_id, old.word_id))
            if replacement is not None:
                future.text = replacement.text
                future.confidence = replacement.confidence
                future.bounding_box = deepcopy(replacement.bounding_box)
            future_words.append(future)

        new_letters_by_new_key: dict[tuple[int, int], list[ReceiptLetter]] = {}
        for letter in receipt_letters:
            new_letters_by_new_key.setdefault(
                (letter.line_id, letter.word_id), []
            ).append(letter)

        # --- Add unmatched new words to the receipt ---
        addition_matches: list[tuple[ReceiptWord, ReceiptWord]] = []
        words_to_add: list[ReceiptWord] = []
        letters_to_add_for_new: list[ReceiptLetter] = []

        if unmatched_new_words:
            # Compute Y-range for each existing receipt line.
            line_y_ranges: dict[int, tuple[float, float]] = {}
            for w in future_words:
                wy = float(w.bounding_box.get("y", 0))
                wh = float(w.bounding_box.get("height", 0))
                cur = line_y_ranges.get(w.line_id)
                if cur is None:
                    line_y_ranges[w.line_id] = (wy, wy + wh)
                else:
                    line_y_ranges[w.line_id] = (
                        min(cur[0], wy),
                        max(cur[1], wy + wh),
                    )

            # Track max word_id per line so new words get unique IDs.
            max_word_id: dict[int, int] = {}
            for w in existing_words:
                if (
                    w.line_id not in max_word_id
                    or w.word_id > max_word_id[w.line_id]
                ):
                    max_word_id[w.line_id] = w.word_id

            for new_word in sorted(
                unmatched_new_words,
                key=lambda word: (
                    float(word.bounding_box["x"]),
                    float(word.bounding_box["y"]),
                    word.line_id,
                    word.word_id,
                ),
            ):
                # Guard 4a — confidence floor (same 0.5 as Guard 3a).
                if new_word.confidence < 0.5:
                    logger.info(
                        "Skipping unmatched re-OCR word '%s' — confidence %.4f below floor 0.5",
                        new_word.text,
                        new_word.confidence,
                    )
                    continue

                # Guard 4b — noise rejection.
                if is_noise_text(new_word.text):
                    logger.info(
                        "Skipping unmatched re-OCR word '%s' — noise text",
                        new_word.text,
                    )
                    continue

                nw_y = float(new_word.bounding_box.get("y", 0))
                nw_h = float(new_word.bounding_box.get("height", 0))

                # Find existing line with best Y-overlap.
                best_line_id: int | None = None
                best_overlap = 0.0
                for lid, (ly_min, ly_max) in line_y_ranges.items():
                    overlap = max(
                        0.0, min(nw_y + nw_h, ly_max) - max(nw_y, ly_min)
                    )
                    if overlap > best_overlap:
                        best_overlap = overlap
                        best_line_id = lid

                if best_line_id is None:
                    logger.info(
                        "Skipping unmatched re-OCR word '%s' — no line overlap",
                        new_word.text,
                    )
                    continue

                next_wid = max_word_id.get(best_line_id, 0) + 1
                max_word_id[best_line_id] = next_wid

                words_to_add.append(
                    ReceiptWord(
                        image_id=ocr_job.image_id,
                        receipt_id=ocr_job.receipt_id,
                        line_id=best_line_id,
                        word_id=next_wid,
                        text=new_word.text,
                        bounding_box=new_word.bounding_box,
                        top_left=new_word.top_left,
                        top_right=new_word.top_right,
                        bottom_left=new_word.bottom_left,
                        bottom_right=new_word.bottom_right,
                        angle_degrees=new_word.angle_degrees,
                        angle_radians=new_word.angle_radians,
                        confidence=new_word.confidence,
                        extracted_data=new_word.extracted_data,
                        is_noise=is_noise_text(new_word.text),
                    )
                )

                addition_matches.append((new_word, words_to_add[-1]))

                for letter_idx, letter in enumerate(
                    new_letters_by_new_key.get(
                        (new_word.line_id, new_word.word_id), []
                    ),
                    start=1,
                ):
                    letters_to_add_for_new.append(
                        ReceiptLetter(
                            image_id=ocr_job.image_id,
                            receipt_id=ocr_job.receipt_id,
                            line_id=best_line_id,
                            word_id=next_wid,
                            letter_id=letter_idx,
                            text=letter.text,
                            bounding_box=letter.bounding_box,
                            top_left=letter.top_left,
                            top_right=letter.top_right,
                            bottom_left=letter.bottom_left,
                            bottom_right=letter.bottom_right,
                            angle_degrees=letter.angle_degrees,
                            angle_radians=letter.angle_radians,
                            confidence=letter.confidence,
                        )
                    )

                logger.info(
                    "Adding unmatched re-OCR word '%s' to line %d as word %d",
                    new_word.text,
                    best_line_id,
                    next_wid,
                )

        # A partially completed multi-word insert on one line cannot safely
        # recover its reserved IDs without a durable plan. Keep additions
        # independent across lines until that atomic admission exists.
        addition_lines = [word.line_id for word in words_to_add]
        if len(addition_lines) != len(set(addition_lines)):
            return self._fail_regional_reocr(
                ocr_job,
                ocr_routing_decision,
                "Ambiguous multiple regional OCR additions on one line; receipt unchanged",
            )

        future_all = future_words + words_to_add
        # An inserted word can expand its line envelope on redelivery. Keep
        # additions isolated from every other line in every partial state,
        # so their placement and the prefix-insertion guard cannot change.
        line_envelopes: dict[int, tuple[float, float]] = {}
        for word in existing_words + future_all:
            bottom = float(word.bounding_box["y"])
            top = bottom + float(word.bounding_box["height"])
            previous = line_envelopes.get(word.line_id, (bottom, top))
            line_envelopes[word.line_id] = (
                min(previous[0], bottom),
                max(previous[1], top),
            )
        if any(
            min(
                float(word.bounding_box["y"])
                + float(word.bounding_box["height"]),
                top,
            )
            > max(float(word.bounding_box["y"]), bottom)
            for word in words_to_add
            for line_id, (bottom, top) in line_envelopes.items()
            if line_id != word.line_id
        ):
            return self._fail_regional_reocr(
                ocr_job,
                ocr_routing_decision,
                "Ambiguous regional OCR addition spans multiple lines; receipt unchanged",
            )
        affected_lines = (
            {old.line_id for _, old in matches}
            | {word.line_id for word in words_to_add}
            | {word.line_id for word in orphaned_words}
        )
        original_x = {
            (word.line_id, word.word_id): float(word.bounding_box["x"])
            for word in existing_words
        }
        for line_id in affected_lines:
            ordered = sorted(
                (word for word in future_all if word.line_id == line_id),
                key=lambda word: word.word_id,
            )

            def stable_order(left: ReceiptWord, right: ReceiptWord) -> bool:
                left_key, right_key = (left.line_id, left.word_id), (
                    right.line_id,
                    right.word_id,
                )
                left_x, right_x = float(left.bounding_box["x"]), float(
                    right.bounding_box["x"]
                )
                left_states = (left_x, original_x.get(left_key, left_x))
                right_states = (right_x, original_x.get(right_key, right_x))
                if (
                    left_key in original_x
                    and right_key in original_x
                    and original_x[left_key] > original_x[right_key] + 1e-9
                ):
                    return min(left_states) > max(right_states) + 1e-9
                return max(left_states) <= min(right_states) + 1e-9

            if any(
                not stable_order(left, right)
                for index, left in enumerate(ordered)
                for right in ordered[index + 1 :]
            ):
                return self._fail_regional_reocr(
                    ocr_job,
                    ocr_routing_decision,
                    "Regional OCR replacement would reorder stable word IDs; receipt unchanged",
                )
        future_candidates = [
            word
            for word in future_all
            if region_x1 <= self._bbox_center_x(word.bounding_box) <= region_x2
            and region_y1
            <= self._bbox_center_y(word.bounding_box)
            <= region_y2
        ]
        future_usable, future_protected, _, future_error = (
            self._regional_usable_words(receipt_words, future_candidates)
        )
        future_matches, future_ambiguous = self._regional_match_plan(
            future_usable, future_candidates, future_protected
        )

        def correspondence(
            pairs: list[tuple[ReceiptWord, ReceiptWord]],
        ) -> set[tuple[int, int, int, int]]:
            return {
                (new.line_id, new.word_id, old.line_id, old.word_id)
                for new, old in pairs
            }

        if (
            future_error
            or future_ambiguous
            or correspondence(future_matches)
            != correspondence(matches + addition_matches)
        ):
            return self._fail_regional_reocr(
                ocr_job,
                ocr_routing_decision,
                "Ambiguous regional OCR correspondence after replacement; receipt unchanged",
            )

        if not self._regional_partial_states_safe(
            receipt_words,
            existing_words,
            future_all,
            matches + addition_matches,
            (region_x1, region_y1, region_x2, region_y2),
        ):
            return self._fail_regional_reocr(
                ocr_job,
                ocr_routing_decision,
                "Ambiguous regional OCR correspondence across partial writes; receipt unchanged",
            )

        words_to_update: list[ReceiptWord] = []
        words_to_delete: list[ReceiptWord] = []
        letters_to_delete: list[ReceiptLetter] = []
        letters_to_add: list[ReceiptLetter] = []
        words_rejected = rejected_observation_count
        changed_word_ids: set[tuple[int, int]] = set()

        for new_word, existing_word in matches:
            # Guard 3a: Absolute confidence floor.
            # Reject if the new OCR confidence is too low — the crop
            # may have produced garbage text.
            if new_word.confidence < 0.5:
                logger.info(
                    "Rejecting overlay for word %s#%s line=%d word=%d: "
                    "new confidence %.4f below floor 0.5 (text '%s' -> '%s')",
                    ocr_job.image_id,
                    ocr_job.receipt_id,
                    existing_word.line_id,
                    existing_word.word_id,
                    new_word.confidence,
                    existing_word.text,
                    new_word.text,
                )
                words_rejected += 1
                continue

            # Guard 3b: Confidence-based quality check (identical text).
            # If the text is identical and the new confidence is lower,
            # reject this overlay to avoid degrading existing data.
            if (
                new_word.text == existing_word.text
                and new_word.confidence < existing_word.confidence
            ):
                logger.info(
                    "Rejecting overlay for word %s#%s line=%d word=%d: "
                    "text unchanged and confidence dropped %.4f -> %.4f",
                    ocr_job.image_id,
                    ocr_job.receipt_id,
                    existing_word.line_id,
                    existing_word.word_id,
                    existing_word.confidence,
                    new_word.confidence,
                )
                words_rejected += 1
                continue

            # Guard 3c: Significant confidence drop with text change.
            # If the text changed but confidence dropped substantially,
            # the crop likely produced a misread — reject.
            confidence_drop = existing_word.confidence - new_word.confidence
            if new_word.text != existing_word.text and confidence_drop > 0.15:
                logger.info(
                    "Rejecting overlay for word %s#%s line=%d word=%d: "
                    "text changed '%s' -> '%s' with confidence drop "
                    "%.4f -> %.4f (delta %.4f > 0.15)",
                    ocr_job.image_id,
                    ocr_job.receipt_id,
                    existing_word.line_id,
                    existing_word.word_id,
                    existing_word.text,
                    new_word.text,
                    existing_word.confidence,
                    new_word.confidence,
                    confidence_drop,
                )
                words_rejected += 1
                continue

            if new_word.text != existing_word.text:
                changed_word_ids.add(
                    (existing_word.line_id, existing_word.word_id)
                )

            existing_word.text = new_word.text
            existing_word.bounding_box = new_word.bounding_box
            existing_word.top_left = new_word.top_left
            existing_word.top_right = new_word.top_right
            existing_word.bottom_left = new_word.bottom_left
            existing_word.bottom_right = new_word.bottom_right
            existing_word.angle_degrees = new_word.angle_degrees
            existing_word.angle_radians = new_word.angle_radians
            existing_word.confidence = new_word.confidence
            existing_word.extracted_data = new_word.extracted_data
            existing_word.is_noise = is_noise_text(new_word.text)
            words_to_update.append(existing_word)

            old_letters = existing_letters_by_word.get(
                (existing_word.line_id, existing_word.word_id), []
            )
            letters_to_delete.extend(old_letters)

            replacement_letters = new_letters_by_new_key.get(
                (new_word.line_id, new_word.word_id), []
            )
            for letter_idx, letter in enumerate(replacement_letters, start=1):
                letters_to_add.append(
                    ReceiptLetter(
                        image_id=ocr_job.image_id,
                        receipt_id=ocr_job.receipt_id,
                        line_id=existing_word.line_id,
                        word_id=existing_word.word_id,
                        letter_id=letter_idx,
                        text=letter.text,
                        bounding_box=letter.bounding_box,
                        top_left=letter.top_left,
                        top_right=letter.top_right,
                        bottom_left=letter.bottom_left,
                        bottom_right=letter.bottom_right,
                        angle_degrees=letter.angle_degrees,
                        angle_radians=letter.angle_radians,
                        confidence=letter.confidence,
                    )
                )

        # --- Delete orphaned candidate words (in re-OCR region but not
        # matched by any new word).  Their letters are collected first
        # so we can remove them in the correct order.
        for orphan in orphaned_words:
            orphan_letters = existing_letters_by_word.get(
                (orphan.line_id, orphan.word_id), []
            )
            letters_to_delete.extend(orphan_letters)
            words_to_delete.append(orphan)
            logger.info(
                "Deleting orphaned word '%s' (line=%d word=%d) — "
                "no re-OCR match in region",
                orphan.text,
                orphan.line_id,
                orphan.word_id,
            )

        deleted_word_ids = {(w.line_id, w.word_id) for w in words_to_delete}
        labels_to_revalidate = [
            label
            for label in labels
            if (label.line_id, label.word_id) in changed_word_ids
            and (label.line_id, label.word_id) not in deleted_word_ids
        ]
        labels_to_delete = [
            label
            for label in labels
            if (label.line_id, label.word_id) in deleted_word_ids
        ]

        for label in labels_to_revalidate:
            label.validation_status = ValidationStatus.PENDING.value
            label.label_proposed_by = "regional_reocr_revalidation"
            label.reasoning = (
                "Regional re-OCR changed this word text; label requires "
                "revalidation."
            )

        labels_for_embedding = [
            label
            for label in labels
            if (label.line_id, label.word_id) not in deleted_word_ids
        ]

        # Invalidate labels before changing their word text. Otherwise a
        # failed label write followed by a replay sees identical text and
        # can leave the old label VALID indefinitely.
        if labels_to_revalidate:
            self.dynamo.update_receipt_word_labels(labels_to_revalidate)
        if labels_to_delete:
            self.dynamo.delete_receipt_word_labels(labels_to_delete)
        if words_to_update:
            self.dynamo.update_receipt_words(words_to_update)
        if words_to_add:
            self.dynamo.add_receipt_words(words_to_add)
        # Delete old letters BEFORE adding replacements. The old letters
        # and new letters can share the same (line_id, word_id, letter_id)
        # keys, so adding first then deleting would clobber the new data.
        if letters_to_delete:
            self.dynamo.remove_receipt_letters(letters_to_delete)
        if letters_to_add:
            self.dynamo.put_receipt_letters(letters_to_add)
        if letters_to_add_for_new:
            self.dynamo.put_receipt_letters(letters_to_add_for_new)
        if words_to_delete:
            self.dynamo.delete_receipt_words(words_to_delete)

        # Rebuild every line from the final word set, including lines whose
        # only word was deleted by a previous interrupted attempt. Restricting
        # this to this attempt's changed IDs leaves those lines stale forever.
        post_overlay_words = [
            word
            for word in existing_words
            if (word.line_id, word.word_id) not in deleted_word_ids
        ] + words_to_add
        words_by_line: dict[int, list[ReceiptWord]] = {}
        for word in post_overlay_words:
            words_by_line.setdefault(word.line_id, []).append(word)
        lines_to_update: list[ReceiptLine] = []
        for line in details.lines:
            line_words = sorted(
                words_by_line.get(line.line_id, []),
                # Keep persisted text aligned with word-based consumers,
                # including legacy lines whose IDs disagree with geometry.
                # Unsafe insertions/replacements are rejected before writes.
                key=lambda word: word.word_id,
            )
            rebuilt_text = " ".join(word.text for word in line_words)
            if line.text != rebuilt_text:
                line.text = rebuilt_text
                lines_to_update.append(line)
        if lines_to_update:
            self.dynamo.update_receipt_lines(lines_to_update)

        # Use the same in-memory entities for native refresh. Reading GSI3
        # immediately after the writes can regenerate vectors from stale OCR.
        reocr_delta_after = self._items_zone_delta(
            post_overlay_words, zone_baseline
        )
        words_accepted = len(words_to_update) + len(words_to_add)
        # Re-embed the full receipt so the native DynamoDB vector corpus
        # reflects corrected text: write_native_embeddings
        # sweeps the stale *_EMBEDDING items (with UnprocessedItems retries)
        # and rewrites from the receipt's current text in ONE batched OpenAI
        # call. Failure is surfaced, not swallowed (codex flip P1): the
        # stale rows may already be gone, so the job must fail retryably
        # instead of acknowledging success with a partial native corpus.
        native_refresh_error = None
        try:

            def _write_native() -> dict[str, object]:
                return dynamo_embedding_write.write_native_embeddings(
                    cast("EmbeddingTableHandle", self.dynamo),
                    image_id=ocr_job.image_id,
                    receipt_id=ocr_job.receipt_id,
                    lines=details.lines,
                    words=post_overlay_words,
                    word_labels=labels_for_embedding,
                    receipt_place=details.place,
                    sweep_existing=True,
                )

            # The old rows are swept, so an incomplete replacement must
            # retry (the writer's skip-existing makes retries complete
            # the remainder) and fail loudly if it cannot (codex flip P1).
            dual_report = None
            last_exc: Optional[Exception] = None
            for _attempt in range(3):
                try:
                    dual_report = _write_native()
                    last_exc = None
                # pylint: disable-next=broad-exception-caught
                except Exception as write_exc:
                    # CONTRACTUAL retry: a raise is treated like an
                    # incomplete report; exhaustion surfaces below.
                    last_exc = write_exc
                    dual_report = None
                    logger.warning(
                        "Re-OCR native write raised, retrying: %s",
                        write_exc,
                    )
                    continue
                if not report_incomplete(dual_report):
                    break
                logger.warning(
                    "Re-OCR native write incomplete, retrying: %s",
                    dual_report,
                )
            if dual_report is None:
                raise RuntimeError(
                    "re-OCR native replacement raised on every attempt"
                ) from last_exc
            if report_incomplete(dual_report):
                raise RuntimeError(
                    "re-OCR native replacement incomplete "
                    f"after retries: {dual_report}"
                )
            logger.info("Re-OCR native refresh: %s", dual_report)
        # pylint: disable-next=broad-exception-caught
        except Exception as native_exc:
            # CONTRACTUAL: surfaced, not swallowed (codex flip P1) —
            # stale rows may already be swept, so the job must fail
            # retryably instead of acknowledging a partial corpus.
            logger.exception("Re-OCR native embedding refresh failed")
            native_refresh_error = str(native_exc)

        if native_refresh_error is not None:
            return {
                "success": False,
                "retryable": True,
                "error": (
                    "native vector refresh failed after re-OCR "
                    f"(retryable): {native_refresh_error}"
                ),
                "image_id": ocr_job.image_id,
                "receipt_id": ocr_job.receipt_id,
                "image_type": "REGIONAL_REOCR",
            }

        # Queue acceptance is part of correction completion: downstream
        # summary/line-item consumers must observe corrected unlabeled digits.
        # A failed send raises through process_ocr_job and is redriven by SQS.
        summary_queue_url = os.environ.get("RECEIPT_SUMMARY_QUEUE_URL")
        if summary_queue_url:
            boto3.client("sqs").send_message(
                QueueUrl=summary_queue_url,
                MessageBody=json.dumps(
                    {
                        "entity_data": {
                            "image_id": ocr_job.image_id,
                            "receipt_id": ocr_job.receipt_id,
                        }
                    }
                ),
            )
            logger.info(
                "Enqueued summary recompute for %s#%s after re-OCR",
                ocr_job.image_id,
                ocr_job.receipt_id,
            )

        # The durable routing marker is last. A failed or interrupted native
        # refresh/send cannot make the next delivery skip unfinished work.
        self._record_reocr_completion_metrics(
            ocr_job,
            words_accepted=words_accepted,
            words_rejected=words_rejected,
            delta_before=reocr_delta_before,
            delta_after=reocr_delta_after,
        )
        ocr_routing_decision.status = OCRStatus.COMPLETED.value
        ocr_routing_decision.receipt_count = 1
        ocr_routing_decision.updated_at = datetime.now(timezone.utc)
        self.dynamo.complete_ocr_routing_decision(ocr_routing_decision, owner)

        return {
            "success": True,
            "image_id": ocr_job.image_id,
            "receipt_id": ocr_job.receipt_id,
            "image_type": "REGIONAL_REOCR",
            "line_count": len(receipt_lines),
            "word_count": len(words_to_update) + len(words_to_add),
            "words_replaced": len(words_to_update),
            "words_added": len(words_to_add),
            "words_deleted": len(words_to_delete),
            "words_rejected": words_rejected,
            "reocr_delta_before": reocr_delta_before,
            "reocr_delta_after": reocr_delta_after,
            "labels_revalidated": len(labels_to_revalidate),
            "labels_deleted": len(labels_to_delete),
            "lines_rebuilt": len(lines_to_update),
        }

    def _process_swift_single_pass(
        self,
        ocr_json: Dict[str, Any],
        ocr_job: Any,
        ocr_routing_decision: Any,
    ) -> Dict[str, Any]:
        """
        Process Swift single-pass OCR results.

        Swift has already done:
        - OCR on original image
        - Classification (NATIVE/PHOTO/SCAN)
        - Clustering
        - Perspective/affine transforms
        - OCR on warped receipts (REFINEMENT)
        - Upload of warped images to S3

        This method just creates DynamoDB entities from the pre-processed data.
        """
        image_id = ocr_job.image_id
        current_time = datetime.now(timezone.utc)

        # Get and validate image type from classification
        classification = ocr_json.get("classification", {})
        image_type_str = classification.get("image_type", "NATIVE").upper()
        try:
            image_type = ImageType[image_type_str]
        except KeyError:
            image_type = ImageType.NATIVE
        # Use normalized enum name for consistency
        image_type_str = image_type.name

        receipts = ocr_json.get("receipts", [])
        receipt_count = len(receipts)

        logger.info(
            "Processing Swift single-pass: image_id=%s, image_type=%s, "
            "receipt_count=%s",
            image_id,
            image_type_str,
            receipt_count,
        )

        # Create Line/Word/Letter entities from first-pass OCR (original image)
        original_lines = ocr_json.get("lines", [])
        if original_lines:
            lines, words, letters = self._parse_original_ocr_from_swift(
                image_id, original_lines
            )
            if lines:
                self.dynamo.add_lines(lines)
            if words:
                self.dynamo.add_words(words)
            if letters:
                self.dynamo.add_letters(letters)
            logger.info(
                "Created first-pass entities: %s lines, %s words, %s letters",
                len(lines),
                len(words),
                len(letters),
            )

        all_receipt_lines = []
        all_receipt_words = []
        # Track lines/words per receipt for individual merchant resolution
        per_receipt_data: Dict[int, Dict[str, Any]] = {}
        successful_receipts = 0

        # Download the original image once: it backs the image-level CDN and
        # is the fallback source for regenerating receipt crops in-process.
        image_width = int(classification.get("image_width", 0) or 0)
        image_height = int(classification.get("image_height", 0) or 0)
        original_image = self._download_original_image(
            ocr_job.s3_bucket, ocr_job.s3_key, image_id
        )

        for receipt_idx, receipt_data in enumerate(receipts):
            try:
                # Validate required fields exist
                receipt_id = receipt_data["cluster_id"]
                bounds = receipt_data["bounds"]
                s3_key = receipt_data["s3_key"]
                warped_width = receipt_data["warped_width"]
                warped_height = receipt_data["warped_height"]

                # Validate bounds structure has all required corners
                required_corners = [
                    "top_left",
                    "top_right",
                    "bottom_left",
                    "bottom_right",
                ]
                if not all(corner in bounds for corner in required_corners):
                    raise ValueError(
                        "Missing required bounds corners for receipt "
                        f"{receipt_id}"
                    )

            except (KeyError, ValueError) as exc:
                logger.error(
                    "Skipping malformed receipt %s in image %s: %s",
                    receipt_idx,
                    image_id,
                    exc,
                )
                continue

            # Create Receipt entity
            # Swift writes crops beside its OCR results, which may be in a
            # different bucket from the original upload.
            raw_s3_key = f"receipts/{image_id}/{s3_key}"

            receipt = Receipt(
                image_id=image_id,
                receipt_id=receipt_id,
                width=warped_width,
                height=warped_height,
                timestamp_added=current_time,
                raw_s3_bucket=ocr_routing_decision.s3_bucket,
                raw_s3_key=raw_s3_key,
                top_left=bounds["top_left"],
                top_right=bounds["top_right"],
                bottom_left=bounds["bottom_left"],
                bottom_right=bounds["bottom_right"],
            )

            # Generate the receipt CDN crop. A failure here is logged and
            # metered but never silently swallowed: the receipt is still
            # persisted so OCR data is preserved, and the missing CDN keys
            # become an alarmable signal rather than a permanent blank image.
            crop_image = self._obtain_receipt_crop(
                receipt=receipt,
                source_bucket=ocr_routing_decision.s3_bucket,
                raw_s3_key=raw_s3_key,
                image_id=image_id,
                receipt_id=receipt_id,
                original_image=original_image,
                image_width=image_width,
                image_height=image_height,
            )
            if crop_image is None:
                self._emit_cdn_failure(
                    "receipt", image_id, "crop_unavailable", receipt_id
                )
            else:
                try:
                    receipt_cdn_keys = upload_all_cdn_formats(
                        crop_image,
                        self.site_bucket,
                        f"assets/{image_id}/{receipt_id}",
                        generate_thumbnails=True,
                    )
                    self._apply_cdn_keys(
                        receipt, receipt_cdn_keys, self.site_bucket
                    )
                    logger.info(
                        "Processed receipt %s for CDN: %s",
                        receipt_id,
                        raw_s3_key,
                    )
                except (ClientError, OSError) as cdn_exc:
                    self._emit_cdn_failure(
                        "receipt", image_id, str(cdn_exc), receipt_id
                    )

            self.dynamo.add_receipt(receipt)

            # Process OCR lines from warped image (already refined by Swift)
            lines_data = receipt_data.get("lines", [])
            receipt_lines, receipt_words, receipt_letters = (
                self._parse_receipt_ocr_from_swift(
                    image_id, receipt_id, lines_data
                )
            )

            # Store receipt OCR entities
            if receipt_lines:
                self.dynamo.add_receipt_lines(receipt_lines)
                all_receipt_lines.extend(receipt_lines)
            if receipt_words:
                self.dynamo.add_receipt_words(receipt_words)
                all_receipt_words.extend(receipt_words)
            persist_receipt_rows(
                self.dynamo,
                image_id,
                receipt_id,
                receipt_lines,
                receipt_words,
            )
            if receipt_letters:
                self.dynamo.add_receipt_letters(receipt_letters)

            # Barcodes / QR codes detected on the warped receipt crop.
            receipt_barcodes = self._parse_receipt_barcodes_from_swift(
                image_id, receipt_id, receipt_data.get("barcodes", [])
            )
            if receipt_barcodes:
                self.dynamo.add_receipt_barcodes(receipt_barcodes)

            # Sections + line items the worker already decoded on device.
            # Must run AFTER persist_receipt_rows: ReceiptSection.row_ids
            # reference the ReceiptRow ids that call materializes.
            worker_structure = self._persist_worker_structure(
                image_id, receipt_id, receipt_data, current_time
            )

            logger.info(
                "Created receipt %s: %s lines, %s words, %s letters, "
                "%s barcodes",
                receipt_id,
                len(receipt_lines),
                len(receipt_words),
                len(receipt_letters),
                len(receipt_barcodes),
            )

            successful_receipts += 1

            # Store per-receipt data for individual merchant resolution
            per_receipt_data[receipt_id] = {
                "lines": receipt_lines,
                "words": receipt_words,
                "worker_structure": worker_structure,
            }

        # Update routing decision
        ocr_routing_decision.status = OCRStatus.COMPLETED.value
        ocr_routing_decision.receipt_count = successful_receipts
        ocr_routing_decision.updated_at = current_time
        self.dynamo.update_ocr_routing_decision(ocr_routing_decision)

        # Create Image entity (Swift provides dimensions in classification);
        # image_width/image_height and original_image were resolved above.
        if image_width > 0 and image_height > 0:
            image_entity = Image(
                image_id=image_id,
                width=image_width,
                height=image_height,
                timestamp_added=current_time,
                raw_s3_bucket=ocr_job.s3_bucket,
                raw_s3_key=ocr_job.s3_key,
                image_type=image_type,
                receipt_count=successful_receipts,
            )

            # Process original image for CDN (reuse the already-downloaded
            # original; "original" suffix avoids colliding with receipt keys).
            if original_image is None:
                self._emit_cdn_failure(
                    "image", image_id, "original_unavailable"
                )
            else:
                try:
                    cdn_keys = upload_all_cdn_formats(
                        original_image,
                        self.site_bucket,
                        f"assets/{image_id}/original",
                        generate_thumbnails=True,
                    )
                    self._apply_cdn_keys(
                        image_entity, cdn_keys, self.site_bucket
                    )
                    logger.info(
                        "Processed original image for CDN: %s", image_id
                    )
                except (ClientError, OSError) as cdn_exc:
                    self._emit_cdn_failure("image", image_id, str(cdn_exc))

            self.dynamo.add_image(image_entity)
            logger.info(
                "Created Image entity: %s (%dx%d, type=%s)",
                image_id,
                image_width,
                image_height,
                image_type_str,
            )
        else:
            logger.warning(
                "Skipping Image entity creation - missing dimensions for %s",
                image_id,
            )

        # Return only successfully persisted receipt IDs
        all_receipt_ids = sorted(per_receipt_data.keys())

        return {
            "success": True,
            "image_id": image_id,
            "image_type": image_type_str,
            "receipt_id": all_receipt_ids[0] if all_receipt_ids else None,
            "receipt_ids": all_receipt_ids,
            "per_receipt_data": per_receipt_data,
            "receipt_count": successful_receipts,
            "receipt_lines": all_receipt_lines,
            "receipt_words": all_receipt_words,
            "line_count": len(all_receipt_lines),
            "word_count": len(all_receipt_words),
            "swift_single_pass": True,  # Flag for handler to enable embeddings
        }

    def _owner_stated_line_items(self, image_id: str, receipt_id: int) -> bool:
        """True when the receipt's fact override states its line items
        (``DynamoClient.receipt_line_items_owner_locked``)."""
        return self.dynamo.receipt_line_items_owner_locked(
            image_id, receipt_id
        )

    def _persist_worker_structure(
        self,
        image_id: str,
        receipt_id: int,
        receipt_data: Dict[str, Any],
        created_at: datetime,
    ) -> Optional[Dict[str, Any]]:
        """Persist sections + line items the Mac worker decoded on device.

        Strictly additive. A payload carrying neither ``sections`` nor
        ``line_items`` -- every worker build before that contract, and every
        legacy/PHOTO path -- returns ``None`` and leaves ingest byte-identical
        to its previous behavior.

        Two downstream stages already know how to defer to these rows:

        * ``assign_and_persist_sections`` (run by the embedding processor
          right after this method) skips section types that already exist, so
          worker sections suppress a duplicate cloud proposal instead of
          racing it;
        * the stream stage (``infra/receipt_line_item_updater``) recognizes
          the worker ``extractor_version`` and compares rather than blindly
          overwriting.

        Provenance is never taken on faith: whatever the payload claims, rows
        are stamped with a worker source, so an ingest payload can never
        impersonate the cloud producer. Malformed entries are skipped
        individually -- structure is a bonus on top of OCR persistence and
        must never cost the receipt its words.
        """
        sections_payload = receipt_data.get("sections") or []
        items_payload = receipt_data.get("line_items") or []
        if not sections_payload and not items_payload:
            return None

        # Receipt-level verdict the worker computed on device (additive;
        # absent on payloads from earlier worker builds). The graded
        # baseline agreement is stamped on every row so worker rows carry
        # the same #1324 diagnostics as cloud-recomputed ones.
        reconciliation = receipt_data.get("reconciliation") or {}
        if not isinstance(reconciliation, dict):
            logger.warning(
                "Ignoring malformed worker reconciliation for %s:%s: %r",
                image_id,
                receipt_id,
                reconciliation,
            )
            reconciliation = {}
        # The entity documents the grade as an int in 1..3 and raises on
        # anything else -- including ``True``, since bool subclasses int.
        # An out-of-band value would fail every row's construction and cost
        # the receipt its whole line-item set, so drop it to None instead.
        figures_agreeing = reconciliation.get("baseline_figures_agreeing")
        if (
            isinstance(figures_agreeing, bool)
            or not isinstance(figures_agreeing, int)
            or not 1 <= figures_agreeing <= 3
        ):
            figures_agreeing = None

        sections: list[ReceiptSection] = []
        for entry in sections_payload:
            try:
                model_source = entry.get("model_source")
                if not is_worker_model_source(model_source):
                    model_source = SWIFT_WORKER_MODEL_SOURCE
                sections.append(
                    ReceiptSection(
                        image_id=image_id,
                        receipt_id=receipt_id,
                        section_type=str(entry["section_type"]),
                        line_ids=[int(x) for x in entry["line_ids"]],
                        row_ids=(
                            [int(x) for x in entry["row_ids"]]
                            if entry.get("row_ids")
                            else None
                        ),
                        confidence=(
                            float(entry["confidence"])
                            if entry.get("confidence") is not None
                            else None
                        ),
                        validation_status=ValidationStatus.PENDING.value,
                        model_source=model_source,
                        created_at=created_at,
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "Skipping malformed worker section for %s:%s: %s",
                    image_id,
                    receipt_id,
                    exc,
                )

        line_items: list[ReceiptLineItem] = []
        for entry in items_payload:
            try:
                extractor_version = entry.get("extractor_version")
                if not is_worker_extractor_version(extractor_version):
                    # Pre-contract worker builds shipped line items with no
                    # extractor_version; stamp them so the consistency
                    # checker can still tell them from a cloud recompute.
                    extractor_version = SWIFT_WORKER_EXTRACTOR_VERSION
                name = str(entry.get("name") or "")
                quality = (
                    "low"
                    if entry.get("name_quality") == "low" or not name
                    else "ok"
                )
                line_items.append(
                    ReceiptLineItem(
                        image_id=image_id,
                        receipt_id=receipt_id,
                        item_index=int(entry["item_index"]),
                        name=name,
                        price=float(entry["price"]),
                        line_ids=[int(x) for x in entry["line_ids"]],
                        extractor_version=extractor_version,
                        extracted_at=created_at,
                        quantity=entry.get("quantity"),
                        unit_price=entry.get("unit_price"),
                        is_discount=bool(entry.get("is_discount")),
                        raw_text=str(entry.get("raw_text") or ""),
                        name_quality=quality,
                        # The worker reconciles against its own SCANNED
                        # printed figures (no summary exists at ingest);
                        # the stream stage re-reconciles against the real
                        # summary once one is written.
                        reconciliation_status=(
                            entry.get("reconciliation_status") or None
                        ),
                        baseline_figures_agreeing=figures_agreeing,
                        source_model_source=SWIFT_WORKER_MODEL_SOURCE,
                        source_section_status=ValidationStatus.PENDING.value,
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "Skipping malformed worker line item for %s:%s: %s",
                    image_id,
                    receipt_id,
                    exc,
                )

        if sections:
            # Batch put (not add_receipt_section) so an SQS redelivery
            # rewrites rather than raising EntityAlreadyExistsError.
            self.dynamo.add_receipt_sections(sections)
        if line_items and self._owner_stated_line_items(image_id, receipt_id):
            # The owner stated this receipt's items (ReceiptFactOverride
            # .line_items); the worker's decode must not replace them.
            logger.info(
                "Keeping owner-stated line items for %s:%s; dropping %d "
                "worker rows",
                image_id,
                receipt_id,
                len(line_items),
            )
            line_items = []
        if line_items:
            self.dynamo.delete_receipt_line_items_for_receipt(
                image_id, receipt_id
            )
            self.dynamo.add_receipt_line_items(line_items)
            if self._owner_stated_line_items(image_id, receipt_id):
                # Stated while the rows above were being written: they
                # may have replaced the stated ones, and a line-item
                # write fires nothing. Moving the summary timestamp makes
                # the line-item stage write the stated rows back.
                self.dynamo.touch_receipt_summary_timestamp(
                    image_id,
                    receipt_id,
                    datetime.now(timezone.utc).isoformat(),
                )
                logger.info(
                    "Owner stated line items for %s:%s during the worker "
                    "write; requested a rewrite",
                    image_id,
                    receipt_id,
                )

        summary = {
            "sections": len(sections),
            "line_items": len(line_items),
            "section_types": sorted(
                str(section.section_type) for section in sections
            ),
            "extractor_version": (
                line_items[0].extractor_version if line_items else None
            ),
            "printed_subtotal": receipt_data.get("printed_subtotal"),
            "should_reocr_items_zone": receipt_data.get(
                "should_reocr_items_zone"
            ),
            "reconciliation_status": reconciliation.get("status"),
            "baseline_source": reconciliation.get("baseline_source"),
        }
        logger.info(
            "Persisted worker-decoded structure for %s:%s: %s",
            image_id,
            receipt_id,
            summary,
        )
        return summary

    def _parse_receipt_barcodes_from_swift(
        self,
        image_id: str,
        receipt_id: int,
        barcodes_data: list[Dict[str, Any]],
    ) -> list[ReceiptBarcode]:
        """Parse Swift barcode output into ReceiptBarcode entities.

        Each barcode carries the decoded payload (stored as the entity ``text``;
        "" when the symbol was located but not decoded), the Vision symbology, and
        a normalized bounding box in the warped-receipt coordinate space (matching
        the receipt's lines/words). The angle is derived from the top edge and the
        confidence clamped into (0, 1]. Malformed entries are skipped.
        """
        barcodes: list[ReceiptBarcode] = []
        for idx, data in enumerate(barcodes_data):
            symbology = data.get("symbology")
            bbox = data.get("bounding_box", {})
            geometry_ok = all(
                k in bbox for k in ("x", "y", "width", "height")
            ) and all(
                all(k in data.get(corner, {}) for k in ("x", "y"))
                for corner in (
                    "top_left",
                    "top_right",
                    "bottom_left",
                    "bottom_right",
                )
            )
            if not symbology or not geometry_ok:
                logger.warning(
                    "Skipping barcode %s with missing symbology/geometry "
                    "for receipt %s",
                    idx,
                    receipt_id,
                )
                continue

            top_left, top_right = data["top_left"], data["top_right"]
            angle_radians = atan2(
                top_right["y"] - top_left["y"],
                top_right["x"] - top_left["x"],
            )
            raw_confidence = data.get("confidence")
            try:
                confidence = (
                    1.0
                    if raw_confidence is None
                    else min(1.0, max(0.01, float(raw_confidence)))
                )
            except (TypeError, ValueError):
                logger.warning(
                    "Skipping barcode %s with malformed confidence %r "
                    "for receipt %s",
                    idx,
                    raw_confidence,
                    receipt_id,
                )
                continue
            # Vision prepends a mode/ECI control byte to some payloads (e.g. QR
            # byte-mode: "\x1ahttps://..."); strip leading/trailing C0 controls.
            payload = (data.get("payload") or "").strip(_BARCODE_CTRL_CHARS)
            try:
                barcodes.append(
                    ReceiptBarcode(
                        image_id=image_id,
                        receipt_id=receipt_id,
                        barcode_id=idx,
                        symbology=str(symbology),
                        text=payload,
                        bounding_box=bbox,
                        top_left=top_left,
                        top_right=top_right,
                        bottom_left=data["bottom_left"],
                        bottom_right=data["bottom_right"],
                        angle_degrees=degrees(angle_radians),
                        angle_radians=angle_radians,
                        confidence=confidence,
                    )
                )
            except (ValueError, AssertionError) as exc:
                logger.warning(
                    "Skipping invalid barcode %s for receipt %s: %s",
                    idx,
                    receipt_id,
                    exc,
                )
        return barcodes

    def _parse_receipt_ocr_from_swift(
        self,
        image_id: str,
        receipt_id: int,
        lines_data: list[Dict[str, Any]],
    ) -> tuple[list[ReceiptLine], list[ReceiptWord], list[ReceiptLetter]]:
        """
        Parse Swift OCR output into ReceiptLine/ReceiptWord/ReceiptLetter
        entities.

        The Swift JSON structure matches the standard OCR format with nested
        lines -> words -> letters.

        Entries with invalid data are skipped with a warning:
        - Lines with empty text are skipped
        - Words with empty text or confidence <= 0 are skipped
        - Letters with text != 1 char or confidence <= 0 are skipped
        """
        receipt_lines = []
        receipt_words = []
        receipt_letters = []

        def _has_valid_geometry(data: dict[str, Any]) -> bool:
            """Check if geometry fields have required keys."""
            bbox = data.get("bounding_box", {})
            if not all(k in bbox for k in ("x", "y", "width", "height")):
                return False
            for corner in (
                "top_left",
                "top_right",
                "bottom_left",
                "bottom_right",
            ):
                point = data.get(corner, {})
                if not all(k in point for k in ("x", "y")):
                    return False
            return True

        for line_idx, line_data in enumerate(lines_data, start=1):
            line_text = line_data.get("text", "")
            if not line_text:
                logger.warning(
                    "Skipping line %s with empty text for receipt %s",
                    line_idx,
                    receipt_id,
                )
                continue

            if not _has_valid_geometry(line_data):
                logger.warning(
                    "Skipping line %s with missing geometry for receipt %s",
                    line_idx,
                    receipt_id,
                )
                continue

            receipt_line = ReceiptLine(
                image_id=image_id,
                receipt_id=receipt_id,
                line_id=line_idx,
                text=line_text,
                bounding_box=line_data["bounding_box"],
                top_left=line_data["top_left"],
                top_right=line_data["top_right"],
                bottom_left=line_data["bottom_left"],
                bottom_right=line_data["bottom_right"],
                angle_degrees=line_data.get("angle_degrees", 0.0),
                angle_radians=line_data.get("angle_radians", 0.0),
                confidence=line_data.get("confidence", 1.0),
            )
            receipt_lines.append(receipt_line)

            for word_idx, word_data in enumerate(
                line_data.get("words", []), start=1
            ):
                word_text = word_data.get("text", "")
                word_confidence = word_data.get("confidence", 0.0)

                if not word_text or word_confidence <= 0.0:
                    logger.warning(
                        "Skipping word %s in line %s (empty text or "
                        "confidence <= 0) for receipt %s",
                        word_idx,
                        line_idx,
                        receipt_id,
                    )
                    continue

                if not _has_valid_geometry(word_data):
                    logger.warning(
                        "Skipping word %s in line %s with missing geometry "
                        "for receipt %s",
                        word_idx,
                        line_idx,
                        receipt_id,
                    )
                    continue

                receipt_word = ReceiptWord(
                    image_id=image_id,
                    receipt_id=receipt_id,
                    line_id=line_idx,
                    word_id=word_idx,
                    text=word_text,
                    bounding_box=word_data["bounding_box"],
                    top_left=word_data["top_left"],
                    top_right=word_data["top_right"],
                    bottom_left=word_data["bottom_left"],
                    bottom_right=word_data["bottom_right"],
                    angle_degrees=word_data.get("angle_degrees", 0.0),
                    angle_radians=word_data.get("angle_radians", 0.0),
                    confidence=word_confidence,
                    extracted_data=word_data.get("extracted_data"),
                )
                receipt_words.append(receipt_word)

                for letter_idx, letter_data in enumerate(
                    word_data.get("letters", []), start=1
                ):
                    letter_text = letter_data.get("text", "")
                    letter_confidence = letter_data.get("confidence", 0.0)

                    # ReceiptLetter requires exactly 1 character and
                    # confidence > 0.
                    if len(letter_text) != 1 or letter_confidence <= 0.0:
                        continue

                    # Skip letters with missing geometry
                    if not _has_valid_geometry(letter_data):
                        continue

                    receipt_letter = ReceiptLetter(
                        image_id=image_id,
                        receipt_id=receipt_id,
                        line_id=line_idx,
                        word_id=word_idx,
                        letter_id=letter_idx,
                        text=letter_text,
                        bounding_box=letter_data["bounding_box"],
                        top_left=letter_data["top_left"],
                        top_right=letter_data["top_right"],
                        bottom_left=letter_data["bottom_left"],
                        bottom_right=letter_data["bottom_right"],
                        angle_degrees=letter_data.get("angle_degrees", 0.0),
                        angle_radians=letter_data.get("angle_radians", 0.0),
                        confidence=letter_confidence,
                    )
                    receipt_letters.append(receipt_letter)

        return receipt_lines, receipt_words, receipt_letters

    def _parse_original_ocr_from_swift(
        self,
        image_id: str,
        lines_data: list[Dict[str, Any]],
    ) -> tuple[list[Line], list[Word], list[Letter]]:
        """
        Parse Swift first-pass OCR output into Line/Word/Letter entities.

        These are the original image OCR results used for classification and
        clustering, before perspective/affine transforms are applied.
        """
        lines = []
        words = []
        letters = []

        def _has_valid_geometry(data: dict[str, Any]) -> bool:
            """Check if geometry fields have required keys."""
            bbox = data.get("bounding_box", {})
            if not all(k in bbox for k in ("x", "y", "width", "height")):
                return False
            for corner in (
                "top_left",
                "top_right",
                "bottom_left",
                "bottom_right",
            ):
                point = data.get(corner, {})
                if not all(k in point for k in ("x", "y")):
                    return False
            return True

        for line_idx, line_data in enumerate(lines_data, start=1):
            line_text = line_data.get("text", "")
            if not line_text or not _has_valid_geometry(line_data):
                continue

            line = Line(
                image_id=image_id,
                line_id=line_idx,
                text=line_text,
                bounding_box=line_data["bounding_box"],
                top_left=line_data["top_left"],
                top_right=line_data["top_right"],
                bottom_left=line_data["bottom_left"],
                bottom_right=line_data["bottom_right"],
                angle_degrees=line_data.get("angle_degrees", 0.0),
                angle_radians=line_data.get("angle_radians", 0.0),
                confidence=line_data.get("confidence", 1.0),
            )
            lines.append(line)

            for word_idx, word_data in enumerate(
                line_data.get("words", []), start=1
            ):
                word_text = word_data.get("text", "")
                word_confidence = word_data.get("confidence", 0.0)
                if (
                    not word_text
                    or word_confidence <= 0
                    or not _has_valid_geometry(word_data)
                ):
                    continue

                word = Word(
                    image_id=image_id,
                    line_id=line_idx,
                    word_id=word_idx,
                    text=word_text,
                    bounding_box=word_data["bounding_box"],
                    top_left=word_data["top_left"],
                    top_right=word_data["top_right"],
                    bottom_left=word_data["bottom_left"],
                    bottom_right=word_data["bottom_right"],
                    angle_degrees=word_data.get("angle_degrees", 0.0),
                    angle_radians=word_data.get("angle_radians", 0.0),
                    confidence=word_confidence,
                )
                words.append(word)

                for letter_idx, letter_data in enumerate(
                    word_data.get("letters", []), start=1
                ):
                    letter_text = letter_data.get("text", "")
                    letter_confidence = letter_data.get("confidence", 0.0)
                    if len(letter_text) != 1 or letter_confidence <= 0:
                        continue
                    if not _has_valid_geometry(letter_data):
                        continue

                    letter = Letter(
                        image_id=image_id,
                        line_id=line_idx,
                        word_id=word_idx,
                        letter_id=letter_idx,
                        text=letter_text,
                        bounding_box=letter_data["bounding_box"],
                        top_left=letter_data["top_left"],
                        top_right=letter_data["top_right"],
                        bottom_left=letter_data["bottom_left"],
                        bottom_right=letter_data["bottom_right"],
                        angle_degrees=letter_data.get("angle_degrees", 0.0),
                        angle_radians=letter_data.get("angle_radians", 0.0),
                        confidence=letter_confidence,
                    )
                    letters.append(letter)

        return lines, words, letters

    def _process_first_pass_job(
        self,
        image: Any,
        ocr_data: OCRData,
        ocr_job: Any,
        ocr_routing_decision: Any,
        top_level_barcodes: Optional[list[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Process a first-pass OCR job.

        ``top_level_barcodes`` carries Swift's full-image barcode detections,
        which only the NATIVE path (single full-image receipt) consumes.
        """
        # Classify image type
        image_type = classify_image_layout(
            lines=ocr_data.lines,
            image_height=image.height,
            image_width=image.width,
        )

        logger.info(
            "Image %s classified as %s (dimensions: %sx%s)",
            ocr_job.image_id,
            image_type,
            image.width,
            image.height,
        )

        try:
            if image_type == ImageType.NATIVE:
                logger.info("Processing native receipt %s", ocr_job.image_id)

                # Convert image OCR to receipt OCR
                receipt_lines, receipt_words, _ = image_ocr_to_receipt_ocr(
                    lines=ocr_data.lines,
                    words=ocr_data.words,
                    letters=ocr_data.letters,
                    receipt_id=1,
                )

                process_native(
                    raw_bucket=self.raw_bucket,
                    site_bucket=self.site_bucket,
                    dynamo_table_name=self.table_name,
                    ocr_job_queue_url=self.ocr_job_queue_url,
                    image=image,
                    lines=ocr_data.lines,
                    words=ocr_data.words,
                    letters=ocr_data.letters,
                    ocr_routing_decision=ocr_routing_decision,
                    ocr_job=ocr_job,
                )

                # NATIVE is a single full-image receipt (receipt_id=1), so
                # Swift's full-image barcode detections map directly onto it.
                native_barcodes = self._parse_receipt_barcodes_from_swift(
                    ocr_job.image_id, 1, top_level_barcodes or []
                )
                if native_barcodes:
                    self.dynamo.add_receipt_barcodes(native_barcodes)
                    logger.info(
                        "Stored %s native barcodes for image %s receipt 1",
                        len(native_barcodes),
                        ocr_job.image_id,
                    )
                return {
                    "success": True,
                    "image_id": ocr_job.image_id,
                    "image_type": "NATIVE",
                    "receipt_id": 1,  # NATIVE always produces receipt_id=1
                    "line_count": len(receipt_lines),
                    "word_count": len(receipt_words),
                }

            if image_type == ImageType.PHOTO:
                logger.info("Processing photo %s", ocr_job.image_id)
                process_photo(
                    raw_bucket=self.raw_bucket,
                    site_bucket=self.site_bucket,
                    dynamo_table_name=self.table_name,
                    ocr_job_queue_url=self.ocr_job_queue_url,
                    ocr_routing_decision=ocr_routing_decision,
                    ocr_job=ocr_job,
                    image=image,
                )
                return {
                    "success": True,
                    "image_id": ocr_job.image_id,
                    "image_type": "PHOTO",
                    "receipt_id": None,  # Multiple receipts
                }

            if image_type == ImageType.SCAN:
                logger.info("Processing scan %s", ocr_job.image_id)
                process_scan(
                    raw_bucket=self.raw_bucket,
                    site_bucket=self.site_bucket,
                    dynamo_table_name=self.table_name,
                    ocr_job_queue_url=self.ocr_job_queue_url,
                    ocr_routing_decision=ocr_routing_decision,
                    ocr_job=ocr_job,
                    image=image,
                )
                return {
                    "success": True,
                    "image_id": ocr_job.image_id,
                    "image_type": "SCAN",
                    "receipt_id": None,  # Multiple receipts
                }

            # Defensive fallback: kept in case the ImageType enum gains a
            # new member or an unexpected value reaches this point at
            # runtime. mypy proves this unreachable because the three known
            # ImageType members are each handled above, so the exhaustiveness
            # check below is intentionally retained for runtime safety.
            logger.error(  # type: ignore[unreachable]
                "Unknown image type: %s", image_type
            )
            self._update_routing_decision_with_error(ocr_routing_decision)
            return {
                "success": False,
                "error": f"Unknown image type: {image_type}",
            }

        except ValueError as exc:
            logger.error(
                "Geometry error in processing for image %s: %s",
                ocr_job.image_id,
                exc,
                exc_info=True,
            )
            self._update_routing_decision_with_error(ocr_routing_decision)
            return {
                "success": False,
                "error": f"Geometry error: {exc}",
            }

    def _update_routing_decision_with_error(
        self, ocr_routing_decision: Any
    ) -> None:
        """Updates the OCR routing decision with an error status."""
        ocr_routing_decision.status = OCRStatus.FAILED.value
        ocr_routing_decision.receipt_count = 0
        ocr_routing_decision.updated_at = datetime.now(timezone.utc)
        self.dynamo.update_ocr_routing_decision(ocr_routing_decision)
