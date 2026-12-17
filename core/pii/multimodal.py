# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Visual OCR PII redaction gate for multimodal image inputs (``core/pii/multimodal.py``).

When ``before_llm`` PII redaction or pre-model pseudonymisation is active, raw
images must not cross an external vision-LLM boundary with unmasked Aadhaar,
PAN, GSTIN, card numbers, phone numbers, or email addresses.

This module runs word-bounding-box OCR (via ``pytesseract`` when the ``tesseract``
binary is installed), checks each word and sliding line window through the
active ``PIIRedactor`` / ``PseudonymSession``, paints solid opaque black boxes
over matching pixel coordinates on a derived PNG copy, and returns the redacted
image bytes alongside the redacted OCR transcript.

Fail-closed rule: if ``before_llm`` masking is required and the ``tesseract``
binary is unavailable to verify pixel-level absence of PII, ``pixel_verified``
is ``False`` so the multimodal builder automatically falls back to non-pixel
metadata/text instead of leaking unverified image bytes.
"""

from __future__ import annotations

import asyncio
import io
import shutil
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class VisualRedactionResult:
    """Outcome of inspecting and visually redacting an image."""

    image_bytes: bytes
    mime_type: str
    ocr_text_redacted: str
    boxes_redacted: int
    pixel_verified: bool


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def _redact_image_sync(
    image_bytes: bytes,
    *,
    redactor: Any,
    token_map: dict[str, str] | None,
) -> VisualRedactionResult:
    from PIL import Image, ImageDraw

    if not tesseract_available():
        return VisualRedactionResult(
            image_bytes=image_bytes,
            mime_type="image/png",
            ocr_text_redacted="",
            boxes_redacted=0,
            pixel_verified=False,
        )

    try:
        import pytesseract  # type: ignore[import-untyped]
    except ImportError:
        return VisualRedactionResult(
            image_bytes=image_bytes,
            mime_type="image/png",
            ocr_text_redacted="",
            boxes_redacted=0,
            pixel_verified=False,
        )

    with Image.open(io.BytesIO(image_bytes)) as src:
        canvas = src.convert("RGB")
        ocr_data = pytesseract.image_to_data(canvas, output_type=pytesseract.Output.DICT)

        words: list[str] = list(ocr_data.get("text") or [])
        lefts: list[int] = list(ocr_data.get("left") or [])
        tops: list[int] = list(ocr_data.get("top") or [])
        widths: list[int] = list(ocr_data.get("width") or [])
        heights: list[int] = list(ocr_data.get("height") or [])
        line_nums: list[int] = list(ocr_data.get("line_num") or [0] * len(words))
        block_nums: list[int] = list(ocr_data.get("block_num") or [0] * len(words))

        # Group word indices by (block_num, line_num) so multi-token PII (e.g. spaced
        # 12-digit Aadhaar or 16-digit card numbers) is caught across adjacent words.
        lines_by_key: dict[tuple[int, int], list[int]] = {}
        for idx, raw_word in enumerate(words):
            if raw_word and raw_word.strip():
                key = (
                    block_nums[idx] if idx < len(block_nums) else 0,
                    line_nums[idx] if idx < len(line_nums) else 0,
                )
                lines_by_key.setdefault(key, []).append(idx)

        indices_to_mask: set[int] = set()
        redacted_lines: list[str] = []

        for indices in lines_by_key.values():
            line_words = [words[i].strip() for i in indices]
            joined_line = " ".join(line_words)
            _raw_masked, found_tokens = redactor.redact(joined_line)
            if token_map is not None:
                from core.langgraph.tool_adapter import _redact_text_with_token_map

                masked_line = _redact_text_with_token_map(joined_line, redactor, token_map)
            else:
                masked_line = _raw_masked
            redacted_lines.append(masked_line)
            if not found_tokens:
                continue

            # Identify exact word boxes overlapping any detected PII original substring.
            originals = [orig for orig in found_tokens.values() if orig]
            for i in indices:
                w_clean = words[i].strip()
                w_alnum = "".join(ch for ch in w_clean if ch.isalnum())
                for orig in originals:
                    orig_alnum = "".join(ch for ch in orig if ch.isalnum())
                    if (
                        w_clean in orig
                        or orig in w_clean
                        or (len(w_alnum) >= 3 and orig_alnum and w_alnum in orig_alnum)
                    ):
                        indices_to_mask.add(i)
                        break

        draw = ImageDraw.Draw(canvas)
        pad = 4
        img_w, img_h = canvas.size
        for i in sorted(indices_to_mask):
            x0 = max(0, int(lefts[i]) - pad)
            y0 = max(0, int(tops[i]) - pad)
            x1 = min(img_w, int(lefts[i] + widths[i]) + pad)
            y1 = min(img_h, int(tops[i] + heights[i]) + pad)
            draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))

        out = io.BytesIO()
        canvas.save(out, format="PNG")
        return VisualRedactionResult(
            image_bytes=out.getvalue(),
            mime_type="image/png",
            ocr_text_redacted="\n".join(redacted_lines).strip(),
            boxes_redacted=len(indices_to_mask),
            pixel_verified=True,
        )


async def redact_image_for_llm(
    image_bytes: bytes,
    *,
    mime_type: str,
    pii_mode: str,
    redactor: Any,
    token_map: dict[str, str] | None = None,
    pseudonymiser: Any = None,
) -> VisualRedactionResult:
    """Inspect and redact visual PII before sending an image to an external vision model."""
    requires_pre_llm = pii_mode == "before_llm" or pseudonymiser is not None
    if not requires_pre_llm:
        return VisualRedactionResult(
            image_bytes=image_bytes,
            mime_type=mime_type,
            ocr_text_redacted="",
            boxes_redacted=0,
            pixel_verified=True,
        )

    result = await asyncio.to_thread(
        _redact_image_sync,
        image_bytes,
        redactor=redactor,
        token_map=token_map if pseudonymiser is None else None,
    )
    if pseudonymiser is not None and result.ocr_text_redacted:
        pseudo_text = await pseudonymiser.pseudonymise_value(result.ocr_text_redacted)
        result = VisualRedactionResult(
            image_bytes=result.image_bytes,
            mime_type=result.mime_type,
            ocr_text_redacted=str(pseudo_text),
            boxes_redacted=result.boxes_redacted,
            pixel_verified=result.pixel_verified,
        )
    if result.boxes_redacted > 0:
        logger.info("visual_pii_boxes_redacted", boxes=result.boxes_redacted)
    return result
