# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Phase 1 regression tests: Grantex SDK 0.10.1 upgrade, async offloading,
single-flight SWR JWKS caching, buyer A2A stream auth, and httpsig hardening.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from grantex import AsyncGrantex, Grantex, GrantexApiError
from jwt.algorithms import RSAAlgorithm

from auth import grantex_middleware as gm
from auth import grantex_registration as gr
from core.langgraph import agent_graph, grantex_auth


def _make_rsa_jwk(kid: str = "kid-swr-1") -> dict[str, object]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return jwk


# ── core/langgraph/grantex_auth.py ────────────────────────────────────────


def test_verify_grant_scopes_raises_grantex_api_error_403_not_type_error() -> None:
    fake_client = MagicMock()
    fake_client.tokens.verify.return_value = SimpleNamespace(
        grant_id="grnt_1",
        agent_did="did:grantex:ag_1",
        principal_id="user_1",
        scopes=["agenticorg:finance:read"],
        expires_at="2027-01-01T00:00:00Z",
    )
    with patch.object(grantex_auth, "get_grantex_client", return_value=fake_client):
        with pytest.raises(GrantexApiError) as exc_info:
            grantex_auth.verify_grant_scopes(
                "placeholder-jwt",
                ["agenticorg:finance:read", "tool:tally:write:post_voucher"],
            )
    assert exc_info.value.status_code == 403
    assert "tool:tally:write:post_voucher" in str(exc_info.value)


async def test_register_agent_on_grantex_and_delegate_offload_to_thread() -> None:
    fake_client = MagicMock()
    fake_client.agents.register.return_value = SimpleNamespace(id="ag_async_1", did="did:grantex:ag_async_1")
    fake_client.grants.delegate.return_value = {"grantId": "grnt_child_1", "grantToken": "placeholder-child-jwt"}
    to_thread_calls: list[str] = []

    async def fake_to_thread(fn, *args, **kwargs):
        to_thread_calls.append(getattr(fn, "__name__", repr(fn)))
        return fn(*args, **kwargs)

    with (
        patch.object(grantex_auth, "get_grantex_client", return_value=fake_client),
        patch.object(grantex_auth.asyncio, "to_thread", side_effect=fake_to_thread),
    ):
        agent = await grantex_auth.register_agent_on_grantex(
            name="Finance Bot",
            agent_type="accountant",
            domain="finance",
            authorized_tools=[],
        )
        delegated = await grantex_auth.delegate_to_child_agent(
            parent_grant_token="placeholder-parent-jwt",
            child_agent_id="ag_async_1",
            child_scopes=["agenticorg:finance:read"],
            expires_in="4h",
        )

    assert agent.id == "ag_async_1"
    assert delegated["grantId"] == "grnt_child_1"
    assert len(to_thread_calls) == 2
    fake_client.agents.register.assert_called_once()
    fake_client.grants.delegate.assert_called_once_with(
        parent_grant_token="placeholder-parent-jwt",
        sub_agent_id="ag_async_1",
        scopes=["agenticorg:finance:read"],
        expires_in="4h",
    )


async def test_get_async_grantex_client_returns_async_grantex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRANTEX_API_KEY", "gx_test_placeholder_key")
    client = grantex_auth.get_async_grantex_client()
    try:
        assert isinstance(client, AsyncGrantex)
    finally:
        await client.aclose()


def test_get_async_grantex_client_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GRANTEX_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GRANTEX_API_KEY"):
        grantex_auth.get_async_grantex_client()


# ── auth/grantex_registration.py ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (28800, "8h"),
        (3600, "1h"),
        (120, "2m"),
        (90, "90s"),
        ("4h", "4h"),
        (" 30m ", "30m"),
        ("", "8h"),
        (None, "8h"),
        ("7200", "2h"),
    ],
)
def test_normalize_expires_in_converts_ints_to_duration_strings(raw: str | int | None, expected: str) -> None:
    assert gr._normalize_expires_in(raw) == expected


