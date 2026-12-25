# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Comprehensive Wave 5 unit tests: Sandbox, Multimodal RAG, Agentic Browser, Tool Discovery & Custom HTTP Tools."""

from __future__ import annotations

import io
import json
import os
import sys
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langchain_core.tools import StructuredTool

from api.deps import get_current_tenant, get_current_user
from api.v1 import tool_registry_custom
from core.config import settings
from core.langgraph import builtin_tools, tool_adapter
from core.langgraph.tool_search import (
    build_discover_authorized_tools,
    rank_authorized_tools,
    score_tool_relevance,
    select_tools_for_turn,
)
from core.rag import extractors, rerank
from core.rag.citations import Citation, citation_from_row
from core.rag.sync import SyncCheckpoint, SyncItem, sync_knowledge_source
from core.rpa import agentic_browser
from core.sandbox import _worker as sandbox_worker
from core.sandbox import runner as sandbox_runner
from core.tool_gateway import custom_http, registry
from rpa.egress_guard import EgressBlocked

TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
ADMIN_USER_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


@pytest.fixture(autouse=True)
def _no_db_kek_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("core.crypto.tenant_secrets._resolve_kek", AsyncMock(return_value=""))


def _dummy_tool(name: str, description: str) -> StructuredTool:
    async def _fn(query: str = "") -> dict[str, Any]:
        return {"tool": name, "query": query}

    return StructuredTool.from_function(coroutine=_fn, name=name, description=description)


class _AsyncSessionCM:
    def __init__(self, session: Any) -> None:
        self._session = session

    async def __aenter__(self) -> Any:
        return self._session

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


# ── 1. Sandbox Worker & Runner (Python + Read-Only SQL) ─────────────────────


