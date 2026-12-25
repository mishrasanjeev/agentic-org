# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 2 regression tests: DB-outside-network Sagas, timeouts, bulkheads, circuit breaker & secondary offloads."""

from __future__ import annotations

import asyncio
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from connectors.composio.adapter import ComposioConnectorAdapter
from connectors.framework import base_connector
from connectors.framework.circuit_breaker import CircuitBreaker, CircuitState
from core.config import settings
from core.pii.redactor import PIIRedactor
from core.rag import query as rag_query
from core.rpa import agentic_browser
from core.rpa import tools as rpa_tools
from core.tool_gateway.gateway import ToolGateway


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: object, ex: int | None = None) -> bool:
        self.store[key] = str(value)
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def incr(self, key: str) -> int:
        val = int(self.store.get(key, "0")) + 1
        self.store[key] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.mark.asyncio
async def test_circuit_breaker_tenant_isolation_half_open_max_and_redis_fail_open() -> None:
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout=10, half_open_max=2)
    fake = _FakeRedis()
    cb.redis = fake  # type: ignore[assignment]

    # Tenant A trips the breaker; tenant B remains completely unaffected.
    await cb.record_failure("shopify", tenant_id="tenant-a")
    await cb.record_failure("shopify", tenant_id="tenant-a")
    assert await cb.can_execute("shopify", tenant_id="tenant-a") is False
    assert await cb.can_execute("shopify", tenant_id="tenant-b") is True
    assert fake.ttls.get("cb:tenant-a:shopify:state", 0) >= 600

    # Simulate recovery timeout elapsed -> enters HALF_OPEN and enforces half_open_max=2.
    fake.store["cb:tenant-a:shopify:last_fail"] = "0"
    assert await cb.can_execute("shopify", tenant_id="tenant-a") is True  # probe 1 (transitions OPEN->HALF_OPEN)
    assert await cb._get_state("tenant-a:shopify") == CircuitState.HALF_OPEN
    assert await cb.can_execute("shopify", tenant_id="tenant-a") is True  # probe 2
    assert await cb.can_execute("shopify", tenant_id="tenant-a") is False  # probe 3 rejected!

    await cb.record_success("shopify", tenant_id="tenant-a")
    assert await cb._get_state("tenant-a:shopify") == CircuitState.CLOSED

    # Redis outage fails open rather than blocking all connectors.
    broken = AsyncMock()
    broken.get.side_effect = RedisConnectionError("redis down")
    cb.redis = broken
    assert await cb.can_execute("shopify", tenant_id="tenant-a") is True


@pytest.mark.asyncio
async def test_tool_gateway_bulkhead_timeout_and_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "tool_timeout_enforce_enabled", True)
    monkeypatch.setattr(settings, "tool_default_timeout_seconds", 0.05)
    monkeypatch.setattr(settings, "tool_connector_concurrency_limit", 2)
    monkeypatch.setattr(settings, "circuit_breaker_enabled", True)

    cb = CircuitBreaker(failure_threshold=1, recovery_timeout=60, half_open_max=1)
    cb.redis = _FakeRedis()  # type: ignore[assignment]

    active = 0
    max_active = 0

    class _SlowConnector:
        async def execute_tool(self, tool_name: str, params: dict) -> dict:
            nonlocal active, max_active
            if tool_name == "hang":
                await asyncio.sleep(0.3)
                return {"ok": True}
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.02)
                return {"ok": True}
            finally:
                active -= 1

    gw = ToolGateway(circuit_breaker=cb)
    gw.register_connector("demo", _SlowConnector(), tenant_id="t1")
    from auth.run_grants import NO_RUN_GRANT_FOR_TESTS

    with patch("core.tool_gateway.gateway.tool_registry.screen_call", new=AsyncMock(return_value=None)):
        # Bulkhead caps concurrency at 2 across 5 simultaneous tool calls.
        results = await asyncio.gather(
            *(
                gw.execute(
                    tenant_id="t1",
                    agent_id="a1",
                    agent_scopes=["tool:demo:admin"],
                    connector_name="demo",
                    tool_name="fast",
                    params={},
                    run_grant=NO_RUN_GRANT_FOR_TESTS,
                )
                for _ in range(5)
            )
        )
        assert all(r == {"ok": True} for r in results), f"unexpected results: {results}"
        assert max_active <= 2

        # Enforced timeout trips E1001 and opens the circuit breaker (threshold=1).
        timed_out = await gw.execute(
            tenant_id="t1",
            agent_id="a1",
            agent_scopes=["tool:demo:admin"],
            connector_name="demo",
            tool_name="hang",
            params={},
            run_grant=NO_RUN_GRANT_FOR_TESTS,
        )
        assert timed_out["error"]["code"] == "E1001"

        # Subsequent call short-circuits immediately with E1008.
        short_circuited = await gw.execute(
            tenant_id="t1",
            agent_id="a1",
            agent_scopes=["tool:demo:admin"],
            connector_name="demo",
            tool_name="fast",
            params={},
            run_grant=NO_RUN_GRANT_FOR_TESTS,
        )
        assert short_circuited["error"]["code"] == "E1008"