@pytest.mark.parametrize("bad", [0, -10, True])
def test_normalize_expires_in_rejects_non_positive_or_bool(bad: Any) -> None:
    with pytest.raises(ValueError, match="expires_in"):
        gr._normalize_expires_in(bad)


def test_setup_delegation_normalizes_integer_expires_in() -> None:
    fake_client = MagicMock()
    fake_client.grants.delegate.return_value = {"grantId": "grnt_norm_1"}
    with patch.object(gr, "_get_grantex_client", return_value=fake_client):
        result = gr.setup_delegation(
            parent_grant_token="placeholder-parent-jwt",
            child_grantex_agent_id="ag_child_1",
            child_scopes=["agenticorg:finance:read"],
            expires_in=28800,
        )
    assert result == {"grantId": "grnt_norm_1"}
    fake_client.grants.delegate.assert_called_once_with(
        parent_grant_token="placeholder-parent-jwt",
        sub_agent_id="ag_child_1",
        scopes=["agenticorg:finance:read"],
        expires_in="8h",
    )


def test_update_agent_scopes_uses_official_sdk_patch_on_real_grantex_client() -> None:
    seen_requests: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path, json.loads(request.content.decode())))
        return httpx.Response(
            200,
            json={
                "agentId": "ag_patch_1",
                "did": "did:grantex:ag_patch_1",
                "developerId": "dev_1",
                "name": "Test Agent",
                "description": "",
                "scopes": ["agenticorg:sales:read"],
                "status": "active",
                "createdAt": "2026-12-27T00:00:00Z",
                "updatedAt": "2026-12-27T00:00:00Z",
            },
        )

    client = Grantex(api_key="gx_test_placeholder", base_url="https://auth.example.test")
    client._http._client = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://auth.example.test")
    try:
        gr.update_agent_scopes(client, "ag_patch_1", ["agenticorg:sales:read"])
    finally:
        client.close()

    assert seen_requests == [("PATCH", "/v1/agents/ag_patch_1", {"scopes": ["agenticorg:sales:read"]})]


# ── core/langgraph/agent_graph.py ─────────────────────────────────────────


async def test_validate_tool_scopes_offloads_enforce_connector_grant_to_thread() -> None:
    from langchain_core.messages import AIMessage

    called_via_to_thread = False

    async def fake_to_thread(fn, *args, **kwargs):
        nonlocal called_via_to_thread
        called_via_to_thread = True
        return fn(*args, **kwargs)

    ai_msg = AIMessage(content="", tool_calls=[{"name": "list_contacts", "args": {}, "id": "call_1"}])
    state = {"messages": [ai_msg], "grant_token": "placeholder-jwt", "agent_id": "ag_1"}

    with (
        patch.object(agent_graph, "get_grantex_client", return_value=MagicMock()),
        patch.object(agent_graph, "_build_tool_index", return_value={"list_contacts": ("hubspot", "desc")}),
        patch.object(agent_graph, "enforce_connector_grant", return_value=SimpleNamespace(allowed=True, reason="")),
        patch.object(agent_graph.asyncio, "to_thread", side_effect=fake_to_thread),
    ):
        out = await agent_graph.validate_tool_scopes(state)  # type: ignore[arg-type]

    assert out == {}
    assert called_via_to_thread is True


# ── auth/grantex_middleware.py (Single-Flight + SWR JWKS + buyer stream) ──


def test_jwks_cache_coalesces_concurrent_fetches_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    gm._reset_jwks_cache()
    jwk = _make_rsa_jwk("kid-sf-1")
    fetch_count = 0
    fetch_lock = threading.Lock()
    entered = threading.Event()

    def fake_get(url: str, timeout: float) -> SimpleNamespace:
        nonlocal fetch_count
        with fetch_lock:
            fetch_count += 1
        entered.set()
        time.sleep(0.05)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"keys": [jwk]})

    monkeypatch.setattr(httpx, "get", fake_get)
    try:
        jwks_uri = "https://issuer.example/.well-known/jwks.json"
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(gm._cached_signing_key, jwks_uri, "kid-sf-1") for _ in range(8)]
            keys = [f.result() for f in futs]
        assert len(keys) == 8
        assert fetch_count == 1
    finally:
        gm._reset_jwks_cache()