def test_sandbox_worker_inprocess_audit_hook_and_main(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _worker audit hook blocks sockets/outside-workspace writes and main() serializes output artifacts."""
    captured_hooks: list[Any] = []
    monkeypatch.setattr(sys, "addaudithook", lambda fn: captured_hooks.append(fn))

    ws = tmp_path / "ws"
    ws.mkdir()
    sandbox_worker._install_audit_hook(os.path.realpath(str(ws)), (os.path.realpath("/usr/lib"),))
    assert len(captured_hooks) == 1
    hook = captured_hooks[0]

    with pytest.raises(PermissionError, match="restricted operation"):
        hook("socket.connect", ("1.1.1.1", 443))

    with pytest.raises(PermissionError, match="write outside"):
        hook("open", ("/etc/passwd", "w"))

    with pytest.raises(PermissionError, match="read outside"):
        hook("open", ("/etc/shadow", "r"))

    with pytest.raises(PermissionError, match="mutation outside"):
        hook("os.remove", ("/etc/hosts",))

    # Allowed inside workspace and int fd
    hook("open", (3, "r"))
    hook("open", (str(ws / "out" / "report.csv"), "w"))

    # Test _worker.main() invalid args & invalid stdin
    out_invalid = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["_worker.py"])
    monkeypatch.setattr(sys, "stdout", out_invalid)
    assert sandbox_worker.main() == 2

    bad_stdin = SimpleNamespace(buffer=io.BytesIO(b"{not-json"))
    out_bad_json = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["_worker.py", str(ws), "128", "5"])
    monkeypatch.setattr(sys, "stdin", bad_stdin)
    monkeypatch.setattr(sys, "stdout", out_bad_json)
    assert sandbox_worker.main() == 2

    # Test _worker.main() happy path with file generation and rlimits mocked
    orig_cwd = os.getcwd()
    orig_env = dict(os.environ)
    try:
        payload = {
            "code": (
                "import os\n"
                "with open(os.path.join(WORKSPACE_OUT, 'recon.csv'), 'w') as fh:\n"
                "    fh.write('id,amount\\n1,500\\n')\n"
                "print('done')\n"
                "result = {'sum': INPUT_VARS['x'] + 25}\n"
            ),
            "variables": {"x": 75},
        }
        good_stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode("utf-8")))
        out_ok = io.StringIO()
        with patch("resource.setrlimit"):
            monkeypatch.setattr(sys, "stdin", good_stdin)
            monkeypatch.setattr(sys, "stdout", out_ok)
            rc = sandbox_worker.main()
        assert rc == 0
        parsed = json.loads(out_ok.getvalue())
        assert parsed["ok"] is True
        assert parsed["result"] == {"sum": 100}
        assert len(parsed["files"]) == 1
        assert parsed["files"][0]["filename"] == "recon.csv"

        # Failure path inside sandbox code
        err_stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps({"code": "1 / 0"}).encode("utf-8")))
        out_err = io.StringIO()
        with patch("resource.setrlimit"):
            monkeypatch.setattr(sys, "stdin", err_stdin)
            monkeypatch.setattr(sys, "stdout", out_err)
            rc_err = sandbox_worker.main()
        assert rc_err == 1
        assert "ZeroDivisionError" in (json.loads(out_err.getvalue())["error"] or "")
    finally:
        os.chdir(orig_cwd)
        os.environ.clear()
        os.environ.update(orig_env)


@pytest.mark.asyncio
async def test_execute_python_sandbox_subprocess_and_remote_and_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify out-of-process sandbox execution, socket block, MediaVault artifacts, remote URL, and SQL checks."""
    monkeypatch.setattr(settings, "code_sandbox_enabled", False)
    with pytest.raises(sandbox_runner.SandboxDisabledError):
        await sandbox_runner.execute_python_sandbox(TENANT_A, "result = 1")

    monkeypatch.setattr(settings, "code_sandbox_enabled", True)
    monkeypatch.setattr(settings, "sandbox_url", "")
    monkeypatch.setattr(settings, "media_vault_enabled", True)

    with pytest.raises(sandbox_runner.SandboxExecutionError):
        await sandbox_runner.execute_python_sandbox(TENANT_A, "   ")

    fake_stored = SimpleNamespace(
        id=uuid.uuid4(),
        filename="summary.csv",
        mime_type="text/csv",
        size_bytes=18,
    )
    fake_input_meta = SimpleNamespace(filename="ledger.csv")
    with (
        patch.object(
            sandbox_runner.MediaVault,
            "read_bytes",
            new=AsyncMock(return_value=(fake_input_meta, b"a,b\n1,2\n", None)),
        ),
        patch.object(sandbox_runner.MediaVault, "store_bytes", new=AsyncMock(return_value=fake_stored)),
    ):
        res = await sandbox_runner.execute_python_sandbox(
            TENANT_A,
            (
                "import os\n"
                "data = open(os.path.join(WORKSPACE_IN, 'ledger.csv')).read()\n"
                "with open(os.path.join(WORKSPACE_OUT, 'summary.csv'), 'w') as f:\n"
                "    f.write(data)\n"
                "result = {'rows': 1, 'factor': INPUT_VARS['factor']}\n"
            ),
            variables={"factor": 3},
            input_asset_ids=[str(uuid.uuid4())],
        )
    assert res.ok is True
    assert res.result == {"rows": 1, "factor": 3}
    assert len(res.artifacts) == 1
    assert res.artifacts[0]["asset_id"] == str(fake_stored.id)

    # Socket escape attempt inside real child process must be blocked by audit hook
    blocked_res = await sandbox_runner.execute_python_sandbox(
        TENANT_A,
        "import socket\ns = socket.socket()\ns.connect(('1.1.1.1', 80))\n",
    )
    assert blocked_res.ok is False
    assert "PermissionError" in (blocked_res.error or "")

    # Remote sandbox URL path
    monkeypatch.setattr(settings, "sandbox_url", "https://sandbox.provider.example/v1/run")
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"ok": True, "stdout": "remote-ok", "result": 42, "isolation": ["remote"]}
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False
    with (
        patch(
            "core.sandbox.runner.validate_public_url_async",
            new=AsyncMock(return_value=SimpleNamespace(url="https://sandbox.provider.example/v1/run")),
        ),
        patch("core.sandbox.runner.httpx.AsyncClient", return_value=mock_client),
    ):
        remote_res = await sandbox_runner.execute_python_sandbox(TENANT_A, "result = 42")
    assert remote_res.ok is True
    assert remote_res.result == 42

    # SQL validation & read-only execution
    for bad_sql in (
        "",
        "DELETE FROM invoices",
        "SELECT * FROM invoices; DROP TABLE invoices",
        "SELECT * FROM users",
        "SELECT pg_sleep(5) FROM invoices",
        "SELECT * FROM secret_unknown_table",
    ):
        with pytest.raises(sandbox_runner.SandboxExecutionError):
            sandbox_runner.validate_readonly_sql(bad_sql)

    valid_sql = sandbox_runner.validate_readonly_sql(
        "WITH recent AS (SELECT id, total_amount FROM invoices) SELECT * FROM recent;"
    )
    assert valid_sql.lower().startswith("with recent")

    fake_result = MagicMock()
    fake_result.keys.return_value = ["id", "total_amount"]
    fake_result.fetchall.return_value = [("inv-1", 1250.5)]
    fake_db = AsyncMock()
    fake_db.execute.return_value = fake_result

    with patch("core.sandbox.runner.get_tenant_session", return_value=_AsyncSessionCM(fake_db)):
        sql_out = await sandbox_runner.execute_readonly_sql(
            TENANT_A,
            "SELECT id, total_amount FROM invoices",
            company_id=uuid.uuid4(),
            max_rows=10,
        )
    assert sql_out["ok"] is True
    assert sql_out["row_count"] == 1
    assert sql_out["rows"][0]["total_amount"] == 1250.5


# ── 2. Multimodal RAG, Reranker, Sync & Built-In Tools ──────────────────────


