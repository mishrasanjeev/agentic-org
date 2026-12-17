# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 2 unit, security, and HTTP route tests for durable multimedia chat."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from api.deps import get_current_tenant, get_user_domains
from api.v1 import chat as chat_api
from core.chat.service import (
    ChatAttachmentNotFoundError,
    ChatService,
    ChatThreadNotFoundError,
    extract_artifacts_from_output,
    extract_citations_from_result,
)
from core.models.chat_thread import ChatThread, ChatThreadMessage
from core.models.media_asset import MediaAsset
from core.ownership import Caller


class _FakeScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = list(rows)

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeExecuteResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = list(rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeScalarResult:
        return _FakeScalarResult(self._rows)


class _InMemoryChatDB:
    """In-memory tenant-scoped SQLAlchemy stand-in enforcing tenant and ID predicates."""

    def __init__(self) -> None:
        self.threads: dict[uuid.UUID, ChatThread] = {}
        self.messages: list[ChatThreadMessage] = []
        self.assets: dict[uuid.UUID, MediaAsset] = {}

    @asynccontextmanager
    async def session(self, tenant_id: uuid.UUID, company_id: uuid.UUID | None = None):
        del company_id
        db = self

        class _Sess:
            def add(self, obj: Any) -> None:
                if isinstance(obj, ChatThread):
                    db.threads[obj.id] = obj
                elif isinstance(obj, ChatThreadMessage):
                    db.messages.append(obj)
                elif isinstance(obj, MediaAsset):
                    db.assets[obj.id] = obj

            async def flush(self) -> None:
                return None

            async def execute(self, stmt: Any) -> _FakeExecuteResult:
                compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
                if "FROM chat_threads" in compiled:
                    rows = [
                        t
                        for t in db.threads.values()
                        if t.tenant_id == tenant_id
                        and t.deleted_at is None
                        and (
                            "chat_threads.id =" not in compiled
                            or t.id.hex in compiled
                            or str(t.id) in compiled
                        )
                    ]
                    rows.sort(key=lambda r: (bool(r.pinned), r.last_message_at), reverse=True)
                    return _FakeExecuteResult(rows)

                if "FROM chat_messages" in compiled:
                    rows = [
                        m
                        for m in db.messages
                        if m.tenant_id == tenant_id
                        and (
                            "chat_messages.thread_id =" not in compiled
                            or m.thread_id.hex in compiled
                            or str(m.thread_id) in compiled
                        )
                    ]
                    rows.sort(key=lambda m: m.created_at)
                    return _FakeExecuteResult(rows)

                if "FROM media_assets" in compiled:
                    rows = [
                        a
                        for a in db.assets.values()
                        if a.tenant_id == tenant_id
                        and a.deleted_at is None
                        and (a.id.hex in compiled or str(a.id) in compiled)
                    ]
                    return _FakeExecuteResult(rows)

                return _FakeExecuteResult([])

        yield _Sess()


class TestChatServicePersistenceAndIsolation:
    @pytest.mark.asyncio
    async def test_encrypted_threads_and_messages_enforce_tenant_and_owner_isolation(self) -> None:
        fake_db = _InMemoryChatDB()
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        user_1 = uuid.uuid4()
        user_2 = uuid.uuid4()
        company_a = uuid.uuid4()

        svc = ChatService()
        with (
            patch("core.chat.service.get_tenant_session", side_effect=fake_db.session),
            patch("core.chat.service.resolve_tenant_kek", AsyncMock(return_value="")),
        ):
            created = await svc.create_thread(
                tenant_id=tenant_a,
                owner_user_id=user_1,
                company_id=company_a,
                title=None,
            )
            assert created.title == "New conversation"
            tid_uuid = uuid.UUID(created.id)
            raw_thread_row = fake_db.threads[tid_uuid]
            assert raw_thread_row.title_ciphertext != "New conversation"

            await svc.append_message(
                tenant_id=tenant_a,
                thread_id=tid_uuid,
                owner_user_id=user_1,
                role="user",
                text="Analyze Q3 GST reconciliation variance",
                company_id=company_a,
                auto_retitle_if_default=True,
            )
            await svc.append_message(
                tenant_id=tenant_a,
                thread_id=tid_uuid,
                owner_user_id=user_1,
                role="agent",
                text="Found 2 invoice mismatches totaling INR 48,200.",
                agent_name="Recon Agent",
                domain="finance",
                confidence=0.93,
                tool_calls=[{"tool_name": "zoho_books_get_invoices", "status": "success", "latency_ms": 140}],
                citations=[{"id": "doc-1", "title": "GSTR-2B Oct", "excerpt": "Invoice #442 mismatch", "page": 2}],
            )

            # Raw stored message content is encrypted, never plaintext.
            assert "Analyze Q3 GST" not in fake_db.messages[0].content_ciphertext
            assert "48,200" not in fake_db.messages[1].content_ciphertext

            detail = await svc.get_thread_detail(
                tenant_id=tenant_a,
                thread_id=tid_uuid,
                owner_user_id=user_1,
            )
            assert detail.thread.title == "Analyze Q3 GST reconciliation variance"
            assert len(detail.messages) == 2
            assert detail.messages[0].text == "Analyze Q3 GST reconciliation variance"
            assert detail.messages[1].citations[0]["title"] == "GSTR-2B Oct"

            # Cross-user within same tenant MUST fail closed with ChatThreadNotFoundError.
            with pytest.raises(ChatThreadNotFoundError):
                await svc.get_thread_detail(
                    tenant_id=tenant_a,
                    thread_id=tid_uuid,
                    owner_user_id=user_2,
                )

            # Cross-tenant MUST fail closed with ChatThreadNotFoundError.
            with pytest.raises(ChatThreadNotFoundError):
                await svc.get_thread_detail(
                    tenant_id=tenant_b,
                    thread_id=tid_uuid,
                    owner_user_id=user_1,
                )

            # Pin & rename thread
            updated = await svc.update_thread(
                tenant_id=tenant_a,
                thread_id=tid_uuid,
                owner_user_id=user_1,
                title="Q3 GST Variance Audit",
                pinned=True,
            )
            assert updated.pinned is True
            assert updated.title == "Q3 GST Variance Audit"

            # Soft-delete sets deleted_at while preserving encrypted rows for audit retention.
            await svc.delete_thread(
                tenant_id=tenant_a,
                thread_id=tid_uuid,
                owner_user_id=user_1,
            )
            assert raw_thread_row.deleted_at is not None
            assert raw_thread_row.title_ciphertext
            assert len(fake_db.messages) == 2

            with pytest.raises(ChatThreadNotFoundError):
                await svc.get_thread_detail(
                    tenant_id=tenant_a,
                    thread_id=tid_uuid,
                    owner_user_id=user_1,
                )

    @pytest.mark.asyncio
    async def test_resolve_attachments_rejects_cross_tenant_and_quarantined_assets(self) -> None:
        fake_db = _InMemoryChatDB()
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        clean_id = uuid.uuid4()
        quarantined_id = uuid.uuid4()
        other_tenant_id = uuid.uuid4()

        fake_db.assets[clean_id] = MediaAsset(
            id=clean_id,
            tenant_id=tenant_a,
            source="chat_upload",
            modality="document",
            mime_type="application/pdf",
            filename="invoice.pdf",
            size_bytes=4096,
            sha256="a" * 64,
            storage_backend="memory",
            storage_uri="memory://1",
            dek_ciphertext="enc",
            metadata_json={"page_count": 3},
            scan_status="clean",
        )
        fake_db.assets[quarantined_id] = MediaAsset(
            id=quarantined_id,
            tenant_id=tenant_a,
            source="chat_upload",
            modality="document",
            mime_type="application/pdf",
            filename="bad.pdf",
            size_bytes=1024,
            sha256="b" * 64,
            storage_backend="memory",
            storage_uri="memory://2",
            dek_ciphertext="enc",
            metadata_json={},
            scan_status="quarantined",
        )
        fake_db.assets[other_tenant_id] = MediaAsset(
            id=other_tenant_id,
            tenant_id=tenant_b,
            source="chat_upload",
            modality="image",
            mime_type="image/png",
            filename="foreign.png",
            size_bytes=2048,
            sha256="c" * 64,
            storage_backend="memory",
            storage_uri="memory://3",
            dek_ciphertext="enc",
            metadata_json={},
            scan_status="clean",
        )

        svc = ChatService()
        with patch("core.chat.service.get_tenant_session", side_effect=fake_db.session):
            resolved = await svc.resolve_attachments(tenant_id=tenant_a, asset_ids=[str(clean_id)])
            assert len(resolved) == 1
            assert resolved[0]["filename"] == "invoice.pdf"
            assert resolved[0]["content_url"] == f"/api/v1/media/{clean_id}/content"

            with pytest.raises(ChatAttachmentNotFoundError):
                await svc.resolve_attachments(tenant_id=tenant_a, asset_ids=[str(quarantined_id)])

            with pytest.raises(ChatAttachmentNotFoundError):
                await svc.resolve_attachments(tenant_id=tenant_a, asset_ids=[str(other_tenant_id)])


class TestCitationAndArtifactExtraction:
    def test_extracts_citations_charts_tables_and_generated_files(self) -> None:
        run_result = {
            "output": {
                "answer": "Revenue grew 18% QoQ.",
                "citations": [
                    {
                        "id": "kb-1",
                        "title": "Q3 Board Deck.pdf",
                        "excerpt": "Net revenue +18%",
                        "page": 7,
                        "score": 0.94,
                    }
                ],
                "chart": {
                    "title": "Quarterly Revenue",
                    "kind": "bar",
                    "x_key": "quarter",
                    "data": [{"quarter": "Q2", "value": 100}, {"quarter": "Q3", "value": 118}],
                },
                "table": {
                    "title": "Aging Summary",
                    "columns": ["Bucket", "Amount"],
                    "rows": [["0-30d", "85,000"], ["31-60d", "12,000"]],
                },
            },
            "tool_calls": [
                {
                    "tool_name": "python_sandbox_run",
                    "result": {
                        "generated_files": [
                            {
                                "asset_id": "11111111-2222-3333-4444-555555555555",
                                "filename": "recon_report.xlsx",
                                "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                "size_bytes": 18432,
                            }
                        ]
                    },
                }
            ],
        }

        citations = extract_citations_from_result(run_result)
        assert len(citations) == 1
        assert citations[0]["title"] == "Q3 Board Deck.pdf"
        assert citations[0]["page"] == 7

        artifacts = extract_artifacts_from_output(run_result)
        kinds = [a["artifact_type"] for a in artifacts]
        assert kinds == ["chart", "table", "file"]
        assert artifacts[2]["content_url"] == "/api/v1/media/11111111-2222-3333-4444-555555555555/content"


class TestChatThreadsAndStreamHTTPRoutes:
    def test_threads_crud_sse_stream_and_feature_flag_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_db = _InMemoryChatDB()
        tenant_id = uuid.uuid4()
        user_id = uuid.uuid4()
        company_id = uuid.uuid4()

        app = FastAPI()

        @app.middleware("http")
        async def _inject_caller(request: Request, call_next):
            if request.headers.get("x-test-unauth") != "1":
                request.state.user_id = str(user_id)
                request.state.user_sub = str(user_id)
                request.state.claims = {"sub": str(user_id), "agenticorg:user_id": str(user_id)}
                request.state.role = "admin"
            return await call_next(request)

        app.include_router(chat_api.router, prefix="/api/v1")
        app.dependency_overrides[get_current_tenant] = lambda: str(tenant_id)
        app.dependency_overrides[get_user_domains] = lambda: None

        caller = Caller(user_id=user_id, role="admin", domains=None, is_admin=True, is_machine=False)

        with (
            patch("core.chat.service.get_tenant_session", side_effect=fake_db.session),
            patch("core.chat.service.resolve_tenant_kek", AsyncMock(return_value="")),
            patch("api.v1.agents._require_company_for_tenant", AsyncMock(return_value=company_id)),
            patch("api.v1.chat.caller_from_request", return_value=caller),
            patch(
                "api.v1.chat._find_agent_for_domain",
                AsyncMock(
                    return_value=(
                        "CFO Agent",
                        str(uuid.uuid4()),
                        "cfo_assistant",
                        ["zoho_books_get_invoices"],
                    )
                ),
            ),
            patch(
                "api.v1.chat._load_routed_agent",
                AsyncMock(
                    return_value=SimpleNamespace(
                        llm_provider=None,
                        llm_config=None,
                        visibility="tenant",
                        owner_user_id=None,
                        connector_ids=[],
                    )
                ),
            ),
            patch("api.v1.agents._resolve_agent_connector_ids_for_type", AsyncMock(return_value=[])),
            patch("api.v1.chat._record_cost_ledger", AsyncMock(return_value=True)),
            patch("api.v1.chat._load_session", AsyncMock(return_value=[])),
            patch("api.v1.chat._save_session", AsyncMock(return_value=None)),
            patch(
                "core.langgraph.runner.run_agent",
                AsyncMock(
                    return_value={
                        "status": "completed",
                        "output": {
                            "answer": "Cash runway is **18.4 months**.",
                            "citations": [
                                {
                                    "id": "c1",
                                    "title": "Treasury Ledger",
                                    "excerpt": "Runway 18.4m",
                                    "page": 1,
                                }
                            ],
                        },
                        "confidence": 0.94,
                        "tool_calls": [
                            {
                                "tool_name": "zoho_books_get_cash_flow",
                                "status": "success",
                                "latency_ms": 92,
                            }
                        ],
                        "performance": {"total_latency_ms": 210, "llm_tokens_used": 320, "llm_cost_usd": 0.001},
                    }
                ),
            ),
        ):
            client = TestClient(app)

            # Fail-closed 401 when principal claim is absent.
            assert client.get("/api/v1/chat/threads", headers={"x-test-unauth": "1"}).status_code == 401

            status_res = client.get("/api/v1/chat/status")
            assert status_res.status_code == 200
            assert status_res.json()["enabled"] is True

            create_res = client.post(
                "/api/v1/chat/threads",
                json={"company_id": str(company_id), "title": "Board Cash Review"},
            )
            assert create_res.status_code == 201
            thread_id = create_res.json()["id"]

            assert (
                client.post(
                    f"/api/v1/chat/threads/{thread_id}/messages:stream",
                    json={"query": "unauth", "company_id": str(company_id)},
                    headers={"x-test-unauth": "1"},
                ).status_code
                == 401
            )

            list_res = client.get(f"/api/v1/chat/threads?company_id={company_id}")
            assert list_res.status_code == 200
            assert list_res.json()["total"] == 1
            assert list_res.json()["items"][0]["title"] == "Board Cash Review"

            stream_res = client.post(
                f"/api/v1/chat/threads/{thread_id}/messages:stream",
                json={"query": "What is our cash runway?", "company_id": str(company_id)},
            )
            assert stream_res.status_code == 200
            assert stream_res.headers["content-type"].startswith("text/event-stream")
            body_text = stream_res.text
            assert "event: run.started" in body_text
            assert "event: citation.added" in body_text
            assert "event: run.completed" in body_text
            assert "18.4 months" in body_text

            detail_res = client.get(f"/api/v1/chat/threads/{thread_id}")
            assert detail_res.status_code == 200
            msgs = detail_res.json()["messages"]
            assert len(msgs) == 2
            assert msgs[0]["role"] == "user"
            assert msgs[1]["role"] == "agent"
            assert msgs[1]["tool_calls"][0]["tool_name"] == "zoho_books_get_cash_flow"
            assert msgs[1]["citations"][0]["title"] == "Treasury Ledger"

            del_res = client.delete(f"/api/v1/chat/threads/{thread_id}")
            assert del_res.status_code == 200
            assert client.get(f"/api/v1/chat/threads/{thread_id}").status_code == 404

            # Disabling multimedia_chat_enabled fails closed with 404 on thread routes.
            monkeypatch.setattr(chat_api.settings, "multimedia_chat_enabled", False)
            assert client.get("/api/v1/chat/threads").status_code == 404
