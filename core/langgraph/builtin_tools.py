# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Built-In Agent OS Platform Tools (``core/langgraph/builtin_tools.py``).

Wires internal AgenticOrg capabilities directly into ``build_tools_for_agent``
and ``_execute_connector_tool`` under ``ToolGateway`` governance, domain ACLs,
and Grantex scopes:

1. ``knowledge`` built-in connector:
   - ``knowledge_search`` (aliases: ``knowledge_base_search``, ``search_knowledge``)
   - ``knowledge_get_excerpt``
   Enforces ``core.rag.access.sql_clause`` domain isolation, runs retrieval
   guardrails (``guard_retrieval_texts``), and returns structured ``Citation``
   dictionaries so ``tool_adapter`` streams ``citation.added`` events.

2. ``sandbox`` built-in connector:
   - ``python_sandbox_run``
   - ``sql_readonly_query``
   Executes analytics Python code and read-only SQL strictly inside the
   authenticated tenant & company scope, emitting ``ArtifactBlock``s for
   generated files.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import structlog
from sqlalchemy import text as sa_text

from core.database import get_tenant_session
from core.governance.guardrails.hooks import guard_retrieval_texts
from core.rag import access as knowledge_access
from core.rag import query as rag_query
from core.rag.citations import (
    PROVENANCE_COLUMNS,
    PROVENANCE_JOIN,
    Citation,
    citation_from_row,
    highlights,
    source_prefix,
)
from core.sandbox.runner import (
    SandboxDisabledError,
    SandboxExecutionError,
    execute_python_sandbox,
    execute_readonly_sql,
)

logger = structlog.get_logger()

BUILTIN_CONNECTOR_NAMES: frozenset[str] = frozenset({"knowledge", "sandbox"})


def _citation_from_joined_row(row: Any, id_idx: int, source_idx: int) -> Citation:
    rest = list(row[source_idx + 1 : source_idx + 6]) + [None] * 5
    return citation_from_row(row[id_idx], row[source_idx], *rest[:5])


