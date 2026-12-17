# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Isolated Code Interpreter & Read-Only SQL Data Sandbox Runner (``core/sandbox/runner.py``).

Provides:
1. ``execute_python_sandbox``: mounts authorized ``MediaVault`` input attachments
   into an ephemeral ``/workspace/in/`` directory, executes analytics Python code
   either against a dedicated network-disabled ``AGENTICORG_SANDBOX_URL`` worker
   or via hardened out-of-process ``python -I -B core/sandbox/_worker.py``
   (``RLIMIT_CPU`` + ``RLIMIT_AS`` + ``sys.addaudithook`` blocking sockets,
   subprocesses, and external filesystem access), and persists ``/workspace/out/``
   files back to ``MediaVault`` as ``ArtifactBlock``s.
2. ``execute_readonly_sql``: strict read-only single-statement ``SELECT``/``WITH``
   analytics query executor over allowlisted tenant-RLS tables under PostgreSQL
   ``SET LOCAL TRANSACTION READ ONLY`` and ``SET LOCAL statement_timeout = '5000'``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import structlog
from sqlalchemy import text as sa_text

from core.config import settings
from core.database import get_tenant_session
from core.llm.blocks import ArtifactBlock
from core.media.vault import MediaVault
from core.security.egress import build_pinned_async_transport, validate_public_url_async

logger = structlog.get_logger()

_WORKER_SCRIPT = Path(__file__).resolve().parent / "_worker.py"
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Allowlisted tenant-RLS tables permitted in read-only SQL analytics queries.
ALLOWED_SQL_TABLES: frozenset[str] = frozenset(
    {
        "invoices",
        "txn_records",
        "txn_findings",
        "commerce_orders",
        "commerce_carts",
        "spend_usage_rollups",
        "spend_usage_records",
        "knowledge_documents",
        "agents",
        "workflow_runs",
    }
)

_FORBIDDEN_SQL_PATTERNS = re.compile(
    r"\b(?:"
    r"insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|"
    r"call|do|execute|prepare|deallocate|listen|notify|vacuum|analyze|"
    r"set|reset|show|lock|pg_sleep|pg_read_file|pg_ls_dir|lo_import|lo_export|"
    r"dblink|pg_catalog|information_schema|current_setting|set_config|"
    r"tenant_ai_credentials|connector_configs|users|api_keys|media_assets"
    r")\b",
    re.IGNORECASE,
)
_TABLE_REF_RE = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_.]*)", re.IGNORECASE)
_CTE_NAME_RE = re.compile(r"(?:\bwith\b|,)\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+as\s*\(", re.IGNORECASE)
_SQL_COMMENT_RE = re.compile(r"(--[^\n]*|/\*[\s\S]*?\*/)")


class SandboxDisabledError(RuntimeError):
    """Raised when ``AGENTICORG_CODE_SANDBOX_ENABLED`` is false."""


class SandboxExecutionError(ValueError):
    """Raised when sandbox inputs or SQL statements violate security policy."""


@dataclass
class SandboxResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    result: Any = None
    error: str | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    isolation: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "result": self.result,
            "error": self.error,
            "artifacts": list(self.artifacts),
            "isolation": list(self.isolation),
        }


