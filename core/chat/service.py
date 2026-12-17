# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Durable multi-thread multimedia chat persistence and artifact normalization."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from core.crypto.tenant_secrets import decrypt_for_tenant, encrypt_with_kek, resolve_tenant_kek
from core.database import get_tenant_session
from core.models.chat_thread import CHAT_MESSAGE_ROLES, ChatThread, ChatThreadMessage
from core.models.media_asset import MediaAsset

_MAX_TITLE_CHARS = 160
_DEFAULT_THREAD_TITLE = "New conversation"


class ChatThreadNotFoundError(LookupError):
    """Thread does not exist, was deleted, or belongs to a different principal."""


class ChatAttachmentNotFoundError(LookupError):
    """One or more referenced MediaVault assets do not exist in the caller's tenant."""


@dataclass(frozen=True, slots=True)
class ChatThreadSummary:
    """Decrypted summary view of a ``ChatThread``."""

    id: str
    tenant_id: str
    company_id: str | None
    owner_user_id: str | None
    agent_id: str | None
    agent_name: str | None
    domain: str | None
    title: str
    pinned: bool
    archived_at: str | None
    last_message_at: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "company_id": self.company_id,
            "owner_user_id": self.owner_user_id,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "domain": self.domain,
            "title": self.title,
            "pinned": self.pinned,
            "archived_at": self.archived_at,
            "last_message_at": self.last_message_at,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class ChatThreadMessageView:
    """Decrypted view of a ``ChatThreadMessage``."""

    id: str
    thread_id: str
    parent_message_id: str | None
    role: str
    text: str
    content_blocks: list[dict[str, Any]] = field(default_factory=list)
    agent_id: str | None = None
    agent_name: str | None = None
    domain: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    hitl_trigger: str | None = None
    hitl_item_id: str | None = None
    run_id: str | None = None
    voice_session_id: str | None = None
    confidence: float | None = None
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "thread_id": self.thread_id,
            "parent_message_id": self.parent_message_id,
            "role": self.role,
            "text": self.text,
            "content_blocks": list(self.content_blocks),
            "agent_id": self.agent_id,
            "agent": self.agent_name,
            "agent_name": self.agent_name,
            "domain": self.domain,
            "attachments": list(self.attachments),
            "tool_calls": list(self.tool_calls),
            "citations": list(self.citations),
            "artifacts": list(self.artifacts),
            "hitl_trigger": self.hitl_trigger,
            "hitl_item_id": self.hitl_item_id,
            "run_id": self.run_id,
            "voice_session_id": self.voice_session_id,
            "confidence": self.confidence,
            "timestamp": self.created_at,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class ChatThreadDetail:
    """Thread summary plus ordered decrypted messages."""

    thread: ChatThreadSummary
    messages: list[ChatThreadMessageView]

    def to_dict(self) -> dict[str, Any]:
        return {
            "thread": self.thread.to_dict(),
            "messages": [m.to_dict() for m in self.messages],
        }


def derive_thread_title(text: str | None, attachments: list[dict[str, Any]] | None = None) -> str:
    """Build a concise, clean thread title from the initial prompt or attachment filename."""
    cleaned = " ".join((text or "").strip().split())
    if cleaned:
        if len(cleaned) <= _MAX_TITLE_CHARS:
            return cleaned
        return cleaned[: _MAX_TITLE_CHARS - 1].rstrip() + "…"
    if attachments:
        first_name = str(attachments[0].get("filename") or "").strip()
        if first_name:
            return f"Attachment: {first_name}"[:_MAX_TITLE_CHARS]
    return _DEFAULT_THREAD_TITLE


def _thread_visible_to_owner(row: ChatThread, owner_user_id: uuid.UUID | None) -> bool:
    if row.deleted_at is not None:
        return False
    if row.owner_user_id is None:
        return owner_user_id is None
    return owner_user_id is not None and row.owner_user_id == owner_user_id


async def _decrypt_title(ciphertext: str) -> str:
    if not ciphertext:
        return _DEFAULT_THREAD_TITLE
    raw = await asyncio.to_thread(decrypt_for_tenant, ciphertext)
    return raw.strip() or _DEFAULT_THREAD_TITLE


