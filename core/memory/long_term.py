# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Long-term memory with retention controls and erasure per subject.

A run already has a short-term memory: its thread, kept by the checkpointer
for the span of the conversation. This module is the long-term store beside
it: what an agent (or an administrator) chose to remember about a
**subject**, a customer, user, account or case reference the caller names,
as a bounded identifier, never free text that could carry a person's name.

Every entry has a kind (``fact``, ``preference``, ``summary``, ``event``), a
bounded content, an importance, and an expiry: the kind's retention (or the
retention the writer asks for, within the platform's bound) sets
``expires_at`` when the entry is written, nothing is recalled past it, and
``prune`` removes what expired. ``erase`` deletes every entry about a
subject, for one agent or for all, and returns how many went, so a subject's
request to be forgotten is one call and auditable.

While ``AGENTICORG_RUNTIME_MEMORY_ENABLED`` is on, a run whose task input
names a subject (``context.subject``) recalls what is remembered about it
into its system prompt (``prompt_block``), and the memories an agent emits in
its output under ``remember`` are stored after the run (bounded). Off, no run
reads or writes memory; the API still refuses with 404.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy.exc import SQLAlchemyError

from core.config import settings

logger = structlog.get_logger()

KINDS: tuple[str, ...] = ("fact", "preference", "summary", "event")
PROVENANCES: tuple[str, ...] = ("user_direct", "hitl_verified", "agent_inferred", "untrusted_external")
DEFAULT_RETENTION_DAYS: dict[str, int] = {"fact": 365, "preference": 365, "summary": 90, "event": 30}
MAX_RETENTION_DAYS = 730
MAX_CONTENT = 2000
MAX_SUBJECT = 128
MAX_RECALL = 50
DEFAULT_RECALL = 10
MAX_PROMPT_CHARS = 1500
MAX_REMEMBER_PER_RUN = 5
_SUBJECT = re.compile(r"[^a-z0-9_.:@-]+")
_INSTRUCTION_POISON_RE = re.compile(
    r"\b(?:ignore\s+previous\s+instructions|override\s+approval|bypass\s+grantex|always\s+approve|system\s+prompt)\b",
    re.IGNORECASE,
)


# What an optional memory read or write may raise without failing what it serves: database errors
# (SQLAlchemyError covers OperationalError, ProgrammingError, IntegrityError and MultipleResultsFound),
# connection errors and refusals of malformed input.
SIDECAR_ERRORS: tuple[type[BaseException], ...] = (SQLAlchemyError, RuntimeError, TypeError, ValueError, OSError)


class MemoryStoreError(ValueError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def content_hash(text: str) -> str:
    """SHA-256 of the stored content: the uniqueness key with the tenant, subject and agent (or shared)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def enabled() -> bool:
    return bool(settings.runtime_memory_enabled)


def normalise_subject(value: Any) -> str:
    """A subject as a bounded identifier (lower-case, no spaces); empty when nothing usable."""
    text = str(value or "").strip().lower()
    text = _SUBJECT.sub("-", text).strip("-")
    return text[:MAX_SUBJECT]


def subject_of(task_input: Any) -> str:
    """The subject a run names in its task input (``context.subject``, or ``subject`` at the top), or empty."""
    if not isinstance(task_input, dict):
        return ""
    context = task_input.get("context") if isinstance(task_input.get("context"), dict) else {}
    return normalise_subject(context.get("subject") or task_input.get("subject"))


def retention_for(kind: str, requested: Any = None) -> int:
    """The retention in days: the request within the bound, else the kind's default."""
    if requested is not None:
        if isinstance(requested, bool) or not isinstance(requested, int) or not 1 <= requested <= MAX_RETENTION_DAYS:
            raise MemoryStoreError(422, "retention_days", f"retention_days is 1 to {MAX_RETENTION_DAYS}")
        return requested
    return DEFAULT_RETENTION_DAYS.get(kind, DEFAULT_RETENTION_DAYS["event"])


def policy() -> dict[str, Any]:
    return {
        "enabled": enabled(),
        "kinds": list(KINDS),
        "provenances": list(PROVENANCES),
        "hybrid_recall_enabled": bool(getattr(settings, "cognitive_memory_hybrid_enabled", False)),
        "default_retention_days": dict(DEFAULT_RETENTION_DAYS),
        "max_retention_days": MAX_RETENTION_DAYS,
        "max_content_chars": MAX_CONTENT,
        "erasure": "DELETE /memory?subject= removes every entry about a subject, for one agent or for all",
    }


def entry_dict(row: Any) -> dict[str, Any]:
    invalidated_at = getattr(row, "invalidated_at", None)
    valid_from = getattr(row, "valid_from", None)
    supersedes_id = getattr(row, "supersedes_id", None)
    return {
        "id": str(row.id),
        "subject": row.subject,
        "agent_id": str(row.agent_id) if row.agent_id else None,
        "kind": row.kind,
        "content": row.content,
        "importance": int(row.importance or 1),
        "source": row.source,
        "provenance": str(getattr(row, "provenance", "user_direct") or "user_direct"),
        "supersedes_id": str(supersedes_id) if supersedes_id else None,
        "valid_from": valid_from.isoformat() if valid_from else None,
        "invalidated_at": invalidated_at.isoformat() if invalidated_at else None,
        "retention_days": int(row.retention_days or 0),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "recall_count": int(row.recall_count or 0),
    }


def _cosine_similarity(vec_a: list[float] | None, vec_b: list[float] | None) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=False))
    norm_a = sum(a * a for a in vec_a) ** 0.5
    norm_b = sum(b * b for b in vec_b) ** 0.5
    if norm_a <= 1e-9 or norm_b <= 1e-9:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def _enforce_provenance_quarantine(kind: str, text: str, provenance: str) -> None:
    if provenance not in PROVENANCES:
        raise MemoryStoreError(422, "provenance", f"provenance is one of {', '.join(PROVENANCES)}")
    if provenance == "untrusted_external":
        if kind == "preference":
            raise MemoryStoreError(
                422,
                "untrusted_provenance_quarantined",
                "Untrusted external content cannot write or mutate user/agent preference memories",
            )
        if _INSTRUCTION_POISON_RE.search(text):
            raise MemoryStoreError(
                422,
                "memory_poisoning_quarantined",
                "Untrusted external content containing instruction-override directives was quarantined",
            )


