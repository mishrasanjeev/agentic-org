# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for RPA allowlist & route guard, ServiceNow timeout, A2A version,
Python SDK path encoding, and ratcheted core/workflows -> api layer boundary."""

from __future__ import annotations

import ast
import pathlib
import sys
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

# Baseline set of existing upward imports from core/ and workflows/ into api.*.
# New upward imports MUST NOT be added; refactoring PRs shrink this set.
_ALLOWED_UPWARD_IMPORTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("core/channels/runtime.py", "api.deps"),
        ("core/channels/runtime.py", "api.v1.agents"),
        ("core/channels/runtime.py", "api.v1.workflows"),
        ("core/commerce/artifact_freshness.py", "api.v1"),
        ("core/commerce/catalog_autosync.py", "api.v1"),
        ("core/commerce/network.py", "api.v1.commerce_ucp_publishing"),
        ("core/commerce/network_telegram.py", "api.v1.network"),
        ("core/commerce/ucp/handlers.py", "api.v1.commerce_ucp"),
        ("core/conversation/supervisor.py", "api.websocket.feed"),
        ("core/customer_agent/turns.py", "api.v1.agents"),
        ("core/demo_delivery.py", "api.v1.demo"),
        ("core/demo_delivery.py", "api.v1.sales"),
        ("core/insights/export_jobs.py", "api.v1.insights"),
        ("core/insights/export_jobs.py", "api.v1.insights_explore"),
        ("core/insights/packs.py", "api.v1.insights"),
        ("core/insights/platform.py", "api.v1.auth"),
        ("core/insights/scheduled.py", "api.v1.insights"),
        ("core/insights/telemetry.py", "api.v1.insights"),
        ("core/onboarding_desk/senders.py", "api.v1.agents"),
        ("core/ownership.py", "api.deps"),
        ("core/reports/generator.py", "api.v1.kpis"),
        ("core/seed_tenant.py", "api.v1.agents"),
        ("core/speech/assist.py", "api.v1.knowledge"),
        ("core/tasks/custom_domain_tasks.py", "api.v1.merchant_custom_domains"),
        ("core/tasks/health_snapshot.py", "api.v1.health"),
        ("core/tasks/rpa_tasks.py", "api.v1.rpa_schedules"),
        ("core/tasks/workflow_tasks.py", "api.v1.approvals"),
        ("core/tasks/workflow_tasks.py", "api.v1.workflows"),
        ("workflows/run_sync.py", "api.v1.workflows"),
    }
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "../egress_guard",
        "sub.module",
        "_registry",
        "__init__",
        "UPPER",
        "bad/name",
        "bad name",
    ],
)
async def test_rpa_executor_rejects_invalid_script_name(bad_name: str) -> None:
    from core.rpa.executor import execute_rpa_script

    with (
        patch("core.rpa.executor._PLAYWRIGHT_AVAILABLE", True),
        patch("core.rpa.executor.importlib.import_module") as mock_import,
    ):
        result = await execute_rpa_script(bad_name, {})

    assert result["success"] is False
    assert "Invalid RPA script name" in result["error"]
    mock_import.assert_not_called()


@pytest.mark.asyncio
async def test_rpa_executor_rejects_missing_script_without_importing() -> None:
    from core.rpa.executor import execute_rpa_script

    with (
        patch("core.rpa.executor._PLAYWRIGHT_AVAILABLE", True),
        patch("core.rpa.executor.importlib.import_module") as mock_import,
    ):
        result = await execute_rpa_script("missing_unknown_script_name", {})

    assert result["success"] is False
    assert "not found" in result["error"]
    mock_import.assert_not_called()


@pytest.mark.asyncio
async def test_rpa_executor_attaches_egress_route_guard_centrally() -> None:
    fake_module = ModuleType("rpa.scripts.route_guard_probe")

    async def fake_run(_page, _params):
        return {"ok": True}

    fake_module.run = fake_run  # type: ignore[attr-defined]

    mock_page = AsyncMock()
    mock_page.on = MagicMock()
    mock_page.route = AsyncMock()
    mock_page.screenshot = AsyncMock(return_value=b"\x89PNG")

    mock_context = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.set_default_timeout = MagicMock()

    mock_browser = AsyncMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_pw = AsyncMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    mock_cm = AsyncMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_pw)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    with (
        patch.dict(sys.modules, {"rpa.scripts.route_guard_probe": fake_module}),
        patch("core.rpa.executor._PLAYWRIGHT_AVAILABLE", True),
        patch("core.rpa.executor.async_playwright", return_value=mock_cm),
    ):
        from core.rpa.executor import execute_rpa_script

        result = await execute_rpa_script("route_guard_probe", {})

    assert result["success"] is True
    mock_page.route.assert_awaited_once()
    pattern, handler = mock_page.route.await_args.args
    assert pattern == "**/*"
    assert callable(handler)


@pytest.mark.asyncio
async def test_servicenow_authenticate_passes_explicit_timeout() -> None:
    from connectors.ops.servicenow import ServicenowConnector

    connector = ServicenowConnector({"instance": "acme-dev"})
    connector.timeout_ms = 12500
    connector._get_secret = lambda name: f"synthetic-{name}"  # type: ignore[method-assign]

    captured: dict[str, object] = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, path, data=None):
            captured["path"] = path
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json = MagicMock(return_value={"access_token": "tok-123"})
            return resp

    with patch("connectors.ops.servicenow.httpx.AsyncClient", _FakeClient):
        await connector._authenticate()

    assert captured["base_url"] == "https://acme-dev.service-now.com"
    assert captured["timeout"] == pytest.approx(12.5)
    assert connector._auth_headers["Authorization"] == "Bearer tok-123"


@pytest.mark.asyncio
async def test_a2a_agent_card_uses_pyproject_version() -> None:
    from api.v1.a2a import agent_card
    from api.v1.product_facts import _version_from_pyproject

    card = await agent_card()
    assert card["version"] == _version_from_pyproject()
    assert card["version"] != "4.0.0"


def test_python_sdk_encodes_and_validates_path_segments() -> None:
    sdk_root = str(_REPO_ROOT / "sdk")
    if sdk_root not in sys.path:
        sys.path.insert(0, sdk_root)
    from agenticorg.client import AgenticOrg

    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(200, json={"ok": True, "run_id": "r1", "status": "completed"})

    client = AgenticOrg(api_key="test-key", base_url="https://api.example.test")
    client._http.close()
    client._http = httpx.Client(
        base_url="https://api.example.test",
        transport=httpx.MockTransport(handler),
    )
    client.agents._http = client._http
    client.connectors._http = client._http
    client.workflows._http = client._http
    client.knowledge._http = client._http
    client.rpa._http = client._http
    client.bridges._http = client._http
    client.commerce._http = client._http
    client.a2a._http = client._http

    for bad in ("../admin", "foo/bar", "a?x=1", "a#frag", "..", ".", ""):
        with pytest.raises(ValueError, match="Invalid"):
            client.agents.get(bad)
        with pytest.raises(ValueError, match="Invalid"):
            client.connectors.health(bad)
        with pytest.raises(ValueError, match="Invalid"):
            client.workflows.get(bad)
        with pytest.raises(ValueError, match="Invalid"):
            client.knowledge.delete(bad)
        with pytest.raises(ValueError, match="Invalid"):
            client.rpa.run(bad)
        with pytest.raises(ValueError, match="Invalid"):
            client.bridges.status(bad)
        with pytest.raises(ValueError, match="Invalid"):
            client.commerce.onboarding_packet(bad)
        with pytest.raises(ValueError, match="Invalid"):
            client.a2a.revoke_buyer_access(bad)

    client.agents.get("agent id+1")
    client.agents.run("11111111-1111-4111-8111-111111111111")
    client.connectors.get("conn+1")
    client.connectors.health("conn+1")
    client.connectors.test("conn+1")
    client.a2a.revoke_buyer_access("acc+1")
    client.workflows.get("wf+1")
    client.workflows.run("wf+1")
    client.workflows.get_run("run+1")
    client.workflows.cancel_run("run+1")
    client.knowledge.delete("doc+1")
    client.rpa.run("script+1")
    client.bridges.status("br+1")
    client.bridges.deregister("br+1")
    client.bridges.route("tally+1", {"op": "ping"})
    client.commerce.onboarding_packet("pkt+1")
    client.commerce.protocol_adapter("schema org", merchant_id="m1", seller_agent_id="s1")

    assert seen_paths[0] == "/api/v1/agents/agent%20id%2B1"
    assert "/api/v1/agents/11111111-1111-4111-8111-111111111111/run" in seen_paths
    assert "/api/v1/connectors/conn%2B1" in seen_paths
    assert "/api/v1/connectors/conn%2B1/health" in seen_paths
    assert "/api/v1/connectors/conn%2B1/test" in seen_paths
    assert "/api/v1/a2a/commerce/buyer-access/acc%2B1" in seen_paths
    assert "/api/v1/workflows/wf%2B1" in seen_paths
    assert "/api/v1/workflows/wf%2B1/run" in seen_paths
    assert "/api/v1/workflows/runs/run%2B1" in seen_paths
    assert "/api/v1/workflows/runs/run%2B1/cancel" in seen_paths
    assert "/api/v1/knowledge/documents/doc%2B1" in seen_paths
    assert "/api/v1/rpa/scripts/script%2B1/run" in seen_paths
    assert "/api/v1/bridge/br%2B1/status" in seen_paths
    assert "/api/v1/bridge/br%2B1" in seen_paths
    assert "/api/v1/bridge/route/tally%2B1" in seen_paths
    assert "/api/v1/commerce/runtime/seller-agents/onboarding-packets/pkt%2B1" in seen_paths
    assert any(
        p.startswith("/api/v1/commerce/runtime/protocol-adapters/schema%20org?")
        for p in seen_paths
    )
    client.close()


def test_core_and_workflows_add_no_new_upward_imports_to_api() -> None:
    """Architecture ratchet: core/ and workflows/ must never add new imports from api.*."""
    discovered: set[tuple[str, str]] = set()
    for root_name in ("core", "workflows"):
        for py_path in sorted((_REPO_ROOT / root_name).rglob("*.py")):
            rel = py_path.relative_to(_REPO_ROOT).as_posix()
            tree = ast.parse(py_path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and (
                    node.module == "api" or node.module.startswith("api.")
                ):
                    discovered.add((rel, node.module))
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "api" or alias.name.startswith("api."):
                            discovered.add((rel, alias.name))

    unexpected = sorted(discovered - _ALLOWED_UPWARD_IMPORTS)
    assert not unexpected, (
        "New upward import(s) from core/ or workflows/ into api.* detected; "
        f"extract shared logic into core/ instead: {unexpected}"
    )
