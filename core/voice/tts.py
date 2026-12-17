# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Pluggable sentence-chunked streaming Text-to-Speech (TTS) adapters.

Supported engines:
- ``sarvam`` (``tts_sarvam`` — Sarvam Bulbul v2 natural Indic & Indian-English synthesis)
- ``cartesia`` (``tts_cartesia`` — Cartesia Sonic low-latency synthesis)
- ``elevenlabs`` (``tts_elevenlabs`` — ElevenLabs Flash v2.5 multilingual streaming MP3)
- ``azure`` (``tts_azure`` — Azure Neural SSML voices across all 23+ supported locales)
- ``openai`` (``tts_openai`` — OpenAI ``gpt-4o-mini-tts`` streaming audio)
- ``piper_local`` (local ``piper`` synthesis offloaded via ``asyncio.to_thread`` when installed)

Markdown formatting, code blocks, table pipes, and raw URLs are stripped prior to synthesis so
agents speak clean conversational sentences, and long responses are split on natural sentence
boundaries (including Devanagari danda ``।``) so first-audio latency (TTFA) begins on sentence 1.
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import uuid
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass
from xml.sax.saxutils import escape as xml_escape

import httpx
import structlog

from core.ai_providers.resolver import ProviderNotConfigured, ResolvedCredential, get_provider_credential
from core.security.egress import build_pinned_async_transport, validate_public_url_async
from core.voice.locales import is_indic_locale, normalize_voice_locale, resolve_tts_voice_for_locale

logger = structlog.get_logger()

_AZURE_REGION_RE = re.compile(r"^[a-z0-9-]{2,32}$")
_VOICE_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_TTS_TIMEOUT_S = 35.0
_MAX_TTS_CHARS = 8_000

TTS_ENGINE_SLUGS: dict[str, str] = {
    "sarvam": "tts_sarvam",
    "tts_sarvam": "tts_sarvam",
    "cartesia": "tts_cartesia",
    "tts_cartesia": "tts_cartesia",
    "elevenlabs": "tts_elevenlabs",
    "tts_elevenlabs": "tts_elevenlabs",
    "azure": "tts_azure",
    "tts_azure": "tts_azure",
    "openai": "tts_openai",
    "tts_openai": "tts_openai",
    "piper_local": "piper_local",
    "piper": "piper_local",
}


class VoiceTTSError(RuntimeError):
    """Typed TTS error carrying HTTP status code and safe error code."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class TTSAudioChunk:
    audio_bytes: bytes
    mime_type: str
    sentence_index: int
    text_segment: str
    engine: str


def piper_local_available() -> bool:
    try:
        import piper  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return False
    return True


_RAW_URL_RE = re.compile(r"https?://[^\s<>)\]]+")
_MD_DECORATION_RE = re.compile(r"\*\*|__|\*|_|~~|`")


def _strip_fenced_code(text: str) -> str:
    out: list[str] = []
    pos = 0
    while True:
        start = text.find("```", pos)
        if start < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        end = text.find("```", start + 3)
        if end < 0:
            out.append(" Code block omitted. ")
            break
        out.append(" Code block omitted. ")
        pos = end + 3
    return "".join(out)


def _strip_markdown_links(text: str) -> str:
    """Linear O(n) removal of ``[label](http://...|https://...|mailto:...)`` without regex backtracking."""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        lb = text.find("[", pos)
        if lb < 0:
            out.append(text[pos:])
            break
        mid = text.find("](", lb + 1)
        if mid < 0:
            out.append(text[pos:])
            break
        # If another '[' appeared before '](', advance to the rightmost '[' before ']('
        inner_lb = text.rfind("[", lb + 1, mid)
        if inner_lb >= 0:
            out.append(text[pos:inner_lb])
            lb = inner_lb
        else:
            out.append(text[pos:lb])
        rp = text.find(")", mid + 2)
        if rp < 0:
            out.append(text[lb:])
            break
        target = text[mid + 2 : rp].strip().lower()
        if target.startswith(("http://", "https://", "mailto:")):
            out.append(text[lb + 1 : mid])
            pos = rp + 1
        else:
            out.append(text[lb : mid + 2])
            pos = mid + 2
    return "".join(out)


def _is_table_separator_line(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    return bool(cells) and all(bool(c) and "--" in c and set(c) <= {"-", ":"} for c in cells)


def _strip_line_prefix(line: str) -> str:
    lstripped = line.lstrip()
    if lstripped.startswith("#"):
        idx = 0
        while idx < len(lstripped) and idx < 6 and lstripped[idx] == "#":
            idx += 1
        return lstripped[idx:].lstrip()
    if len(lstripped) >= 2 and lstripped[0] in "-*+" and lstripped[1].isspace():
        return lstripped[2:].lstrip()
    return line


def strip_markdown_for_speech(text: str) -> str:
    """Convert Markdown/GFM agent replies into natural spoken prose in linear O(n) time."""
    bounded = (text or "")[: _MAX_TTS_CHARS * 4]
    cleaned = _strip_fenced_code(bounded)
    cleaned = _strip_markdown_links(cleaned)
    cleaned = _RAW_URL_RE.sub("", cleaned)
    lines = [_strip_line_prefix(line) for line in cleaned.splitlines() if not _is_table_separator_line(line)]
    cleaned = " ".join(lines).replace("|", ", ")
    cleaned = _MD_DECORATION_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:_MAX_TTS_CHARS]


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?।\n])\s+")


