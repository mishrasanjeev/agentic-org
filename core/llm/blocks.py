# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Multimodal ContentBlock schema and capability-aware LangChain HumanMessage builder.

Converts ``MediaVault`` asset references or structured content blocks attached to
an agent or chat run into provider-compatible LangChain multimodal content lists:

* Vision-capable models receive native ``image_url`` blocks after visual OCR PII
  inspection (falling back to redacted text/metadata if pixel-level verification
  is unavailable under ``before_llm`` PII mode).
* Non-vision models automatically receive extracted OCR/document/spreadsheet/audio
  transcripts so every model in ``LLM_CATALOG`` handles every attachment gracefully.
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from typing import Annotated, Any, Literal

import structlog
from pydantic import BaseModel, Field, TypeAdapter

from core.ai_providers.catalog import LLM_CATALOG, LLMModel, find_llm
from core.media.transcode import extract_video_preview, normalize_audio_to_wav16k
from core.media.vault import MediaVault, StoredMediaAsset, get_media_vault
from core.pii.multimodal import redact_image_for_llm

logger = structlog.get_logger()

MAX_ATTACHMENTS_PER_TURN = 12
MAX_EXTRACTED_CHARS_PER_ASSET = 32_000


class TextBlock(BaseModel):
    type: Literal["text"] = "text"
    text: str


class ImageBlock(BaseModel):
    type: Literal["image"] = "image"
    asset_id: str
    mime_type: str = "image/png"
    detail: Literal["auto", "low", "high"] = "auto"
    ocr_text: str | None = None


class AudioBlock(BaseModel):
    type: Literal["audio"] = "audio"
    asset_id: str
    mime_type: str = "audio/wav"
    duration_ms: int | None = None
    transcript: str | None = None


class VideoBlock(BaseModel):
    type: Literal["video"] = "video"
    asset_id: str
    mime_type: str = "video/mp4"
    duration_ms: int | None = None
    transcript: str | None = None


class DocumentBlock(BaseModel):
    type: Literal["document"] = "document"
    asset_id: str
    mime_type: str = "application/pdf"
    filename: str = ""
    page_count: int | None = None


class ArtifactBlock(BaseModel):
    type: Literal["artifact"] = "artifact"
    asset_id: str | None = None
    artifact_type: Literal["chart", "table", "file", "code", "approval_card"] = "file"
    title: str = ""
    spec: dict[str, Any] = Field(default_factory=dict)


ContentBlock = Annotated[
    TextBlock | ImageBlock | AudioBlock | VideoBlock | DocumentBlock | ArtifactBlock,
    Field(discriminator="type"),
]

_CONTENT_BLOCK_ADAPTER: TypeAdapter[ContentBlock] = TypeAdapter(ContentBlock)


def parse_content_block(raw: dict[str, Any]) -> ContentBlock:
    """Validate a raw dictionary into a typed :data:`ContentBlock`."""
    return _CONTENT_BLOCK_ADAPTER.validate_python(raw)


def resolve_model_capabilities(model: str | None, provider: str | None = None) -> LLMModel | None:
    """Look up multimodal capability flags for ``(provider, model)`` in ``LLM_CATALOG``."""
    name = (model or "").strip()
    entry = find_llm(provider, name) if provider else None
    if entry is None and name:
        entry = next((item for item in LLM_CATALOG if item.model == name), None)
    return entry


async def _mask_text_for_llm(
    text: str,
    *,
    pii_mode: str,
    redactor: Any,
    token_map: dict[str, str],
    pseudonymiser: Any = None,
) -> str:
    if not text:
        return ""
    if pseudonymiser is not None:
        return str(await pseudonymiser.pseudonymise_value(text))
    if pii_mode == "before_llm" and redactor is not None:
        from core.langgraph.tool_adapter import _redact_text_with_token_map

        return _redact_text_with_token_map(text, redactor, token_map)
    return text


async def _transcribe_audio_bytes(
    tenant_id: uuid.UUID,
    data: bytes,
    mime_type: str,
) -> str:
    """Best-effort transcription of attached audio via normalized 16 kHz WAV."""
    from core.speech.audio import SpeechError, decode_wav
    from core.speech.transcribe import transcribe, whisper_available

    try:
        wav_bytes, _meta = await normalize_audio_to_wav16k(data, mime_type)
        recording = await asyncio.to_thread(decode_wav, wav_bytes)
    except (SpeechError, ValueError) as exc:
        logger.info("multimodal_audio_decode_unavailable", mime_type=mime_type, reason=str(exc)[:120])
        return ""

    engines_to_try = ["faster_whisper", "deepgram"] if whisper_available() else ["deepgram"]
    for eng in engines_to_try:
        try:
            words = await transcribe(tenant_id, recording, engine=eng)
            if words:
                return " ".join(w.text for w in words).strip()
        except SpeechError:
            continue
    return ""