async def execute_knowledge_search(
    query: str,
    top_k: int = 5,
    *,
    tenant_id: str | None = None,
    domain: str | None = None,
) -> dict[str, Any]:
    """Search the tenant's governed Knowledge Base and return grounded chunks with structured citations."""
    if not tenant_id:
        return {"error": "Authenticated tenant context is required for knowledge_search"}
    clean_query = (query or "").strip()[:1000]
    if not clean_query:
        return {"results": [], "citations": [], "total": 0}

    tid = uuid.UUID(str(tenant_id))
    capped_k = max(1, min(20, int(top_k)))
    allowed_domains = knowledge_access.normalise_domains([domain] if domain else None)
    acl_sql, acl_params = knowledge_access.sql_clause(allowed_domains)

    async def _search_once(q_text: str, k_val: int) -> list[dict[str, Any]]:
        # Vector search first, lexical ILIKE fallback when embeddings are unavailable
        try:
            from core.embeddings import embed_one_async, rag_embedding_column

            qvec = await embed_one_async(q_text)
            vec_literal = "[" + ",".join(f"{x:.6f}" for x in qvec) + "]"
            col = rag_embedding_column()
            async with get_tenant_session(tid) as session:
                rows = (
                    await session.execute(
                        sa_text(
                            "SELECT d.title, d.content, "  # noqa: S608  # nosec B608
                            f"1 - (d.{col} <=> CAST(:q AS vector)) AS score, d.id, d.source, {PROVENANCE_COLUMNS} "
                            f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                            f"WHERE d.tenant_id = :tid AND d.status = 'ready' AND d.{col} IS NOT NULL{acl_sql} "
                            f"ORDER BY d.{col} <=> CAST(:q AS vector) LIMIT :k"
                        ),
                        {"q": vec_literal, "tid": str(tid), "k": k_val, **acl_params},
                    )
                ).fetchall()
            if rows:
                return [
                    {
                        "id": str(r[3]),
                        "document_name": str(r[0] or ""),
                        "chunk_text": str(r[1] or "")[:1200],
                        "score": round(float(r[2] or 0.0), 4),
                        "citation": _citation_from_joined_row(r, 3, 4),
                    }
                    for r in rows
                ]
        # enterprise-gate: broad-except-ok reason=vector-search-unavailable-falls-back-to-lexical-search
        except Exception as exc:
            logger.debug("knowledge_tool_vector_fallback", error_type=type(exc).__name__)

        async with get_tenant_session(tid) as session:
            rows = (
                await session.execute(
                    sa_text(
                        f"SELECT d.title, d.content, d.id, d.source, {PROVENANCE_COLUMNS} "  # noqa: S608  # nosec B608
                        f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                        "WHERE d.tenant_id = :tid AND d.status = 'ready' AND "
                        f"(d.title ILIKE :like OR d.content ILIKE :like){acl_sql} LIMIT :k"
                    ),
                    {"tid": str(tid), "like": f"%{q_text}%", "k": k_val, **acl_params},
                )
            ).fetchall()
        return [
            {
                "id": str(r[2]),
                "document_name": str(r[0] or ""),
                "chunk_text": str(r[1] or "")[:1200],
                "score": 0.5,
                "citation": _citation_from_joined_row(r, 2, 3),
            }
            for r in rows
        ]

    planned = rag_query.plan(clean_query)
    hits, trace_obj = await rag_query.retrieve(
        planned,
        capped_k,
        lambda q_str: _search_once(q_str, capped_k),
        key=lambda item: item["id"],
        score_of=lambda item: float(item["score"]),
        rescore=lambda item, fused_score: {**item, "score": fused_score},
    )
    trace = trace_obj.as_dict()
    if not hits:
        return {"results": [], "citations": [], "total": 0, "trace": trace}

    screened_texts = await guard_retrieval_texts(
        [h["chunk_text"] for h in hits],
        tenant_id=str(tid),
        use_case="knowledge_search",
    )

    final_results: list[dict[str, Any]] = []
    final_citations: list[dict[str, Any]] = []
    for hit, safe_text in zip(hits, screened_texts, strict=False):
        if safe_text is None:
            continue
        cit: Citation = hit["citation"]
        cit_dict = {
            **cit.model_dump(),
            "document_name": hit["document_name"],
            "label": cit.label(),
            "excerpt": safe_text[:320],
        }
        final_citations.append(cit_dict)
        final_results.append(
            {
                "document_id": hit["id"],
                "document_name": hit["document_name"],
                "chunk_text": safe_text,
                "score": hit["score"],
                "citation": cit_dict,
            }
        )

    return {
        "results": final_results,
        "citations": final_citations,
        "total": len(final_results),
        "trace": trace,
    }