def test_jwks_cache_swr_serves_stale_key_on_transient_failure_and_fails_closed_on_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gm._reset_jwks_cache()
    jwks_uri = "https://issuer.example/.well-known/jwks.json"
    jwk = _make_rsa_jwk("kid-swr-1")

    def ok_get(url: str, timeout: float) -> SimpleNamespace:
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"keys": [jwk]})

    monkeypatch.setattr(httpx, "get", ok_get)
    try:
        initial_key = gm._cached_signing_key(jwks_uri, "kid-swr-1")
        # Expire fresh window while staying inside SWR stale grace window.
        now = time.monotonic()
        with gm._jwks_lock:
            gm._jwks_keys[(jwks_uri, "kid-swr-1")] = (now - 1.0, now + 120.0, initial_key)

        def fail_get(url: str, timeout: float) -> SimpleNamespace:
            raise httpx.ConnectTimeout("upstream blip")

        monkeypatch.setattr(httpx, "get", fail_get)
        stale_returned = gm._cached_signing_key(jwks_uri, "kid-swr-1")
        assert stale_returned is initial_key

        # Explicit key rotation (JWKS responds 200 without kid) must fail closed.
        def rotated_get(url: str, timeout: float) -> SimpleNamespace:
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"keys": [_make_rsa_jwk("kid-new-2")]})

        monkeypatch.setattr(httpx, "get", rotated_get)
        with pytest.raises(gm.GrantexAuthError, match="no unique RSA key"):
            gm._cached_signing_key(jwks_uri, "kid-swr-1")
    finally:
        gm._reset_jwks_cache()


def test_buyer_credential_allowed_on_a2a_message_stream_and_blocked_elsewhere() -> None:
    app = FastAPI()
    app.add_middleware(gm.GrantexAuthMiddleware)

    @app.post("/api/v1/a2a/message:stream")
    async def a2a_stream() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/v1/agents")
    async def agents_list() -> dict[str, bool]:
        return {"ok": True}

    fake_identity = SimpleNamespace(
        access_id="acc_1",
        tenant_id="00000000-0000-0000-0000-000000000001",
        buyer_agent_id="shopper-01",
        merchant_id="merchant.example",
        seller_agent_id="00000000-0000-0000-0000-000000000002",
    )

    client = TestClient(app)
    headers = {"Authorization": "Bearer ao_buyer_placeholder_token"}

    with (
        patch("core.commerce.a2a_buyer_access.resolve_buyer_token", AsyncMock(return_value=fake_identity)),
        patch.object(gm, "clear_auth_failures", AsyncMock(return_value=None)),
    ):
        resp_stream = client.post("/api/v1/a2a/message:stream", headers=headers)
        assert resp_stream.status_code == 200
        assert resp_stream.json() == {"ok": True}

        resp_agents = client.get("/api/v1/agents", headers=headers)
        assert resp_agents.status_code == 403
        assert resp_agents.json()["detail"] == "Buyer credential is A2A-only"


# ── grantex-agent-httpsig security/DoS upgrade checks ─────────────────────


def test_httpsig_in_memory_nonce_store_enforces_max_entries_bound() -> None:
    from grantex_agent_httpsig import InMemoryNonceStore

    now = 1_700_000_000
    store = InMemoryNonceStore(clock=lambda: now, max_entries=5)
    for i in range(12):
        assert store.check_and_store("key-1", f"nonce-{i}", now + 60) is True
    assert store.check_and_store("key-1", "nonce-11", now + 60) is False
    assert len(store._seen) <= 5