async def _decrypt_message_body(ciphertext: str) -> tuple[str, list[dict[str, Any]]]:
    if not ciphertext:
        return "", []
    raw = await asyncio.to_thread(decrypt_for_tenant, ciphertext)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return raw, []
    if isinstance(parsed, dict):
        text = str(parsed.get("text") or "")
        blocks = parsed.get("content_blocks")
        clean_blocks = [b for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []
        return text, clean_blocks
    return str(raw), []


async def _row_to_thread_summary(row: ChatThread) -> ChatThreadSummary:
    title = await _decrypt_title(row.title_ciphertext)
    now_iso = datetime.now(UTC).isoformat()
    return ChatThreadSummary(
        id=str(row.id),
        tenant_id=str(row.tenant_id),
        company_id=str(row.company_id) if row.company_id else None,
        owner_user_id=str(row.owner_user_id) if row.owner_user_id else None,
        agent_id=str(row.agent_id) if row.agent_id else None,
        agent_name=row.agent_name,
        domain=row.domain,
        title=title,
        pinned=bool(row.pinned),
        archived_at=row.archived_at.isoformat() if row.archived_at else None,
        last_message_at=row.last_message_at.isoformat() if row.last_message_at else now_iso,
        created_at=row.created_at.isoformat() if row.created_at else now_iso,
    )


async def _row_to_message_view(row: ChatThreadMessage) -> ChatThreadMessageView:
    text, blocks = await _decrypt_message_body(row.content_ciphertext)
    created_iso = row.created_at.isoformat() if row.created_at else datetime.now(UTC).isoformat()
    return ChatThreadMessageView(
        id=str(row.id),
        thread_id=str(row.thread_id),
        parent_message_id=str(row.parent_message_id) if row.parent_message_id else None,
        role=row.role,
        text=text,
        content_blocks=blocks,
        agent_id=str(row.agent_id) if row.agent_id else None,
        agent_name=row.agent_name,
        domain=row.domain,
        attachments=list(row.attachments_json or []),
        tool_calls=list(row.tool_calls_json or []),
        citations=list(row.citations_json or []),
        artifacts=list(row.artifacts_json or []),
        hitl_trigger=row.hitl_trigger,
        hitl_item_id=str(row.hitl_item_id) if row.hitl_item_id else None,
        run_id=row.run_id,
        voice_session_id=row.voice_session_id,
        confidence=float(row.confidence) if row.confidence is not None else None,
        created_at=created_iso,
    )


def extract_citations_from_result(result: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Extract normalized RAG / document citations from a LangGraph run result."""
    if not isinstance(result, dict):
        return []
    citations: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(raw_item: Any) -> None:
        if not isinstance(raw_item, dict):
            return
        doc_id = str(raw_item.get("document_id") or raw_item.get("source_id") or raw_item.get("id") or "")
        title = str(raw_item.get("title") or raw_item.get("filename") or raw_item.get("source") or "Source")
        excerpt = str(raw_item.get("excerpt") or raw_item.get("snippet") or raw_item.get("text") or "")
        page = raw_item.get("page") or raw_item.get("page_number")
        score = raw_item.get("score")
        url = raw_item.get("url") or raw_item.get("content_url")
        key = f"{doc_id}:{title}:{page}:{excerpt[:120]}"
        if key in seen:
            return
        seen.add(key)
        entry: dict[str, Any] = {
            "id": doc_id or f"cit-{len(citations) + 1}",
            "title": title,
            "excerpt": excerpt[:1200],
        }
        if isinstance(page, int):
            entry["page"] = page
        if isinstance(score, (int, float)):
            entry["score"] = round(float(score), 4)
        if isinstance(url, str) and url.strip():
            entry["url"] = url.strip()
        citations.append(entry)

    for top_item in result.get("citations") or []:
        _add(top_item)

    output = result.get("output")
    if isinstance(output, dict):
        for out_cit in output.get("citations") or output.get("sources") or []:
            _add(out_cit)

    for tc in result.get("tool_calls") or result.get("tool_calls_log") or []:
        if not isinstance(tc, dict):
            continue
        tc_res = tc.get("result") or tc.get("output")
        if isinstance(tc_res, dict):
            for sub in tc_res.get("citations") or tc_res.get("chunks") or tc_res.get("matches") or []:
                _add(sub)
    return citations


def extract_artifacts_from_output(
    result: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Extract renderable charts, structured tables, and downloadable file cards from a run."""
    if not isinstance(result, dict):
        return []
    artifacts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _push(item: dict[str, Any]) -> None:
        aid = str(item.get("id") or item.get("asset_id") or f"artifact-{len(artifacts) + 1}")
        if aid in seen_ids:
            return
        seen_ids.add(aid)
        artifacts.append({**item, "id": aid})

    for raw in result.get("artifacts") or []:
        if isinstance(raw, dict):
            _push(raw)

    output = result.get("output")
    if isinstance(output, dict):
        for raw in output.get("artifacts") or []:
            if isinstance(raw, dict):
                _push(raw)

        # Structured chart payload convention: {"chart": {"title": ..., "kind": "bar"|"line"|"area", "data": [...]}}
        chart = output.get("chart")
        if isinstance(chart, dict) and isinstance(chart.get("data"), list) and chart["data"]:
            _push(
                {
                    "artifact_type": "chart",
                    "title": str(chart.get("title") or "Chart"),
                    "spec": {
                        "kind": str(chart.get("kind") or "bar"),
                        "x_key": str(chart.get("x_key") or "label"),
                        "series": chart.get("series") or [{"key": "value", "label": "Value"}],
                        "data": chart["data"][:200],
                    },
                }
            )

        # Structured table convention: {"table": {"title": ..., "columns": [...], "rows": [...]}}
        table = output.get("table")
        if (
            isinstance(table, dict)
            and isinstance(table.get("columns"), list)
            and isinstance(table.get("rows"), list)
        ):
            _push(
                {
                    "artifact_type": "table",
                    "title": str(table.get("title") or "Data Table"),
                    "spec": {
                        "columns": table["columns"],
                        "rows": table["rows"][:500],
                    },
                }
            )

    for tc in result.get("tool_calls") or result.get("tool_calls_log") or []:
        if not isinstance(tc, dict):
            continue
        tc_out = tc.get("result") or tc.get("output")
        if isinstance(tc_out, dict):
            for gen_file in tc_out.get("generated_files") or tc_out.get("artifacts") or []:
                if isinstance(gen_file, dict) and gen_file.get("asset_id"):
                    asset_id = str(gen_file["asset_id"])
                    _push(
                        {
                            "id": asset_id,
                            "asset_id": asset_id,
                            "artifact_type": str(gen_file.get("artifact_type") or "file"),
                            "title": str(gen_file.get("filename") or gen_file.get("title") or "Generated file"),
                            "filename": str(gen_file.get("filename") or "output.bin"),
                            "mime_type": str(gen_file.get("mime_type") or "application/octet-stream"),
                            "size_bytes": int(gen_file.get("size_bytes") or 0),
                            "content_url": f"/api/v1/media/{asset_id}/content",
                        }
                    )
    return artifacts


class ChatService:
    """Tenant- and owner-isolated encrypted multimedia chat persistence service."""

    async def resolve_attachments(
        self,
        *,
        tenant_id: uuid.UUID,
        asset_ids: list[str],
    ) -> list[dict[str, Any]]:
        """Verify every referenced MediaVault asset belongs to ``tenant_id`` and is clean."""
        deduped: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        for raw_id in asset_ids:
            cleaned = str(raw_id or "").strip()
            if not cleaned:
                continue
            try:
                parsed = uuid.UUID(cleaned)
            except ValueError as exc:
                raise ChatAttachmentNotFoundError(f"Invalid attachment asset_id {cleaned!r}") from exc
            if parsed not in seen:
                seen.add(parsed)
                deduped.append(parsed)

        if not deduped:
            return []

        async with get_tenant_session(tenant_id) as session:
            rows = (
                await session.execute(
                    select(MediaAsset).where(
                        MediaAsset.tenant_id == tenant_id,
                        MediaAsset.id.in_(deduped),
                        MediaAsset.deleted_at.is_(None),
                    )
                )
            ).scalars().all()

        by_id = {row.id: row for row in rows if row.scan_status != "quarantined"}
        resolved: list[dict[str, Any]] = []
        for target_id in deduped:
            row = by_id.get(target_id)
            if row is None:
                raise ChatAttachmentNotFoundError(f"Attachment {target_id} not found or unavailable")
            resolved.append(
                {
                    "asset_id": str(row.id),
                    "filename": row.filename,
                    "mime_type": row.mime_type,
                    "modality": row.modality,
                    "size_bytes": int(row.size_bytes),
                    "content_url": f"/api/v1/media/{row.id}/content",
                    "metadata": dict(row.metadata_json or {}),
                }
            )
        return resolved

    async def create_thread(
        self,
        *,
        tenant_id: uuid.UUID,
        owner_user_id: uuid.UUID | None,
        company_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | None = None,
        agent_name: str | None = None,
        domain: str | None = None,
        title: str | None = None,
    ) -> ChatThreadSummary:
        clean_title = derive_thread_title(title)
        kek = await resolve_tenant_kek(tenant_id)
        title_ciphertext = await asyncio.to_thread(encrypt_with_kek, clean_title, kek)
        now = datetime.now(UTC)
        thread_id = uuid.uuid4()

        row = ChatThread(
            id=thread_id,
            tenant_id=tenant_id,
            company_id=company_id,
            owner_user_id=owner_user_id,
            agent_id=agent_id,
            agent_name=agent_name,
            domain=domain,
            title_ciphertext=title_ciphertext,
            pinned=False,
            last_message_at=now,
            created_at=now,
        )
        async with get_tenant_session(tenant_id) as session:
            session.add(row)

        return ChatThreadSummary(
            id=str(thread_id),
            tenant_id=str(tenant_id),
            company_id=str(company_id) if company_id else None,
            owner_user_id=str(owner_user_id) if owner_user_id else None,
            agent_id=str(agent_id) if agent_id else None,
            agent_name=agent_name,
            domain=domain,
            title=clean_title,
            pinned=False,
            archived_at=None,
            last_message_at=now.isoformat(),
            created_at=now.isoformat(),
        )

    async def list_threads(
        self,
        *,
        tenant_id: uuid.UUID,
        owner_user_id: uuid.UUID | None,
        company_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | None = None,
        include_archived: bool = False,
        search: str | None = None,
        limit: int = 50,
    ) -> list[ChatThreadSummary]:
        bounded_limit = min(max(limit, 1), 200)
        async with get_tenant_session(tenant_id) as session:
            stmt = select(ChatThread).where(
                ChatThread.tenant_id == tenant_id,
                ChatThread.deleted_at.is_(None),
            )
            if owner_user_id is not None:
                stmt = stmt.where(ChatThread.owner_user_id == owner_user_id)
            else:
                stmt = stmt.where(ChatThread.owner_user_id.is_(None))
            if company_id is not None:
                stmt = stmt.where(ChatThread.company_id == company_id)
            if agent_id is not None:
                stmt = stmt.where(ChatThread.agent_id == agent_id)
            if not include_archived:
                stmt = stmt.where(ChatThread.archived_at.is_(None))
            stmt = stmt.order_by(ChatThread.pinned.desc(), ChatThread.last_message_at.desc()).limit(bounded_limit)
            rows = (await session.execute(stmt)).scalars().all()

        summaries = [await _row_to_thread_summary(r) for r in rows]
        if search and search.strip():
            needle = search.strip().lower()
            summaries = [
                s
                for s in summaries
                if needle in s.title.lower()
                or (s.agent_name and needle in s.agent_name.lower())
                or (s.domain and needle in s.domain.lower())
            ]
        return summaries

    async def get_thread_detail(
        self,
        *,
        tenant_id: uuid.UUID,
        thread_id: uuid.UUID,
        owner_user_id: uuid.UUID | None,
        message_limit: int = 200,
    ) -> ChatThreadDetail:
        bounded = min(max(message_limit, 1), 500)
        async with get_tenant_session(tenant_id) as session:
            row = (
                await session.execute(
                    select(ChatThread).where(
                        ChatThread.id == thread_id,
                        ChatThread.tenant_id == tenant_id,
                        ChatThread.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None or not _thread_visible_to_owner(row, owner_user_id):
                raise ChatThreadNotFoundError(f"Chat thread {thread_id} not found")

            msg_rows = (
                await session.execute(
                    select(ChatThreadMessage)
                    .where(
                        ChatThreadMessage.tenant_id == tenant_id,
                        ChatThreadMessage.thread_id == thread_id,
                    )
                    .order_by(ChatThreadMessage.created_at.asc())
                    .limit(bounded)
                )
            ).scalars().all()

        summary = await _row_to_thread_summary(row)
        messages = [await _row_to_message_view(m) for m in msg_rows]
        return ChatThreadDetail(thread=summary, messages=messages)

    async def update_thread(
        self,
        *,
        tenant_id: uuid.UUID,
        thread_id: uuid.UUID,
        owner_user_id: uuid.UUID | None,
        title: str | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
    ) -> ChatThreadSummary:
        new_title_ciphertext: str | None = None
        if title is not None:
            clean = derive_thread_title(title)
            kek = await resolve_tenant_kek(tenant_id)
            new_title_ciphertext = await asyncio.to_thread(encrypt_with_kek, clean, kek)

        async with get_tenant_session(tenant_id) as session:
            row = (
                await session.execute(
                    select(ChatThread).where(
                        ChatThread.id == thread_id,
                        ChatThread.tenant_id == tenant_id,
                        ChatThread.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None or not _thread_visible_to_owner(row, owner_user_id):
                raise ChatThreadNotFoundError(f"Chat thread {thread_id} not found")
            if new_title_ciphertext is not None:
                row.title_ciphertext = new_title_ciphertext
            if pinned is not None:
                row.pinned = bool(pinned)
            if archived is not None:
                row.archived_at = datetime.now(UTC) if archived else None
            await session.flush()
            return await _row_to_thread_summary(row)

    async def delete_thread(
        self,
        *,
        tenant_id: uuid.UUID,
        thread_id: uuid.UUID,
        owner_user_id: uuid.UUID | None,
    ) -> bool:
        """Soft-delete a thread while retaining encrypted ciphertext for audit/retention."""
        async with get_tenant_session(tenant_id) as session:
            row = (
                await session.execute(
                    select(ChatThread).where(
                        ChatThread.id == thread_id,
                        ChatThread.tenant_id == tenant_id,
                        ChatThread.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None or not _thread_visible_to_owner(row, owner_user_id):
                raise ChatThreadNotFoundError(f"Chat thread {thread_id} not found")
            row.deleted_at = datetime.now(UTC)
        return True

    async def append_message(
        self,
        *,
        tenant_id: uuid.UUID,
        thread_id: uuid.UUID,
        owner_user_id: uuid.UUID | None,
        role: str,
        text: str,
        content_blocks: list[dict[str, Any]] | None = None,
        company_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | None = None,
        agent_name: str | None = None,
        domain: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        hitl_trigger: str | None = None,
        hitl_item_id: uuid.UUID | None = None,
        run_id: str | None = None,
        voice_session_id: str | None = None,
        confidence: float | None = None,
        parent_message_id: uuid.UUID | None = None,
        auto_retitle_if_default: bool = False,
    ) -> ChatThreadMessageView:
        if role not in CHAT_MESSAGE_ROLES:
            raise ValueError(f"Unsupported chat message role {role!r}")

        kek = await resolve_tenant_kek(tenant_id)
        payload = json.dumps(
            {
                "text": text,
                "content_blocks": content_blocks or [],
            },
            ensure_ascii=False,
        )
        content_ciphertext = await asyncio.to_thread(encrypt_with_kek, payload, kek)
        candidate_title_ciphertext: str | None = None
        if auto_retitle_if_default and role == "user":
            derived = derive_thread_title(text, attachments)
            if derived != _DEFAULT_THREAD_TITLE:
                candidate_title_ciphertext = await asyncio.to_thread(encrypt_with_kek, derived, kek)

        now = datetime.now(UTC)
        message_id = uuid.uuid4()

        async with get_tenant_session(tenant_id) as session:
            thread_row = (
                await session.execute(
                    select(ChatThread).where(
                        ChatThread.id == thread_id,
                        ChatThread.tenant_id == tenant_id,
                        ChatThread.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if thread_row is None or not _thread_visible_to_owner(thread_row, owner_user_id):
                raise ChatThreadNotFoundError(f"Chat thread {thread_id} not found")

            if candidate_title_ciphertext is not None:
                existing_title = await _decrypt_title(thread_row.title_ciphertext)
                if existing_title == _DEFAULT_THREAD_TITLE:
                    thread_row.title_ciphertext = candidate_title_ciphertext

            if agent_id is not None and thread_row.agent_id is None:
                thread_row.agent_id = agent_id
            if agent_name and not thread_row.agent_name:
                thread_row.agent_name = agent_name
            if domain and not thread_row.domain:
                thread_row.domain = domain
            thread_row.last_message_at = now

            msg_row = ChatThreadMessage(
                id=message_id,
                tenant_id=tenant_id,
                company_id=company_id or thread_row.company_id,
                thread_id=thread_id,
                parent_message_id=parent_message_id,
                role=role,
                agent_id=agent_id,
                agent_name=agent_name,
                domain=domain,
                content_ciphertext=content_ciphertext,
                attachments_json=list(attachments or []),
                tool_calls_json=list(tool_calls or []),
                citations_json=list(citations or []),
                artifacts_json=list(artifacts or []),
                hitl_trigger=hitl_trigger,
                hitl_item_id=hitl_item_id,
                run_id=run_id,
                voice_session_id=voice_session_id,
                confidence=confidence,
                created_at=now,
            )
            session.add(msg_row)

        return ChatThreadMessageView(
            id=str(message_id),
            thread_id=str(thread_id),
            parent_message_id=str(parent_message_id) if parent_message_id else None,
            role=role,
            text=text,
            content_blocks=list(content_blocks or []),
            agent_id=str(agent_id) if agent_id else None,
            agent_name=agent_name,
            domain=domain,
            attachments=list(attachments or []),
            tool_calls=list(tool_calls or []),
            citations=list(citations or []),
            artifacts=list(artifacts or []),
            hitl_trigger=hitl_trigger,
            hitl_item_id=str(hitl_item_id) if hitl_item_id else None,
            run_id=run_id,
            voice_session_id=voice_session_id,
            confidence=confidence,
            created_at=now.isoformat(),
        )