async def execute_knowledge_get_excerpt(
    document_id: str,
    highlight_query: str = "",
    *,
    tenant_id: str | None = None,
    domain: str | None = None,
) -> dict[str, Any]:
    """Fetch the full text of a cited Knowledge Base chunk plus neighbouring chunk IDs under domain ACLs."""
    if not tenant_id:
        return {"error": "Authenticated tenant context is required for knowledge_get_excerpt"}
    try:
        tid = uuid.UUID(str(tenant_id))
        doc_uuid = uuid.UUID(str(document_id).strip())
    except ValueError:
        return {"error": "document_id must be a valid UUID"}

    allowed_domains = knowledge_access.normalise_domains([domain] if domain else None)
    acl_sql, acl_params = knowledge_access.sql_clause(allowed_domains)

    async with get_tenant_session(tid) as session:
        row = (
            await session.execute(
                sa_text(
                    f"SELECT d.id, d.title, d.content, d.source, {PROVENANCE_COLUMNS} "  # noqa: S608  # nosec B608
                    f"FROM knowledge_documents d{PROVENANCE_JOIN} "
                    f"WHERE d.id = :id AND d.tenant_id = :tid AND d.status = 'ready'{acl_sql} LIMIT 1"
                ),
                {"id": str(doc_uuid), "tid": str(tid), **acl_params},
            )
        ).fetchone()
        if row is None:
            return {"error": "not_found", "message": "Knowledge chunk not found or outside authorized domain"}

        cit = _citation_from_joined_row(row, 0, 3)
        previous_id: str | None = None
        next_id: str | None = None
        prefix = source_prefix(row[3])
        if prefix and cit.chunk_index is not None:
            for offset, slot in ((-1, "previous"), (1, "next")):
                neighbour = (
                    await session.execute(
                        sa_text(
                            "SELECT d.id FROM knowledge_documents d "  # noqa: S608  # nosec B608
                            "WHERE d.tenant_id = :tid AND d.status = 'ready' "
                            f"AND d.source LIKE :pattern{acl_sql} LIMIT 1"
                        ),
                        {"tid": str(tid), "pattern": f"{prefix}#chunk{cit.chunk_index + offset}-%", **acl_params},
                    )
                ).fetchone()
                if neighbour is not None:
                    if slot == "previous":
                        previous_id = str(neighbour[0])
                    else:
                        next_id = str(neighbour[0])

    raw_content = str(row[2] or "")
    screened = await guard_retrieval_texts([raw_content], tenant_id=str(tid), use_case="knowledge_search")
    if not screened or screened[0] is None:
        return {"error": "not_found", "message": "Knowledge chunk withheld by retrieval guardrail"}

    cit_dict = {
        **cit.model_dump(),
        "document_name": str(row[1] or ""),
        "label": cit.label(),
        "excerpt": screened[0][:320],
    }
    return {
        "document_id": str(row[0]),
        "document_name": str(row[1] or ""),
        "content": screened[0],
        "citation": cit_dict,
        "citations": [cit_dict],
        "highlights": highlights(screened[0], highlight_query),
        "previous_id": previous_id,
        "next_id": next_id,
    }


async def execute_python_sandbox_tool(
    code: str,
    variables: dict[str, Any] | None = None,
    input_asset_ids: list[str] | None = None,
    *,
    tenant_id: str | None = None,
    company_id: str | None = None,
) -> dict[str, Any]:
    """Execute deterministic Python calculations, reconciliations, or file generation inside an isolated sandbox."""
    if not tenant_id:
        return {"ok": False, "error": "Authenticated tenant context is required"}
    try:
        res = await execute_python_sandbox(
            uuid.UUID(str(tenant_id)),
            code,
            variables=variables,
            input_asset_ids=input_asset_ids,
            company_id=uuid.UUID(str(company_id)) if company_id else None,
        )
        return res.to_dict()
    except (SandboxDisabledError, SandboxExecutionError) as exc:
        return {"ok": False, "error": str(exc)}


async def execute_sql_readonly_tool(
    sql_query: str,
    max_rows: int = 100,
    *,
    tenant_id: str | None = None,
    company_id: str | None = None,
) -> dict[str, Any]:
    """Execute a read-only SELECT analytics query against tenant-isolated business tables."""
    if not tenant_id:
        return {"ok": False, "error": "Authenticated tenant context is required"}
    try:
        return await execute_readonly_sql(
            uuid.UUID(str(tenant_id)),
            sql_query,
            company_id=uuid.UUID(str(company_id)) if company_id else None,
            max_rows=max_rows,
        )
    except (SandboxDisabledError, SandboxExecutionError) as exc:
        return {"ok": False, "error": str(exc)}


# LLM-facing schema signatures (excluding server-bound ``tenant_id`` / ``company_id`` / ``domain`` kwargs!)
async def _schema_knowledge_search(query: str, top_k: int = 5) -> dict[str, Any]:
    """Search the tenant Knowledge Base for policy documents, SOPs, and reports with exact citations."""
    return {"query": query, "top_k": top_k}