def test_llm_factory_builders_pass_explicit_timeout_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.langgraph import llm_factory

    monkeypatch.setattr(settings, "llm_request_timeout_seconds", 45.0)
    monkeypatch.setattr(settings, "llm_max_retries", 1)

    with (
        patch.object(llm_factory, "_resolve_cloud_api_key", return_value="test-key"),
        patch("langchain_google_genai.ChatGoogleGenerativeAI") as mock_gemini,
        patch("langchain_anthropic.ChatAnthropic") as mock_anthropic,
        patch("langchain_openai.ChatOpenAI") as mock_openai,
    ):
        llm_factory._build_gemini_model("gemini-3.6-flash", 0.2, 1024, "t1")
        g_kwargs = mock_gemini.call_args.kwargs
        assert g_kwargs["timeout"] == 45.0
        assert g_kwargs["max_retries"] == 1
        assert "temperature" not in g_kwargs  # Gemini 3.x must never receive temperature

        llm_factory._build_anthropic_model("claude-sonnet-4-20250514", 0.2, 1024, "t1")
        a_kwargs = mock_anthropic.call_args.kwargs
        assert a_kwargs["default_request_timeout"] == 45.0
        assert a_kwargs["max_retries"] == 1

        llm_factory._build_openai_model("gpt-4o-mini", 0.2, 1024, "t1")
        o_kwargs = mock_openai.call_args.kwargs
        assert o_kwargs["request_timeout"] == 45.0
        assert o_kwargs["max_retries"] == 1


@pytest.mark.asyncio
async def test_browser_download_enforces_streaming_size_cap_and_rpa_clamps_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agentic_browser_enabled", True)
    monkeypatch.setattr(settings, "media_max_upload_bytes", 10)

    yielded_chunks = 0

    async def _huge_stream():
        nonlocal yielded_chunks
        for _ in range(100):
            yielded_chunks += 1
            yield b"012345"

    resp = MagicMock(status_code=200, headers={"content-type": "application/octet-stream"})
    resp.aiter_bytes = _huge_stream
    stream_cm = AsyncMock()
    stream_cm.__aenter__.return_value = resp
    stream_cm.__aexit__.return_value = False
    client = AsyncMock()
    client.stream = MagicMock(return_value=stream_cm)
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False

    with (
        patch("core.rpa.agentic_browser.validate_egress_url", new=AsyncMock()),
        patch("core.rpa.agentic_browser.httpx.AsyncClient", return_value=client),
    ):
        out = await agentic_browser.browser_download(
            "https://merchant.example/large.bin",
            tenant_id=str(uuid.uuid4()),
        )
    assert out == {"ok": False, "error": "download_too_large"}
    assert yielded_chunks == 2  # aborted on second chunk (12 > 10), never read all 100 chunks!

    with patch("core.rpa.executor.execute_rpa_script", new=AsyncMock(return_value={"ok": True})) as mock_exec:
        await rpa_tools._browser_rpa_execute("sample_script", timeout_s=9999)
        assert mock_exec.call_args.kwargs["timeout_s"] == 300
        await rpa_tools._browser_rpa_execute("sample_script", timeout_s=-5)
        assert mock_exec.call_args.kwargs["timeout_s"] == 1