async def _extract_document_text(data: bytes, mime_type: str, filename: str) -> tuple[str, int | None]:
    """Extract structured text and page count using ``core.rag.extractors``."""
    from core.rag.extractors import UnsupportedMimeType, extract

    try:
        extracted = await asyncio.to_thread(extract, data, mime_type, filename)
        full_text = extracted.full_text()
        pages_in_spans = [s.page for s in extracted.spans if isinstance(s.page, int) and s.page > 0]
        raw_extra_pages = extracted.extra.get("page_count") if isinstance(extracted.extra, dict) else None
        page_count = int(raw_extra_pages) if isinstance(raw_extra_pages, int) else (
            max(pages_in_spans) if pages_in_spans else None
        )
        return full_text[:MAX_EXTRACTED_CHARS_PER_ASSET], page_count
    except (UnsupportedMimeType, ValueError):
        # Fallback for UTF-8 code/text extensions not listed in RAG extractors
        try:
            return data.decode("utf-8")[:MAX_EXTRACTED_CHARS_PER_ASSET], None
        except UnicodeDecodeError:
            return "", None


def extract_attachment_asset_ids(task_input: dict[str, Any]) -> list[uuid.UUID]:
    """Extract deduplicated MediaVault asset UUIDs from ``task_input``."""
    candidates: list[Any] = []
    for container in (task_input, task_input.get("inputs") or {}):
        if not isinstance(container, dict):
            continue
        raw_att = container.get("attachments")
        if isinstance(raw_att, list):
            candidates.extend(raw_att)
        raw_blocks = container.get("content_blocks")
        if isinstance(raw_blocks, list):
            candidates.extend(raw_blocks)

    asset_ids: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for item in candidates:
        raw_id: Any = None
        if isinstance(item, (str, uuid.UUID)):
            raw_id = item
        elif isinstance(item, dict):
            raw_id = item.get("asset_id") or item.get("id")
        if raw_id is None:
            continue
        try:
            uid = uuid.UUID(str(raw_id))
        except ValueError:
            continue
        if uid not in seen:
            seen.add(uid)
            asset_ids.append(uid)
        if len(asset_ids) >= MAX_ATTACHMENTS_PER_TURN:
            break
    return asset_ids


async def build_multimodal_human_content(
    *,
    base_text: str,
    asset_ids: list[uuid.UUID],
    tenant_id: str,
    company_id: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    pii_mode: str = "before_log",
    redactor: Any = None,
    token_map: dict[str, str] | None = None,
    pseudonymiser: Any = None,
    vault: MediaVault | None = None,
) -> str | list[dict[str, Any]]:
    """Build a LangChain ``HumanMessage.content`` payload from ``base_text`` + MediaVault assets.

    When ``asset_ids`` is empty, returns ``base_text`` as a plain ``str`` so non-multimodal
    runs preserve 100% identical behavior.
    """
    if not asset_ids:
        return base_text

    tid = uuid.UUID(str(tenant_id))
    cid = uuid.UUID(str(company_id)) if company_id else None
    media_vault = vault or get_media_vault()
    tmap = token_map if token_map is not None else {}
    caps = resolve_model_capabilities(model, provider)
    supports_vision = bool(caps and caps.supports_vision)
    supports_native_audio = bool(caps and caps.supports_native_audio)
    supports_native_pdf = bool(caps and caps.supports_native_pdf)

    blocks: list[dict[str, Any]] = [{"type": "text", "text": base_text}]

    for aid in asset_ids[:MAX_ATTACHMENTS_PER_TURN]:
        stored, raw_bytes, pre_extracted = await media_vault.read_bytes(
            tenant_id=tid,
            asset_id=aid,
            company_id=cid,
        )
        await _append_asset_blocks(
            blocks=blocks,
            stored=stored,
            raw_bytes=raw_bytes,
            pre_extracted=pre_extracted,
            tenant_id=tid,
            supports_vision=supports_vision,
            supports_native_audio=supports_native_audio,
            supports_native_pdf=supports_native_pdf,
            pii_mode=pii_mode,
            redactor=redactor,
            token_map=tmap,
            pseudonymiser=pseudonymiser,
        )

    return blocks