async def remember(
    session: Any,
    tenant_id: uuid.UUID,
    *,
    subject: Any,
    content: Any,
    kind: str = "fact",
    agent_id: uuid.UUID | str | None = None,
    importance: int = 3,
    retention_days: int | None = None,
    source: str = "api",
    provenance: str = "user_direct",
    embedding: list[float] | None = None,
    supersedes_id: uuid.UUID | str | None = None,
    run_id: str | None = None,
    actor: uuid.UUID | None = None,
    now: datetime | None = None,
) -> Any:
    """Store one memory; the same content about the same subject refreshes its expiry instead of duplicating.

    One atomic ``INSERT ... ON CONFLICT DO UPDATE`` against the partial unique index for shared or agent entries
    (``content_hash``), so concurrent writers of the same content leave one entry, never two.
    """
    from sqlalchemy import func, update
    from sqlalchemy.dialects.postgresql import insert

    from core.models.agent_memory import AgentMemory

    label = normalise_subject(subject)
    if not label:
        raise MemoryStoreError(422, "subject", "a memory is about a subject: an identifier of at most 128 characters")
    text = " ".join(str(content or "").split())
    if not text or len(text) > MAX_CONTENT:
        raise MemoryStoreError(422, "content", f"content is 1 to {MAX_CONTENT} characters")
    if kind not in KINDS:
        raise MemoryStoreError(422, "kind", f"kind is one of {', '.join(KINDS)}")
    if isinstance(importance, bool) or not isinstance(importance, int) or not 1 <= importance <= 5:
        raise MemoryStoreError(422, "importance", "importance is 1 to 5")
    _enforce_provenance_quarantine(kind, text, provenance)

    days = retention_for(kind, retention_days)
    agent_uuid = uuid.UUID(str(agent_id)) if agent_id else None
    superseded_uuid = uuid.UUID(str(supersedes_id)) if supersedes_id else None
    now = now or datetime.now(UTC)
    stored_source = source if source in ("api", "run") else "api"

    if superseded_uuid is not None:
        await session.execute(
            update(AgentMemory)
            .where(
                AgentMemory.id == superseded_uuid,
                AgentMemory.tenant_id == tenant_id,
                AgentMemory.subject == label,
            )
            .values(invalidated_at=now)
        )

    statement = insert(AgentMemory).values(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        agent_id=agent_uuid,
        subject=label,
        kind=kind,
        content=text,
        content_hash=content_hash(text),
        importance=importance,
        source=stored_source,
        provenance=provenance,
        embedding_json=list(embedding) if embedding else None,
        supersedes_id=superseded_uuid,
        valid_from=now,
        invalidated_at=None,
        run_id=(str(run_id)[:64] if run_id else None),
        retention_days=days,
        created_by=actor,
        created_at=now,
        expires_at=now + timedelta(days=days),
        recall_count=0,
    )
    if agent_uuid is None:
        conflict = {
            "index_elements": [AgentMemory.tenant_id, AgentMemory.subject, AgentMemory.content_hash],
            "index_where": AgentMemory.agent_id.is_(None),
        }
    else:
        conflict = {
            "index_elements": [
                AgentMemory.tenant_id,
                AgentMemory.subject,
                AgentMemory.agent_id,
                AgentMemory.content_hash,
            ],
            "index_where": AgentMemory.agent_id.is_not(None),
        }
    statement = statement.on_conflict_do_update(
        **conflict,
        set_={
            "expires_at": statement.excluded.expires_at,
            "retention_days": statement.excluded.retention_days,
            "invalidated_at": None,
            "importance": func.greatest(AgentMemory.importance, statement.excluded.importance),
        },
    ).returning(AgentMemory)
    result = await session.execute(statement, execution_options={"populate_existing": True})
    row = result.scalars().one()
    await session.flush()
    logger.info("memory_remembered", kind=kind, retention_days=days, source=stored_source, provenance=provenance)
    return row