@pytest.mark.asyncio
async def test_multimodal_rag_rerank_sync_and_builtin_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify timed audio/video RAG extraction, VLM captioning, reranking, delta sync, and built-in tools."""
    # Citation frame_timestamp_s round-trip
    cit: Citation = citation_from_row(
        "doc-1", "upload:call.wav", paragraph=1, heading="Transcript", frame_timestamp_s=42.5
    )
    assert cit.frame_timestamp_s == 42.5
    assert "0:42" in cit.label()

    # Audio & Video timed transcript extraction
    monkeypatch.setattr(settings, "rag_audio_enabled", True)
    monkeypatch.setattr(settings, "rag_video_enabled", True)
    extractors.set_rag_audio_transcriber(
        lambda _b, _m: [(0.0, "Welcome to quarterly review"), (14.2, "Revenue grew 18 percent")]
    )
    try:
        audio_ext = extractors.extract(b"RIFF0000WAVEfmt ", "audio/wav", filename="review.wav")
        assert audio_ext.extraction_method == "audio-transcriber-hook"
        assert len(audio_ext.spans) == 2
        assert audio_ext.spans[1].frame_timestamp_s == 14.2

        video_ext = extractors.extract(b"\x00\x00\x00\x18ftypmp42", "video/mp4", filename="demo.mp4")
        assert video_ext.extraction_method == "video+audio-transcriber-hook"
        assert len(video_ext.spans) == 2
    finally:
        extractors.set_rag_audio_transcriber(None)

    # VLM visual captioning fallback
    extractors.set_vlm_image_captioner(lambda _b, _m: "Bar chart showing Q4 ARR by region")
    try:
        assert extractors._caption_visual_image(b"png", "image/png", (800, 600)) == "Bar chart showing Q4 ARR by region"
    finally:
        extractors.set_vlm_image_captioner(None)
    assert "800x600" in extractors._caption_visual_image(b"png", "image/png", (800, 600))

    # Cross-encoder reranker with custom scorer & fallback
    cands = [
        rerank.Candidate(key="c1", title="Travel Policy", text="Hotel reimbursement cap is 250 USD", fused=0.5),
        rerank.Candidate(key="c2", title="Refund SOP", text="Customer refund approval threshold is 500 USD", fused=0.6),
    ]
    ranked = rerank.rerank_with_cross_encoder(
        "refund threshold",
        cands,
        top_k=2,
        scorer_override=lambda _q, docs: [0.1, 0.95][: len(docs)],
    )
    assert ranked[0][0].key == "c2"
    assert ranked[0][1] == 0.95

    # Incremental knowledge sync (dedup by etag + sha256 + delete handling)
    monkeypatch.setattr(settings, "rag_audio_enabled", False)
    persisted: list[str] = []
    deleted_ids: list[str] = []
    cp = SyncCheckpoint(source_kind="google_drive")
    batch1 = [
        SyncItem(external_id="g1", title="sop.txt", mime_type="text/plain", content_bytes=b"Policy v1", etag="v1"),
        SyncItem(external_id="g2", title="call.mp3", mime_type="audio/mpeg", content_bytes=b"\xff\xfb\x90\x64"),
    ]

    async def _persister(_tid: uuid.UUID, item: SyncItem, _ext: Any) -> None:
        persisted.append(item.external_id)

    async def _deleter(_tid: uuid.UUID, ext_id: str) -> None:
        deleted_ids.append(ext_id)

    delta1 = await sync_knowledge_source(
        tenant_id=TENANT_A,
        checkpoint=cp,
        fetcher=AsyncMock(return_value=(batch1, "cursor-1")),
        persister=_persister,
        deleter=_deleter,
    )
    assert delta1.indexed_count == 1
    assert delta1.unsupported_count == 1
    assert cp.cursor == "cursor-1"

    # Re-run unchanged g1 + delete g1
    batch2 = [
        SyncItem(external_id="g1", title="sop.txt", mime_type="text/plain", content_bytes=b"Policy v1", etag="v1"),
        SyncItem(external_id="g9", title="old.txt", mime_type="text/plain", content_bytes=b"", deleted=True),
    ]
    delta2 = await sync_knowledge_source(
        tenant_id=TENANT_A,
        checkpoint=cp,
        fetcher=AsyncMock(return_value=(batch2, "cursor-2")),
        persister=_persister,
        deleter=_deleter,
    )
    assert delta2.skipped_unchanged_count == 1
    assert delta2.deleted_count == 1
    assert deleted_ids == ["g9"]
    assert delta2.to_dict()["next_cursor"] == "cursor-2"

    with pytest.raises(ValueError, match="Unsupported knowledge sync source"):
        await sync_knowledge_source(
            tenant_id=TENANT_A,
            checkpoint=SyncCheckpoint(source_kind="unknown_source"),
            fetcher=AsyncMock(),
        )

    # Built-in knowledge_search & knowledge_get_excerpt + sandbox dispatch
    doc_id = uuid.uuid4()
    search_db = AsyncMock()
    search_rows = MagicMock()
    search_rows.fetchall.return_value = [
        (
            "Expense Policy",
            "Meals and hotel reimbursement rules for domestic travel",
            doc_id,
            "upload:expense.pdf#chunk1-abcdef123456",
            2,
            1,
            "Domestic Travel",
            None,
            None,
        )
    ]
    search_db.execute.return_value = search_rows

    with (
        patch("core.embeddings.embed_one_async", new=AsyncMock(side_effect=RuntimeError("no embedder"))),
        patch("core.langgraph.builtin_tools.get_tenant_session", return_value=_AsyncSessionCM(search_db)),
        patch(
            "core.langgraph.builtin_tools.guard_retrieval_texts", new=AsyncMock(side_effect=lambda texts, **_kw: texts)
        ),
    ):
        ks = await builtin_tools.dispatch_builtin_connector_tool(
            "knowledge",
            "knowledge_search",
            {"query": "hotel reimbursement", "top_k": 3},
            tenant_id=str(TENANT_A),
            company_id=None,
            domain="finance",
        )
    assert ks["total"] == 1
    assert len(ks["citations"]) == 1

    excerpt_db = AsyncMock()
    first_call = MagicMock()
    first_call.fetchone.return_value = (
        doc_id,
        "Expense Policy #1",
        "Full excerpt text about hotel reimbursement",
        "upload:expense.pdf#chunk1-abcdef123456",
        2,
        1,
        "Domestic Travel",
        None,
        None,
    )
    neighbour_call = MagicMock()
    neighbour_call.fetchone.return_value = None
    excerpt_db.execute.side_effect = [first_call, neighbour_call, neighbour_call]
    with (
        patch("core.langgraph.builtin_tools.get_tenant_session", return_value=_AsyncSessionCM(excerpt_db)),
        patch(
            "core.langgraph.builtin_tools.guard_retrieval_texts", new=AsyncMock(side_effect=lambda texts, **_kw: texts)
        ),
    ):
        ex = await builtin_tools.dispatch_builtin_connector_tool(
            "knowledge",
            "knowledge_get_excerpt",
            {"document_id": str(doc_id), "highlight_query": "hotel"},
            tenant_id=str(TENANT_A),
            company_id=None,
            domain="finance",
        )
    assert "hotel" in ex["content"]
    assert len(ex["highlights"]) >= 1

    monkeypatch.setattr(settings, "code_sandbox_enabled", False)
    sb_disabled = await builtin_tools.dispatch_builtin_connector_tool(
        "sandbox",
        "python_sandbox_run",
        {"code": "result = 1"},
        tenant_id=str(TENANT_A),
        company_id=None,
        domain=None,
    )
    assert sb_disabled["ok"] is False


# ── 3. Agentic Browser (SSRF Guard, Co-Browse Challenge, Storage State & Download) ──


@pytest.mark.asyncio
async def test_agentic_browser_ssrf_cobrowse_vault_and_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify SSRF block, compact DOM parsing, co-browse challenge handoff, KEK vault, and MediaVault download."""
    monkeypatch.setattr(settings, "agentic_browser_enabled", False)
    with pytest.raises(agentic_browser.AgenticBrowserDisabledError):
        await agentic_browser.browser_navigate("https://portal.merchant.example")

    monkeypatch.setattr(settings, "agentic_browser_enabled", True)

    # Tenant-KEK encrypted browser storage state round-trip + cross-tenant rejection
    sealed = await agentic_browser.seal_browser_storage_state(TENANT_A, {"cookies": [{"name": "sid", "value": "xyz"}]})
    unsealed = agentic_browser.unseal_browser_storage_state(TENANT_A, sealed)
    assert unsealed["cookies"][0]["name"] == "sid"
    with pytest.raises(PermissionError, match="tenant mismatch"):
        agentic_browser.unseal_browser_storage_state(TENANT_B, sealed)

    # SSRF block on internal IP / metadata endpoint
    with patch(
        "core.rpa.agentic_browser.validate_egress_url",
        new=AsyncMock(side_effect=EgressBlocked("private_ip", "Blocked metadata IP")),
    ):
        ssrf_res = await agentic_browser.browser_navigate("http://169.254.169.254/latest/meta-data/")
    assert ssrf_res["ok"] is False
    assert ssrf_res["error"] == "egress_blocked"

    # Normal page navigate & extract (using HTTP HTML fallback when Playwright unavailable)
    sample_html = (
        "<html><head><title>Vendor Portal</title><script>ignored()</script></head>"
        "<body><h1>Invoices</h1><a href='/inv/1'>Download Invoice #1</a>"
        "<input name='search' placeholder='Search invoices' />"
        "<button>Export CSV</button></body></html>"
    )
    monkeypatch.setattr(agentic_browser, "_PLAYWRIGHT_AVAILABLE", False)
    with (
        patch("core.rpa.agentic_browser.validate_egress_url", new=AsyncMock()),
        patch(
            "core.rpa.agentic_browser._fetch_validated_html",
            new=AsyncMock(return_value=("https://portal.merchant.example/invoices", sample_html)),
        ),
        patch("core.rpa.agentic_browser.guard_retrieval_texts", new=AsyncMock(side_effect=lambda texts, **_kw: texts)),
    ):
        nav_ok = await agentic_browser.browser_snapshot_dom(
            "https://portal.merchant.example/invoices",
            tenant_id=str(TENANT_A),
        )
        ext_ok = await agentic_browser.browser_extract(
            "https://portal.merchant.example/invoices",
            tenant_id=str(TENANT_A),
        )
    assert nav_ok["ok"] is True
    assert nav_ok["title"] == "Vendor Portal"
    assert len(nav_ok["elements"]) >= 3
    assert ext_ok["ok"] is True
    assert "Invoices" in ext_ok["content"]

    # Co-browse challenge detection (OTP / human verification wall — never bypassed!)
    challenge_html = (
        "<html><head><title>Sign In</title></head><body>Enter the OTP sent to your mobile device</body></html>"
    )
    with (
        patch("core.rpa.agentic_browser.validate_egress_url", new=AsyncMock()),
        patch(
            "core.rpa.agentic_browser._fetch_validated_html",
            new=AsyncMock(return_value=("https://portal.merchant.example/mfa", challenge_html)),
        ),
    ):
        cobrowse = await agentic_browser.browser_navigate(
            "https://portal.merchant.example/mfa", tenant_id=str(TENANT_A)
        )
    assert cobrowse["ok"] is False
    assert cobrowse["status"] == "human_cobrowse_required"

    # browser_act validation & graceful Playwright-unavailable response
    bad_act = await agentic_browser.browser_act("https://portal.merchant.example", "hover", "#btn")  # type: ignore[arg-type]
    assert bad_act["error"] == "invalid_action"
    with patch("core.rpa.agentic_browser.validate_egress_url", new=AsyncMock()):
        no_pw_act = await agentic_browser.browser_act("https://portal.merchant.example", "click", "#btn")
    assert no_pw_act["error"] == "playwright_unavailable"

    # browser_download -> MediaVault ArtifactBlock
    async def _aiter_pdf():
        yield b"%PDF-1.4 invoice"

    dl_resp = MagicMock(status_code=200, headers={"content-type": "application/pdf"})
    dl_resp.aiter_bytes = _aiter_pdf
    dl_stream_cm = AsyncMock()
    dl_stream_cm.__aenter__.return_value = dl_resp
    dl_stream_cm.__aexit__.return_value = False
    dl_client = AsyncMock()
    dl_client.stream = MagicMock(return_value=dl_stream_cm)
    dl_client.__aenter__.return_value = dl_client
    dl_client.__aexit__.return_value = False
    stored_dl = SimpleNamespace(
        id=uuid.uuid4(),
        filename="invoice.pdf",
        mime_type="application/pdf",
        size_bytes=16,
    )
    with (
        patch("core.rpa.agentic_browser.validate_egress_url", new=AsyncMock()),
        patch("core.rpa.agentic_browser.httpx.AsyncClient", return_value=dl_client),
        patch.object(agentic_browser.MediaVault, "store_bytes", new=AsyncMock(return_value=stored_dl)),
    ):
        dl_out = await agentic_browser.browser_download(
            "https://portal.merchant.example/inv/1.pdf",
            filename="invoice.pdf",
            tenant_id=str(TENANT_A),
        )
    assert dl_out["ok"] is True
    assert dl_out["asset_id"] == str(stored_dl.id)
    assert dl_out["artifacts"][0]["type"] == "artifact"