def split_sentences_for_tts(text: str, *, max_chunk_chars: int = 240) -> list[str]:
    """Split spoken text into low-latency sentence chunks bounded to ``max_chunk_chars``."""
    spoken = strip_markdown_for_speech(text)
    if not spoken:
        return []
    raw_parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(spoken) if part.strip()]
    chunks: list[str] = []
    current = ""
    for part in raw_parts:
        if len(part) > max_chunk_chars:
            if current:
                chunks.append(current)
                current = ""
            # Further split long clauses on commas/semicolons or hard window
            words = part.split(" ")
            buf = ""
            for w in words:
                candidate = f"{buf} {w}".strip() if buf else w
                if len(candidate) <= max_chunk_chars:
                    buf = candidate
                else:
                    if buf:
                        chunks.append(buf)
                    buf = w[:max_chunk_chars]
            if buf:
                chunks.append(buf)
            continue

        candidate = f"{current} {part}".strip() if current else part
        if len(candidate) <= max_chunk_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = part
    if current:
        chunks.append(current)
    return chunks


async def _synthesize_sarvam_segment(
    cred: ResolvedCredential,
    segment: str,
    *,
    language: str,
    voice: str,
    speaking_rate: float,
) -> tuple[bytes, str]:
    spec = normalize_voice_locale(language)
    target_lang = spec.sarvam_code if spec.sarvam_code and spec.sarvam_code != "unknown" else "en-IN"
    body = {
        "inputs": [segment[:500]],
        "target_language_code": target_lang,
        "speaker": voice,
        "pace": max(0.5, min(2.0, speaking_rate)),
        "speech_sample_rate": 16000,
        "enable_preprocessing": True,
        "model": "bulbul:v2",
    }
    try:
        async with httpx.AsyncClient(
            timeout=_TTS_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                "https://api.sarvam.ai/text-to-speech",
                headers={
                    "api-subscription-key": cred.secret,
                    "Content-Type": "application/json",
                },
                json=body,
            )
    except httpx.HTTPError as exc:
        raise VoiceTTSError(502, "tts_provider_unreachable", f"Sarvam TTS failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceTTSError(502, "tts_provider_error", f"Sarvam TTS returned HTTP {resp.status_code}")

    payload = resp.json() if resp.content else {}
    audios = payload.get("audios") or []
    if not audios or not isinstance(audios[0], str):
        raise VoiceTTSError(502, "tts_empty_audio", "Sarvam TTS returned no audio payload")
    return base64.b64decode(audios[0]), "audio/wav"


async def _synthesize_cartesia_segment(
    cred: ResolvedCredential,
    segment: str,
    *,
    language: str,
    voice: str,
) -> tuple[bytes, str]:
    spec = normalize_voice_locale(language)
    cartesia_lang = "hi" if spec.code in {"hi-IN", "hi-Latn"} else spec.code.split("-", 1)[0]
    if cartesia_lang == "auto_detect":
        cartesia_lang = "en"
    body = {
        "model_id": "sonic-2",
        "transcript": segment,
        "voice": {"mode": "id", "id": voice},
        "language": cartesia_lang,
        "output_format": {
            "container": "mp3",
            "sample_rate": 24000,
            "bit_rate": 64000,
        },
    }
    try:
        async with httpx.AsyncClient(
            timeout=_TTS_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                "https://api.cartesia.ai/tts/bytes",
                headers={
                    "X-API-Key": cred.secret,
                    "Cartesia-Version": "2024-11-13",
                    "Content-Type": "application/json",
                },
                json=body,
            )
    except httpx.HTTPError as exc:
        raise VoiceTTSError(502, "tts_provider_unreachable", f"Cartesia TTS failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceTTSError(502, "tts_provider_error", f"Cartesia TTS returned HTTP {resp.status_code}")
    return bytes(resp.content), "audio/mpeg"


async def _synthesize_elevenlabs_segment(
    cred: ResolvedCredential,
    segment: str,
    *,
    voice: str,
) -> tuple[bytes, str]:
    if not _VOICE_ID_SAFE_RE.match(voice):
        raise VoiceTTSError(422, "invalid_voice_id", "Voice identifier contains disallowed characters")
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream"
    try:
        async with httpx.AsyncClient(
            timeout=_TTS_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                url,
                params={"output_format": "mp3_22050_32"},
                headers={
                    "xi-api-key": cred.secret,
                    "Content-Type": "application/json",
                },
                json={
                    "text": segment,
                    "model_id": "eleven_flash_v2_5",
                },
            )
    except httpx.HTTPError as exc:
        raise VoiceTTSError(502, "tts_provider_unreachable", f"ElevenLabs TTS failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceTTSError(502, "tts_provider_error", f"ElevenLabs TTS returned HTTP {resp.status_code}")
    return bytes(resp.content), "audio/mpeg"


async def _synthesize_azure_segment(
    cred: ResolvedCredential,
    segment: str,
    *,
    language: str,
    voice: str,
    speaking_rate: float,
) -> tuple[bytes, str]:
    cfg = cred.provider_config if isinstance(cred.provider_config, dict) else {}
    region = str(cfg.get("region") or "centralindia").strip().lower()
    if not _AZURE_REGION_RE.match(region):
        raise VoiceTTSError(422, "invalid_azure_region", "Azure Speech provider_config.region is malformed")
    spec = normalize_voice_locale(language)
    xml_lang = "hi-IN" if spec.code == "hi-Latn" else ("en-IN" if spec.code == "auto_detect" else spec.code)
    if not _VOICE_ID_SAFE_RE.match(voice):
        raise VoiceTTSError(422, "invalid_voice_id", "Azure voice name is malformed")
    rate_pct = int(round((max(0.5, min(2.0, speaking_rate)) - 1.0) * 100))
    rate_attr = f"{rate_pct:+d}%"
    ssml = (
        f"<speak version='1.0' xml:lang='{xml_escape(xml_lang)}'>"
        f"<voice name='{xml_escape(voice)}'>"
        f"<prosody rate='{rate_attr}'>{xml_escape(segment)}</prosody>"
        f"</voice></speak>"
    )
    validated = await validate_public_url_async(
        f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1",
        allowed_schemes=("https",),
        require_dns=True,
    )
    try:
        async with httpx.AsyncClient(
            timeout=_TTS_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                validated.url,
                headers={
                    "Ocp-Apim-Subscription-Key": cred.secret,
                    "Content-Type": "application/ssml+xml",
                    "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
                    "User-Agent": "AgenticOrgVoice",
                },
                content=ssml.encode("utf-8"),
            )
    except httpx.HTTPError as exc:
        raise VoiceTTSError(502, "tts_provider_unreachable", f"Azure TTS failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceTTSError(502, "tts_provider_error", f"Azure TTS returned HTTP {resp.status_code}")
    return bytes(resp.content), "audio/mpeg"


async def _synthesize_openai_segment(
    cred: ResolvedCredential,
    segment: str,
    *,
    voice: str,
    speaking_rate: float,
) -> tuple[bytes, str]:
    allowed_voices = {"alloy", "ash", "ballad", "coral", "echo", "nova", "sage", "shimmer"}
    selected_voice = voice if voice in allowed_voices else "alloy"
    try:
        async with httpx.AsyncClient(
            timeout=_TTS_TIMEOUT_S,
            transport=build_pinned_async_transport(require_dns=True),
        ) as client:
            resp = await client.post(
                "https://api.openai.com/v1/audio/speech",
                headers={
                    "Authorization": f"Bearer {cred.secret}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "gpt-4o-mini-tts",
                    "input": segment,
                    "voice": selected_voice,
                    "response_format": "mp3",
                    "speed": max(0.5, min(2.0, speaking_rate)),
                },
            )
    except httpx.HTTPError as exc:
        raise VoiceTTSError(502, "tts_provider_unreachable", f"OpenAI TTS failed: {type(exc).__name__}") from exc

    if resp.status_code >= 400:
        raise VoiceTTSError(502, "tts_provider_error", f"OpenAI TTS returned HTTP {resp.status_code}")
    return bytes(resp.content), "audio/mpeg"


def _synthesize_piper_sync(segment: str, *, voice: str) -> tuple[bytes, str]:
    from piper.voice import PiperVoice  # type: ignore[import-not-found]

    piper_voice = PiperVoice.load(voice)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_out:
        piper_voice.synthesize(segment, wav_out)
    return buf.getvalue(), "audio/wav"


async def resolve_tts_engine_and_credential(
    tenant_id: uuid.UUID,
    *,
    requested_engine: str = "auto",
    language: str = "en-IN",
) -> tuple[str, ResolvedCredential | None]:
    """Select an active TTS engine and resolve its tenant/platform credential."""
    engine = (requested_engine or "auto").strip().lower()
    if engine and engine not in {"auto", "provider_managed"}:
        slug = TTS_ENGINE_SLUGS.get(engine)
        if slug is None:
            raise VoiceTTSError(422, "unknown_tts_engine", f"Unsupported TTS engine: {engine!r}")
        if slug == "piper_local":
            if not piper_local_available():
                raise VoiceTTSError(
                    503,
                    "piper_local_unavailable",
                    "piper-tts is not installed in this runtime; configure a cloud TTS credential",
                )
            return "piper_local", None
        try:
            cred = await get_provider_credential(tenant_id, slug, "tts")
        except ProviderNotConfigured as exc:
            # Allow OpenAI TTS to fall back to the tenant's general ("openai", "llm") key if tts_openai isn't separate
            if slug == "tts_openai":
                try:
                    cred = await get_provider_credential(tenant_id, "openai", "llm")
                    return "openai", cred
                except ProviderNotConfigured:
                    pass
            raise VoiceTTSError(
                503,
                "tts_credential_missing",
                f"No credential configured for {slug}. Add one in AI Provider Credentials.",
            ) from exc
        return slug.removeprefix("tts_"), cred

    candidates = (
        ("tts_sarvam", "tts_azure", "tts_elevenlabs", "tts_cartesia", "tts_openai")
        if is_indic_locale(language)
        else ("tts_cartesia", "tts_elevenlabs", "tts_openai", "tts_azure", "tts_sarvam")
    )
    for slug in candidates:
        try:
            cred = await get_provider_credential(tenant_id, slug, "tts")
            return slug.removeprefix("tts_"), cred
        except ProviderNotConfigured:
            continue

    # Check if general OpenAI LLM credential is available for OpenAI audio speech fallback
    try:
        cred = await get_provider_credential(tenant_id, "openai", "llm")
        return "openai", cred
    except ProviderNotConfigured:
        pass

    if piper_local_available():
        return "piper_local", None

    raise VoiceTTSError(
        503,
        "no_tts_engine_configured",
        "No TTS provider credential is configured for this tenant (Sarvam, Cartesia, ElevenLabs, Azure, or OpenAI).",
    )


async def stream_speech_chunks(
    tenant_id: uuid.UUID,
    text: str,
    *,
    language: str = "en-IN",
    engine: str = "auto",
    voice: str | None = None,
    speaking_rate: float = 1.0,
) -> AsyncIterator[TTSAudioChunk]:
    """Yield synthesized audio chunks sentence-by-sentence for low first-audio latency."""
    segments = split_sentences_for_tts(text)
    if not segments:
        raise VoiceTTSError(422, "empty_speech_text", "No speakable text remained after stripping formatting")

    canonical_engine, cred = await resolve_tts_engine_and_credential(
        tenant_id,
        requested_engine=engine,
        language=language,
    )
    resolved_voice = resolve_tts_voice_for_locale(canonical_engine, language, voice)

    for idx, segment in enumerate(segments):
        if canonical_engine == "piper_local":
            audio_bytes, mime_type = await asyncio.to_thread(
                _synthesize_piper_sync,
                segment,
                voice=resolved_voice,
            )
        else:
            assert cred is not None
            if canonical_engine == "sarvam":
                audio_bytes, mime_type = await _synthesize_sarvam_segment(
                    cred,
                    segment,
                    language=language,
                    voice=resolved_voice,
                    speaking_rate=speaking_rate,
                )
            elif canonical_engine == "cartesia":
                audio_bytes, mime_type = await _synthesize_cartesia_segment(
                    cred,
                    segment,
                    language=language,
                    voice=resolved_voice,
                )
            elif canonical_engine == "elevenlabs":
                audio_bytes, mime_type = await _synthesize_elevenlabs_segment(
                    cred,
                    segment,
                    voice=resolved_voice,
                )
            elif canonical_engine == "azure":
                audio_bytes, mime_type = await _synthesize_azure_segment(
                    cred,
                    segment,
                    language=language,
                    voice=resolved_voice,
                    speaking_rate=speaking_rate,
                )
            elif canonical_engine == "openai":
                audio_bytes, mime_type = await _synthesize_openai_segment(
                    cred,
                    segment,
                    voice=resolved_voice,
                    speaking_rate=speaking_rate,
                )
            else:
                raise VoiceTTSError(422, "unknown_tts_engine", f"Unsupported TTS engine: {canonical_engine!r}")

        yield TTSAudioChunk(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            sentence_index=idx,
            text_segment=segment,
            engine=canonical_engine,
        )


async def synthesize_speech(
    tenant_id: uuid.UUID,
    text: str,
    *,
    language: str = "en-IN",
    engine: str = "auto",
    voice: str | None = None,
    speaking_rate: float = 1.0,
) -> tuple[bytes, str, str]:
    """Synthesize full text and return ``(audio_bytes, mime_type, engine)``."""
    spoken = strip_markdown_for_speech(text)
    if not spoken:
        raise VoiceTTSError(422, "empty_speech_text", "No speakable text remained after stripping formatting")

    # For WAV-returning engines (Sarvam / Piper), synthesize as bounded single-WAV or concatenate PCM frames cleanly
    chunks: list[TTSAudioChunk] = []
    async for chunk in stream_speech_chunks(
        tenant_id,
        spoken,
        language=language,
        engine=engine,
        voice=voice,
        speaking_rate=speaking_rate,
    ):
        chunks.append(chunk)

    first = chunks[0]
    if len(chunks) == 1 or first.mime_type == "audio/mpeg":
        # MP3 frames are self-framing and concatenate cleanly
        return b"".join(c.audio_bytes for c in chunks), first.mime_type, first.engine

    # Merge multi-sentence WAV buffers into a single valid RIFF/WAV container
    merged_frames = bytearray()
    params = None
    for c in chunks:
        with wave.open(io.BytesIO(c.audio_bytes), "rb") as reader:
            if params is None:
                params = reader.getparams()
            merged_frames.extend(reader.readframes(reader.getnframes()))
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        assert params is not None
        writer.setparams(params)
        writer.writeframes(bytes(merged_frames))
    return out.getvalue(), "audio/wav", first.engine