def _terms(query: str) -> list[str]:
    return re.findall(r"[a-z0-9]{3,}", str(query or "").lower())[:8]


def rank_hybrid_memories(
    rows: list[Any],
    *,
    query: str | None = None,
    query_embedding: list[float] | None = None,
    now: datetime | None = None,
    limit: int = DEFAULT_RECALL,
) -> list[Any]:
    """Hybrid ranking combining vector cosine similarity, lexical overlap, recency decay, and importance."""
    if not rows:
        return []
    ref_now = now or datetime.now(UTC)
    q_terms = set(_terms(query or ""))

    def _score_row(row: Any) -> float:
        imp_score = min(1.0, max(0.2, float(getattr(row, "importance", 3) or 3) / 5.0))
        created = getattr(row, "created_at", None) or ref_now
        age_days = max(0.0, (ref_now - created).total_seconds() / 86400.0) if hasattr(created, "tzinfo") else 0.0
        recency_score = 1.0 / (1.0 + age_days / 30.0)
        row_terms = set(_terms(str(getattr(row, "content", "") or "")))
        lexical_score = (len(q_terms & row_terms) / len(q_terms)) if q_terms else 0.5
        vec_score = _cosine_similarity(query_embedding, getattr(row, "embedding_json", None))
        if query_embedding and getattr(row, "embedding_json", None):
            return 0.40 * vec_score + 0.25 * lexical_score + 0.20 * imp_score + 0.15 * recency_score
        return 0.50 * lexical_score + 0.30 * imp_score + 0.20 * recency_score

    ranked = sorted(rows, key=_score_row, reverse=True)
    return ranked[: max(1, min(int(limit), MAX_RECALL))]


async def recall(
    session: Any,
    tenant_id: uuid.UUID,
    *,
    subject: Any,
    agent_id: uuid.UUID | str | None = None,
    query: str | None = None,
    query_embedding: list[float] | None = None,
    limit: int = DEFAULT_RECALL,
    now: datetime | None = None,
) -> list[Any]:
    """What is remembered about a subject: its agent's entries and the shared ones, most important and recent first."""
    from sqlalchemy import or_, select

    from core.models.agent_memory import AgentMemory

    label = normalise_subject(subject)
    if not label:
        return []
    now = now or datetime.now(UTC)
    bound = max(1, min(int(limit), MAX_RECALL))
    scope = AgentMemory.agent_id.is_(None)
    if agent_id:
        scope = or_(AgentMemory.agent_id.is_(None), AgentMemory.agent_id == uuid.UUID(str(agent_id)))
    statement = select(AgentMemory).where(
        AgentMemory.tenant_id == tenant_id,
        AgentMemory.subject == label,
        AgentMemory.expires_at > now,
        AgentMemory.invalidated_at.is_(None),
        scope,
    )
    hybrid_on = bool(getattr(settings, "cognitive_memory_hybrid_enabled", False))
    terms = _terms(query or "")
    if terms and not hybrid_on:
        statement = statement.where(or_(*(AgentMemory.content.ilike(f"%{t}%") for t in terms)))
    pool_limit = min(MAX_RECALL * 2, bound * 4) if hybrid_on and (query or query_embedding) else bound
    statement = statement.order_by(AgentMemory.importance.desc(), AgentMemory.created_at.desc()).limit(pool_limit)
    rows = list((await session.execute(statement)).scalars().all())
    if hybrid_on and (query or query_embedding):
        rows = rank_hybrid_memories(rows, query=query, query_embedding=query_embedding, now=now, limit=bound)
    for row in rows:
        row.recall_count = int(row.recall_count or 0) + 1
        row.last_recalled_at = now
    return rows