# ── 4. Semantic Authorized-Tool Discovery & tool_adapter Wiring ─────────────


@pytest.mark.asyncio
async def test_semantic_tool_search_and_tool_adapter_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify top-K ranking, discover_authorized_tools scope boundary, and build_tools_for_agent built-in indexing."""
    catalog = [
        _dummy_tool("gmail__send_email", "Send an email message via Gmail"),
        _dummy_tool("slack__post_message", "Post a message to a Slack channel"),
        _dummy_tool("zoho_books__list_invoices", "List unpaid vendor invoices for reconciliation"),
        _dummy_tool("tally__get_trial_balance", "Fetch ledger trial balance report"),
        _dummy_tool("knowledge_search", "Search tenant Knowledge Base policy documents"),
    ]
    assert score_tool_relevance("reconcile unpaid vendor invoice", catalog[2]) > score_tool_relevance(
        "reconcile unpaid vendor invoice", catalog[0]
    )

    shortlist = select_tools_for_turn(catalog, task_query="vendor invoice reconciliation", enabled=True, top_k=2)
    assert len(shortlist) == 3  # top 2 + discover_authorized_tools
    assert shortlist[0].name == "zoho_books__list_invoices"
    assert shortlist[-1].name == "discover_authorized_tools"

    discover = build_discover_authorized_tools(catalog)
    found = await discover.ainvoke({"query": "trial balance ledger", "limit": 3})
    assert found["total_authorized_tools"] == 5
    assert found["matches"][0]["name"] == "tally__get_trial_balance"
    assert len(rank_authorized_tools("", catalog, top_k=2)) == 2

    # build_tools_for_agent resolves built-in knowledge, sandbox, rpa, and custom_http even when connector_names=[]
    monkeypatch.setattr(settings, "dynamic_tool_search_enabled", False)
    built = tool_adapter.build_tools_for_agent(
        [
            "knowledge_search",
            "sandbox:python_sandbox_run",
            "rpa:browser_extract",
            "custom_http:lookup_order",
        ],
        connector_names=[],
        tenant_id=str(TENANT_A),
    )
    built_names = {t.name for t in built}
    assert "knowledge_search" in built_names
    assert "sandbox__python_sandbox_run" in built_names
    assert "rpa__browser_extract" in built_names
    assert "custom_http__lookup_order" in built_names


# ── 5. Custom OpenAPI 3.1 & Signed HTTPS Webhook Tools + Admin API ──────────


@pytest.mark.asyncio
async def test_custom_http_gateway_and_admin_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify tenant-KEK sealing, OpenAPI 3.1 parsing, HMAC-SHA256 webhook calls, and registry-http* routes."""
    monkeypatch.setattr(settings, "tool_registry_enabled", True)
    monkeypatch.setattr(settings, "custom_http_tools_enabled", True)

    with patch(
        "core.tool_gateway.custom_http.validate_public_url_async",
        new=AsyncMock(return_value=SimpleNamespace(url="https://api.merchant.example/v1/orders/{order_id}")),
    ):
        ciphertext, masked = await custom_http.validate_and_seal_endpoint_config(
            TENANT_A,
            {
                "url": "https://api.merchant.example/v1/orders/{order_id}",
                "method": "POST",
                "headers": {"X-Custom": "1", "Host": "evil.example"},
                "auth_header": "Authorization",
                "auth_secret": "sec-token-123",
                "hmac_signing_secret": "hmac-key-456",
            },
        )
    assert masked["has_auth_secret"] is True
    assert masked["has_hmac_signing_secret"] is True
    assert "Host" not in masked["header_keys"]

    # Cross-tenant unseal must fail closed with 403
    with pytest.raises(custom_http.CustomHttpToolError) as exc_info:
        custom_http.unseal_endpoint_config(TENANT_B, ciphertext)
    assert exc_info.value.status == 403

    # OpenAPI 3.1 parser + HTTP rejection
    with pytest.raises(custom_http.CustomHttpToolError):
        custom_http.parse_openapi_operations({"paths": {}}, base_url_override="http://insecure.example")

    ops = custom_http.parse_openapi_operations(
        {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.merchant.example/v1"}],
            "paths": {
                "/orders/{order_id}": {
                    "post": {
                        "operationId": "lookupOrder",
                        "summary": "Lookup order",
                        "parameters": [
                            {"name": "order_id", "in": "path", "required": True, "schema": {"type": "string"}}
                        ],
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"include_items": {"type": "boolean"}},
                                        "required": ["include_items"],
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }
    )
    assert len(ops) == 1
    assert ops[0]["name"] == "custom_http:lookuporder"
    assert set(ops[0]["input_schema"]["required"]) == {"order_id", "include_items"}

    # Path parameter traversal guard
    with pytest.raises(custom_http.CustomHttpToolError):
        custom_http._interpolate_url_and_params(
            "https://api.merchant.example/orders/{order_id}", {"order_id": "../admin"}
        )

    # Execute custom HTTP tool with schema enforcement + HMAC signature + guardrail screening
    fake_row = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=TENANT_A,
        name="custom_http:lookup_order",
        description="Lookup order",
        input_schema={
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "note": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
        output_schema={"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]},
        risk="read",
        timeout_seconds=15,
        max_output_bytes=65536,
        untrusted_output=True,
        enabled=True,
        endpoint_config_ciphertext=ciphertext,
    )
    row_result = MagicMock()
    row_result.scalar_one_or_none.return_value = fake_row
    exec_db = AsyncMock()
    exec_db.execute.return_value = row_result

    # Input schema violation rejected before network call
    with (
        patch("core.tool_gateway.custom_http.get_tenant_session", return_value=_AsyncSessionCM(exec_db)),
        pytest.raises(custom_http.CustomHttpToolError) as schema_exc,
    ):
        await custom_http.execute_custom_http_tool(TENANT_A, "lookup_order", {"wrong": 1})
    assert schema_exc.value.code == "input_schema_violation"

    captured_req: dict[str, Any] = {}

    async def _fake_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        captured_req["method"] = method
        captured_req["url"] = url
        captured_req["headers"] = kwargs.get("headers") or {}
        return httpx.Response(200, content=json.dumps({"status": "delivered"}).encode("utf-8"))

    http_client = AsyncMock()
    http_client.request.side_effect = _fake_request
    http_client.__aenter__.return_value = http_client
    http_client.__aexit__.return_value = False

    with (
        patch("core.tool_gateway.custom_http.get_tenant_session", return_value=_AsyncSessionCM(exec_db)),
        patch(
            "core.tool_gateway.custom_http.validate_public_url_async",
            new=AsyncMock(return_value=SimpleNamespace(url="https://api.merchant.example/v1/orders/ORD-9")),
        ),
        patch("core.tool_gateway.custom_http.httpx.AsyncClient", return_value=http_client),
        patch(
            "core.tool_gateway.custom_http.guard_retrieval_texts", new=AsyncMock(side_effect=lambda texts, **_kw: texts)
        ),
    ):
        exec_res = await custom_http.execute_custom_http_tool(
            TENANT_A,
            "custom_http:lookup_order",
            {"order_id": "ORD-9", "note": "priority"},
        )
    assert exec_res["status"] == "delivered"
    assert exec_res["_untrusted"] is True
    assert captured_req["headers"]["Authorization"] == "Bearer sec-token-123"
    assert captured_req["headers"]["X-AgenticOrg-Signature-256"].startswith("sha256=")

    # FastAPI route tests for api/v1/tool_registry_custom.py
    app = FastAPI()

    @app.middleware("http")
    async def _inject_admin_scopes(request: Any, call_next: Any) -> Any:
        request.state.scopes = ["agenticorg:admin"]
        request.state.claims = {"sub": ADMIN_USER_ID, "role": "admin"}
        return await call_next(request)

    app.include_router(tool_registry_custom.router, prefix="/api/v1")
    app.dependency_overrides[get_current_tenant] = lambda: str(TENANT_A)
    app.dependency_overrides[get_current_user] = lambda: {"sub": ADMIN_USER_ID, "role": "admin", "roles": ["admin"]}

    api_db = AsyncMock()
    api_db.add = MagicMock()
    none_res = MagicMock()
    none_res.scalar_one_or_none.return_value = None
    some_res = MagicMock()
    some_res.scalar_one_or_none.return_value = fake_row

    async def _flush_assign_id() -> None:
        for call in api_db.add.call_args_list:
            obj = call.args[0]
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    api_db.flush.side_effect = _flush_assign_id

    with (
        patch("api.v1.tool_registry_custom.get_tenant_session", return_value=_AsyncSessionCM(api_db)),
        patch(
            "core.tool_gateway.custom_http.validate_public_url_async",
            new=AsyncMock(return_value=SimpleNamespace(url="https://api.merchant.example/v1/orders/lookup")),
        ),
        patch.object(registry, "invalidate"),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            api_db.execute.return_value = none_res
            r_put = await ac.put(
                "/api/v1/tools/registry-http/custom_http:lookup_order",
                json={
                    "description": "Lookup order",
                    "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
                    "risk": "read",
                    "url": "https://api.merchant.example/v1/orders/lookup",
                    "method": "POST",
                    "auth_secret": "tok-1",
                },
            )
            assert r_put.status_code == 200
            assert r_put.json()["http_endpoint"]["has_auth_secret"] is True

            api_db.execute.return_value = some_res
            r_get = await ac.get("/api/v1/tools/registry-http/custom_http:lookup_order")
            assert r_get.status_code == 200
            assert r_get.json()["name"] == "custom_http:lookup_order"

            api_db.execute.return_value = none_res
            r_imp = await ac.post(
                "/api/v1/tools/registry-openapi/import",
                json={
                    "spec": {
                        "openapi": "3.1.0",
                        "servers": [{"url": "https://api.merchant.example/v1"}],
                        "paths": {"/orders/lookup": {"get": {"operationId": "get_order", "summary": "Get order"}}},
                    }
                },
            )
            assert r_imp.status_code == 200
            assert r_imp.json()["imported_count"] == 1

            with patch(
                "api.v1.tool_registry_custom.execute_custom_http_tool",
                new=AsyncMock(return_value={"status_code": 200, "data": {"ok": True}}),
            ):
                r_inv = await ac.post(
                    "/api/v1/tools/registry-http/custom_http:lookup_order/invoke",
                    json={"params": {"order_id": "ORD-1"}},
                )
            assert r_inv.status_code == 200
            assert r_inv.json()["ok"] is True


@pytest.mark.asyncio
async def test_wave5_coverage_branches_and_adapter_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise tool_adapter dispatch for rpa/knowledge/sandbox/custom_http, Playwright browser_act, and RAG edges."""
    # 1. rerank_with_cross_encoder empty & disabled fallback
    assert rerank.rerank_with_cross_encoder("q", [], 5) == []
    monkeypatch.setattr(settings, "rag_cross_encoder_rerank_enabled", False)
    cands = [rerank.Candidate(key="c1", title="Policy", text="Policy text", fused=0.5)]
    assert len(rerank.rerank_with_cross_encoder("policy", cands, 1)) == 1

    # 2. builtin_tools edge paths & schemas
    assert "error" in await builtin_tools.execute_knowledge_search("q", tenant_id=None)
    assert (await builtin_tools.execute_knowledge_search("   ", tenant_id=str(TENANT_A)))["total"] == 0
    assert "error" in await builtin_tools.execute_knowledge_get_excerpt("not-a-uuid", tenant_id=str(TENANT_A))
    assert "error" in await builtin_tools.execute_knowledge_get_excerpt(str(uuid.uuid4()), tenant_id=None)
    assert (await builtin_tools.execute_python_sandbox_tool("x=1", tenant_id=None))["ok"] is False
    assert (await builtin_tools.execute_sql_readonly_tool("SELECT 1", tenant_id=None))["ok"] is False
    await builtin_tools._schema_knowledge_search("q")
    await builtin_tools._schema_knowledge_get_excerpt("id")
    await builtin_tools._schema_python_sandbox_run("x=1")
    await builtin_tools._schema_sql_readonly_query("SELECT 1")

    monkeypatch.setattr(settings, "code_sandbox_enabled", True)
    with patch(
        "core.langgraph.builtin_tools.execute_readonly_sql",
        new=AsyncMock(return_value={"ok": True, "rows": [{"n": 1}], "row_count": 1}),
    ):
        sql_res = await builtin_tools.dispatch_builtin_connector_tool(
            "sandbox",
            "sql_readonly_query",
            {"sql_query": "SELECT id FROM invoices", "max_rows": 5},
            tenant_id=str(TENANT_A),
            company_id=str(uuid.uuid4()),
            domain=None,
        )
    assert sql_res["ok"] is True

    # 3. tool_adapter._dispatch_checked_tool dispatch for knowledge, sandbox, rpa, and custom_http
    allow_decision = SimpleNamespace(dispatch_allowed=True)
    with (
        patch("core.langgraph.tool_adapter.evaluate_action", new=AsyncMock(return_value=allow_decision)),
        patch(
            "core.langgraph.builtin_tools.dispatch_builtin_connector_tool",
            new=AsyncMock(return_value={"results": [], "total": 0}),
        ),
    ):
        ta_kb = await tool_adapter._dispatch_checked_tool(
            "knowledge",
            "knowledge_search",
            {"query": "policy"},
            None,
            tenant_id=str(TENANT_A),
        )
    assert ta_kb["total"] == 0

    monkeypatch.setattr(settings, "agentic_browser_enabled", True)
    with (
        patch("core.langgraph.tool_adapter.evaluate_action", new=AsyncMock(return_value=allow_decision)),
        patch(
            "core.rpa.tools.RPA_TOOL_HANDLERS",
            {"browser_extract": AsyncMock(return_value={"ok": True, "content": "extracted"})},
        ),
    ):
        ta_rpa = await tool_adapter._dispatch_checked_tool(
            "rpa",
            "browser_extract",
            {"url": "https://portal.merchant.example"},
            None,
            tenant_id=str(TENANT_A),
            company_id=str(uuid.uuid4()),
        )
    assert ta_rpa["ok"] is True

    with patch("core.langgraph.tool_adapter.evaluate_action", new=AsyncMock(return_value=allow_decision)):
        no_tenant_http = await tool_adapter._dispatch_checked_tool(
            "custom_http", "lookup_order", {}, None, tenant_id=None
        )
    assert "error" in no_tenant_http

    with (
        patch("core.langgraph.tool_adapter.evaluate_action", new=AsyncMock(return_value=allow_decision)),
        patch(
            "core.tool_gateway.custom_http.execute_custom_http_tool",
            new=AsyncMock(return_value={"status": "ok", "_untrusted": True}),
        ),
    ):
        ta_http = await tool_adapter._dispatch_checked_tool(
            "custom_http",
            "lookup_order",
            {"order_id": "1"},
            None,
            tenant_id=str(TENANT_A),
        )
    assert ta_http["status"] == "ok"

    # 4. Agentic browser _fetch_validated_html redirect + mocked Playwright browser_act
    r302 = MagicMock(status_code=302, headers={"location": "/final"}, text="")
    r200 = MagicMock(status_code=200, headers={}, text="<html><title>Final</title><body>Loaded</body></html>")
    c1 = AsyncMock()
    c1.get.return_value = r302
    c1.__aenter__.return_value = c1
    c1.__aexit__.return_value = False
    c2 = AsyncMock()
    c2.get.return_value = r200
    c2.__aenter__.return_value = c2
    c2.__aexit__.return_value = False
    with (
        patch("core.rpa.agentic_browser.validate_egress_url", new=AsyncMock()),
        patch("core.rpa.agentic_browser.httpx.AsyncClient", side_effect=[c1, c2]),
    ):
        f_url, f_html = await agentic_browser._fetch_validated_html("https://portal.merchant.example/start")
    assert f_url == "https://portal.merchant.example/final"
    assert "Final" in f_html

    fake_page = AsyncMock()
    fake_page.url = "https://portal.merchant.example/app"
    fake_page.content.side_effect = [
        "<html><title>App</title><body><button id='go'>Go</button></body></html>",
        "<html><title>Done</title><body>Submitted</body></html>",
    ]
    fake_ctx = AsyncMock()
    fake_ctx.new_page.return_value = fake_page
    fake_browser = AsyncMock()
    fake_browser.new_context.return_value = fake_ctx
    fake_pw_obj = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=fake_browser)))
    fake_pw_cm = AsyncMock()
    fake_pw_cm.__aenter__.return_value = fake_pw_obj
    fake_pw_cm.__aexit__.return_value = False

    monkeypatch.setattr(agentic_browser, "_PLAYWRIGHT_AVAILABLE", True)
    monkeypatch.setattr(agentic_browser, "async_playwright", lambda: fake_pw_cm)
    with (
        patch("core.rpa.agentic_browser.validate_egress_url", new=AsyncMock()),
        patch("core.rpa.agentic_browser.apply_playwright_route_guard", new=AsyncMock()),
        patch(
            "core.rpa.agentic_browser.guard_retrieval_texts",
            new=AsyncMock(side_effect=lambda texts, **_kw: texts),
        ),
    ):
        act_res = await agentic_browser.browser_act(
            "https://portal.merchant.example/app",
            "click",
            "#go",
            tenant_id=str(TENANT_A),
        )
    assert act_res["ok"] is True
    assert act_res["title"] == "Done"
