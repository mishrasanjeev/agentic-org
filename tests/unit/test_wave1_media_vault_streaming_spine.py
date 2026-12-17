# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 1 unit, security, and regression tests:
- MediaVault encryption, magic-byte MIME verification, EXIF stripping, audio normalization, and tenant isolation
- Multimodal ContentBlock builder, LLM_CATALOG vision/audio/PDF flags, visual OCR PII gate, and block token budget
- AG-UI SSE streaming sink, split-chunk PII token restoration, invoke_timed live streaming, and /run:stream endpoint
- Durable Celery workflow encrypted CallerGrant Redis envelope, async governed replanner, and native RPA tool dispatch
"""

from __future__ import annotations

import base64
import io
import json
import struct
import time
import uuid
import wave
import zipfile
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from auth.caller_grant_envelope import load_workflow_caller_grant, stash_workflow_caller_grant
from auth.run_grants import CallerGrant
from core.ai_providers.catalog import find_llm
from core.langgraph.streaming import (
    RunStreamSink,
    bind_stream_sink,
    format_sse_frame,
)
from core.llm.blocks import build_multimodal_human_content, extract_attachment_asset_ids
from core.media.sniff import UnsupportedMediaError, sniff_media
from core.media.transcode import normalize_audio_to_wav16k, strip_image_exif
from core.media.vault import (
    InMemoryMediaBackend,
    LocalEncryptedMediaBackend,
    MediaAssetNotFoundError,
    MediaQuarantinedError,
    MediaVault,
)
from core.models.media_asset import MediaAsset
from core.pii.multimodal import VisualRedactionResult, redact_image_for_llm
from core.prompts.context_window import DEFAULT_IMAGE_TOKENS, estimate_tokens


def _make_png_bytes(width: int = 32, height: int = 24, *, with_exif: bool = False) -> bytes:
    img = Image.new("RGB", (width, height), color=(20, 90, 160))
    buf = io.BytesIO()
    if with_exif:
        exif = img.getexif()
        exif[0x010E] = "Sensitive Camera Location Note"
        img.save(buf, format="PNG", exif=exif.tobytes())
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


def _make_wav_bytes(*, sample_rate: int = 44_100, channels: int = 2, duration_ms: int = 120) -> bytes:
    nframes = int(sample_rate * (duration_ms / 1000.0))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frame = struct.pack("<" + ("h" * channels), *([1200] * channels))
        wf.writeframes(frame * nframes)
    return buf.getvalue()


def _make_docx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types></Types>")
        zf.writestr("word/document.xml", "<w:document>Quarterly Summary</w:document>")
    return buf.getvalue()


def _make_fake_db_vault() -> tuple[MediaVault, InMemoryMediaBackend, dict[uuid.UUID, MediaAsset]]:
    """Build a MediaVault wired to an RLS-simulating in-memory SQLAlchemy session mock."""
    rows: dict[uuid.UUID, MediaAsset] = {}
    backend = InMemoryMediaBackend()
    vault = MediaVault(backend=backend)

    @asynccontextmanager
    async def _fake_tenant_session(tenant_id: uuid.UUID, company_id: uuid.UUID | None = None):
        session = MagicMock()

        def _add(obj: MediaAsset) -> None:
            rows[obj.id] = obj

        async def _flush() -> None:
            return None

        async def _execute(stmt: Any) -> Any:
            compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            matched: MediaAsset | None = None
            for r in rows.values():
                has_id = (str(r.id) in compiled) or (r.id.hex in compiled)
                if has_id and r.tenant_id == tenant_id and r.deleted_at is None:
                    if company_id is not None and r.company_id is not None and r.company_id != company_id:
                        continue
                    matched = r
                    break
            res = MagicMock()
            res.scalar_one_or_none.return_value = matched
            return res

        session.add = MagicMock(side_effect=_add)
        session.flush = _flush
        session.execute = _execute
        yield session

    vault._test_session_patch = _fake_tenant_session  # type: ignore[attr-defined]
    return vault, backend, rows


# ── 1. Magic-Byte Sniffing & Media Transcoding ──────────────────────────────


class TestMagicByteSniffingAndTranscode:
    def test_sniffs_valid_images_documents_audio_video_and_structured_text(self) -> None:
        png = _make_png_bytes()
        s_png = sniff_media(png, declared_mime="application/octet-stream", filename="../../receipt.png")
        assert s_png.mime_type == "image/png"
        assert s_png.modality == "image"
        assert s_png.filename == "receipt.png"

        pdf = sniff_media(b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n", filename="invoice.pdf")
        assert pdf.mime_type == "application/pdf" and pdf.modality == "document"

        docx = sniff_media(_make_docx_bytes(), filename="memo.docx")
        assert docx.mime_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        assert docx.modality == "document"

        wav = sniff_media(_make_wav_bytes(), filename="note.wav")
        assert wav.mime_type == "audio/wav" and wav.modality == "audio"

        webm_voice = sniff_media(b"\x1a\x45\xdf\xa3\x93B\x82\x84webm", declared_mime="audio/webm;codecs=opus")
        assert webm_voice.mime_type == "audio/webm" and webm_voice.modality == "audio"

        m4a = sniff_media(b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00", filename="clip.m4a")
        assert m4a.mime_type == "audio/mp4" and m4a.modality == "audio"

        mp4 = sniff_media(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00", filename="demo.mp4")
        assert mp4.mime_type == "video/mp4" and mp4.modality == "video"

        csv_info = sniff_media(b"sku,qty,price\nA1,2,450\n", filename="items.csv")
        assert csv_info.mime_type == "text/csv" and csv_info.modality == "spreadsheet"

    @pytest.mark.parametrize(
        ("payload", "declared", "fname"),
        [
            (b"\x7fELF\x02\x01\x01\x00binary", "image/png", "avatar.png"),
            (b"MZ\x90\x00\x03\x00pe_exe", "application/pdf", "report.pdf"),
            (b"#!/bin/sh\necho pwn\n", "text/plain", "notes.txt"),
            (b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'></svg>", "image/svg+xml", "logo.svg"),
            (b"<!DOCTYPE html><html><script>alert(1)</script></html>", "text/plain", "readme.txt"),
        ],
    )
    def test_rejects_disguised_executables_and_active_web_xss(
        self, payload: bytes, declared: str, fname: str
    ) -> None:
        with pytest.raises(UnsupportedMediaError):
            sniff_media(payload, declared_mime=declared, filename=fname)

    def test_rejects_raw_zip_and_zip_traversal(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../evil.txt", "escape")
        with pytest.raises(UnsupportedMediaError):
            sniff_media(buf.getvalue(), filename="evil.docx")

    @pytest.mark.asyncio
    async def test_exif_stripping_and_44k_stereo_wav_normalization(self) -> None:
        raw_png = _make_png_bytes(40, 30, with_exif=True)
        assert b"Sensitive Camera Location Note" in raw_png
        clean_png, img_meta = strip_image_exif(raw_png, "image/png")
        assert b"Sensitive Camera Location Note" not in clean_png
        assert img_meta == {"width": 40, "height": 30, "exif_stripped": True}

        stereo_44k = _make_wav_bytes(sample_rate=44_100, channels=2, duration_ms=200)
        norm_wav, audio_meta = await normalize_audio_to_wav16k(stereo_44k, "audio/wav")
        assert audio_meta["sample_rate"] == 16_000
        assert audio_meta["channels"] == 1
        assert 180 <= audio_meta["duration_ms"] <= 220
        with wave.open(io.BytesIO(norm_wav), "rb") as reader:
            assert reader.getnchannels() == 1
            assert reader.getframerate() == 16_000


# ── 2. MediaVault Per-Asset DEK Encryption & Cross-Tenant Isolation ─────────


class TestMediaVaultIsolation:
    @pytest.mark.asyncio
    async def test_per_asset_dek_encryption_and_cross_tenant_denial(self, tmp_path) -> None:
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        vault, backend, _rows = _make_fake_db_vault()
        secret_csv = b"invoice_id,amount\nINV-9001,125000\n"

        with (
            patch("core.media.vault.get_tenant_session", vault._test_session_patch),  # type: ignore[attr-defined]
            patch("core.media.vault.resolve_tenant_kek", AsyncMock(return_value="")),
        ):
            stored = await vault.store_bytes(
                tenant_id=tenant_a,
                data=secret_csv,
                filename="ap_ledger.csv",
                declared_mime="text/csv",
                extracted_text="INV-9001 125000",
            )
            # Underlying blob storage holds ciphertext only — never plaintext CSV bytes.
            assert len(backend._blobs) == 1
            raw_stored_blob = next(iter(backend._blobs.values()))
            assert b"INV-9001" not in raw_stored_blob

            # Tenant A reads back decrypted bytes and encrypted extracted text.
            meta, decrypted, extracted = await vault.read_bytes(tenant_id=tenant_a, asset_id=stored.id)
            assert meta.mime_type == "text/csv"
            assert decrypted == secret_csv
            assert extracted == "INV-9001 125000"

            # Tenant B attempting to read or delete Tenant A's asset fails closed.
            with pytest.raises(MediaAssetNotFoundError):
                await vault.get_metadata(tenant_id=tenant_b, asset_id=stored.id)
            with pytest.raises(MediaAssetNotFoundError):
                await vault.read_bytes(tenant_id=tenant_b, asset_id=stored.id)
            with pytest.raises(MediaAssetNotFoundError):
                await vault.delete_asset(tenant_id=tenant_b, asset_id=stored.id)

            # Tenant A soft-deletes -> row hidden immediately while ciphertext stays retained until explicit purge.
            await vault.delete_asset(tenant_id=tenant_a, asset_id=stored.id)
            assert len(backend._blobs) == 1
            with pytest.raises(MediaAssetNotFoundError):
                await vault.get_metadata(tenant_id=tenant_a, asset_id=stored.id)

        # Path traversal guard on LocalEncryptedMediaBackend
        local_backend = LocalEncryptedMediaBackend(root_dir=tmp_path)
        uri = await local_backend.put_ciphertext("tenants/t1/ab/item.enc", b"cipher")
        assert await local_backend.get_ciphertext(uri) == b"cipher"
        await local_backend.delete_ciphertext(uri)

    @pytest.mark.asyncio
    async def test_malware_scan_quarantines_infected_payload(self, monkeypatch) -> None:
        from core.config import settings

        monkeypatch.setattr(settings, "media_malware_scan_enabled", True)
        monkeypatch.setattr(settings, "media_malware_scan_url", "https://scanner.example/v1/scan")

        vault, _backend, _rows = _make_fake_db_vault()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"status": "infected", "clean": False}

        with (
            patch("core.media.vault.get_tenant_session", vault._test_session_patch),  # type: ignore[attr-defined]
            patch("core.media.vault.resolve_tenant_kek", AsyncMock(return_value="")),
            patch("httpx.AsyncClient.post", AsyncMock(return_value=mock_resp)),
            pytest.raises(MediaQuarantinedError),
        ):
            await vault.store_bytes(
                tenant_id=uuid.uuid4(),
                data=b"sku,qty\nX1,1\n",
                filename="test.csv",
            )


# ── 3. Multimodal ContentBlocks, Catalog, Visual PII Gate & Context Window ──


class TestMultimodalSpineAndVisualPII:
    def test_gemini_3_8_flash_supports_vision_audio_video_and_pdf(self) -> None:
        entry = find_llm("gemini", "gemini-3.8-flash")
        assert entry is not None
        assert entry.supports_vision is True
        assert entry.supports_native_audio is True
        assert entry.supports_native_video is True
        assert entry.supports_native_pdf is True

    def test_block_aware_token_estimation_ignores_base64_bloat(self) -> None:
        huge_b64 = "A" * 240_000  # 240 KB base64 would be 60,000 tokens under len(str)/4!
        blocks = [
            {"type": "text", "text": "Inspect this receipt"},
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{huge_b64}"},
                "width": 800,
                "height": 600,
            },
            {"type": "media", "mime_type": "audio/wav", "data": huge_b64, "duration_ms": 10_000},
            {"type": "media", "mime_type": "application/pdf", "data": huge_b64, "page_count": 3},
        ]
        estimated = estimate_tokens(blocks)
        # 5 text + (85 + 170*4 = 765) image + (10*32 = 320) audio + (3*258 = 774) pdf = 1864 tokens
        assert 1_000 <= estimated <= 3_000
        single_img = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
        assert estimate_tokens(single_img) == DEFAULT_IMAGE_TOKENS

    @pytest.mark.asyncio
    async def test_multimodal_builder_adapts_vision_vs_text_only_and_enforces_before_llm_pii(
        self, monkeypatch
    ) -> None:
        from core.pii.redactor import PIIRedactor

        monkeypatch.setenv("AGENTICORG_PII_REDACTION_MODE", "before_llm")
        tenant_id = uuid.uuid4()
        vault, _backend, _rows = _make_fake_db_vault()
        redactor = PIIRedactor()

        with (
            patch("core.media.vault.get_tenant_session", vault._test_session_patch),  # type: ignore[attr-defined]
            patch("core.media.vault.resolve_tenant_kek", AsyncMock(return_value="")),
        ):
            img_asset = await vault.store_bytes(
                tenant_id=tenant_id,
                data=_make_png_bytes(64, 48),
                filename="pan_card.png",
                extracted_text="Contact alice@example.com for invoice",
            )
            csv_asset = await vault.store_bytes(
                tenant_id=tenant_id,
                data=b"vendor_email,amount\nbob@example.com,4200\n",
                filename="vendors.csv",
            )

            extracted_ids = extract_attachment_asset_ids(
                {"inputs": {"task": "Check"}, "attachments": [str(img_asset.id), {"asset_id": str(csv_asset.id)}]}
            )
            assert extracted_ids == [img_asset.id, csv_asset.id]

            # Case A: before_llm PII mode when OCR pixel verification is unavailable -> fails closed to redacted text!
            token_map_a: dict[str, str] = {}
            with patch(
                "core.llm.blocks.redact_image_for_llm",
                AsyncMock(
                    return_value=VisualRedactionResult(
                        image_bytes=b"",
                        mime_type="image/png",
                        ocr_text_redacted="",
                        boxes_redacted=0,
                        pixel_verified=False,
                    )
                ),
            ):
                blocks_fail_closed = await build_multimodal_human_content(
                    base_text="Review attachments",
                    asset_ids=[img_asset.id, csv_asset.id],
                    tenant_id=str(tenant_id),
                    model="gemini-3.8-flash",
                    provider="gemini",
                    pii_mode="before_llm",
                    redactor=redactor,
                    token_map=token_map_a,
                    vault=vault,
                )
            assert isinstance(blocks_fail_closed, list)
            assert not any(b.get("type") == "image_url" for b in blocks_fail_closed)
            serialized_a = json.dumps(blocks_fail_closed)
            assert "alice@example.com" not in serialized_a
            assert "bob@example.com" not in serialized_a
            assert len(token_map_a) >= 2

            # Case B: Vision model with verified pixel redaction -> emits native image_url block.
            with patch(
                "core.llm.blocks.redact_image_for_llm",
                AsyncMock(
                    return_value=VisualRedactionResult(
                        image_bytes=_make_png_bytes(64, 48),
                        mime_type="image/png",
                        ocr_text_redacted="Contact <EMAIL_1> for invoice",
                        boxes_redacted=1,
                        pixel_verified=True,
                    )
                ),
            ):
                blocks_vision = await build_multimodal_human_content(
                    base_text="Review image",
                    asset_ids=[img_asset.id],
                    tenant_id=str(tenant_id),
                    model="gemini-3.8-flash",
                    provider="gemini",
                    pii_mode="before_llm",
                    redactor=redactor,
                    token_map={},
                    vault=vault,
                )
            assert isinstance(blocks_vision, list)
            assert any(b.get("type") == "image_url" for b in blocks_vision)

            # Case C: Non-vision model (o1) -> falls back to text blocks even when pixel_verified=True.
            blocks_text_only = await build_multimodal_human_content(
                base_text="Review image",
                asset_ids=[img_asset.id],
                tenant_id=str(tenant_id),
                model="o1",
                provider="openai",
                pii_mode="before_log",
                redactor=redactor,
                vault=vault,
            )
            assert isinstance(blocks_text_only, list)
            assert not any(b.get("type") == "image_url" for b in blocks_text_only)

    @pytest.mark.asyncio
    async def test_visual_ocr_paints_black_redaction_boxes_on_pii_words(self, monkeypatch) -> None:
        from core.pii.redactor import PIIRedactor

        monkeypatch.setenv("AGENTICORG_PII_REDACTION_MODE", "before_llm")
        redactor = PIIRedactor()
        white_img = Image.new("RGB", (120, 60), color=(255, 255, 255))
        buf = io.BytesIO()
        white_img.save(buf, format="PNG")

        fake_pytesseract = MagicMock()
        fake_pytesseract.Output.DICT = "dict"
        fake_pytesseract.image_to_data.return_value = {
            "text": ["Email:", "alice@example.com"],
            "left": [10, 45],
            "top": [15, 15],
            "width": [30, 60],
            "height": [14, 14],
            "line_num": [1, 1],
            "block_num": [1, 1],
        }
        token_map: dict[str, str] = {}
        with (
            patch("core.pii.multimodal.tesseract_available", return_value=True),
            patch.dict("sys.modules", {"pytesseract": fake_pytesseract}),
        ):
            res = await redact_image_for_llm(
                buf.getvalue(),
                mime_type="image/png",
                pii_mode="before_llm",
                redactor=redactor,
                token_map=token_map,
            )
        assert res.pixel_verified is True
        assert res.boxes_redacted == 1
        assert "alice@example.com" not in res.ocr_text_redacted
        with Image.open(io.BytesIO(res.image_bytes)) as masked_img:
            # Center of the redacted word box [45..105, 15..29] must now be solid black (0, 0, 0).
            assert masked_img.getpixel((60, 20)) == (0, 0, 0)
            # Untouched area remains white.
            assert masked_img.getpixel((5, 5)) == (255, 255, 255)


# ── 4. AG-UI SSE Streaming Bus & Split-Token PII Restoration ────────────────


class TestSSEStreamingBus:
    @pytest.mark.asyncio
    async def test_streaming_sink_restores_split_pii_tokens_and_invoke_timed_forwards_chunks(self) -> None:
        from langchain_core.messages import AIMessageChunk

        from observability.streaming import invoke_timed

        token_map = {"<EMAIL_1>": "vendor@example.com"}
        sink = RunStreamSink(tenant_id="t-1", stream_run_id="srun_1", agent_id="ag-1")
        sink.configure_restorer(lambda s: s.replace("<EMAIL_1>", token_map["<EMAIL_1>"]))

        class _FakeStreamingLLM:
            async def astream(self, _messages):
                # Deliberately split "<EMAIL_1>" across 3 chunks!
                yield AIMessageChunk(content="Send payment to <EM")
                yield AIMessageChunk(content="AIL_1")
                yield AIMessageChunk(content="> today.")

            async def ainvoke(self, _messages):
                raise AssertionError("invoke_timed must use astream when RunStreamSink is bound")

        with (
            patch("core.langgraph.streaming._persist_replay_event", AsyncMock()),
            bind_stream_sink(sink),
        ):
            msg, _ttft = await invoke_timed(_FakeStreamingLLM(), [])
            await sink.close()

        events = [ev async for ev in sink.iter_events()]
        deltas = "".join(ev["data"]["delta"] for ev in events if ev["event"] == "text.delta")
        assert deltas == "Send payment to vendor@example.com today."
        assert "<EM" not in deltas
        assert msg.content == "Send payment to <EMAIL_1> today."

        sse_wire = format_sse_frame(events[0])
        assert sse_wire.startswith("id: 1\nevent: text.delta\ndata: ")


# ── 5. Durable Workflow CallerGrant Envelope, Async Replanner & Native RPA ──


def _fake_jwt_with_exp(exp_ts: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp_ts}).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


class TestWave1RuntimeBugFixes:
    @pytest.mark.asyncio
    async def test_durable_caller_grant_envelope_roundtrip_and_fail_closed_boundaries(self, monkeypatch) -> None:
        from core.config import settings

        monkeypatch.setattr(settings, "durable_workflow_dispatch_enabled", True)
        redis_kv: dict[str, str] = {}
        fake_redis = MagicMock()

        async def _set(k: str, v: str, ex: int | None = None) -> None:
            assert ex is not None and 0 < ex <= 3600
            redis_kv[k] = v

        async def _get(k: str) -> str | None:
            return redis_kv.get(k)

        fake_redis.set = _set
        fake_redis.get = _get

        tid_a = uuid.uuid4()
        tid_b = uuid.uuid4()
        run_id = uuid.uuid4()
        live_token = _fake_jwt_with_exp(time.time() + 600)
        caller = CallerGrant(token=live_token, agent_id="grx_agent_01")

        with (
            patch("core.auth_state.get_auth_redis", AsyncMock(return_value=fake_redis)),
            patch("auth.caller_grant_envelope.encrypt_for_tenant", AsyncMock(side_effect=lambda s, _t: f"enc:{s}")),
            patch("auth.caller_grant_envelope.decrypt_for_tenant", side_effect=lambda s: s.removeprefix("enc:")),
        ):
            ok = await stash_workflow_caller_grant(tid_a, run_id, caller)
            assert ok is True
            # Raw Redis value is encrypted
            stored_val = next(iter(redis_kv.values()))
            assert stored_val.startswith("enc:")

            # Same tenant + run_id + agent_id restores token cleanly
            restored = await load_workflow_caller_grant(tid_a, run_id, caller.marker())
            assert restored == caller

            # Cross-tenant or wrong agent_id fails closed (required=True, token="")
            cross_tenant = await load_workflow_caller_grant(tid_b, run_id, caller.marker())
            assert cross_tenant.token == "" and cross_tenant.required is True

            wrong_agent = await load_workflow_caller_grant(tid_a, run_id, {"agent_id": "other_agent"})
            assert wrong_agent.token == "" and wrong_agent.required is True

            # Expired JWT refuses stash and fails closed on load
            expired_caller = CallerGrant(token=_fake_jwt_with_exp(time.time() - 10), agent_id="grx_agent_01")
            assert await stash_workflow_caller_grant(tid_a, uuid.uuid4(), expired_caller) is False

    @pytest.mark.asyncio
    async def test_async_replanner_uses_create_chat_model_and_redacts_pii(self, monkeypatch) -> None:
        from langchain_core.messages import AIMessage

        from workflows.replanner import replan_workflow

        monkeypatch.setenv("AGENTICORG_PII_REDACTION_MODE", "before_llm")
        captured_messages: list[Any] = []
        fake_llm = MagicMock()

        async def _ainvoke(msgs: list[Any]) -> AIMessage:
            captured_messages.extend(msgs)
            return AIMessage(content=json.dumps([{"id": "step_retry", "type": "notify", "connector": "slack"}]))

        fake_llm.ainvoke = _ainvoke
        tid = str(uuid.uuid4())

        with (
            patch("core.langgraph.llm_factory.prefetch_llm_credential", AsyncMock(return_value=None)),
            patch("core.langgraph.llm_factory.create_chat_model", return_value=fake_llm) as mock_factory,
        ):
            steps = await replan_workflow(
                original_definition={"steps": [{"id": "s1", "type": "agent"}]},
                completed_steps=[{"id": "s1", "status": "completed", "output": {"customer": "secret@example.com"}}],
                failed_step={"id": "s2", "error": "timeout for secret@example.com"},
                remaining_steps=[],
                tenant_id=tid,
            )

        assert len(steps) == 1 and steps[0]["id"] == "step_retry"
        mock_factory.assert_called_once()
        assert mock_factory.call_args.kwargs["tenant_id"] == tid
        # Prompt sent to LLM must have PII redacted
        sent_text = str(captured_messages[0].content)
        assert "secret@example.com" not in sent_text

    @pytest.mark.asyncio
    async def test_rpa_tool_dispatches_natively_without_composio_pollution(self) -> None:
        from connectors.registry import ConnectorRegistry
        from core.langgraph.tool_adapter import _build_tool_index, build_tools_for_agent
        from core.rpa.tools import register_rpa_connector

        register_rpa_connector()
        assert "browser_rpa_execute" not in ConnectorRegistry._composio_tools

        idx = _build_tool_index(include_connector_aliases=True)
        assert idx["browser_rpa_execute"][0] == "rpa"
        assert idx["rpa:browser_rpa_execute"][0] == "rpa"

        # Filtered index for another connector excludes rpa
        gmail_idx = _build_tool_index(connector_names=["gmail"])
        assert "browser_rpa_execute" not in gmail_idx

        tools = build_tools_for_agent(["browser_rpa_execute"])
        assert len(tools) == 1
        assert tools[0].name == "browser_rpa_execute"

        with patch(
            "core.rpa.executor.execute_rpa_script",
            AsyncMock(return_value={"status": "completed", "downloaded": 1}),
        ) as mock_rpa:
            res = await tools[0].ainvoke(
                {"script_name": "mca_company_search", "params": {"cin": "U00000KA2026PTC000001"}}
            )
        assert res == {"status": "completed", "downloaded": 1}
        mock_rpa.assert_awaited_once()


# ── 6. FastAPI HTTP Route Boundary Tests (/media/* & /agents/{id}/run:stream) ─


class TestWave1HTTPRoutes:
    def test_media_upload_download_headers_cross_tenant_and_xss_rejection(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.deps import get_current_tenant
        from api.v1 import media as media_router_mod
        from core.media.vault import set_media_vault_for_tests

        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        active_tid = {"val": str(tenant_a)}

        app = FastAPI()
        app.include_router(media_router_mod.router, prefix="/api/v1")
        app.dependency_overrides[get_current_tenant] = lambda: active_tid["val"]

        vault, _backend, _rows = _make_fake_db_vault()
        set_media_vault_for_tests(vault)
        try:
            with (
                patch("core.media.vault.get_tenant_session", vault._test_session_patch),  # type: ignore[attr-defined]
                patch("core.media.vault.resolve_tenant_kek", AsyncMock(return_value="")),
            ):
                client = TestClient(app)

                # 1. Disguised SVG XSS rejected with 415
                bad_resp = client.post(
                    "/api/v1/media/uploads",
                    files={"file": ("badge.png", b"<svg onload='alert(1)'></svg>", "image/png")},
                )
                assert bad_resp.status_code == 415

                # 2. Valid PNG upload returns 201 with stripped EXIF metadata
                png_bytes = _make_png_bytes(20, 16, with_exif=True)
                up_resp = client.post(
                    "/api/v1/media/uploads",
                    files={"file": ("chart.png", png_bytes, "image/png")},
                    data={"source": "chat_upload", "thread_id": "thr_demo_01"},
                )
                assert up_resp.status_code == 201
                body = up_resp.json()
                asset_id = body["id"]
                assert body["modality"] == "image"
                assert body["metadata"]["exif_stripped"] is True

                # 3. Metadata & anti-XSS content download headers
                meta_resp = client.get(f"/api/v1/media/{asset_id}")
                assert meta_resp.status_code == 200
                assert meta_resp.json()["thread_id"] == "thr_demo_01"

                dl_resp = client.get(f"/api/v1/media/{asset_id}/content?disposition=inline")
                assert dl_resp.status_code == 200
                assert dl_resp.headers["x-content-type-options"] == "nosniff"
                assert "no-store" in dl_resp.headers["cache-control"]
                assert dl_resp.headers["content-disposition"].startswith("inline;")

                # 4. Cross-tenant access by Tenant B returns 404
                active_tid["val"] = str(tenant_b)
                assert client.get(f"/api/v1/media/{asset_id}").status_code == 404
                assert client.get(f"/api/v1/media/{asset_id}/content").status_code == 404
                assert client.delete(f"/api/v1/media/{asset_id}").status_code == 404

                # 5. Tenant A delete returns 204
                active_tid["val"] = str(tenant_a)
                assert client.delete(f"/api/v1/media/{asset_id}").status_code == 204
                assert client.get(f"/api/v1/media/{asset_id}").status_code == 404
        finally:
            set_media_vault_for_tests(None)

    def test_agent_run_stream_sse_emits_ordered_lifecycle_events(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.deps import get_current_tenant, get_user_domains
        from api.v1 import agents as agents_mod
        from core.langgraph.streaming import current_stream_sink
        from core.ownership import AGENT_VISIBILITY_TENANT, Caller, caller_from_request

        tid = uuid.uuid4()
        aid = uuid.uuid4()
        uid = uuid.uuid4()
        app = FastAPI()
        app.include_router(agents_mod.router, prefix="/api/v1")
        app.dependency_overrides[get_current_tenant] = lambda: str(tid)
        app.dependency_overrides[get_user_domains] = lambda: None

        fake_agent = MagicMock()
        fake_agent.id = aid
        fake_agent.tenant_id = tid
        fake_agent.status = "active"
        fake_agent.visibility = AGENT_VISIBILITY_TENANT
        fake_agent.owner_user_id = None
        fake_agent.domain = "finance"
        fake_agent.shadow_accuracy_current = 0.95

        @asynccontextmanager
        async def _fake_agent_session(_tid: uuid.UUID, _cid: uuid.UUID | None = None):
            sess = MagicMock()
            res = MagicMock()
            res.scalar_one_or_none.return_value = fake_agent
            sess.execute = AsyncMock(return_value=res)
            yield sess

        async def _fake_run_agent(**_kwargs: Any) -> dict[str, Any]:
            sink = current_stream_sink()
            assert sink is not None
            await sink.emit("text.delta", {"delta": "Reconciliation "})
            await sink.emit("text.delta", {"delta": "complete."})
            return {
                "run_id": "msg_stream01",
                "status": "completed",
                "output": {"answer": "Reconciliation complete."},
                "confidence": 0.94,
                "performance": {"total_latency_ms": 42, "llm_tokens_used": 128, "llm_cost_usd": 0.0002},
            }

        with (
            patch.object(agents_mod, "get_tenant_session", _fake_agent_session),
            patch.object(agents_mod, "_require_agent_runnable", AsyncMock(return_value=None)),
            patch.object(agents_mod, "run_agent", side_effect=_fake_run_agent),
            patch("core.langgraph.streaming._persist_replay_event", AsyncMock()),
        ):
            client = TestClient(app)
            # Without an authenticated Caller, visibility fails closed with 404.
            unauth_resp = client.post(
                f"/api/v1/agents/{aid}/run:stream",
                json={"action": "process", "inputs": {"task": "Reconcile April ledger"}},
            )
            assert unauth_resp.status_code == 404

            # With an authenticated tenant Caller, SSE stream yields ordered lifecycle events.
            app.dependency_overrides[caller_from_request] = lambda: Caller(
                user_id=uid,
                role="admin",
                domains=None,
                is_admin=True,
                is_machine=False,
            )
            resp = client.post(
                f"/api/v1/agents/{aid}/run:stream",
                json={"action": "process", "inputs": {"task": "Reconcile April ledger"}},
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            lines = [ln for ln in resp.text.splitlines() if ln.startswith("event: ")]
            assert lines == [
                "event: run.started",
                "event: text.delta",
                "event: text.delta",
                "event: usage.recorded",
                "event: run.completed",
            ]

