# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Incremental Knowledge Sync Connectors (``core/rag/sync.py``).

Provides cursor-, ETag-, and SHA-256-deduplicated delta synchronization from
enterprise knowledge repositories (``google_drive``, ``sharepoint``,
``confluence``, ``notion``, ``slack``, ``s3``) into tenant-scoped RAG
extraction chunks without re-indexing unchanged documents.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from core.rag.extractors import ExtractedContent, UnsupportedMimeType, extract

SUPPORTED_KNOWLEDGE_SYNC_SOURCES: tuple[str, ...] = (
    "google_drive",
    "sharepoint",
    "confluence",
    "notion",
    "slack",
    "s3",
)


@dataclass(frozen=True)
class SyncItem:
    """One upstream document or message change event returned by a sync source."""

    external_id: str
    title: str
    mime_type: str
    content_bytes: bytes
    etag: str | None = None
    domain: str | None = None
    deleted: bool = False
    source_uri: str | None = None

    @property
    def content_sha256(self) -> str:
        return hashlib.sha256(self.content_bytes).hexdigest()


@dataclass
class SyncCheckpoint:
    """Per-tenant incremental sync state (cursor + known external_id -> sha256 map)."""

    source_kind: str
    cursor: str | None = None
    digests: dict[str, str] = field(default_factory=dict)


@dataclass
class SyncDeltaResult:
    source_kind: str
    next_cursor: str | None
    indexed_count: int = 0
    skipped_unchanged_count: int = 0
    deleted_count: int = 0
    unsupported_count: int = 0
    extracted_documents: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "next_cursor": self.next_cursor,
            "indexed_count": self.indexed_count,
            "skipped_unchanged_count": self.skipped_unchanged_count,
            "deleted_count": self.deleted_count,
            "unsupported_count": self.unsupported_count,
            "documents": list(self.extracted_documents),
        }


SourceFetcher = Callable[[str | None], Awaitable[tuple[list[SyncItem], str | None]]]
DocumentPersister = Callable[[uuid.UUID, SyncItem, ExtractedContent], Awaitable[None]]
DocumentDeleter = Callable[[uuid.UUID, str], Awaitable[None]]


async def sync_knowledge_source(
    *,
    tenant_id: uuid.UUID,
    checkpoint: SyncCheckpoint,
    fetcher: SourceFetcher,
    persister: DocumentPersister | None = None,
    deleter: DocumentDeleter | None = None,
) -> SyncDeltaResult:
    """Fetch incremental changes since ``checkpoint.cursor``, deduplicate by SHA-256, and extract changed items."""
    kind = (checkpoint.source_kind or "").strip().lower()
    if kind not in SUPPORTED_KNOWLEDGE_SYNC_SOURCES:
        raise ValueError(f"Unsupported knowledge sync source: {kind!r}")

    items, next_cursor = await fetcher(checkpoint.cursor)
    result = SyncDeltaResult(source_kind=kind, next_cursor=next_cursor)

    for item in items:
        if item.deleted:
            checkpoint.digests.pop(item.external_id, None)
            if deleter is not None:
                await deleter(tenant_id, item.external_id)
            result.deleted_count += 1
            continue

        digest_token = f"{item.etag or ''}:{item.content_sha256}"
        if checkpoint.digests.get(item.external_id) == digest_token:
            result.skipped_unchanged_count += 1
            continue

        try:
            extracted = extract(item.content_bytes, item.mime_type, filename=item.title)
        except UnsupportedMimeType:
            result.unsupported_count += 1
            continue

        if persister is not None:
            await persister(tenant_id, item, extracted)

        checkpoint.digests[item.external_id] = digest_token
        result.indexed_count += 1
        result.extracted_documents.append(
            {
                "external_id": item.external_id,
                "title": item.title,
                "domain": item.domain,
                "mime_type": extracted.mime_type,
                "extraction_method": extracted.extraction_method,
                "span_count": len(extracted.spans),
                "total_chars": extracted.total_chars,
                "sha256": item.content_sha256,
            }
        )

    checkpoint.cursor = next_cursor
    return result
