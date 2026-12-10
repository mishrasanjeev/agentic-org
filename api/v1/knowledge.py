"""Tenant-scoped knowledge uploads, native retrieval and optional managed indexing.

PostgreSQL stores upload state and native indexed chunks. An optional managed
index is subject to residency checks; retrieval preserves caller domain limits.
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from api.deps import get_current_tenant, get_user_domains, require_scope
from api.route_metadata import route_meta
from core import spend
from core.config import settings
from core.rag import access as knowledge_access
from core.rag import entities as knowledge_entities
from core.rag import metrics as rag_metrics
from core.rag import query as query_transform
from core.rag import reindex as rag_reindex
from core.rag import rerank
from core.rag.citations import (
    PROVENANCE_COLUMNS,
    PROVENANCE_JOIN,
    Citation,
    citation_from_row,
    highlights,
    source_prefix,
)
from core.rag.filters import SearchFilters, sql_clauses
from core.runtime_capacity import AsyncCapacityGate, CapacityLimitError
from observability import tracing

logger = structlog.get_logger()

router = APIRouter()

_RAGFLOW_URL = os.getenv("RAGFLOW_API_URL", "")
_RAGFLOW_KEY = os.getenv("RAGFLOW_API_KEY", "")

try:
    import httpx as _httpx
except ImportError:  # pragma: no cover
    _httpx = None  # type: ignore[assignment]

_RAGFLOW_ERRORS = ((_httpx.HTTPError,) if _httpx else ()) + (
    ConnectionError,
    KeyError,
    TimeoutError,
    TypeError,
    ValueError,
)
_NATIVE_VECTOR_ERRORS = (
    ImportError,
    RuntimeError,
    SQLAlchemyError,
    ConnectionError,
    TimeoutError,
    TypeError,
    ValueError,
) + ((_httpx.HTTPError,) if _httpx else ())
_DB_READ_ERRORS = (SQLAlchemyError, RuntimeError, TypeError, ValueError)
_DB_WRITE_ERRORS = (SQLAlchemyError, RuntimeError, TypeError, ValueError)

_DOCUMENT_EXTRACTION_CAPACITY = AsyncCapacityGate(
    "document extraction",
    limit=settings.document_extraction_max_concurrency,
    queue_timeout_seconds=settings.document_extraction_queue_timeout_seconds,
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _ragflow_available() -> bool:
    return bool(_RAGFLOW_URL and _httpx)


async def _ragflow_allowed(tenant_id: str | None) -> bool:
    """Residency: the managed retrieval service is an external provider and needs an attestation.

    Every call that sends data to the service or reads tenant data back from
    it (upload, search, list, statistics) asks here first. Deletion does not:
    removing a document from the external index is the direction residency
    wants, so a tenant whose attestation lapsed can still clear it out.
    """
    from core.governance.residency import check_provider

    decision = await check_provider(tenant_id, "ragflow", kind="rag")
    if decision.blocked:
        logger.warning("ragflow_refused_residency", reason=decision.reason)
    return not decision.blocked


def _ragflow_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _RAGFLOW_KEY:
        headers["Authorization"] = f"Bearer {_RAGFLOW_KEY}"
    return headers


def _dataset_for(tenant_id: str) -> str:
    """Return the RAGFlow dataset ID owned by this tenant.

    SECURITY_AUDIT-2026-04-19 HIGH-07: every tenant previously shared
    ``datasets/default``, so list/search/delete could surface another
    tenant's documents. Each tenant now has its own dataset. The ID is
    derived deterministically so re-deploys keep talking to the same
    backing storage, and it contains only URL-safe characters.
    """
    safe = "".join(c for c in str(tenant_id) if c.isalnum() or c in "-_")
    return f"tenant_{safe}" if safe else "tenant_unknown"


async def _ragflow_ensure_dataset(dataset_id: str) -> None:
    """Create the per-tenant dataset in RAGFlow if it does not yet exist.

    Best-effort — RAGFlow returns 409 (or similar) when the dataset is
    already present. We intentionally ignore errors here: the caller's
    primary operation (upload / search) will surface a real failure.
    """
    async with _httpx.AsyncClient(base_url=_RAGFLOW_URL, timeout=15) as client:
        try:
            await client.post(
                "/api/v1/datasets",
                json={"name": dataset_id, "id": dataset_id},
                headers=_ragflow_headers(),
            )
        except _RAGFLOW_ERRORS:  # noqa: S110
            # Dataset may already exist, or RAGFlow may reject the id
            # format. In either case the downstream call will report.
            pass


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------
class SearchRequest(BaseModel):
    query: str
    top_k: int = Field(default=5, ge=1, le=100)
    # Narrow the documents a query may match (core/rag/filters.py); every field is an AND condition.
    filters: SearchFilters | None = None
    # Carry the retrieval trace (core/rag/query.py) in the response; nothing without the transform switch.
    trace: bool = False


class TraceStep(BaseModel):
    stage: str
    elapsed_ms: int = 0
    detail: dict[str, Any] = Field(default_factory=dict)


class RetrievalTrace(BaseModel):
    steps: list[TraceStep]


class SearchResult(BaseModel):
    chunk_text: str
    score: float
    document_name: str
    # Where the chunk came from (core/rag/citations.py); None for sources that keep no provenance.
    citation: Citation | None = None


class SearchResponse(BaseModel):
    results: list[SearchResult]
    # The steps that produced the results, when asked for and the transform is on.
    trace: RetrievalTrace | None = None


# Canonical status values surfaced to the UI. "ready" was a legacy
# RAGFlow-side label that leaked straight into the response; it is now
# normalised to "indexed" before it reaches the client.
DOC_STATUS_PROCESSING = "processing"
DOC_STATUS_INDEXED = "indexed"
DOC_STATUS_FAILED = "failed"
# enterprise-gate: process-local-ok reason=static-legacy-status-normalization-map
_LEGACY_STATUS_MAP: dict[str, str] = {
    # map everything the upload path or RAGFlow might set onto the three
    # canonical values the frontend badge component knows about.
    "ready": DOC_STATUS_INDEXED,
    "done": DOC_STATUS_INDEXED,
    "ok": DOC_STATUS_INDEXED,
    "processed": DOC_STATUS_INDEXED,
}


def _normalize_status(raw: str | None) -> str:
    """Map any incoming status string onto the canonical set."""
    if not raw:
        return DOC_STATUS_PROCESSING
    return _LEGACY_STATUS_MAP.get(raw, raw)


class DocumentOut(BaseModel):
    document_id: str
    filename: str
    content_type: str | None = None
    size_bytes: int
    status: str
    ingestion_status: str = "not_attempted"
    ingestion_error: str | None = None
    created_at: str
    # TC_010: frontend expected `uploaded_at` but the API only returned
    # `created_at`, so the Uploaded column rendered "-" for every row.
    # We now expose both; `uploaded_at` is the user-facing name and
    # `created_at` is retained for back-compat with SDK consumers.
    uploaded_at: str
    deleted: bool = False
    extraction_method: str | None = None
    ocr_applied: bool = False
    ocr_confidence: float | None = None


class DocumentListResponse(BaseModel):
    items: list[DocumentOut]
    total: int


class StatsResponse(BaseModel):
    total_documents: int
    total_chunks: int
    index_size_mb: float


class DuplicateDocumentError(Exception):
    """Raised when an upload would create a filename duplicate in the
    current tenant scope (TC_011)."""

    def __init__(self, document_id: str, filename: str) -> None:
        self.document_id = document_id
        self.filename = filename
        super().__init__(f"document already exists: {filename}")


# ---------------------------------------------------------------------------
# RAGFlow proxy helpers
# ---------------------------------------------------------------------------
async def _ragflow_upload(
    tenant_id: str,
    filename: str,
    content: bytes,
    content_type: str | None,
) -> dict[str, Any]:
    """Upload a document to the tenant's private RAGFlow dataset."""
    dataset_id = _dataset_for(tenant_id)
    await _ragflow_ensure_dataset(dataset_id)
    async with _httpx.AsyncClient(base_url=_RAGFLOW_URL, timeout=60) as client:
        resp = await client.post(
            f"/api/v1/datasets/{dataset_id}/documents",
            files={"file": (filename, content, content_type or "application/octet-stream")},
            headers={"Authorization": f"Bearer {_RAGFLOW_KEY}"} if _RAGFLOW_KEY else {},
            params={"tenant_id": tenant_id},
        )
        resp.raise_for_status()
        return resp.json()


async def _ragflow_search(tenant_id: str, query: str, top_k: int) -> list[dict[str, Any]]:
    """Search documents inside the tenant's own dataset only."""
    dataset_id = _dataset_for(tenant_id)
    async with _httpx.AsyncClient(base_url=_RAGFLOW_URL, timeout=30) as client:
        resp = await client.post(
            "/api/v1/retrieval",
            json={"query": query, "top_k": top_k, "dataset_ids": [dataset_id]},
            headers=_ragflow_headers(),
        )
        resp.raise_for_status()
        data = resp.json()
        chunks = data.get("data", {}).get("chunks", [])
        return [
            {
                "chunk_text": c.get("content", "")[:300],
                "score": round(c.get("similarity", 0.0), 4),
                "document_name": c.get("document_name", ""),
            }
            for c in chunks
        ]


async def _ragflow_list(tenant_id: str) -> list[dict[str, Any]]:
    """List documents from the tenant's dataset only."""
    dataset_id = _dataset_for(tenant_id)
    async with _httpx.AsyncClient(base_url=_RAGFLOW_URL, timeout=30) as client:
        resp = await client.get(
            f"/api/v1/datasets/{dataset_id}/documents",
            headers=_ragflow_headers(),
        )
        resp.raise_for_status()
        data = resp.json()
        docs = data.get("data", {}).get("documents", data.get("data", []))
        if isinstance(docs, dict):
            docs = docs.get("docs", [])
        return docs if isinstance(docs, list) else []


async def _ragflow_delete(tenant_id: str, doc_id: str) -> bool:
    """Delete a document from the tenant's dataset."""
    dataset_id = _dataset_for(tenant_id)
    async with _httpx.AsyncClient(base_url=_RAGFLOW_URL, timeout=30) as client:
        resp = await client.delete(
            f"/api/v1/datasets/{dataset_id}/documents/{doc_id}",
            headers=_ragflow_headers(),
        )
        return resp.status_code < 400