async def _schema_knowledge_get_excerpt(document_id: str, highlight_query: str = "") -> dict[str, Any]:
    """Read the full text and surrounding chunk links for a cited Knowledge Base document_id."""
    return {"document_id": document_id, "highlight_query": highlight_query}


async def _schema_python_sandbox_run(
    code: str,
    variables: dict[str, Any] | None = None,
    input_asset_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Run Python analytics code in a network-isolated sandbox (/workspace/in -> /workspace/out)."""
    return {"code": code, "variables": variables, "input_asset_ids": input_asset_ids}


async def execute_memory_recall_tool(
    subject: str,
    query: str = "",
    limit: int = 10,
    *,
    tenant_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Recall governed long-term memories for a subject within the authenticated tenant."""
    if not tenant_id:
        return {"ok": False, "error": "Authenticated tenant context is required"}
    from core.memory import long_term

    if not long_term.enabled():
        return {"ok": False, "error": "runtime_memory_disabled"}
    tid = uuid.UUID(str(tenant_id))
    async with get_tenant_session(tid) as session:
        rows = await long_term.recall(
            session,
            tid,
            subject=subject,
            agent_id=agent_id or None,
            query=query or None,
            limit=max(1, min(25, int(limit))),
        )
        entries = [long_term.entry_dict(r) for r in rows]
    return {"ok": True, "subject": long_term.normalise_subject(subject), "entries": entries, "total": len(entries)}


async def execute_memory_store_tool(
    subject: str,
    content: str,
    kind: str = "fact",
    importance: int = 3,
    *,
    tenant_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Store a bounded long-term memory entry for a subject under provenance governance."""
    if not tenant_id:
        return {"ok": False, "error": "Authenticated tenant context is required"}
    from core.memory import long_term

    if not long_term.enabled():
        return {"ok": False, "error": "runtime_memory_disabled"}
    tid = uuid.UUID(str(tenant_id))
    try:
        async with get_tenant_session(tid) as session:
            row = await long_term.remember(
                session,
                tid,
                subject=subject,
                content=content,
                kind=kind,
                agent_id=agent_id or None,
                importance=int(importance),
                source="run",
                provenance="agent_inferred",
            )
            return {"ok": True, "entry": long_term.entry_dict(row)}
    except long_term.MemoryStoreError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


async def execute_memory_forget_tool(
    subject: str,
    *,
    tenant_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Erase this agent's stored memories for ``subject`` within the authenticated tenant."""
    if not tenant_id:
        return {"ok": False, "error": "Authenticated tenant context is required"}
    from core.memory import long_term

    if not long_term.enabled():
        return {"ok": False, "error": "runtime_memory_disabled"}
    tid = uuid.UUID(str(tenant_id))
    try:
        async with get_tenant_session(tid) as session:
            erased = await long_term.erase(session, tid, subject=subject, agent_id=agent_id or None)
        return {"ok": True, "subject": long_term.normalise_subject(subject), "erased": erased}
    except long_term.MemoryStoreError as exc:
        return {"ok": False, "error": exc.code, "message": exc.message}


async def _schema_sql_readonly_query(sql_query: str, max_rows: int = 100) -> dict[str, Any]:
    """Run a read-only PostgreSQL SELECT analytics query against tenant-RLS business tables."""
    return {"sql_query": sql_query, "max_rows": max_rows}


async def _schema_memory_recall(subject: str, query: str = "", limit: int = 10) -> dict[str, Any]:
    """Recall long-term facts, preferences, and summaries stored for a subject identifier."""
    return {"subject": subject, "query": query, "limit": limit}


async def _schema_memory_store(
    subject: str,
    content: str,
    kind: str = "fact",
    importance: int = 3,
) -> dict[str, Any]:
    """Store a verified long-term fact, preference, summary, or event for a subject identifier."""
    return {"subject": subject, "content": content, "kind": kind, "importance": importance}


async def _schema_memory_forget(subject: str) -> dict[str, Any]:
    """Erase this agent's stored long-term memories for a subject identifier."""
    return {"subject": subject}


KNOWLEDGE_TOOL_SCHEMAS: dict[str, Callable[..., Any]] = {
    "knowledge_search": _schema_knowledge_search,
    "knowledge_base_search": _schema_knowledge_search,
    "search_knowledge": _schema_knowledge_search,
    "knowledge_get_excerpt": _schema_knowledge_get_excerpt,
}

SANDBOX_TOOL_SCHEMAS: dict[str, Callable[..., Any]] = {
    "python_sandbox_run": _schema_python_sandbox_run,
    "sql_readonly_query": _schema_sql_readonly_query,
}

MEMORY_TOOL_SCHEMAS: dict[str, Callable[..., Any]] = {
    "memory_recall": _schema_memory_recall,
    "memory_store": _schema_memory_store,
    "memory_forget": _schema_memory_forget,
}


async def dispatch_builtin_connector_tool(
    connector_name: str,
    tool_name: str,
    params: dict[str, Any],
    *,
    tenant_id: str | None,
    company_id: str | None,
    domain: str | None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Dispatch a ``knowledge``, ``sandbox``, or ``memory`` built-in tool with server-derived bindings."""
    if connector_name == "knowledge":
        if tool_name in {"knowledge_search", "knowledge_base_search", "search_knowledge"}:
            return await execute_knowledge_search(
                query=str(params.get("query") or ""),
                top_k=int(params.get("top_k") or 5),
                tenant_id=tenant_id,
                domain=str(domain) if domain else None,
            )
        if tool_name == "knowledge_get_excerpt":
            return await execute_knowledge_get_excerpt(
                document_id=str(params.get("document_id") or ""),
                highlight_query=str(params.get("highlight_query") or ""),
                tenant_id=tenant_id,
                domain=str(domain) if domain else None,
            )
        return {"error": f"Knowledge tool {tool_name!r} not found"}

    if connector_name == "sandbox":
        if tool_name == "python_sandbox_run":
            return await execute_python_sandbox_tool(
                code=str(params.get("code") or ""),
                variables=params.get("variables") if isinstance(params.get("variables"), dict) else None,
                input_asset_ids=params.get("input_asset_ids")
                if isinstance(params.get("input_asset_ids"), list)
                else None,
                tenant_id=tenant_id,
                company_id=company_id,
            )
        if tool_name == "sql_readonly_query":
            return await execute_sql_readonly_tool(
                sql_query=str(params.get("sql_query") or ""),
                max_rows=int(params.get("max_rows") or 100),
                tenant_id=tenant_id,
                company_id=company_id,
            )
        return {"error": f"Sandbox tool {tool_name!r} not found"}

    if connector_name == "memory":
        if tool_name == "memory_recall":
            return await execute_memory_recall_tool(
                subject=str(params.get("subject") or ""),
                query=str(params.get("query") or ""),
                limit=int(params.get("limit") or 10),
                tenant_id=tenant_id,
                agent_id=agent_id,
            )
        if tool_name == "memory_store":
            return await execute_memory_store_tool(
                subject=str(params.get("subject") or ""),
                content=str(params.get("content") or ""),
                kind=str(params.get("kind") or "fact"),
                importance=int(params.get("importance") or 3),
                tenant_id=tenant_id,
                agent_id=agent_id,
            )
        if tool_name == "memory_forget":
            return await execute_memory_forget_tool(
                subject=str(params.get("subject") or ""),
                tenant_id=tenant_id,
                agent_id=agent_id,
            )
        return {"error": f"Memory tool {tool_name!r} not found"}

    return {"error": f"Built-in connector {connector_name!r} not found"}