async def _append_asset_blocks(
    *,
    blocks: list[dict[str, Any]],
    stored: StoredMediaAsset,
    raw_bytes: bytes,
    pre_extracted: str | None,
    tenant_id: uuid.UUID,
    supports_vision: bool,
    supports_native_audio: bool,
    supports_native_pdf: bool,
    pii_mode: str,
    redactor: Any,
    token_map: dict[str, str],
    pseudonymiser: Any,
) -> None:
    requires_pre_llm = pii_mode == "before_llm" or pseudonymiser is not None

    # 1. Images -> Visual OCR PII Gate + native image_url (or redacted OCR fallback)
    if stored.modality == "image":
        vis = await redact_image_for_llm(
            raw_bytes,
            mime_type=stored.mime_type,
            pii_mode=pii_mode,
            redactor=redactor,
            token_map=token_map,
            pseudonymiser=pseudonymiser,
        )
        if supports_vision and vis.pixel_verified:
            b64 = base64.b64encode(vis.image_bytes).decode("ascii")
            blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{vis.mime_type};base64,{b64}"},
                    "width": stored.metadata.get("width"),
                    "height": stored.metadata.get("height"),
                }
            )
            if vis.ocr_text_redacted:
                blocks.append(
                    {
                        "type": "text",
                        "text": f"[Attached image '{stored.filename}' OCR text]:\n{vis.ocr_text_redacted}",
                    }
                )
            return

        fallback_text = vis.ocr_text_redacted or (
            await _mask_text_for_llm(
                pre_extracted or "",
                pii_mode=pii_mode,
                redactor=redactor,
                token_map=token_map,
                pseudonymiser=pseudonymiser,
            )
        )
        note = (
            f"[Attached image '{stored.filename}' ({stored.mime_type}, "
            f"{stored.metadata.get('width', '?')}x{stored.metadata.get('height', '?')})]"
        )
        if fallback_text:
            note = f"{note}\nExtracted text:\n{fallback_text}"
        blocks.append({"type": "text", "text": note})
        return

    # 2. Audio -> Transcript (+ native media block when supported and no strict pre-LLM binary restriction)
    if stored.modality == "audio":
        transcript = pre_extracted or await _transcribe_audio_bytes(tenant_id, raw_bytes, stored.mime_type)
        masked_transcript = await _mask_text_for_llm(
            transcript,
            pii_mode=pii_mode,
            redactor=redactor,
            token_map=token_map,
            pseudonymiser=pseudonymiser,
        )
        if supports_native_audio and not requires_pre_llm:
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            blocks.append(
                {
                    "type": "media",
                    "mime_type": stored.mime_type,
                    "data": b64,
                    "duration_ms": stored.metadata.get("duration_ms"),
                }
            )
        summary = f"[Attached audio '{stored.filename}' ({stored.mime_type})]"
        if masked_transcript:
            summary = f"{summary}\nTranscript:\n{masked_transcript}"
        blocks.append({"type": "text", "text": summary})
        return

    # 3. Video -> Keyframes (passed through visual PII gate) + audio track transcript
    if stored.modality == "video":
        frames, audio_wav, vmeta = await extract_video_preview(raw_bytes)
        transcript = pre_extracted or ""
        if not transcript and audio_wav:
            transcript = await _transcribe_audio_bytes(tenant_id, audio_wav, "audio/wav")
        masked_transcript = await _mask_text_for_llm(
            transcript,
            pii_mode=pii_mode,
            redactor=redactor,
            token_map=token_map,
            pseudonymiser=pseudonymiser,
        )
        header = (
            f"[Attached video '{stored.filename}' ({stored.mime_type}, "
            f"{vmeta.get('keyframes_extracted', 0)} keyframes)]"
        )
        if masked_transcript:
            header = f"{header}\nAudio transcript:\n{masked_transcript}"
        blocks.append({"type": "text", "text": header})

        if supports_vision:
            for frame_bytes in frames:
                vis = await redact_image_for_llm(
                    frame_bytes,
                    mime_type="image/jpeg",
                    pii_mode=pii_mode,
                    redactor=redactor,
                    token_map=token_map,
                    pseudonymiser=pseudonymiser,
                )
                if vis.pixel_verified:
                    b64 = base64.b64encode(vis.image_bytes).decode("ascii")
                    blocks.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{vis.mime_type};base64,{b64}"},
                        }
                    )
        return

    # 4. Documents, Spreadsheets & Code (PDF, DOCX, XLSX, PPTX, CSV, JSON, Markdown, Python, SQL)
    doc_text = pre_extracted
    page_count: int | None = stored.metadata.get("page_count")
    if not doc_text:
        doc_text, extracted_pages = await _extract_document_text(raw_bytes, stored.mime_type, stored.filename)
        if page_count is None:
            page_count = extracted_pages

    masked_doc = await _mask_text_for_llm(
        doc_text or "",
        pii_mode=pii_mode,
        redactor=redactor,
        token_map=token_map,
        pseudonymiser=pseudonymiser,
    )

    if (
        stored.mime_type == "application/pdf"
        and supports_native_pdf
        and not requires_pre_llm
        and len(raw_bytes) <= 15_728_640
    ):
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        blocks.append(
            {
                "type": "media",
                "mime_type": "application/pdf",
                "data": b64,
                "page_count": page_count or 1,
            }
        )

    page_note = f", {page_count} pages" if page_count else ""
    blocks.append(
        {
            "type": "text",
            "text": (
                f"[Attached {stored.modality} '{stored.filename}' ({stored.mime_type}{page_note})]:\n"
                f"{masked_doc or '(no extractable text)'}"
            ),
        }
    )