async def _ragflow_dataset_stats(tenant_id: str) -> dict[str, int] | None:
    """Fetch real chunk + index-size metrics for the tenant's dataset.

    TC_007 / TC_008: ``knowledge_stats`` used to hardcode
    ``total_chunks=0`` and derive ``index_size_mb`` from a sum of raw
    file sizes — both misrepresented the RAG index state. Returns
    ``{"chunk_count": int, "index_size_bytes": int}`` on success or
    ``None`` on any failure. Never raises — the caller falls back to a
    DB-derived estimate when we can't reach the registry.
    """
    dataset_id = _dataset_for(tenant_id)
    try:
        async with _httpx.AsyncClient(base_url=_RAGFLOW_URL, timeout=15) as client:
            resp = await client.get(
                "/api/v1/datasets",
                params={"name": dataset_id},
                headers=_ragflow_headers(),
            )
            if resp.status_code >= 400:
                return None
            payload = resp.json()
    except _RAGFLOW_ERRORS as exc:
        logger.debug("ragflow_dataset_stats_failed", error=str(exc))
        return None

    # RAGFlow wraps dataset records in `data` and exposes `chunk_count`
    # (or `chunk_num` in older builds) plus `token_num` / `index_size`.
    # We accept either naming convention so the stats card renders
    # correctly regardless of RAGFlow version.
    datasets = payload.get("data", payload)
    if isinstance(datasets, dict):
        datasets = datasets.get("datasets", [datasets])
    if not isinstance(datasets, list) or not datasets:
        return None
    ds = next(
        (d for d in datasets if d.get("name") == dataset_id or d.get("id") == dataset_id),
        datasets[0],
    )
    chunk_count = int(
        ds.get("chunk_count") or ds.get("chunk_num") or ds.get("chunks_count") or 0,
    )
    # Prefer a field explicitly labelled as bytes. Otherwise fall back
    # to the token count and convert with a 4-bytes-per-token average,
    # which is a reasonable rough estimate of embedded-index storage.
    explicit_bytes = ds.get("index_size_bytes") or ds.get("index_size")
    if explicit_bytes:
        index_size_bytes = int(explicit_bytes)
    else:
        token_num = int(ds.get("token_num") or ds.get("tokens") or 0)
        index_size_bytes = token_num * 4 if token_num else 0
    return {
        "chunk_count": chunk_count,
        "index_size_bytes": index_size_bytes,
    }


async def _db_chunk_count(tenant_id: str) -> int:
    """Count indexed chunks in the Postgres fallback so the Total Chunks
    card still reflects something real when RAGFlow is unavailable.

    TC_004 (Aishwarya 2026-04-22, reopen of TC_007): the original
    implementation only counted ``knowledge_documents`` rows with a
    non-null embedding. But the upload path writes to ``documents``,
    so freshly-uploaded files never showed in the count even after
    RAGFlow marked them "ready". The card sat at zero forever.

    Now we sum two real sources:
      1. ``knowledge_documents`` rows with embeddings (legacy KB seed).
      2. ``documents`` rows with status='indexed' — each contributes
         an estimated chunk count based on file size (roughly
         1 chunk per 2 KB of text, capped at 1500 chunks per doc).

    The estimate is coarse on purpose: chunk size is up to the
    RAGFlow chunker, and the goal is a number that's honestly
    *non-zero* when documents exist and zero when they don't —
    not a pretend-exact count. RAGFlow's real stats path is still
    preferred when available.
    """
    from uuid import UUID as _UUID

    from sqlalchemy import text as _sqtext

    from core.database import get_tenant_session

    tid = _UUID(tenant_id)
    total = 0
    try:
        async with get_tenant_session(tid) as session:
            # Legacy KB content with computed embeddings — column
            # follows the RAG_USE_BGE_M3 flag so the count stays
            # consistent with what /search actually queries.
            from core.embeddings import rag_embedding_column

            ecol = rag_embedding_column()
            legacy_row = (
                await session.execute(
                    _sqtext(
                        "SELECT COUNT(*) FROM knowledge_documents "  # nosec B608 — `ecol` is a module-level constant name, not user input
                        f"WHERE tenant_id = :tid AND status = 'ready' AND {ecol} IS NOT NULL"
                    ),
                    {"tid": str(tid)},
                )
            ).fetchone()
            total += int(legacy_row[0] or 0) if legacy_row else 0

            # Upload-path documents — estimate chunks per file.
            doc_rows = await session.execute(
                _sqtext(
                    "SELECT COALESCE(size_bytes, 0) FROM documents "
                    "WHERE tenant_id = :tid "
                    "  AND status IN ('indexed', 'ready') "
                    "  AND (status IS NULL OR status != 'deleted')"
                ),
                {"tid": str(tid)},
            )
            for (size_bytes,) in doc_rows:
                est = min(max(int(size_bytes) // 2048, 1), 1500)
                total += est
    except _DB_READ_ERRORS as exc:
        logger.debug("db_chunk_count_failed", error=str(exc))
        return 0
    return total


# ---------------------------------------------------------------------------
# PostgreSQL fallback — document metadata persistence
# ---------------------------------------------------------------------------
async def _db_find_existing_by_filename(
    tenant_id: str,
    filename: str,
) -> dict[str, Any] | None:
    """Return the first non-deleted document with the given filename for
    this tenant, or None. Used to block duplicate uploads (TC_011)."""
    from uuid import UUID as _UUID

    from sqlalchemy import case, select

    from core.database import get_tenant_session
    from core.models.document import Document

    tid = _UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Document)
            .where(
                Document.tenant_id == tid,
                Document.filename == filename,
                Document.status != "deleted",
            )
            .order_by(
                case((Document.status == "indexed", 0), (Document.status == "ready", 1), else_=2),
                Document.created_at.desc(),
                Document.id,
            )
            .limit(1)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return {
            "document_id": str(row.id),
            "filename": row.filename,
            "size_bytes": row.size_bytes,
            "status": _normalize_status(row.status),
            "domain": (row.metadata_ or {}).get("domain"),
        }


async def _db_may_mutate_document(tenant_id: str, doc_id: str, domains: list[str]) -> bool:
    from sqlalchemy import select

    from core.database import get_tenant_session
    from core.models.document import Document

    tid, document_id = uuid.UUID(tenant_id), uuid.UUID(doc_id)
    async with get_tenant_session(tid) as session:
        row = (
            await session.execute(
                select(Document.metadata_["domain"].astext).where(Document.tenant_id == tid, Document.id == document_id)
            )
        ).first()
    return row is not None and knowledge_access.may_see(row[0], domains)


async def _db_store_doc(tenant_id: str, doc: dict[str, Any]) -> None:
    """Store document metadata in PostgreSQL (fallback when RAGFlow is down).

    Codex 2026-04-22: persist extracted ``content_text`` (when we
    have one — plain-text formats only) into the JSONB metadata so
    the search fallback can match against real content, not just
    filenames.
    """
    from uuid import UUID as _UUID

    from core.database import get_tenant_session
    from core.models.document import Document

    tid = _UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        db_doc = Document(
            id=_UUID(doc["document_id"]),
            tenant_id=tid,
            # `name` is the legacy NOT NULL column — mirror filename into it
            # so rows are queryable from either generation of schema.
            name=doc["filename"],
            filename=doc["filename"],
            content_type=doc.get("content_type"),
            size_bytes=doc["size_bytes"],
            status=doc["status"],
            metadata_=doc.get("metadata") or {},
        )
        session.add(db_doc)


async def _db_set_doc_status(
    tenant_id: str,
    doc_id: str,
    status: str,
    error: str | None = None,
) -> None:
    """Persist the final index status of a mirrored ``documents`` row."""
    from uuid import UUID as _UUID

    from sqlalchemy import update as _update

    from core.database import get_tenant_session
    from core.models.document import Document

    tid = _UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        row = await session.get(Document, _UUID(doc_id))
        if row is None:
            return
        meta = dict(row.metadata_ or {})
        if error:
            meta["ingestion_error"] = error
        else:
            meta.pop("ingestion_error", None)
        await session.execute(
            _update(Document)
            .where(Document.id == row.id, Document.tenant_id == tid)
            .values(status=status, metadata_=meta)
        )


async def _db_list_docs(tenant_id: str) -> list[dict[str, Any]]:
    """List documents from PostgreSQL."""
    from uuid import UUID as _UUID

    from sqlalchemy import select

    from core.database import get_tenant_session
    from core.models.document import Document

    tid = _UUID(tenant_id)
    async with get_tenant_session(tid) as session:
        result = await session.execute(
            select(Document)
            .where(
                Document.tenant_id == tid,
                Document.status != "deleted",
            )
            .order_by(Document.created_at.desc())
        )
        docs = result.scalars().all()
        return [
            {
                "document_id": str(d.id),
                "filename": d.filename,
                "content_type": d.content_type,
                "size_bytes": d.size_bytes,
                "status": d.status,
                "metadata": d.metadata_ or {},
                "created_at": d.created_at.isoformat() if d.created_at else "",
            }
            for d in docs
        ]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@router.get("/knowledge/supported-types")
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.upload.types.read",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="knowledge.upload.types",
)
async def supported_document_types() -> dict[str, Any]:
    """Return the exact upload/extraction capability advertised to clients."""
    from core.file_ingestion.limits import ALLOWED_EXTENSIONS, MAX_UPLOAD_BYTES
    from core.rag.extractors import MAX_IMAGE_PIXELS, MAX_OCR_PAGES, MAX_PDF_PAGES

    return {
        "extensions": sorted(ALLOWED_EXTENSIONS),
        "ocr_extensions": [".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"],
        "legacy_office_requires_conversion": [".doc", ".xls", ".ppt", ".odt", ".ods", ".odp"],
        "max_upload_bytes": MAX_UPLOAD_BYTES,
        "max_pdf_pages": MAX_PDF_PAGES,
        "max_ocr_pages": MAX_OCR_PAGES,
        "max_image_pixels_per_page": MAX_IMAGE_PIXELS,
        "audio_video_supported": False,
    }


def _canonical_doc_id(value: object) -> str:
    """The id in the form the database gives it back (``documents.id::text``); the raw text if it is no UUID."""
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return str(value)