def _sanitize_filename(name: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", (name or "input.bin").strip()).strip("._")
    return (cleaned or "file.bin")[:100]


async def execute_python_sandbox(
    tenant_id: uuid.UUID,
    code: str,
    *,
    variables: dict[str, Any] | None = None,
    input_asset_ids: list[str] | None = None,
    company_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    thread_id: str | None = None,
    timeout_s: int | None = None,
) -> SandboxResult:
    """Execute analytics Python code in an isolated sandbox and persist output files to MediaVault."""
    if not getattr(settings, "code_sandbox_enabled", False):
        raise SandboxDisabledError("Code sandbox is disabled (AGENTICORG_CODE_SANDBOX_ENABLED=false)")
    if not code or not code.strip():
        raise SandboxExecutionError("Python code must be non-empty")
    if len(code) > 64_000:
        raise SandboxExecutionError("Python code exceeds 64 KB limit")

    effective_timeout = max(1, min(120, int(timeout_s or getattr(settings, "sandbox_timeout_seconds", 15))))
    max_mem_mb = int(getattr(settings, "sandbox_max_memory_mb", 512))
    vault = MediaVault()

    # Load tenant-scoped input attachments from MediaVault before entering sandbox
    staged_inputs: list[tuple[str, bytes]] = []
    for raw_aid in (input_asset_ids or [])[:10]:
        try:
            aid_uuid = uuid.UUID(str(raw_aid).strip())
        except ValueError as exc:
            raise SandboxExecutionError(f"Invalid input_asset_id: {raw_aid!r}") from exc
        meta, raw_bytes = await vault.read_bytes(
            tenant_id=tenant_id,
            asset_id=aid_uuid,
            company_id=company_id,
        )
        staged_inputs.append((_sanitize_filename(meta.filename), raw_bytes))

    remote_url = str(getattr(settings, "sandbox_url", "") or "").strip()
    if remote_url:
        raw_payload = await _execute_remote_sandbox(
            remote_url=remote_url,
            code=code,
            variables=variables or {},
            staged_inputs=staged_inputs,
            timeout_s=effective_timeout,
        )
    else:
        raw_payload = await _execute_local_isolated_worker(
            code=code,
            variables=variables or {},
            staged_inputs=staged_inputs,
            timeout_s=effective_timeout,
            max_mem_mb=max_mem_mb,
        )

    artifacts: list[dict[str, Any]] = []
    if getattr(settings, "media_vault_enabled", False):
        for file_entry in raw_payload.get("files") or []:
            fname = _sanitize_filename(str(file_entry.get("filename") or "output.txt"))
            file_bytes = base64.b64decode(str(file_entry.get("data_b64") or ""))
            if not file_bytes:
                continue
            guessed_mime, _ = mimetypes.guess_type(fname)
            stored = await vault.store_bytes(
                tenant_id=tenant_id,
                data=file_bytes,
                filename=fname,
                declared_mime=guessed_mime or "application/octet-stream",
                source="sandbox_output",
                company_id=company_id,
                uploaded_by_user_id=user_id,
                thread_id=thread_id,
            )
            block = ArtifactBlock(
                artifact_type="file",
                title=fname,
                asset_id=str(stored.id),
                spec={
                    "filename": stored.filename,
                    "mime_type": stored.mime_type,
                    "size_bytes": stored.size_bytes,
                    "download_url": f"/api/v1/media/{stored.id}/download",
                },
            )
            artifacts.append(block.model_dump())

    return SandboxResult(
        ok=bool(raw_payload.get("ok")),
        stdout=str(raw_payload.get("stdout") or ""),
        stderr=str(raw_payload.get("stderr") or ""),
        result=raw_payload.get("result"),
        error=raw_payload.get("error"),
        artifacts=artifacts,
        isolation=list(raw_payload.get("isolation") or []),
    )


async def _execute_remote_sandbox(
    *,
    remote_url: str,
    code: str,
    variables: dict[str, Any],
    staged_inputs: list[tuple[str, bytes]],
    timeout_s: int,
) -> dict[str, Any]:
    validated = await validate_public_url_async(remote_url, allowed_schemes=("https",), require_dns=True)
    async with httpx.AsyncClient(
        timeout=float(timeout_s + 5),
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        resp = await client.post(
            validated.url,
            json={
                "code": code,
                "variables": variables,
                "timeout_s": timeout_s,
                "inputs": [
                    {"filename": name, "data_b64": base64.b64encode(content).decode("ascii")}
                    for name, content in staged_inputs
                ],
            },
        )
    if resp.status_code >= 400:
        return {"ok": False, "error": f"Remote sandbox returned HTTP {resp.status_code}", "isolation": ["remote"]}
    data = resp.json()
    return data if isinstance(data, dict) else {"ok": False, "error": "Malformed remote sandbox payload"}


async def _execute_local_isolated_worker(
    *,
    code: str,
    variables: dict[str, Any],
    staged_inputs: list[tuple[str, bytes]],
    timeout_s: int,
    max_mem_mb: int,
) -> dict[str, Any]:
    workdir = await asyncio.to_thread(tempfile.mkdtemp, prefix="agenticorg-sandbox-")
    try:
        in_dir = Path(workdir) / "in"
        out_dir = Path(workdir) / "out"
        await asyncio.to_thread(in_dir.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(out_dir.mkdir, parents=True, exist_ok=True)
        for fname, content in staged_inputs:
            await asyncio.to_thread((in_dir / fname).write_bytes, content)

        stdin_bytes = json.dumps({"code": code, "variables": variables}).encode("utf-8")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-B",
            str(_WORKER_SCRIPT),
            workdir,
            str(max_mem_mb),
            str(timeout_s),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workdir,
            env={"PYTHONIOENCODING": "utf-8", "LC_ALL": "C.UTF-8"},
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(stdin_bytes),
                timeout=float(timeout_s + 2),
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return {
                "ok": False,
                "error": f"Sandbox execution timed out after {timeout_s}s",
                "stdout": "",
                "stderr": "",
                "isolation": ["timeout_killed"],
            }

        if not stdout_bytes:
            return {
                "ok": False,
                "error": f"Sandbox worker exited with code {proc.returncode}",
                "stderr": stderr_bytes.decode("utf-8", errors="replace")[:4000],
            }
        try:
            parsed = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else {"ok": False, "error": "Invalid worker output"}
        except json.JSONDecodeError:
            return {
                "ok": False,
                "error": "Sandbox worker produced non-JSON stdout",
                "stderr": stderr_bytes.decode("utf-8", errors="replace")[:4000],
            }
    finally:
        await asyncio.to_thread(shutil.rmtree, workdir, True)


def validate_readonly_sql(sql_query: str) -> str:
    """Validate that ``sql_query`` is a single read-only SELECT over allowlisted RLS tables."""
    if not sql_query or not sql_query.strip():
        raise SandboxExecutionError("SQL query must be non-empty")
    stripped_comments = _SQL_COMMENT_RE.sub(" ", sql_query).strip()
    if stripped_comments.endswith(";"):
        stripped_comments = stripped_comments[:-1].strip()
    if ";" in stripped_comments:
        raise SandboxExecutionError("Multi-statement SQL queries are forbidden")

    lowered = stripped_comments.lower()
    if not (lowered.startswith("select ") or lowered.startswith("with ")):
        raise SandboxExecutionError("Only read-only SELECT or WITH ... SELECT queries are allowed")
    if _FORBIDDEN_SQL_PATTERNS.search(stripped_comments):
        raise SandboxExecutionError("Query contains forbidden SQL keyword or restricted table/function")

    cte_names = {m.group(1).lower() for m in _CTE_NAME_RE.finditer(stripped_comments)}
    referenced_tables = [m.group(1).lower() for m in _TABLE_REF_RE.finditer(stripped_comments)]
    if not referenced_tables:
        raise SandboxExecutionError("Query must reference at least one allowlisted business table")

    for tbl in referenced_tables:
        bare = tbl.split(".")[-1]
        if "." in tbl and tbl.split(".")[0] != "public":
            raise SandboxExecutionError(f"Cross-schema reference {tbl!r} is forbidden")
        if bare not in cte_names and bare not in ALLOWED_SQL_TABLES:
            raise SandboxExecutionError(
                f"Table {bare!r} is not in the read-only analytics allowlist ({sorted(ALLOWED_SQL_TABLES)})"
            )

    return stripped_comments


async def execute_readonly_sql(
    tenant_id: uuid.UUID,
    sql_query: str,
    *,
    company_id: uuid.UUID | None = None,
    max_rows: int = 200,
) -> dict[str, Any]:
    """Execute a validated read-only SQL query inside a tenant-RLS, READ ONLY Postgres transaction."""
    if not getattr(settings, "code_sandbox_enabled", False):
        raise SandboxDisabledError("SQL sandbox is disabled (AGENTICORG_CODE_SANDBOX_ENABLED=false)")
    clean_sql = validate_readonly_sql(sql_query)
    capped_rows = max(1, min(1000, int(max_rows)))
    bounded_sql = f"SELECT * FROM ({clean_sql}) AS _sandbox_q LIMIT :_sandbox_limit"  # noqa: S608  # nosec B608

    async with get_tenant_session(tenant_id, company_id) as session:
        await session.execute(sa_text("SET LOCAL TRANSACTION READ ONLY"))
        await session.execute(sa_text("SET LOCAL statement_timeout = '5000'"))
        result = await session.execute(sa_text(bounded_sql), {"_sandbox_limit": capped_rows})
        columns = list(result.keys())
        raw_rows = result.fetchall()

    rows = [
        {
            col: (val if isinstance(val, int | float | bool | str | None) else str(val))
            for col, val in zip(columns, r, strict=False)
        }
        for r in raw_rows
    ]
    return {
        "ok": True,
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": len(rows) >= capped_rows,
    }
