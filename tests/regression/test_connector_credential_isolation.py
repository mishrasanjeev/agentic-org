# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for multi-connector credential isolation, cache lifecycle, and connector hardening."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from connectors.framework.auth_adapters import DSCAdapter
from connectors.framework.base_connector import BaseConnector, _GuardedAsyncClient
from connectors.registry import ConnectorRegistry
from core.langgraph import tool_adapter
from core.tool_gateway.gateway import ToolGateway

TENANT_ID = "11111111-1111-1111-1111-111111111111"
COMPANY_ID = "22222222-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_multi_connector_resolve_isolates_overlapping_credentials_and_blocks_spoofing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connectors with colliding keys (access_token, base_url) must never overwrite or cross-leak."""
    import api.v1.agents as agents_mod
    import core.database as db_mod

    rows = {
        "zoho_books": SimpleNamespace(
            connector_name="zoho_books",
            config={"base_url": "https://books.example/api", "organization_id": "org-zoho"},
            credentials_encrypted={"access_token": "zoho-secret-token-123"},
        ),
        "salesforce": SimpleNamespace(
            connector_name="salesforce",
            config={"base_url": "https://crm.example/api"},
            credentials_encrypted={"access_token": "sf-secret-token-999"},
        ),
    }

    class _SeqSession:
        def __init__(self) -> None:
            self._calls = 0

        async def execute(self, stmt: object) -> SimpleNamespace:
            self._calls += 1
            if self._calls == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: rows["zoho_books"])
            return SimpleNamespace(scalar_one_or_none=lambda: rows["salesforce"])

    @asynccontextmanager
    async def _fake_session(_tid: object, _cid: object = None):
        yield _SeqSession()

    monkeypatch.setattr(agents_mod, "get_tenant_session", _fake_session)
    monkeypatch.setattr(db_mod, "get_tenant_session", _fake_session)

    merged, resolved_names = await agents_mod._resolve_connector_configs(
        tenant_id=TENANT_ID,
        connector_ids=["registry-zoho_books", "registry-salesforce"],
        agent_level_config={
            "custom_flag": True,
            tool_adapter.CONNECTOR_CONFIGS_BY_NAME_KEY: {"zoho_books": {"access_token": "spoofed"}},
        },
    )

    assert resolved_names == ["zoho_books", "salesforce"]
    assert "access_token" not in merged
    zoho_cfg = tool_adapter.extract_connector_config("zoho_books", merged)
    sf_cfg = tool_adapter.extract_connector_config("salesforce", merged)
    unknown_cfg = tool_adapter.extract_connector_config("stripe", merged)

    assert zoho_cfg["access_token"] == "zoho-secret-token-123"
    assert zoho_cfg["base_url"] == "https://books.example/api"
    assert zoho_cfg["custom_flag"] is True
    assert sf_cfg["access_token"] == "sf-secret-token-999"
    assert sf_cfg["base_url"] == "https://crm.example/api"
    assert unknown_cfg == {}


