# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Magic-byte MIME verification and archive safety checks for MediaVault uploads.

Never trusts caller-supplied ``Content-Type`` or filename extensions alone.
Executable binaries, active HTML/SVG/script documents, and decompression bombs
are rejected fail-closed with :class:`UnsupportedMediaError`.
"""

from __future__ import annotations

import io
import json
import pathlib
import zipfile
from dataclasses import dataclass

MAX_ZIP_ENTRIES = 2_000
MAX_ZIP_UNCOMPRESSED_BYTES = 104_857_600  # 100 MiB
MAX_ZIP_EXPANSION_RATIO = 100

_EXECUTABLE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x7fELF", "ELF executable"),
    (b"MZ", "PE/DOS executable"),
    (b"\xfe\xed\xfa\xce", "Mach-O 32-bit binary"),
    (b"\xce\xfa\xed\xfe", "Mach-O 32-bit LE binary"),
    (b"\xfe\xed\xfa\xcf", "Mach-O 64-bit binary"),
    (b"\xcf\xfa\xed\xfe", "Mach-O 64-bit LE binary"),
    (b"\xca\xfe\xba\xbe", "Mach-O universal / Java class binary"),
    (b"#!", "shebang script executable"),
)

_ACTIVE_WEB_MARKERS: tuple[bytes, ...] = (
    b"<!doctype html",
    b"<html",
    b"<svg",
    b"<script",
    b"javascript:",
)

_AUDIO_FTYP_BRANDS = frozenset({b"M4A ", b"M4B ", b"M4P ", b"f4a ", b"mp4a"})
_VIDEO_FTYP_BRANDS = frozenset({b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"dash", b"M4V ", b"f4v "})
_QUICKTIME_BRANDS = frozenset({b"qt  "})

_TEXT_EXTENSIONS: dict[str, tuple[str, str]] = {
    ".csv": ("text/csv", "spreadsheet"),
    ".tsv": ("text/tab-separated-values", "spreadsheet"),
    ".json": ("application/json", "code"),
    ".md": ("text/markdown", "document"),
    ".markdown": ("text/markdown", "document"),
    ".txt": ("text/plain", "document"),
    ".py": ("text/x-python", "code"),
    ".sql": ("application/sql", "code"),
    ".yaml": ("application/yaml", "code"),
    ".yml": ("application/yaml", "code"),
}


class UnsupportedMediaError(ValueError):
    """Raised when uploaded bytes fail magic-byte verification or safety checks."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SniffedMedia:
    """Verified MIME type, canonical modality, and sanitized filename."""

    mime_type: str
    modality: str
    filename: str


def sanitize_filename(filename: str | None, *, fallback_ext: str = ".bin") -> str:
    """Strip directory traversal, control characters, and overlong names."""
    raw = (filename or "").strip().replace("\\", "/")
    base = pathlib.PurePosixPath(raw).name if raw else ""
    cleaned = "".join(ch for ch in base if 32 <= ord(ch) < 127 and ch not in {'"', "'", ";", "\r", "\n"})
    cleaned = cleaned.strip(". ")
    if not cleaned:
        cleaned = f"upload{fallback_ext}"
    if len(cleaned) > 200:
        stem = pathlib.PurePosixPath(cleaned).stem[:160]
        suffix = pathlib.PurePosixPath(cleaned).suffix[:30]
        cleaned = f"{stem}{suffix}"
    return cleaned