@router.post(
    "/knowledge/upload",
    response_model=DocumentOut,
    status_code=201,
    dependencies=[require_scope("approvals:write")],
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.upload",
    rate_limit="file-upload",
    idempotency="filename-dedup-replace-or-allow-duplicate",
    audit_event="knowledge.documents.upload",
)
async def upload_document(
    file: UploadFile,
    tenant_id: str = Depends(get_current_tenant),
    domain: str | None = Query(
        default=None,
        max_length=50,
        pattern=r"^[a-z][a-z0-9_-]*$",
        description=(
            "The domain the document belongs to (finance, hr, ops and so on). Omitted, the document is shared "
            "with the tenant. A caller limited to some domains may upload into those only."
        ),
    ),
    allow_duplicate: bool = Query(
        default=False,
        description=(
            "TC_011: when False (default), an upload whose filename already "
            "exists in the tenant's non-deleted documents returns 409 "
            "Conflict with the existing document_id. Set true to add a "
            "second copy with the same filename — does NOT replace the "
            "existing document. Use ?replace=true for replacement."
        ),
    ),
    replace: bool = Query(
        default=False,
        description=(
            "TC_007 / Codex 2026-04-22 review: when True, soft-delete any "
            "existing document with the same filename (RAGFlow + DB) "
            "only after the replacement has indexed successfully. "
            "Mutually exclusive with allow_duplicate=true."
        ),
    ),
    user_domains: Annotated[list[str] | None, Depends(get_user_domains)] = None,
):
    """Upload a document to the knowledge base.

    Uses RAGFlow for chunking + vector indexing when available.
    Falls back to PostgreSQL metadata storage otherwise.

    Dedup policy:
      - default (neither flag)           → 409 Conflict on filename match
      - ``?allow_duplicate=true``        → add a second doc with same name
      - ``?replace=true``                → index new, then retire existing
    """
    domains = knowledge_access.normalise_domains(user_domains)
    if not knowledge_access.may_see(domain, domains):
        raise HTTPException(403, "You cannot upload knowledge into this domain.")

    # SEC-2026-05-P1-005 (PR-D): validate the upload BEFORE any byte is
    # read. ``validate_upload`` raises HTTPException(415) on disallowed
    # MIME / extension and HTTPException(413) on declared-size overrun.
    # A subsequent ``stream_to_tempfile`` call enforces the same byte
    # cap at the streaming layer in case the declared size was missing
    # or spoofed.
    from core.file_ingestion.limits import validate_upload  # noqa: PLC0415

    validate_upload(file)

    filename = file.filename or "untitled"

    if allow_duplicate and replace:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "conflicting_dedup_flags",
                "message": (
                    "allow_duplicate=true and replace=true are mutually "
                    "exclusive. Pick one: add a second copy, or replace."
                ),
            },
        )

    # Extract before any replacement mutation. A corrupt, unsupported, or
    # unreadable replacement must never delete the currently indexed copy.
    from core.file_ingestion.limits import cleanup_tempfile, stream_to_tempfile
    from core.rag.extractors import UnsupportedMimeType, extract

    # Drawn before extraction: the OCR usage of this extraction is keyed by it unless the upload is
    # stored, and then by the id the document is stored under (core/spend/metering.py).
    doc_id = str(uuid.uuid4())
    upload_path, _content_size = await stream_to_tempfile(file)
    try:
        content = upload_path.read_bytes()
        try:
            try:
                extracted_content = await _DOCUMENT_EXTRACTION_CAPACITY.run_blocking(
                    extract,
                    content,
                    mime_type=(file.content_type or ""),
                    filename=filename,
                )
            except CapacityLimitError as exc:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "document_extraction_capacity_exhausted",
                        "message": str(exc),
                        "retryable": True,
                    },
                    headers={"Retry-After": str(max(1, int(exc.timeout_seconds)))},
                ) from exc
        except UnsupportedMimeType as exc:
            raise HTTPException(
                status_code=415,
                detail={
                    "error": "document_extraction_unsupported",
                    "message": str(exc),
                },
            ) from exc
    finally:
        cleanup_tempfile(upload_path)

    # AI spend (core/spend/metering.py): the pages OCR read for this extraction, noted once whatever
    # happens next: under the stored document's id when the upload is accepted, else under doc_id,
    # which a refused upload never stores.
    stored_doc_id: str | None = None
    try:
        if not extracted_content.spans or extracted_content.total_chars < 2:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "document_has_no_extractable_text",
                    "message": "No usable text was found after native extraction and OCR.",
                },
            )

        # Filename-level dedup. Caller can opt out with
        # ?allow_duplicate=true (adds a second copy) or ?replace=true
        # (retires the old one after the new copy is indexed).
        #
        # Codex 2026-04-22 release-signoff review (TC_006 residual): the
        # old body treated any dedup-lookup failure as "no duplicate,
        # proceed" (fail-open). That allowed a transient DB error to
        # silently insert a second copy of an existing document. Fail-
        # closed here: if we can't read the state, we refuse the upload
        # and ask the caller to retry, the same way every safety-gate in
        # CLAUDE.md is required to behave.
        if not allow_duplicate and not replace:
            try:
                existing = await _db_find_existing_by_filename(tenant_id, filename)
            except _DB_READ_ERRORS as exc:
                logger.error("dedup_lookup_failed", filename=filename, error=str(exc))
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "dedup_lookup_unavailable",
                        "message": (
                            "Could not verify whether this filename already "
                            "exists in the knowledge base. Refusing to upload "
                            "rather than risk silently creating a duplicate. "
                            "Please retry in a few seconds."
                        ),
                    },
                ) from exc
            if existing is not None:
                if not knowledge_access.may_see(existing.get("domain"), domains):
                    raise HTTPException(404, "Document not found")
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "duplicate_filename",
                        "message": (
                            f"A document named {filename!r} is already in the "
                            "knowledge base. Upload again with ?replace=true "
                            "to replace it, or ?allow_duplicate=true to add "
                            "a second copy alongside the existing one."
                        ),
                        "existing_document_id": existing["document_id"],
                    },
                )

        replaces_doc_id: str | None = None
        # Keep the searchable original until the replacement is indexed.
        if replace:
            try:
                existing = await _db_find_existing_by_filename(tenant_id, filename)
            except _DB_READ_ERRORS as exc:
                logger.error("replace_lookup_failed", filename=filename, error=str(exc))
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "replace_lookup_unavailable",
                        "message": (
                            "Could not verify the document being replaced. Refusing "
                            "the upload rather than risk creating a duplicate."
                        ),
                    },
                ) from exc
            if existing is not None:
                if not knowledge_access.may_see(existing.get("domain"), domains):
                    raise HTTPException(404, "Document not found")
                replaces_doc_id = existing["document_id"]

        extracted_text = extracted_content.full_text()

        doc_metadata: dict[str, Any] = {}
        if extracted_text:
            from core.file_ingestion.limits import MAX_EXTRACTED_TEXT_BYTES

            encoded = extracted_text.encode("utf-8")[:MAX_EXTRACTED_TEXT_BYTES]
            doc_metadata["content_text"] = encoded.decode("utf-8", errors="ignore")
        doc_metadata.update(
            {
                "extraction_method": extracted_content.extraction_method,
                "extracted_characters": extracted_content.total_chars,
                "extraction_details": extracted_content.extra,
            }
        )
        # A domain reaches here as a validated string from the query; anything else is no domain.
        domain = domain if isinstance(domain, str) and domain else None
        if domain:
            doc_metadata["domain"] = domain

        from core.rag import upload_recovery

        recovery_job = (
            upload_recovery.prepare(extracted_content, replaces=replaces_doc_id)
            if upload_recovery.enabled() and not _ragflow_available()
            else None
        )
        if recovery_job:
            doc_metadata[upload_recovery.KEY] = recovery_job

        doc: dict[str, Any] = {
            "document_id": doc_id,
            "filename": filename,
            "content_type": file.content_type,
            "size_bytes": len(content),
            "status": DOC_STATUS_PROCESSING,
            "created_at": _now_iso(),
            "metadata": doc_metadata,
        }

        if _ragflow_available() and await _ragflow_allowed(tenant_id):
            try:
                rf_result = await _ragflow_upload(
                    tenant_id,
                    doc["filename"],
                    content,
                    doc["content_type"],
                )
                # RAGFlow returns its own document ID
                rf_doc_id = rf_result.get("data", {}).get("id", doc_id)
                doc["document_id"] = rf_doc_id
                doc["status"] = DOC_STATUS_INDEXED
                logger.info("knowledge_upload_ragflow", doc_id=rf_doc_id, filename=doc["filename"])
            except _RAGFLOW_ERRORS as exc:
                logger.warning("ragflow_upload_failed_fallback_db", error=str(exc))
        # QA sheet 2026-09-14 #48: without a RAGFlow index the row stays
        # ``processing`` until the native pgvector ingestion below succeeds;
        # a failed ingestion is persisted as ``failed`` instead of ``indexed``,
        # so search and the document list never advertise unindexed content.
        native_index_pending = doc["status"] != DOC_STATUS_INDEXED

        # Session 5 TC-013: always mirror metadata to Postgres so the document
        # list survives a RAGFlow outage or a RAGFlow-side search lag. Without
        # this, documents uploaded via the RAGFlow path disappeared from the UI
        # after a page refresh whenever /knowledge/documents fell back to the
        # DB listing (first mirror was only created on RAGFlow upload failure).
        try:
            await _db_store_doc(tenant_id, doc)
        except _DB_WRITE_ERRORS as exc:
            logger.error("db_store_doc_failed", doc_id=doc["document_id"], error=str(exc))
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "document_metadata_persist_failed",
                    "message": (
                        "The document upload could not be durably recorded. Retry before "
                        "treating this document as available in the knowledge base."
                    ),
                    "document_id": doc["document_id"],
                },
            ) from exc
        stored_doc_id = _canonical_doc_id(doc["document_id"])
    finally:
        if spend.enabled():
            spend.note("ocr", tenant_id, extracted=extracted_content, purpose="upload", ref=stored_doc_id or doc_id)

    # Run the canonical pgvector ingestion with the text already extracted
    # above, so every accepted format follows one provenance-aware path and
    # OCR is never repeated.
    ingestion_status = "not_attempted"
    ingestion_error: str | None = None
    try:
        from core.rag import UnsupportedMimeType, ingest_document

        if recovery_job:
            from uuid import UUID

            await upload_recovery.process(UUID(tenant_id), UUID(doc["document_id"]))
            current_status, ingestion_error = await upload_recovery.state(UUID(tenant_id), UUID(doc["document_id"]))
            doc["status"] = current_status
            native_index_pending = False
            ingestion_status = current_status
        else:
            ingest_result = await ingest_document(
                tenant_id=tenant_id,
                title=filename,
                stream=content,
                mime_type=(file.content_type or ""),
                filename=filename,
                source=f"upload://{filename}",
                source_object_id=doc["document_id"],
                source_object_type="upload",
                extracted_content=extracted_content,
                metadata={"domain": domain} if domain else None,
            )
            logger.info(
                "kb_ingest_multimodal",
                doc_id=doc["document_id"],
                chunks_indexed=ingest_result.chunks_indexed,
                embedding_model=ingest_result.embedding_model,
                errors=ingest_result.errors,
            )
            if ingest_result.chunks_indexed > 0:
                ingestion_status = "indexed"
            else:
                # ingest_document reports extraction/chunking/embedding failures
                # as a result with zero chunks instead of raising. Zero chunks
                # means nothing is searchable, so never call that "indexed".
                ingestion_status = "failed"
                ingestion_error = (ingest_result.errors or ["no_chunks_indexed"])[0]
    except UnsupportedMimeType as exc:
        # Defensive fallback. Extraction preflight above should make this
        # unreachable, but keep a truthful partial-index result if an
        # extractor contract changes between phases.
        logger.info(
            "kb_ingest_unsupported_mime",
            doc_id=doc["document_id"],
            mime=file.content_type,
            error=str(exc),
        )
        ingestion_status = "unsupported"
        ingestion_error = "unsupported_mime_type"
    # enterprise-gate: broad-except-ok reason=multimodal-ingest-failure-is-exposed-in-upload-response
    except Exception as exc:
        if recovery_job:
            raise HTTPException(
                503,
                detail={
                    "error": "document_index_recovery_pending",
                    "message": (
                        "The upload is stored and will be retried. Refresh its status before uploading another copy."
                    ),
                    "document_id": doc["document_id"],
                },
            ) from exc
        # Any other failure (embedding model down, DB hiccup) — log,
        # don't fail the upload after the durable document row landed.
        # The response explicitly marks the partial index failure so
        # clients cannot mistake this for full vector-ingestion success.
        logger.warning(
            "kb_ingest_multimodal_failed",
            doc_id=doc["document_id"],
            error=str(exc),
        )
        ingestion_status = "failed"
        ingestion_error = type(exc).__name__

    if native_index_pending:
        doc["status"] = DOC_STATUS_INDEXED if ingestion_status == "indexed" else DOC_STATUS_FAILED
        try:
            await _db_set_doc_status(tenant_id, doc["document_id"], doc["status"], ingestion_error)
        except _DB_WRITE_ERRORS as exc:
            logger.error("db_set_doc_status_failed", doc_id=doc["document_id"], error=str(exc))
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "document_status_persist_failed",
                    "message": (
                        "The document was stored but its index status could not be "
                        "recorded. Retry before treating this document as searchable."
                    ),
                    "document_id": doc["document_id"],
                },
            ) from exc

    if replaces_doc_id and not recovery_job and doc["status"] == DOC_STATUS_INDEXED:
        from uuid import UUID

        from core.database import get_tenant_session

        if _ragflow_available():
            try:
                removed = await _ragflow_delete(tenant_id, replaces_doc_id)
            except _RAGFLOW_ERRORS as exc:
                raise HTTPException(
                    503, "The new copy is indexed, but the old remote copy could not be retired."
                ) from exc
            if not removed:
                raise HTTPException(503, "The new copy is indexed, but the old remote copy could not be retired.")
        async with get_tenant_session(UUID(tenant_id)) as session:
            await upload_recovery.retire(session, UUID(tenant_id), replaces_doc_id)

    return DocumentOut(
        document_id=doc["document_id"],
        filename=doc["filename"],
        content_type=doc["content_type"],
        size_bytes=doc["size_bytes"],
        status=_normalize_status(doc["status"]),
        ingestion_status=ingestion_status,
        ingestion_error=ingestion_error,
        created_at=doc["created_at"],
        uploaded_at=doc["created_at"],
        extraction_method=extracted_content.extraction_method,
        ocr_applied=bool(extracted_content.extra.get("ocr_pages")),
        ocr_confidence=extracted_content.extra.get("ocr_mean_confidence"),
    )