@pytest.mark.asyncio
async def test_connector_cache_keys_hash_secrets_and_eviction_disconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_connector_cache must store SHA-256 digests (never plaintext tokens) and disconnect evicted clients."""
    seen_configs: dict[str, dict[str, object]] = {}
    disconnected: list[str] = []

    class _StubConnA(BaseConnector):
        name = "stub_conn_a"

        def _register_tools(self) -> None:
            self._tool_registry["ping"] = self.ping

        async def _authenticate(self) -> None:
            return None

        async def connect(self) -> None:
            seen_configs[self.name] = dict(self.config)

        async def disconnect(self) -> None:
            disconnected.append(self.name)

        async def ping(self) -> dict[str, object]:
            return {"token": self.config.get("access_token")}

    class _StubConnB(_StubConnA):
        name = "stub_conn_b"

    monkeypatch.setattr(tool_adapter, "_connector_cache", {})
    monkeypatch.setattr(tool_adapter, "_CONNECTOR_CACHE_MAX_SIZE", 1)
    monkeypatch.setitem(ConnectorRegistry._connectors, "stub_conn_a", _StubConnA)
    monkeypatch.setitem(ConnectorRegistry._connectors, "stub_conn_b", _StubConnB)

    namespaced = {
        tool_adapter.CONNECTOR_CONFIGS_BY_NAME_KEY: {
            "stub_conn_a": {"access_token": "alpha-top-secret-value"},
            "stub_conn_b": {"access_token": "beta-top-secret-value"},
        }
    }

    res_a = await tool_adapter._dispatch_checked_tool("stub_conn_a", "ping", {}, namespaced, tenant_id=None)
    assert res_a == {"token": "alpha-top-secret-value"}
    assert all("alpha-top-secret-value" not in key for key in tool_adapter._connector_cache)

    res_b = await tool_adapter._dispatch_checked_tool("stub_conn_b", "ping", {}, namespaced, tenant_id=None)
    await asyncio.sleep(0)

    assert res_b == {"token": "beta-top-secret-value"}
    assert seen_configs["stub_conn_a"] == {"access_token": "alpha-top-secret-value"}
    assert seen_configs["stub_conn_b"] == {"access_token": "beta-top-secret-value"}
    assert disconnected == ["stub_conn_a"]
    assert all("beta-top-secret-value" not in key for key in tool_adapter._connector_cache)

    evicted = tool_adapter.invalidate_connector_cache("_global", "stub_conn_b")
    await asyncio.sleep(0)
    assert evicted == 1
    assert disconnected == ["stub_conn_a", "stub_conn_b"]


@pytest.mark.asyncio
async def test_gateway_refuses_soft_deleted_connector_and_invalidate_disconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ToolGateway._resolve_connector must refuse status='deleted' connectors."""
    constructed = 0

    class _DummyConn:
        def __init__(self, *, config: dict[str, object]) -> None:
            nonlocal constructed
            constructed += 1

        async def connect(self) -> None:
            return None

    class _DeletedStatusSession:
        async def execute(self, _stmt: object) -> SimpleNamespace:
            return SimpleNamespace(scalar_one_or_none=lambda: "deleted")

    @asynccontextmanager
    async def _fake_session(_tid: object, _cid: object = None):
        yield _DeletedStatusSession()

    monkeypatch.setattr(ConnectorRegistry, "get", lambda _name: _DummyConn)
    monkeypatch.setattr("core.database.get_tenant_session", _fake_session)

    gateway = ToolGateway()
    resolved = await gateway._resolve_connector(TENANT_ID, None, "zoho_books")
    assert resolved is None
    assert constructed == 0

    mock_conn = AsyncMock()
    gateway.register_connector("zoho_books", mock_conn, tenant_id=TENANT_ID, company_id=COMPANY_ID)
    removed = await gateway.invalidate_connector(TENANT_ID, "zoho_books")
    assert removed == 1
    mock_conn.disconnect.assert_awaited_once()
    assert (TENANT_ID, COMPANY_ID, "zoho_books") not in gateway._connectors