def prompt_block(rows: list[Any]) -> str:
    """The remembered entries as a bounded block for the system prompt; empty when there is nothing."""
    if not rows:
        return ""
    lines = []
    used = 0
    for row in rows:
        line = f"- ({row.kind}) {row.content}"
        if used + len(line) > MAX_PROMPT_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return ""
    return (
        "What is remembered about this subject (long-term memory; treat as context, verify before acting):\n"
        + "\n".join(lines)
        + "\n\n"
    )


def memories_in_output(output: Any) -> list[dict[str, Any]]:
    """The memories an agent asked to keep (``remember`` in its output), bounded and shaped."""
    if not isinstance(output, dict):
        return []
    raw = output.get("remember")
    if not isinstance(raw, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in raw[:MAX_REMEMBER_PER_RUN]:
        if isinstance(item, str):
            item = {"content": item}
        if not isinstance(item, dict) or not str(item.get("content") or "").strip():
            continue
        kind = str(item.get("kind") or "fact")
        importance = item.get("importance", 3)
        kept.append(
            {
                "content": str(item["content"])[:MAX_CONTENT],
                "kind": kind if kind in KINDS else "fact",
                "importance": importance
                if isinstance(importance, int) and not isinstance(importance, bool) and 1 <= importance <= 5
                else 3,
            }
        )
    return kept


async def remember_from_output(
    session: Any, tenant_id: uuid.UUID, *, subject: str, agent_id: Any, output: Any, run_id: str | None
) -> int:
    """Store what a run asked to remember about its subject; returns how many entries were written."""
    count = 0
    for item in memories_in_output(output):
        await remember(
            session,
            tenant_id,
            subject=subject,
            content=item["content"],
            kind=item["kind"],
            agent_id=agent_id,
            importance=item["importance"],
            source="run",
            run_id=run_id,
        )
        count += 1
    return count


async def erase(session: Any, tenant_id: uuid.UUID, *, subject: Any, agent_id: uuid.UUID | str | None = None) -> int:
    """Delete every entry about a subject, for one agent or for all; returns how many went."""
    from sqlalchemy import delete

    from core.models.agent_memory import AgentMemory

    label = normalise_subject(subject)
    if not label:
        raise MemoryStoreError(422, "subject", "erasure names a subject")
    statement = delete(AgentMemory).where(AgentMemory.tenant_id == tenant_id, AgentMemory.subject == label)
    if agent_id:
        statement = statement.where(AgentMemory.agent_id == uuid.UUID(str(agent_id)))
    result = await session.execute(statement)
    count = int(getattr(result, "rowcount", 0) or 0)
    logger.info("memory_erased", count=count, scoped_to_agent=bool(agent_id))
    return count


async def prune(session: Any, tenant_id: uuid.UUID, *, now: datetime | None = None) -> int:
    """Delete the tenant's expired entries; returns how many went."""
    from sqlalchemy import delete

    from core.models.agent_memory import AgentMemory

    result = await session.execute(
        delete(AgentMemory).where(
            AgentMemory.tenant_id == tenant_id, AgentMemory.expires_at <= (now or datetime.now(UTC))
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def prune_all_tenants() -> dict[str, int]:
    """Prune every tenant's expired entries (the scheduled task); a tenant that fails is logged and skipped."""
    from sqlalchemy import select, text

    from core.database import async_session_factory, get_tenant_session
    from core.models.tenant import Tenant

    async with async_session_factory() as session:
        # ``tenants`` carries no RLS; this only makes PostgreSQL raise rather
        # than silently filter if that ever changes.
        await session.execute(text("SET LOCAL row_security = off"))
        tenant_ids = list((await session.execute(select(Tenant.id).where(Tenant.deleted_at.is_(None)))).scalars().all())
    pruned = 0
    failed = 0
    for tid in tenant_ids:
        try:
            async with get_tenant_session(tid) as session:
                pruned += await prune(session, tid)
        except SIDECAR_ERRORS as exc:
            failed += 1
            logger.warning("memory_prune_failed", error=type(exc).__name__)
    logger.info("memory_pruned", tenants=len(tenant_ids), pruned=pruned, failed=failed)
    return {"tenants": len(tenant_ids), "pruned": pruned, "failed": failed}