@router.get("/knowledge/documents", response_model=DocumentListResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.sensitive.documents.list",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="knowledge.documents.list",
)
async def list_documents(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    """List documents in the knowledge base."""
    # Session 5 TC-013: merge the RAGFlow list with the DB mirror so a
    # just-uploaded document remains visible even if RAGFlow's search
    # index hasn't caught up yet or the connection is flapping. Without
    # this, uploads disappeared after a page refresh.
    rf_docs: list[dict[str, Any]] = []
    db_docs: list[dict[str, Any]] = []

    if _ragflow_available() and await _ragflow_allowed(tenant_id):
        try:
            rf_docs = await _ragflow_list(tenant_id)
        except _RAGFLOW_ERRORS as exc:
            logger.warning("ragflow_list_failed_fallback_db_only", error=str(exc))

    try:
        db_docs = await _db_list_docs(tenant_id)
    except _DB_READ_ERRORS as exc:
        logger.debug("knowledge_db_list_failed", error=str(exc))
    # Document-level access: a limited caller sees shared documents and those of its domains.
    domains = knowledge_access.normalise_domains(user_domains)
    if domains is not None:
        db_docs = [
            record
            for record in db_docs
            if knowledge_access.may_see((record.get("metadata") or {}).get("domain"), domains)
        ]
        rf_docs = [
            record
            for record in rf_docs
            if knowledge_access.may_see((record.get("metadata") or {}).get("domain"), domains)
        ]

    # Merge on document_id — prefer the RAGFlow record when both have it,
    # since RAGFlow carries the current chunk/index status.
    seen: set[str] = set()
    docs: list[dict[str, Any]] = []
    for record in (*rf_docs, *db_docs):
        key = str(record.get("document_id") or record.get("id") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        docs.append(record)

    # Also include knowledge_documents (seeded CA/GST compliance content)
    try:
        from uuid import UUID as _UUID

        from sqlalchemy import text as _sqtext

        from core.database import get_tenant_session as _gts

        tid = _UUID(tenant_id)
        acl_sql, acl_params = knowledge_access.sql_clause(domains, alias="d")
        async with _gts(tid) as session:
            kd_result = await session.execute(
                _sqtext(
                    "SELECT d.id, d.title, d.category, d.file_type, d.token_count, d.created_at "
                    "FROM knowledge_documents d "
                    f"WHERE d.tenant_id = :tid AND d.status = 'ready'{acl_sql} "  # noqa: S608  # nosec B608
                    "AND NOT EXISTS (SELECT 1 FROM documents parent WHERE parent.tenant_id = d.tenant_id "
                    "AND parent.id::text = d.source_object_id) "
                    "ORDER BY d.created_at DESC"
                ),
                {"tid": str(tid), **acl_params},
            )
            for row in kd_result.fetchall():
                docs.append(
                    {
                        "document_id": str(row[0]),
                        "filename": row[1],
                        "content_type": row[3] or "text",
                        "size_bytes": (row[4] or 0) * 4,
                        "status": "ready",
                        "created_at": row[5].isoformat() if row[5] else "",
                    }
                )
    except _DB_READ_ERRORS:
        logger.debug("knowledge_documents_query_skipped")

    total = len(docs)
    start = (page - 1) * per_page
    page_items = docs[start : start + per_page]

    items = [
        DocumentOut(
            document_id=d.get("document_id", d.get("id", "")),
            filename=d.get("filename", d.get("name", "")),
            content_type=d.get("content_type"),
            size_bytes=d.get("size_bytes", d.get("size", 0)),
            status=_normalize_status(d.get("status")),
            ingestion_error=(d.get("metadata") or {}).get("ingestion_error"),
            created_at=d.get("created_at", ""),
            uploaded_at=d.get("uploaded_at") or d.get("created_at", ""),
            extraction_method=(d.get("metadata") or {}).get("extraction_method"),
            ocr_applied=bool((d.get("metadata") or {}).get("extraction_details", {}).get("ocr_pages")),
            ocr_confidence=(d.get("metadata") or {}).get("extraction_details", {}).get("ocr_mean_confidence"),
        )
        for d in page_items
    ]
    return DocumentListResponse(items=items, total=total)


@router.delete(
    "/knowledge/documents/{doc_id}",
    status_code=200,
    dependencies=[require_scope("approvals:write")],
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.documents.delete",
    rate_limit="knowledge-write",
    idempotency="idempotent-delete-by-document-id",
    audit_event="knowledge.documents.delete",
)
async def delete_document(doc_id: str, tenant_id: str = Depends(get_current_tenant),
    user_domains: Annotated[list[str] | None, Depends(get_user_domains)] = None,
):
    """Delete a document from the knowledge base."""
    domains = knowledge_access.normalise_domains(user_domains)
    if domains is not None:
        try:
            visible = await _db_may_mutate_document(tenant_id, doc_id, domains)
        except ValueError as exc:
            raise HTTPException(404, "Document not found") from exc
        except _DB_READ_ERRORS as exc:
            raise HTTPException(503, "Could not authorize document deletion. Please retry.") from exc
        if not visible:
            raise HTTPException(404, "Document not found")
    ragflow_deleted = False
    # Deletion is not residency-gated (see _ragflow_allowed).
    if _ragflow_available():
        try:
            ragflow_deleted = await _ragflow_delete(tenant_id, doc_id)
        except _RAGFLOW_ERRORS as exc:
            logger.warning("ragflow_delete_failed", error=str(exc))

    # Always retire both the document record and any native fallback chunks.
    # RAGFlow and Postgres are independent indexes, so success in one must not
    # leave the other searchable.
    try:
        from uuid import UUID as _UUID

        from sqlalchemy import text as _sqtext
        from sqlalchemy import update
        from sqlalchemy.exc import SQLAlchemyError

        from core.database import get_tenant_session
        from core.models.document import Document

        tid = _UUID(tenant_id)
        document_uuid = _UUID(doc_id)
        async with get_tenant_session(tid) as session:
            result = await session.execute(
                update(Document)
                .where(Document.id == document_uuid, Document.tenant_id == tid)
                .values(status="deleted", metadata_=Document.metadata_.op("-")("index_recovery"))
            )
            await session.execute(
                _sqtext(
                    "UPDATE knowledge_documents SET status = 'deleted' "
                    "WHERE tenant_id = :tid AND source_object_id = :doc_id"
                ),
                {"tid": str(tid), "doc_id": str(document_uuid)},
            )
            if result.rowcount == 0 and not ragflow_deleted:
                raise HTTPException(
                    status_code=404,
                    detail={"error": "document_not_found", "document_id": doc_id},
                )
        return {"ok": True, "document_id": doc_id, "status": "deleted"}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail={"error": "document_not_found", "document_id": doc_id},
        ) from exc
    except SQLAlchemyError as exc:
        logger.error("knowledge_db_delete_failed", doc_id=doc_id, error=str(exc))
        raise HTTPException(
            status_code=503,
            detail={
                "error": "document_delete_failed",
                "message": "Could not durably delete the document. Please retry.",
                "document_id": doc_id,
            },
        ) from exc


async def _native_semantic_search(
    tenant_id: str,
    query: str,
    top_k: int,
    filters: SearchFilters | None = None,
    domains: list[str] | None = None,
) -> list[SearchResult]:
    """Search tenant knowledge, then fall back to uploaded document metadata.

    The hybrid path is opt-in until its index and retrieval quality have been
    verified in the target environment. Never returns an unscoped document.
    """
    from uuid import UUID as _UUID

    from sqlalchemy import func as _func
    from sqlalchemy import text as _sqtext

    from core.database import get_tenant_session

    tid = _UUID(tenant_id)

    hybrid_enabled = settings.knowledge_hybrid_search
    if hybrid_enabled:
        if not query.strip():
            return []
        results = await _native_hybrid_search(tid, query, top_k, filters, domains)
    else:
        results = await _native_vector_or_keyword_search(tid, query, top_k, filters, domains)
    if results:
        return results
    if filters is not None and not filters.is_empty():
        # A narrowed search answers from the knowledge base only: the upload-metadata fallback carries no
        # category, source or type to filter on and would widen the answer past what was asked.
        return []

    # The `documents` upload path stores extracted plain-text in metadata for
    # text/markdown uploads. Keyword-match that layer before the pure
    # filename last-resort so text files actually retrieve on content.
    try:
        acl_sql, acl_params = knowledge_access.metadata_clause(domains)
        content_sql = (
            "SELECT filename, COALESCE(metadata->>'content_text', '') AS content_text "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
            f"FROM documents WHERE tenant_id = :tid AND status = 'indexed'{acl_sql} "
            "AND metadata->>'content_text' IS NOT NULL "
            "AND strpos(lower(metadata->>'content_text'), lower(:query)) > 0 LIMIT :k"
            if hybrid_enabled
            else "SELECT filename, COALESCE(metadata->>'content_text', '') AS content_text "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
            f"FROM documents WHERE tenant_id = :tid AND status = 'indexed'{acl_sql} "
            "AND metadata->>'content_text' IS NOT NULL "
            "AND metadata->>'content_text' ILIKE :like LIMIT :k"
        )
        async with get_tenant_session(tid) as session:
            rows = (
                await session.execute(
                    _sqtext(content_sql),
                    {"tid": str(tid), "query": query, "like": f"%{query}%", "k": top_k, **acl_params},
                )
            ).fetchall()
        results = [
            SearchResult(
                chunk_text=(r[1] or "")[:300],
                score=0.1,  # explicit: below pgvector's real scores
                document_name=r[0] or "",
            )
            for r in rows
        ]
        if results:
            return results
    except _DB_READ_ERRORS as exc:
        logger.debug("documents_content_text_fallback_failed", error=str(exc))

    # TC_009 last-resort: match against uploaded document filenames in
    # the `documents` mirror table. Without this, any query fails when
    # RAGFlow hasn't finished chunking user uploads yet — the UI showed
    # "no results" even though the document the user just dropped in
    # was right there. Returning the filename with a score of 0 and
    # an empty chunk gives the UI enough signal to say "we found
    # alpha.pdf but haven't indexed it yet".
    try:
        from sqlalchemy import or_ as _or
        from sqlalchemy import select as _select

        from core.models.document import Document

        filename_match = (
            _func.strpos(_func.lower(Document.filename), _func.lower(query)) > 0
            if hybrid_enabled
            else Document.filename.ilike(f"%{query}%")
        )
        clauses = [Document.tenant_id == tid, Document.status != "deleted", filename_match]
        if domains is not None:
            # Document-level access: shared uploads and those of the caller's domains.
            document_domain = Document.metadata_["domain"].astext
            clauses.append(
                document_domain.is_(None)
                if not domains
                else _or(document_domain.is_(None), document_domain.in_(domains))
            )
        async with get_tenant_session(tid) as session:
            match_rows = (await session.execute(_select(Document).where(*clauses).limit(top_k))).scalars().all()
            return [
                SearchResult(
                    chunk_text=(
                        f"(matched filename; {d.filename} has not finished "
                        "indexing yet — re-run the query in a few seconds)"
                    ),
                    score=0.0,
                    document_name=d.filename,
                )
                for d in match_rows
            ]
    except _DB_READ_ERRORS as exc:
        logger.debug("filename_fallback_failed", error=str(exc))
        raise RuntimeError("knowledge filename fallback failed") from exc


async def _native_vector_or_keyword_search(
    tid: uuid.UUID,
    query: str,
    top_k: int,
    filters: SearchFilters | None = None,
    domains: list[str] | None = None,
) -> list[SearchResult]:
    """Preserve the default native retrieval behavior during hybrid rollout."""
    from sqlalchemy import text as _sqtext

    from core.database import get_tenant_session

    where_filters, filter_params = sql_clauses(filters)
    acl_sql, acl_params = knowledge_access.sql_clause(domains)
    where_filters += acl_sql
    filter_params = {**filter_params, **acl_params}
    # Try the vector path first. Column + model swap honour the
    # RAG_USE_BGE_M3 flag — both sides flip atomically.
    try:
        from core.embeddings import embed_one_async, rag_embedding_column

        qvec = await embed_one_async(query)
        if spend.enabled():
            spend.note("embeddings", tid, items=(query,), purpose="search")
        vector_literal = "[" + ",".join(f"{x:.6f}" for x in qvec) + "]"
        col = rag_embedding_column()
        async with get_tenant_session(tid) as session:
            rows = (
                await session.execute(
                    _sqtext(
                        "SELECT d.title, d.content, "  # nosec B608 — `col` is a module-level constant name, not user input
                        f"1 - (d.{col} <=> CAST(:q AS vector)) AS score, d.id, d.source, {PROVENANCE_COLUMNS} "
                        f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                        f"WHERE d.tenant_id = :tid AND d.status = 'ready' AND d.{col} IS NOT NULL{where_filters} "
                        f"ORDER BY d.{col} <=> CAST(:q AS vector) "
                        "LIMIT :k"
                    ),
                    {"q": vector_literal, "tid": str(tid), "k": top_k, **filter_params},
                )
            ).fetchall()
        if rows:
            return [
                SearchResult(
                    chunk_text=(r[1] or "")[:300],
                    score=round(float(r[2] or 0.0), 4),
                    document_name=r[0] or "",
                    citation=_citation_of(r, 3, 4),
                )
                for r in rows
            ]
    except _NATIVE_VECTOR_ERRORS as exc:
        logger.debug("native_semantic_search_skipped", error=str(exc))

    # Keyword fallback — surfaces something useful when embeddings are
    # unavailable (e.g. fastembed cache missing in a restricted CI env).
    try:
        async with get_tenant_session(tid) as session:
            rows = (
                await session.execute(
                    _sqtext(
                        f"SELECT d.title, d.content, d.id, d.source, {PROVENANCE_COLUMNS} "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
                        f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                        "WHERE d.tenant_id = :tid AND d.status = 'ready' AND "
                        f"(d.title ILIKE :like OR d.content ILIKE :like){where_filters} "
                        "LIMIT :k"
                    ),
                    {"tid": str(tid), "like": f"%{query}%", "k": top_k, **filter_params},
                )
            ).fetchall()
        results = [
            SearchResult(
                chunk_text=(r[1] or "")[:300],
                score=0.0,
                document_name=r[0] or "",
                citation=_citation_of(r, 2, 3),
            )
            for r in rows
        ]
        if results:
            return results
    except _DB_READ_ERRORS as exc:
        logger.debug("keyword_fallback_failed", error=str(exc))
    return []


def _citation_of(row: Any, id_index: int, source_index: int) -> Citation | None:
    """The citation of a search row: the id at ``id_index``, the source at ``source_index`` and the five
    provenance columns (page, paragraph, heading, sheet, cell range) right after the source."""
    if len(row) <= source_index:
        return None
    rest = list(row[source_index + 1 : source_index + 6]) + [None] * 5
    return citation_from_row(row[id_index], row[source_index], *rest[:5])


def _fuse_native_hits(
    vector_rows: list[tuple[Any, ...]],
    lexical_rows: list[tuple[Any, ...]],
    top_k: int,
) -> list[SearchResult]:
    """Fuse bounded candidate lists by reciprocal rank, then stable row ID.

    A row is ``(id, title, content)`` with, when the search joined provenance,
    the citation as a fourth element.
    """
    scores: dict[str, float] = {}
    hits: dict[str, tuple[str, str, Citation | None]] = {}
    for rows in (vector_rows, lexical_rows):
        for rank, row in enumerate(rows, start=1):
            row_id, title, content = row[0], row[1], row[2]
            citation = row[3] if len(row) > 3 else None
            scores[row_id] = scores.get(row_id, 0.0) + 1.0 / (60 + rank)
            hits.setdefault(row_id, (title, content, citation))
    ordered_ids = sorted(scores, key=lambda row_id: (-scores[row_id], row_id))[:top_k]
    return [
        SearchResult(
            chunk_text=hits[row_id][1][:300],
            score=round(scores[row_id] / (2.0 / 61), 4),
            document_name=hits[row_id][0],
            citation=hits[row_id][2],
        )
        for row_id in ordered_ids
    ]


async def _native_hybrid_search(
    tid: uuid.UUID,
    query: str,
    top_k: int,
    filters: SearchFilters | None = None,
    domains: list[str] | None = None,
) -> list[SearchResult]:
    """Rank tenant-ready rows through PostgreSQL text and pgvector independently, then fuse and re-rank."""
    from sqlalchemy import text as _sqtext

    from core.database import get_tenant_session

    if not query.strip():
        return []
    limit = min(top_k * 4, 200)
    where_filters, filter_params = sql_clauses(filters)
    acl_sql, acl_params = knowledge_access.sql_clause(domains)
    where_filters += acl_sql
    filter_params = {**filter_params, **acl_params}
    params = {"tid": str(tid), "query": query, "limit": limit, **filter_params}
    lexical_rows: list[tuple[str, str, str]] = []
    try:
        async with get_tenant_session(tid) as session:
            rows = (
                await session.execute(
                    _sqtext(
                        f"SELECT d.id, d.title, d.content, d.source, {PROVENANCE_COLUMNS} "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
                        f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                        f"WHERE d.tenant_id = :tid AND d.status = 'ready'{where_filters} "
                        "AND to_tsvector('english', d.title || ' ' || d.content) "
                        "@@ websearch_to_tsquery('english', :query) "
                        "ORDER BY ts_rank_cd(to_tsvector('english', d.title || ' ' || d.content), "
                        "websearch_to_tsquery('english', :query)) DESC, d.id ASC "
                        "LIMIT :limit"
                    ),
                    params,
                )
            ).fetchall()
        lexical_rows = [_hit_row(r) for r in rows]
    except _DB_READ_ERRORS as exc:
        logger.debug("native_full_text_search_skipped", error_type=type(exc).__name__)

    if not lexical_rows:
        try:
            async with get_tenant_session(tid) as session:
                rows = (
                    await session.execute(
                        _sqtext(
                            f"SELECT d.id, d.title, d.content, d.source, {PROVENANCE_COLUMNS} "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
                            f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                            f"WHERE d.tenant_id = :tid AND d.status = 'ready'{where_filters} "
                            "AND (strpos(lower(d.title), lower(:query)) > 0 "
                            "OR strpos(lower(d.content), lower(:query)) > 0) "
                            "ORDER BY CASE WHEN strpos(lower(d.title), lower(:query)) > 0 "
                            "THEN 0 ELSE 1 END, d.id ASC LIMIT :limit"
                        ),
                        params,
                    )
                ).fetchall()
            lexical_rows = [_hit_row(r) for r in rows]
        except _DB_READ_ERRORS as exc:
            logger.debug("native_keyword_search_skipped", error_type=type(exc).__name__)

    vector_rows: list[tuple[str, str, str]] = []
    try:
        from core.embeddings import embed_one_async, rag_embedding_column

        col = rag_embedding_column()
        if col not in {"embedding", "embedding_bge_m3"}:
            raise ValueError("unsupported embedding column")
        vector_sql = (
            f"SELECT d.id, d.title, d.content, d.source, {PROVENANCE_COLUMNS} "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
            f"FROM knowledge_documents d{PROVENANCE_JOIN} "
            f"WHERE d.tenant_id = :tid AND d.status = 'ready' AND d.embedding IS NOT NULL{where_filters} "
            "ORDER BY d.embedding <=> CAST(:vector AS vector), d.id ASC LIMIT :limit"
            if col == "embedding"
            else f"SELECT d.id, d.title, d.content, d.source, {PROVENANCE_COLUMNS} "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
            f"FROM knowledge_documents d{PROVENANCE_JOIN} "
            f"WHERE d.tenant_id = :tid AND d.status = 'ready' AND d.embedding_bge_m3 IS NOT NULL{where_filters} "
            "ORDER BY d.embedding_bge_m3 <=> CAST(:vector AS vector), d.id ASC LIMIT :limit"
        )
        qvec = await embed_one_async(query)
        if spend.enabled():
            spend.note("embeddings", tid, items=(query,), purpose="search")
        vector_literal = "[" + ",".join(f"{x:.6f}" for x in qvec) + "]"
        async with get_tenant_session(tid) as session:
            rows = (
                await session.execute(
                    _sqtext(vector_sql),
                    {"tid": str(tid), "vector": vector_literal, "limit": limit, **filter_params},
                )
            ).fetchall()
        vector_rows = [_hit_row(r) for r in rows]
    except _NATIVE_VECTOR_ERRORS as exc:
        logger.debug("native_vector_search_skipped", error_type=type(exc).__name__)

    if not rerank.enabled():
        return _fuse_native_hits(vector_rows, lexical_rows, top_k)
    # Re-ranking stage: the fused pool, re-scored on the query's own terms, cut to top_k.
    fused = _fuse_native_hits(vector_rows, lexical_rows, limit)
    candidates = [
        rerank.Candidate(key=str(index), title=hit.document_name, text=hit.chunk_text, fused=hit.score)
        for index, hit in enumerate(fused)
    ]
    ordered = rerank.rerank(query, candidates, top_k)
    tracing.set_attributes(**{"search.reranked": len(candidates)})
    by_key = {str(index): hit for index, hit in enumerate(fused)}
    return [
        SearchResult(
            chunk_text=candidate.text,
            score=new_score,
            document_name=candidate.title,
            citation=by_key[candidate.key].citation,
        )
        for candidate, new_score in ordered
    ]


def _hit_row(r: Any) -> tuple[Any, ...]:
    """A hybrid candidate row ``(id, title, content, citation)`` from a joined search row."""
    return (str(r[0]), r[1] or "", r[2] or "", _citation_of(r, 0, 3) if len(r) > 3 else None)


class MetricsResponse(BaseModel):
    window_hours: int
    searches: int
    empty_share: float | None = None
    mean_relevance: float | None = None
    mean_covered_share: float | None = None
    p50_latency_ms: float | None = None
    p95_latency_ms: float | None = None
    expanded_share: float | None = None
    graph_share: float | None = None
    withheld: int = 0
    paths: dict[str, int] = Field(default_factory=dict)


class GroundingRequest(BaseModel):
    model_config = {"extra": "forbid"}

    answer: str = Field(..., min_length=1, max_length=20000)
    chunks: list[str] = Field(default_factory=list, max_length=50)


class GroundingResponse(BaseModel):
    sentences: int
    supported: int
    score: float | None = None
    unsupported: list[str] = Field(default_factory=list)
    hallucination_risk: str


class ReindexRequest(BaseModel):
    model_config = {"extra": "forbid"}

    dry_run: bool = True
    limit: int = Field(100, ge=1, le=rag_reindex.MAX_LIMIT)
    since: date | None = None


class ReindexResponse(BaseModel):
    dry_run: bool
    model: str
    candidates: int
    stale_embeddings: int
    missing_entities: int
    re_embedded: int = 0
    entities_indexed: int = 0


def _metrics_off() -> HTTPException:
    return HTTPException(
        404,
        detail={
            "error": "knowledge_metrics_disabled",
            "message": "Retrieval quality metrics are off for this deployment (AGENTICORG_KNOWLEDGE_METRICS_ENABLED).",
        },
    )


@router.get("/knowledge/metrics", response_model=MetricsResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.sensitive.stats",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="knowledge.metrics",
)
async def knowledge_metrics(
    hours: int = Query(24, ge=1, le=rag_metrics.MAX_WINDOW_HOURS),
    tenant_id: str = Depends(get_current_tenant),
) -> MetricsResponse:
    """The tenant's retrieval quality over the window: searches, relevance, latency percentiles and the path mix."""
    if not rag_metrics.enabled():
        raise _metrics_off()
    tid = uuid.UUID(tenant_id)
    async with _graph_session(tid) as session:
        folded = await rag_metrics.summary(session, tid, hours)
    return MetricsResponse(**folded)


@router.post("/knowledge/metrics/grounding", response_model=GroundingResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.sensitive.search",
    rate_limit="knowledge-search",
    idempotency="read-only",
    audit_event="knowledge.grounding",
)
async def knowledge_grounding(
    body: GroundingRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> GroundingResponse:
    """How much of an answer the given chunks support: the hallucination indicator, computed without a model."""
    if not rag_metrics.enabled():
        raise _metrics_off()
    if any(len(chunk) > 8000 for chunk in body.chunks):
        raise HTTPException(422, detail={"error": "chunk_too_long", "message": "A chunk is at most 8000 characters."})
    return GroundingResponse(**rag_metrics.grounding(body.answer, body.chunks))


@router.post(
    "/knowledge/reindex",
    response_model=ReindexResponse,
    dependencies=[require_scope("approvals:write")],
)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.upload",
    rate_limit="standard",
    idempotency="bounded-batch-repeat-until-zero-candidates",
    audit_event="knowledge.reindex",
)
async def knowledge_reindex(
    body: ReindexRequest,
    tenant_id: str = Depends(get_current_tenant),
) -> ReindexResponse:
    """List the tenant's stale chunks and, unless a dry run, re-embed them and record their missing entities."""
    if not rag_reindex.enabled():
        raise HTTPException(
            404,
            detail={
                "error": "knowledge_reindex_disabled",
                "message": "Re-indexing is off for this deployment (AGENTICORG_KNOWLEDGE_REINDEX_ENABLED).",
            },
        )
    from core.embeddings import rag_embedding_column
    from core.rag import ingest as knowledge_ingest

    tid = uuid.UUID(tenant_id)
    provider, model, _dimensions = await knowledge_ingest._resolve_embedding_profile(tid)
    model_name = f"{provider}/{model}"[:128]
    want_entities = knowledge_entities.enabled()
    async with _graph_session(tid) as session:
        rows = await rag_reindex.stale_chunks(
            session, tid, model_name=model_name, since=body.since, limit=body.limit, want_entities=want_entities
        )
        counted = rag_reindex.counts(rows, model_name=model_name, want_entities=want_entities)
        done = {"re_embedded": 0, "entities_indexed": 0}
        if not body.dry_run and rows:
            done = await rag_reindex.reindex(
                session,
                tid,
                rows,
                model_name=model_name,
                column=rag_embedding_column(),
                embed=knowledge_ingest._embed_chunks,
                want_entities=want_entities,
            )
    return ReindexResponse(dry_run=body.dry_run, model=model_name, **counted, **done)


class GraphEntity(BaseModel):
    entity: str
    kind: str
    chunks: int
    mentions: int
    matched: bool


class GraphEdge(BaseModel):
    source: str
    target: str
    weight: int


class GraphResponse(BaseModel):
    query: str
    entities: list[GraphEntity]
    edges: list[GraphEdge]


@router.get("/knowledge/graph", response_model=GraphResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.sensitive.search",
    rate_limit="knowledge-search",
    idempotency="read-only",
    audit_event="knowledge.graph",
)
async def knowledge_graph(
    q: str = Query(..., min_length=1, max_length=500),
    limit: int = Query(20, ge=1, le=50),
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
) -> GraphResponse:
    """The entities a query names or touches, the entities that share a chunk with them, and the links between."""
    if not knowledge_entities.enabled():
        raise HTTPException(
            404,
            detail={
                "error": "knowledge_graph_disabled",
                "message": "Graph retrieval is off for this deployment (AGENTICORG_KNOWLEDGE_GRAPH_RETRIEVAL_ENABLED).",
            },
        )
    tid = uuid.UUID(tenant_id)
    domains = knowledge_access.normalise_domains(user_domains)
    async with _graph_session(tid) as session:
        matched = await knowledge_entities.matched_entities(session, tid, q, domains, limit=limit)
        related, edges = await knowledge_entities.neighbours(
            session, tid, [m["entity"] for m in matched], domains, limit=limit
        )
    return GraphResponse(
        query=q,
        entities=[GraphEntity(**m) for m in matched + related],
        edges=[GraphEdge(**e) for e in edges],
    )


class ExcerptResponse(BaseModel):
    document_id: str
    document_name: str
    content: str
    citation: Citation | None = None
    # Character spans of the query terms in the content, for the console to mark.
    highlights: list[tuple[int, int]] = Field(default_factory=list)
    previous_id: str | None = None
    next_id: str | None = None


@router.get("/knowledge/documents/{doc_id}/excerpt", response_model=ExcerptResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.sensitive.search",
    rate_limit="knowledge-search",
    idempotency="read-only",
    audit_event="knowledge.excerpt",
)
async def knowledge_excerpt(
    doc_id: uuid.UUID,
    q: str | None = None,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
) -> ExcerptResponse:
    """The chunk a search cited, whole, with the query's terms located and the chunks either side.

    The text passes the retrieval guardrails as a search result does; a chunk
    they withhold is answered with 404.
    """
    from sqlalchemy import text as _sqtext

    from core.database import get_tenant_session

    tid = uuid.UUID(tenant_id)
    acl_sql, acl_params = knowledge_access.sql_clause(knowledge_access.normalise_domains(user_domains))
    async with get_tenant_session(tid) as session:
        row = (
            await session.execute(
                _sqtext(
                    f"SELECT d.id, d.title, d.content, d.source, {PROVENANCE_COLUMNS} "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
                    f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                    f"WHERE d.id = :id AND d.tenant_id = :tid AND d.status = 'ready'{acl_sql} LIMIT 1"
                ),
                {"id": str(doc_id), "tid": str(tid), **acl_params},
            )
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Knowledge chunk not found")
        citation = _citation_of(row, 0, 3)
        previous_id = next_id = None
        prefix = source_prefix(row[3])
        if prefix and citation is not None and citation.chunk_index is not None:
            for offset, slot in ((-1, "previous"), (1, "next")):
                neighbour = (
                    await session.execute(
                        _sqtext(
                            "SELECT d.id FROM knowledge_documents d WHERE d.tenant_id = :tid AND d.status = 'ready' "  # nosec B608 — clauses from core/rag (fixed column names, bound parameters), nothing from the request
                            f"AND d.source LIKE :pattern{acl_sql} LIMIT 1"
                        ),
                        {"tid": str(tid), "pattern": f"{prefix}#chunk{citation.chunk_index + offset}-%", **acl_params},
                    )
                ).fetchone()
                if neighbour is not None:
                    if slot == "previous":
                        previous_id = str(neighbour[0])
                    else:
                        next_id = str(neighbour[0])
    content = row[2] or ""
    kept = await _guard_results(tenant_id, [SearchResult(chunk_text=content, score=1.0, document_name=row[1] or "")])
    if not kept:
        raise HTTPException(404, "Knowledge chunk not found")
    content = kept[0].chunk_text
    return ExcerptResponse(
        document_id=str(row[0]),
        document_name=row[1] or "",
        content=content,
        citation=citation,
        highlights=highlights(content, q or ""),
        previous_id=previous_id,
        next_id=next_id,
    )


async def _guard_results(tenant_id: str, results: list[SearchResult]) -> list[SearchResult]:
    """Retrieved chunks pass the guardrail retrieval stage: a blocked chunk is withheld, a transformed one replaced."""
    from core.governance.guardrails.hooks import guard_retrieval_texts

    texts = await guard_retrieval_texts(
        [r.chunk_text for r in results], tenant_id=tenant_id, use_case="knowledge_search"
    )
    kept = [
        r.model_copy(update={"chunk_text": text}) for r, text in zip(results, texts, strict=True) if text is not None
    ]
    tracing.set_attributes(**{"search.results": len(kept), "search.withheld": len(results) - len(kept)})
    return kept


@router.post("/knowledge/search", response_model=SearchResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.sensitive.search",
    rate_limit="knowledge-search",
    idempotency="read-only",
    audit_event="knowledge.search",
)
async def search_knowledge(
    req: SearchRequest,
    tenant_id: str = Depends(get_current_tenant),
    user_domains: list[str] | None = Depends(get_user_domains),
):
    """Search the knowledge base using vector similarity.

    Order: RAGFlow (if configured) → native pgvector + BGE embeddings →
    keyword fallback. All three paths return the same SearchResult shape.

    TC_002 (Aishwarya 2026-04-24): wrap the whole body so a native
    search failure returns a structured 500 detail instead of the
    opaque global ``E1001 INTERNAL_ERROR`` envelope that the UI only
    knows how to render as "Something went wrong".
    """
    with tracing.span("agenticorg.knowledge.search", tenant=tenant_id, **{"search.top_k": req.top_k}):
        return await _search_knowledge(req, tenant_id, knowledge_access.normalise_domains(user_domains))


async def _agentic_search(
    req: SearchRequest, tenant_id: str, domains: list[str] | None
) -> tuple[list[SearchResult], query_transform.Trace]:
    """Plan the query, search it, expand to its variants when the first pass is weak; every step traced."""
    trace = query_transform.Trace()
    planned = query_transform.plan(req.query)
    model = str(settings.knowledge_query_rewrite_model or "").strip()
    if model:
        proposals, reason = await query_transform.model_variants(uuid.UUID(tenant_id), req.query)
        added = sum(1 for proposal in proposals if planned.add_variant(proposal, "model"))
        trace.add("rewrite", model=model, added=added, reason=reason)

    async def _search(text: str) -> list[SearchResult]:
        return await _native_semantic_search(tenant_id, text, req.top_k, req.filters, domains)

    results, trace = await query_transform.retrieve(
        planned,
        req.top_k,
        _search,
        key=lambda hit: (hit.document_name, hit.chunk_text),
        score_of=lambda hit: hit.score,
        rescore=lambda hit, score: hit.model_copy(update={"score": score}),
        trace=trace,
    )
    logger.info(
        "knowledge_retrieval_traced",
        steps=len(trace.steps),
        variants=len(planned.variants),
        expanded=any(step.get("action") == "expand" for step in trace.steps),
    )
    return results, trace


def _graph_session(tid: uuid.UUID) -> Any:
    """The tenant session graph lookups run in (the seam the tests replace)."""
    from core.database import get_tenant_session

    return get_tenant_session(tid)


async def _graph_results(
    req: SearchRequest, tenant_id: str, domains: list[str] | None
) -> tuple[list[SearchResult], dict[str, Any]]:
    """The chunks the entity graph reaches from the query, scored by how many matched entities they link."""
    tid = uuid.UUID(tenant_id)
    async with _graph_session(tid) as session:
        rows, detail = await knowledge_entities.expand(session, tid, req.query, domains, limit=req.top_k * 2)
    top = max((int(r[-1] or 0) for r in rows), default=0) or 1
    hits = [
        SearchResult(
            chunk_text=(r[2] or "")[:300],
            score=round(int(r[-1] or 0) / top, 4),
            document_name=r[1] or "",
            citation=_citation_of(r, 0, 3),
        )
        for r in rows
    ]
    return hits, detail


async def _with_graph(
    req: SearchRequest,
    tenant_id: str,
    domains: list[str] | None,
    results: list[SearchResult],
    trace: query_transform.Trace | None,
) -> list[SearchResult]:
    """Fuse the graph's chunks into the search results; a graph that fails leaves the results as they were."""
    try:
        hits, detail = await _graph_results(req, tenant_id, domains)
    except (RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
        logger.warning("knowledge_graph_expand_failed", error=type(exc).__name__)
        if trace is not None:
            trace.add("graph", error=type(exc).__name__)
        return results
    if trace is not None:
        trace.add("graph", **detail)
    if not hits:
        return results
    return query_transform.fuse(
        [results, hits],
        req.top_k,
        key=lambda hit: (hit.document_name, hit.chunk_text),
        rescore=lambda hit, score: hit.model_copy(update={"score": score}),
    )


def _trace_out(trace: query_transform.Trace) -> RetrievalTrace:
    return RetrievalTrace(
        steps=[
            TraceStep(
                stage=str(step["stage"]),
                elapsed_ms=int(step.get("elapsed_ms", 0)),
                detail={key: value for key, value in step.items() if key not in ("stage", "elapsed_ms")},
            )
            for step in trace.steps
        ]
    )


async def _record_quality(
    req: SearchRequest,
    tenant_id: str,
    results: list[SearchResult],
    kept: list[SearchResult],
    *,
    path: str,
    started: float,
    trace: query_transform.Trace | None,
) -> None:
    """One figures-only sample per search while the metrics switch is on; a failure never touches the answer."""
    if not rag_metrics.enabled():
        return
    try:
        s = rag_metrics.sample(
            req.query,
            [r.chunk_text for r in kept],
            [r.score for r in kept],
            path=path,
            latency_ms=int((time.monotonic() - started) * 1000),
            expanded=any(step.get("action") == "expand" for step in trace.steps) if trace is not None else False,
            graph=knowledge_entities.enabled(),
            withheld=len(results) - len(kept),
        )
        rag_metrics.observe(s)
        tid = uuid.UUID(tenant_id)
        async with _graph_session(tid) as session:
            await rag_metrics.record(session, tid, s)
    except (RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
        logger.warning("knowledge_metrics_record_failed", error=type(exc).__name__)


async def _search_knowledge(req: SearchRequest, tenant_id: str, domains: list[str] | None = None) -> SearchResponse:
    """The search itself: RAGFlow when configured, else native semantic search; both pass the retrieval guardrails."""
    started = time.monotonic()
    if _ragflow_available() and await _ragflow_allowed(tenant_id):
        try:
            chunks = await _ragflow_search(tenant_id, req.query, req.top_k)
            hits = [SearchResult(**c) for c in chunks]
            kept = await _guard_results(tenant_id, hits)
            await _record_quality(req, tenant_id, hits, kept, path="ragflow", started=started, trace=None)
            return SearchResponse(results=kept)
        except _RAGFLOW_ERRORS as exc:
            logger.warning("ragflow_search_failed", error=str(exc))

    try:
        trace: query_transform.Trace | None = None
        if query_transform.enabled():
            results, trace = await _agentic_search(req, tenant_id, domains)
        else:
            results = await _native_semantic_search(tenant_id, req.query, req.top_k, req.filters, domains)
        if knowledge_entities.enabled():
            results = await _with_graph(req, tenant_id, domains, results, trace)
        kept = await _guard_results(tenant_id, results)
        await _record_quality(
            req,
            tenant_id,
            results,
            kept,
            path="hybrid" if settings.knowledge_hybrid_search else "vector_keyword",
            started=started,
            trace=trace,
        )
        return SearchResponse(
            results=kept,
            trace=_trace_out(trace) if req.trace and trace is not None else None,
        )
    except HTTPException:
        raise
    except (RuntimeError, SQLAlchemyError, TypeError, ValueError) as exc:
        logger.error(
            "knowledge_search_failed",
            tenant_id=tenant_id,
            query_len=len(req.query or ""),
            error=str(exc),
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail=(
                "Knowledge-base search could not complete. Check the "
                "/knowledge/health endpoint to confirm retrieval backends "
                "are reachable. If the problem persists, contact support."
            ),
        ) from exc


_RAGFLOW_HEALTH_CACHE_TTL_SECONDS = 10.0
_ragflow_health_cache: tuple[float, str, bool, str | None] | None = None


def _reset_knowledge_health_cache() -> None:
    """Reset the cached RAGFlow health probe result (used by tests)."""
    global _ragflow_health_cache
    _ragflow_health_cache = None


async def _probe_ragflow_health() -> tuple[bool, str | None]:
    """Probe RAGFlow reachability with a short TTL cache to prevent unauthenticated fan-out."""
    global _ragflow_health_cache
    now = time.monotonic()
    cached = _ragflow_health_cache
    if (
        cached is not None
        and cached[1] == _RAGFLOW_URL
        and now - cached[0] <= _RAGFLOW_HEALTH_CACHE_TTL_SECONDS
    ):
        return cached[2], cached[3]

    reachable = False
    note: str | None = None
    try:
        async with _httpx.AsyncClient(timeout=2) as client:
            resp = await client.get(_RAGFLOW_URL, headers=_ragflow_headers())
            reachable = resp.status_code < 500
            if not reachable:
                note = f"RAGFlow responded HTTP {resp.status_code}."
    except _RAGFLOW_ERRORS as exc:
        # Never echo raw exception strings (which may include internal URLs,
        # hostnames, or transport details) on an unauthenticated endpoint.
        note = f"RAGFlow unreachable ({type(exc).__name__})."

    _ragflow_health_cache = (time.monotonic(), _RAGFLOW_URL, reachable, note)
    return reachable, note


# Codex 2026-04-22 release-signoff residual: KB "semantic retrieval is
# unverified — infra dependency". This probe exposes enough signal so
# ops can confirm retrieval readiness without waiting on a user report.
# Public (no auth) so deployment smoke tests can call it without a token.
@router.get("/knowledge/health")
@route_meta(
    auth_required=False,
    tenant_required=False,
    scope="knowledge.health.public",
    rate_limit="healthcheck",
    idempotency="read-only",
    audit_event="knowledge.health",
    public_reason="deployment-smoke-test-no-tenant-data",
)
async def knowledge_health():
    """Report the knowledge-base runtime mode and key dependencies.

    Returns a structured view of the retrieval stack:
      - ``ragflow_configured``: env vars present.
      - ``ragflow_reachable``: can we GET the RAGFlow root within 2s?
      - ``effective_mode``: "ragflow" | "pgvector" | "keyword"
      - ``notes``: actionable strings for ops.

    Never raises — diagnostic endpoint, always 200 with the state.
    """
    notes: list[str] = []
    ragflow_configured = bool(_RAGFLOW_URL)
    ragflow_reachable = False
    if not ragflow_configured:
        notes.append("Set RAGFLOW_API_URL and RAGFLOW_API_KEY to enable semantic search.")
    elif _httpx is None:
        notes.append("httpx package missing — install to enable the RAGFlow probe.")
    else:
        ragflow_reachable, ragflow_note = await _probe_ragflow_health()
        if ragflow_note:
            notes.append(ragflow_note)

    # Check pgvector + BGE embeddings availability without a tenant scope.
    pgvector_ready = False
    try:
        from core.embeddings import embed_one  # noqa: F401

        pgvector_ready = True
    except (ImportError, RuntimeError, ValueError) as exc:
        notes.append(f"pgvector/BGE fallback unavailable ({type(exc).__name__}).")

    if ragflow_configured and ragflow_reachable:
        effective_mode = "ragflow"
    elif pgvector_ready:
        effective_mode = "pgvector"
        notes.append("RAGFlow down — serving via pgvector fallback.")
    else:
        effective_mode = "keyword"
        notes.append(
            "Neither RAGFlow nor pgvector are ready — using keyword + "
            "filename fallback only. Retrieval quality is limited."
        )

    # S0-07 (PR-4 2026-04-24): surface the last gold-corpus eval score
    # so ops + Codex can confirm retrieval is above the 4.6/5 floor
    # without having to invoke the script manually. The file is
    # written by `scripts/rag_eval.py --output` on every run; absence
    # means "no eval has run against this deploy yet" — not a failure
    # condition for the probe itself, just an honest datapoint.
    #
    # Codex PR #304 P2 review: keep the shape stable across first-run +
    # read failures — always include ran_at / overall_score /
    # per_modality_score / gate_passes, using nulls / empty dict.
    # CodeQL /health leak review: never echo the exception body into
    # the public note — use a stable category string so ops know which
    # failure class fired without leaking paths or tracebacks.
    last_eval: dict[str, object] = {
        "ran_at": None,
        "overall_score": None,
        "per_modality_score": {},
        "gate_passes": None,
    }
    try:
        import json as _json
        import os as _os
        from pathlib import Path as _Path

        _default_eval_path = "/tmp/rag_eval_latest.json"  # noqa: S108  # nosec B108 — admin-configurable via AGENTICORG_RAG_EVAL_REPORT
        eval_path = _Path(_os.environ.get("AGENTICORG_RAG_EVAL_REPORT", _default_eval_path))
        if eval_path.exists():
            with eval_path.open("r", encoding="utf-8") as fh:
                data = _json.load(fh)
            last_eval = {
                "ran_at": data.get("ran_at") or eval_path.stat().st_mtime,
                "overall_score": data.get("overall_score"),
                "per_modality_score": data.get("per_modality_score") or {},
                "gate_passes": data.get("gate_passes"),
            }
    except (FileNotFoundError, PermissionError):
        notes.append("Could not read last eval report: file access failed.")
    except (ValueError, TypeError):
        # JSONDecodeError is a ValueError; malformed payload shouldn't
        # leak path info to an unauthenticated probe.
        notes.append("Could not read last eval report: malformed payload.")
    except OSError:
        notes.append("Could not read last eval report: I/O error.")

    return {
        "ragflow_configured": ragflow_configured,
        "ragflow_reachable": ragflow_reachable,
        "pgvector_ready": pgvector_ready,
        "effective_mode": effective_mode,
        "last_eval": last_eval,
        "quality_floor": 4.6,
        "notes": notes,
    }


@router.get("/knowledge/stats", response_model=StatsResponse)
@route_meta(
    auth_required=True,
    tenant_required=True,
    scope="knowledge.sensitive.stats",
    rate_limit="standard",
    idempotency="read-only",
    audit_event="knowledge.stats",
)
async def knowledge_stats(tenant_id: str = Depends(get_current_tenant)):
    """Return aggregate stats about the knowledge base.

    TC_007/TC_008: previously reported ``total_chunks=0`` unconditionally
    and computed ``index_size_mb`` from a sum of raw file sizes. Now:
      - total_chunks: RAGFlow dataset stats when reachable, else a
        Postgres COUNT of knowledge_documents with embeddings.
      - index_size_mb: RAGFlow-reported index size when available, else
        the file-size sum as a lower-bound estimate.
    Both values are labelled with `source` in debug logs so operators
    can see which path answered.
    """
    docs: list[dict[str, Any]] = []

    if _ragflow_available() and await _ragflow_allowed(tenant_id):
        try:
            docs = await _ragflow_list(tenant_id)
        except _RAGFLOW_ERRORS as exc:
            logger.debug("ragflow_stats_failed", error=str(exc))

    if not docs:
        try:
            docs = await _db_list_docs(tenant_id)
        except _DB_READ_ERRORS as exc:
            logger.debug("db_stats_failed", error=str(exc))

    chunk_count = 0
    index_size_bytes = 0
    stats_source = "fallback"

    # Prefer real RAGFlow metrics when the service is up.
    if _ragflow_available() and await _ragflow_allowed(tenant_id):
        stats = await _ragflow_dataset_stats(tenant_id)
        if stats is not None:
            chunk_count = stats["chunk_count"]
            index_size_bytes = stats["index_size_bytes"]
            stats_source = "ragflow"

    # Postgres fallback — count embedded knowledge_documents rows.
    if chunk_count == 0:
        chunk_count = await _db_chunk_count(tenant_id)
        if chunk_count:
            stats_source = "postgres"

    # Index-size fallback: if RAGFlow didn't provide one, use the sum of
    # raw file sizes as a lower-bound estimate. Better than the old hard
    # zero, explicitly labelled as "file bytes, not index bytes" in the
    # log trail.
    if index_size_bytes == 0:
        index_size_bytes = sum(d.get("size_bytes", d.get("size", 0)) for d in docs)

    logger.debug(
        "knowledge_stats",
        tenant_id=tenant_id,
        source=stats_source,
        total_documents=len(docs),
        total_chunks=chunk_count,
        index_size_bytes=index_size_bytes,
    )
    return StatsResponse(
        total_documents=len(docs),
        total_chunks=chunk_count,
        index_size_mb=round(index_size_bytes / (1024 * 1024), 2),
    )