def _inspect_ooxml_zip(data: bytes, ext: str) -> tuple[str, str]:
    """Inspect a PKZIP container, enforce zip-bomb caps, and classify OOXML Office files."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise UnsupportedMediaError("Archive exceeds maximum entry count")
            total_uncompressed = 0
            names: set[str] = set()
            for info in infos:
                norm_name = info.filename.replace("\\", "/")
                if norm_name.startswith("/") or ".." in pathlib.PurePosixPath(norm_name).parts:
                    raise UnsupportedMediaError("Archive contains unsafe path traversal entry")
                total_uncompressed += max(int(info.file_size), 0)
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise UnsupportedMediaError("Archive exceeds maximum uncompressed byte budget")
                names.add(norm_name)
            compressed_len = max(len(data), 1)
            if total_uncompressed > compressed_len * MAX_ZIP_EXPANSION_RATIO and total_uncompressed > 1_048_576:
                raise UnsupportedMediaError("Archive decompression ratio exceeds safety limit")
    except zipfile.BadZipFile as exc:
        raise UnsupportedMediaError("Corrupted ZIP/OOXML container") from exc

    if "[Content_Types].xml" in names:
        if any(n.startswith("word/") for n in names):
            return (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "document",
            )
        if any(n.startswith("xl/") for n in names):
            return (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "spreadsheet",
            )
        if any(n.startswith("ppt/") for n in names):
            return (
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                "document",
            )

    if ext == ".docx":
        raise UnsupportedMediaError("Disguised ZIP file missing OOXML [Content_Types].xml")
    raise UnsupportedMediaError("Raw ZIP archives are not accepted directly as media assets")


def sniff_media(
    data: bytes,
    *,
    declared_mime: str | None = None,
    filename: str | None = None,
) -> SniffedMedia:
    """Verify binary signature of ``data`` and return canonical MIME + modality."""
    if not data:
        raise UnsupportedMediaError("Empty media payload is not permitted")

    safe_name = sanitize_filename(filename)
    ext = pathlib.PurePosixPath(safe_name).suffix.lower()
    declared = (declared_mime or "").split(";", 1)[0].strip().lower()
    head = data[:64]

    # 1. Explicit executable / script signature rejection (before text fallback).
    for sig, label in _EXECUTABLE_SIGNATURES:
        if head.startswith(sig):
            raise UnsupportedMediaError(f"Executable payload rejected ({label})")

    # 2. Raster images (SVG is intentionally excluded due to embedded script/XXE risk).
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return SniffedMedia(mime_type="image/png", modality="image", filename=safe_name)
    if head.startswith(b"\xff\xd8\xff"):
        return SniffedMedia(mime_type="image/jpeg", modality="image", filename=safe_name)
    if head.startswith((b"GIF87a", b"GIF89a")):
        return SniffedMedia(mime_type="image/gif", modality="image", filename=safe_name)
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return SniffedMedia(mime_type="image/webp", modality="image", filename=safe_name)

    # 3. Documents & Office containers.
    if head.startswith(b"%PDF-"):
        return SniffedMedia(mime_type="application/pdf", modality="document", filename=safe_name)
    if head.startswith(b"PK\x03\x04"):
        mime, modality = _inspect_ooxml_zip(data, ext)
        return SniffedMedia(mime_type=mime, modality=modality, filename=safe_name)
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        if ext == ".xls" or declared == "application/vnd.ms-excel":
            return SniffedMedia(mime_type="application/vnd.ms-excel", modality="spreadsheet", filename=safe_name)
        return SniffedMedia(mime_type="application/msword", modality="document", filename=safe_name)

    # 4. Audio & Video containers.
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return SniffedMedia(mime_type="audio/wav", modality="audio", filename=safe_name)
    if head.startswith(b"OggS"):
        return SniffedMedia(mime_type="audio/ogg", modality="audio", filename=safe_name)
    if head.startswith(b"fLaC"):
        return SniffedMedia(mime_type="audio/flac", modality="audio", filename=safe_name)
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return SniffedMedia(mime_type="audio/mpeg", modality="audio", filename=safe_name)
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        # EBML container (WebM / Matroska). Browser MediaRecorder defaults to audio/webm;codecs=opus.
        if declared.startswith("video/") or ext in {".mkv", ".webm"} and not declared.startswith("audio/"):
            if declared.startswith("audio/") or ext in {".weba"}:
                return SniffedMedia(mime_type="audio/webm", modality="audio", filename=safe_name)
            if declared == "" and ext == ".webm":
                # Inspect early codec markers in first 4 KiB to separate voice notes from video clips.
                probe = data[:4096]
                has_video_codec = any(tag in probe for tag in (b"V_VP8", b"V_VP9", b"V_AV1", b"V_MPEG4"))
                if not has_video_codec:
                    return SniffedMedia(mime_type="audio/webm", modality="audio", filename=safe_name)
            return SniffedMedia(mime_type="video/webm", modality="video", filename=safe_name)
        return SniffedMedia(mime_type="audio/webm", modality="audio", filename=safe_name)
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _AUDIO_FTYP_BRANDS or ext in {".m4a", ".aac"} or declared.startswith("audio/"):
            return SniffedMedia(mime_type="audio/mp4", modality="audio", filename=safe_name)
        if brand in _QUICKTIME_BRANDS:
            return SniffedMedia(mime_type="video/quicktime", modality="video", filename=safe_name)
        if brand in _VIDEO_FTYP_BRANDS or ext == ".mp4" or declared.startswith("video/"):
            return SniffedMedia(mime_type="video/mp4", modality="video", filename=safe_name)

    # 5. UTF-8 structured text (CSV, JSON, Markdown, Plain text, Python, SQL).
    if b"\x00" in data[:4096]:
        raise UnsupportedMediaError("Unrecognized binary format rejected by magic-byte verification")

    try:
        sample_text = data[:65536].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UnsupportedMediaError("Non-UTF-8 unrecognized payload rejected") from exc

    lowered_head = sample_text.lstrip()[:512].lower().encode("utf-8", errors="ignore")
    for marker in _ACTIVE_WEB_MARKERS:
        if lowered_head.startswith(marker) or marker in lowered_head[:256]:
            raise UnsupportedMediaError("Active HTML/SVG/script content is prohibited in MediaVault")

    if ext == ".json" or declared == "application/json":
        try:
            json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise UnsupportedMediaError("Invalid JSON document") from exc
        return SniffedMedia(mime_type="application/json", modality="code", filename=safe_name)

    if ext in _TEXT_EXTENSIONS:
        mime, modality = _TEXT_EXTENSIONS[ext]
        return SniffedMedia(mime_type=mime, modality=modality, filename=safe_name)

    if declared == "text/csv":
        return SniffedMedia(mime_type="text/csv", modality="spreadsheet", filename=safe_name)
    if declared in {"text/markdown", "text/x-markdown"}:
        return SniffedMedia(mime_type="text/markdown", modality="document", filename=safe_name)
    if declared.startswith("text/") or ext == "":
        return SniffedMedia(mime_type="text/plain", modality="document", filename=safe_name)

    raise UnsupportedMediaError(f"Unsupported media format (declared={declared or 'none'}, ext={ext or 'none'})")