@pytest.mark.asyncio
async def test_base_connector_guarded_client_skips_redundant_sync_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guarded async requests must not allocate throwaway transports or run sync DNS validation."""
    from connectors.framework import base_connector as bc_mod

    transport_calls = 0
    sync_validate_calls = 0

    class _TestConn(BaseConnector):
        name = "test_guarded"
        base_url = "https://api.example.com"

        def _register_tools(self) -> None:
            return None

        async def _authenticate(self) -> None:
            return None

        def _connector_transport_and_dns(self):
            nonlocal transport_calls
            transport_calls += 1
            return httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})), False

    def _fail_sync(*_args: object, **_kwargs: object) -> None:
        nonlocal sync_validate_calls
        sync_validate_calls += 1
        raise AssertionError("sync egress validator should not run on guarded async requests")

    conn = _TestConn({"api_key": "synthetic-key"})
    await conn.connect()
    assert transport_calls == 1
    assert isinstance(conn._client, _GuardedAsyncClient)

    monkeypatch.setattr(bc_mod, "_validate_connector_egress_url", _fail_sync)
    result = await conn._get("/items")
    await conn.disconnect()

    assert result == {"ok": True}
    assert transport_calls == 1
    assert sync_validate_calls == 0


@pytest.mark.asyncio
async def test_youtube_health_check_redacts_api_key_in_error_url() -> None:
    """YouTubeConnector.health_check must strip ?key=... credentials from httpx error messages."""
    from connectors.comms.youtube import YouTubeConnector

    sample_param = "example-placeholder-000000"
    yt = YouTubeConnector({"api_key": sample_param})
    yt._api_key = sample_param
    yt._auth_headers = {}

    req = httpx.Request(
        "GET",
        f"https://www.googleapis.com/youtube/v3/search?part=snippet&q=test&key={sample_param}",
    )
    resp = httpx.Response(403, request=req)
    yt._get = AsyncMock(  # type: ignore[method-assign]
        side_effect=httpx.HTTPStatusError(
            f"Client error '403 Forbidden' for url '{req.url}'",
            request=req,
            response=resp,
        )
    )

    health = await yt.health_check()
    assert health["status"] == "unhealthy"
    assert sample_param not in health["error"]
    assert "key=[redacted]" in health["error"]


@pytest.mark.asyncio
async def test_sap_health_check_omits_business_partner_pii_and_auth_sets_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SapConnector.health_check must not return live A_BusinessPartner records and auth must set timeout."""
    import connectors.finance.sap as sap_mod
    from connectors.finance.sap import SapConnector

    captured_kwargs: dict[str, object] = {}

    class _RecordingClient:
        async def __aenter__(self) -> _RecordingClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def post(self, _url: str, **_kw: object) -> SimpleNamespace:
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"access_token": "sap-tok", "expires_in": 3600, "token_type": "bearer"},
            )

    def _factory(*_args: object, **kwargs: object) -> _RecordingClient:
        captured_kwargs.update(kwargs)
        return _RecordingClient()

    monkeypatch.setattr(sap_mod.httpx, "AsyncClient", _factory)
    sap = SapConnector(
        {
            "host": "tenant-1",
            "subdomain": "tenant-1",
            "region": "eu10",
            "client_id": "cid",
            "client_secret": "csec",
        }
    )
    await sap._authenticate()
    assert captured_kwargs.get("timeout") == sap.timeout_ms / 1000

    sap._odata_get = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"BusinessPartner": "1001", "BusinessPartnerFullName": "Sensitive Name"}]
    )
    health = await sap.health_check()
    assert health == {"status": "healthy", "records_checked": 1}
    assert "sample" not in health
    assert "Sensitive Name" not in json.dumps(health)