def test_base_connector_gcp_secret_cache_and_timeout() -> None:
    base_connector.clear_gcp_secret_cache()
    fake_client = MagicMock()
    fake_client.access_secret_version.return_value = types.SimpleNamespace(
        payload=types.SimpleNamespace(data=b'{"api_key":"secret-val"}')
    )
    ref = "gcp://projects/p1/secrets/s1/versions/latest"
    with patch.object(base_connector, "_get_sm_client", return_value=fake_client):
        first = base_connector.BaseConnector._resolve_gcp_secret(ref, "api_key")
        second = base_connector.BaseConnector._resolve_gcp_secret(ref, "api_key")
        assert first == "secret-val"
        assert second == "secret-val"
        assert fake_client.access_secret_version.call_count == 1
        assert fake_client.access_secret_version.call_args.kwargs.get("timeout") == 5.0
    base_connector.clear_gcp_secret_cache()


@pytest.mark.asyncio
async def test_pii_aredact_and_rag_parallel_variants_and_composio_timeout() -> None:
    redactor = PIIRedactor()
    redacted, token_map = await redactor.aredact("Email test@example.com please")
    assert "test@example.com" not in redacted
    assert token_map

    # RAG query variant searches run concurrently and preserve order.
    in_flight = 0
    max_in_flight = 0

    async def fake_search(q: str) -> list[dict]:
        nonlocal in_flight, max_in_flight
        if q == "base":
            return [{"id": "d0", "score": 0.1}]
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            return [{"id": f"doc-{q}", "score": 0.9}]
        finally:
            in_flight -= 1

    plan = rag_query.Plan(original="base", normalised="base", variants=("v1", "v2", "v3"), rules=("test",))
    fused, trace = await rag_query.retrieve(
        plan,
        top_k=5,
        search=fake_search,
        key=lambda h: h["id"],
        score_of=lambda h: h["score"],
        rescore=lambda h, s: {**h, "score": s},
    )
    assert max_in_flight >= 2
    search_queries = [s["query"] for s in trace.steps if s["stage"] == "search"]
    assert search_queries == ["base", "v1", "v2", "v3"]
    assert len(fused) == 4

    # Composio adapter bounds execute_action with self.timeout_ms.
    adapter = ComposioConnectorAdapter.__new__(ComposioConnectorAdapter)
    adapter.timeout_ms = 50
    adapter._entity_id = None

    def slow_action(**_kwargs):
        import time

        time.sleep(0.3)
        return {"ok": True}

    adapter._composio_toolset = types.SimpleNamespace(execute_action=slow_action)
    handler = adapter._make_handler({"app": "notion", "action": "create_page", "description": "test"})
    out = await handler(title="hi")
    assert "timed out" in out["error"].lower()


@pytest.mark.asyncio
async def test_shopify_reader_does_not_retry_non_retryable_4xx() -> None:
    from core.commerce.c6z_runtime_vertical import ShopifyAdminGraphQLClient, ShopifyCredentials

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"errors": "Unauthorized"}, request=request)

    reader = ShopifyAdminGraphQLClient(
        ShopifyCredentials(
            shop_domain="merchant.myshopify.com",
            admin_access_token="tok",
            api_version="2025-10",
        ),
        transport=httpx.MockTransport(handler),
        retry_attempts=3,
        retry_backoff_seconds=0.001,
    )
    with pytest.raises(httpx.HTTPStatusError):
        await reader.fetch_products(page_size=10, max_pages=1)
    assert calls == 1