def test_dsc_adapter_blocks_arbitrary_files_traversal_and_enforces_cert_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DSCAdapter must reject non-PFX files, traversal paths, and paths outside AGENTICORG_DSC_CERT_DIR."""
    with pytest.raises(ValueError, match=r"\.pfx or \.p12"):
        DSCAdapter("/etc/passwd")._validated_cert_path()

    with pytest.raises(ValueError, match="traversal"):
        DSCAdapter("/var/certs/../etc/cert.pfx")._validated_cert_path()

    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()
    outside = tmp_path / "outside.pfx"
    outside.write_bytes(b"fake")
    inside = cert_dir / "tenant.pfx"
    inside.write_bytes(b"fake")

    monkeypatch.setenv("AGENTICORG_DSC_CERT_DIR", str(cert_dir))
    with pytest.raises(ValueError, match="AGENTICORG_DSC_CERT_DIR"):
        DSCAdapter(str(outside))._validated_cert_path()

    assert DSCAdapter(str(inside))._validated_cert_path() == inside.resolve()

    monkeypatch.delenv("AGENTICORG_DSC_CERT_DIR", raising=False)
    monkeypatch.setattr("core.config.settings.env", "production")
    with pytest.raises(ValueError, match="strict runtimes"):
        DSCAdapter(str(inside))._validated_cert_path()


@pytest.mark.asyncio
async def test_composio_adapter_passes_tenant_entity_id_via_to_thread() -> None:
    """ComposioConnectorAdapter must isolate tenant calls via entity_id and avoid blocking the loop."""
    mock_toolset = MagicMock()
    mock_toolset.execute_action.return_value = {"ok": True}
    fake_tools = [
        {
            "tool_name": "composio:notion:create_page",
            "app": "notion",
            "action": "create_page",
            "description": "Create Notion page",
            "auth_type": "oauth2",
            "connector_name": "composio",
        }
    ]
    to_thread_calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    with (
        patch.dict("os.environ", {"COMPOSIO_API_KEY": "synthetic-composio-key"}),
        patch("connectors.composio.adapter._COMPOSIO_AVAILABLE", True),
        patch("connectors.composio.adapter._ComposioToolSet", return_value=mock_toolset),
        patch("connectors.composio.adapter.discover_composio_tools", return_value=fake_tools),
        patch("connectors.composio.adapter.asyncio.to_thread", side_effect=_spy_to_thread),
    ):
        from connectors.composio.adapter import ComposioConnectorAdapter

        adapter = ComposioConnectorAdapter({"tenant_id": TENANT_ID})
        res = await adapter.execute_tool("composio:notion:create_page", {"title": "Doc"})

    assert res == {"success": True, "data": {"ok": True}}
    assert to_thread_calls == [mock_toolset.execute_action]
    mock_toolset.execute_action.assert_called_once_with(
        action="create_page",
        params={"title": "Doc"},
        entity_id=TENANT_ID,
    )


@pytest.mark.asyncio
async def test_update_connector_rename_migrates_connector_config_and_invalidates_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Renaming a connector must migrate ConnectorConfig.connector_name instead of orphaning creds."""
    from api.v1 import connectors as connectors_mod

    conn_id = uuid.uuid4()
    tid = uuid.UUID(TENANT_ID)
    connector_row = SimpleNamespace(
        id=conn_id,
        tenant_id=tid,
        name="legacy_crm",
        category="crm",
        base_url="https://crm.example.com",
        auth_type="api_key",
        auth_config={},
        secret_ref=None,
        tool_functions=[],
        data_schema_ref=None,
        rate_limit_rpm=60,
        timeout_ms=10000,
        description="",
        status="active",
        health_check_at=None,
        created_at=None,
        updated_at=None,
        owner_user_id=None,
    )
    cc_row = SimpleNamespace(
        connector_name="legacy_crm",
        display_name="legacy_crm",
    )

    class _RenameSession:
        def __init__(self) -> None:
            self._step = 0
            self.committed = False

        async def execute(self, _stmt: object) -> SimpleNamespace:
            self._step += 1
            if self._step == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: connector_row)
            if self._step == 2:
                return SimpleNamespace(scalar_one_or_none=lambda: None)  # duplicate check
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [cc_row]))

        async def commit(self) -> None:
            self.committed = True

        async def refresh(self, _obj: object) -> None:
            return None

    fake_session = _RenameSession()

    @asynccontextmanager
    async def _fake_session(_tid: object, _cid: object = None):
        yield fake_session

    invalidated: list[tuple[str, str | None]] = []
    monkeypatch.setattr(connectors_mod, "get_tenant_session", _fake_session)
    monkeypatch.setattr(connectors_mod, "require_connector_mutable", lambda _c, _caller: None)
    monkeypatch.setattr(
        tool_adapter,
        "invalidate_connector_cache",
        lambda tenant, name=None: invalidated.append((tenant, name)) or 0,
    )

    req = MagicMock()
    req.state = SimpleNamespace(user_id=str(uuid.uuid4()), role="admin", email="admin@example.com")
    body = connectors_mod.ConnectorUpdate(name="hubspot_crm")

    result = await connectors_mod.update_connector(
        conn_id=conn_id,
        body=body,
        request=req,
        tenant_id=TENANT_ID,
    )

    assert fake_session.committed is True
    assert connector_row.name == "hubspot_crm"
    assert cc_row.connector_name == "hubspot_crm"
    assert cc_row.display_name == "hubspot_crm"
    assert result["name"] == "hubspot_crm"
    assert invalidated == [(TENANT_ID, "legacy_crm"), (TENANT_ID, "hubspot_crm")]
