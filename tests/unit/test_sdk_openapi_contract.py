# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Contract tests verifying Python sync & async SDK calls against live FastAPI OpenAPI."""

from __future__ import annotations

import importlib
import json
import pathlib
import re
import sys
import uuid
from typing import Any

import httpx
import pytest

from api.main import app


def _load_sdk_classes() -> tuple[Any, Any]:
    sdk_root = str(pathlib.Path(__file__).resolve().parents[2] / "sdk")
    if sdk_root not in sys.path:
        sys.path.insert(0, sdk_root)
    mod = importlib.import_module("agenticorg")
    return mod.AgenticOrg, mod.AsyncAgenticOrg


AgenticOrg, AsyncAgenticOrg = _load_sdk_classes()

_AGENT_ID = str(uuid.UUID("11111111-1111-4111-8111-111111111111"))
_COMPANY_ID = str(uuid.UUID("22222222-2222-4222-8222-222222222222"))
_ASSET_ID = str(uuid.UUID("33333333-3333-4333-8333-333333333333"))
_THREAD_ID = str(uuid.UUID("44444444-4444-4444-8444-444444444444"))
_SESSION_ID = str(uuid.UUID("55555555-5555-4555-8555-555555555555"))
_DATASET_ID = str(uuid.UUID("66666666-6666-4666-8666-666666666666"))
_RUN_ID = str(uuid.UUID("77777777-7777-4777-8777-777777777777"))
_HITL_ID = str(uuid.UUID("88888888-8888-4888-8888-888888888888"))
_TEAM_ID = str(uuid.UUID("99999999-9999-4999-8999-999999999999"))
_ACCESS_ID = str(uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"))


def _template_to_regex(template: str) -> re.Pattern[str]:
    escaped = re.escape(template)
    pattern = re.sub(r"\\\{[^}]+\\\}", r"[^/]+", escaped)
    return re.compile(f"^{pattern}$")


def _resolve_schema(openapi: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        return openapi["components"]["schemas"][name]
    return schema


def _assert_calls_match_openapi(recorded: list[dict[str, Any]]) -> None:
    openapi = app.openapi()
    paths: dict[str, Any] = openapi["paths"]
    compiled = [(tmpl, _template_to_regex(tmpl), spec) for tmpl, spec in paths.items()]

    for call in recorded:
        method = call["method"].lower()
        path = call["path"]
        matched_spec: dict[str, Any] | None = None
        matched_tmpl: str | None = None
        # Exact match first, then template match
        if path in paths and method in paths[path]:
            matched_tmpl = path
            matched_spec = paths[path][method]
        else:
            for tmpl, rx, spec in compiled:
                if rx.match(path) and method in spec:
                    matched_tmpl = tmpl
                    matched_spec = spec
                    break

        assert matched_spec is not None, f"SDK called {method.upper()} {path}, which does not exist in FastAPI OpenAPI"

        # Verify required query parameters are present
        for param in matched_spec.get("parameters", []):
            if param.get("in") == "query" and param.get("required"):
                assert param["name"] in call["params"], (
                    f"{method.upper()} {matched_tmpl} requires query param {param['name']!r}, got {call['params']}"
                )

        # Verify JSON request body required fields and enum constraints
        req_body = matched_spec.get("requestBody", {}).get("content", {}).get("application/json", {})
        if req_body and isinstance(call["json"], dict):
            schema = _resolve_schema(openapi, req_body.get("schema", {}))
            for req_field in schema.get("required", []):
                assert req_field in call["json"], (
                    f"{method.upper()} {matched_tmpl} requires JSON field {req_field!r}, got {sorted(call['json'])}"
                )
            props = schema.get("properties", {})
            for field_name, value in call["json"].items():
                if field_name in props and value is not None:
                    prop_schema = _resolve_schema(openapi, props[field_name])
                    allowed = prop_schema.get("enum")
                    if allowed is not None:
                        assert value in allowed, (
                            f"{method.upper()} {matched_tmpl} field {field_name!r}={value!r} not in {allowed}"
                        )


def _make_recorder_handler(recorded: list[dict[str, Any]]):
    def _handler(request: httpx.Request) -> httpx.Response:
        json_body: Any = None
        content_type = request.headers.get("content-type", "")
        if "json" in content_type and request.content:
            json_body = json.loads(request.content.decode("utf-8"))
        recorded.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": dict(request.url.params),
                "json": json_body,
                "headers": dict(request.headers),
            }
        )
        accept = request.headers.get("accept", "")
        if "text/event-stream" in accept:
            sse_payload = (
                'event: text.delta\ndata: {"delta":"ok"}\n\n'
                'event: run.completed\ndata: {"status":"completed"}\n\n'
            )
            return httpx.Response(
                200,
                text=sse_payload,
                headers={"content-type": "text/event-stream"},
            )
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=b"raw-bytes", headers={"content-type": "application/octet-stream"})
        if request.url.path == "/api/v1/voice/synthesize:stream":
            return httpx.Response(200, content=b"audio-bytes", headers={"content-type": "audio/mpeg"})
        if request.method == "DELETE" and request.url.path.startswith("/api/v1/media/"):
            return httpx.Response(204)
        if request.url.path == "/api/v1/governed-cases" and request.method == "GET":
            return httpx.Response(200, json={"cases": []})
        if request.url.path == "/api/v1/agents" and request.method == "GET":
            return httpx.Response(200, json={"items": [{"id": _AGENT_ID}]})
        if request.url.path.endswith("/run"):
            return httpx.Response(200, json={"run_id": _RUN_ID, "status": "completed", "output": {}})
        return httpx.Response(200, json={"ok": True, "id": _RUN_ID})

    return _handler


def test_sync_and_async_clients_expose_identical_22_resources() -> None:
    expected = {
        "agents",
        "connectors",
        "sop",
        "a2a",
        "mcp",
        "cases",
        "workflows",
        "knowledge",
        "voice",
        "rpa",
        "bridges",
        "commerce",
        "media",
        "chat",
        "memory",
        "evals",
        "guardrails",
        "approvals",
        "tool_registry",
        "spend",
        "agent_teams",
        "traces",
    }
    sync_client = AgenticOrg(api_key="test-key", base_url="https://api.example.test")
    async_client = AsyncAgenticOrg(api_key="test-key", base_url="https://api.example.test")
    try:
        for attr in expected:
            assert hasattr(sync_client, attr), f"Sync AgenticOrg missing resource {attr}"
            assert hasattr(async_client, attr), f"AsyncAgenticOrg missing resource {attr}"
    finally:
        sync_client.close()


def test_sync_sdk_wave_1_to_6_contract_against_live_openapi() -> None:
    recorded: list[dict[str, Any]] = []
    with AgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_make_recorder_handler(recorded)),
    ) as client:
        client.agents.list(domain="finance")
        client.agents.get(_AGENT_ID)
        client.agents.run(_AGENT_ID, inputs={"q": "hi"}, company_id=_COMPANY_ID)
        assert len(list(client.agents.stream(_AGENT_ID, replay_run_id=_RUN_ID, after_seq=1, last_event_id="1"))) == 2
        client.agents.delegate(_AGENT_ID, scopes=["finance:read"])

        assert len(list(client.a2a.stream_message("hello"))) == 2
        client.a2a.get_task(_RUN_ID)
        client.a2a.list_buyer_access("merchant-1")
        client.a2a.revoke_buyer_access(_ACCESS_ID)
        client.mcp.stream("tools/list")

        client.media.upload(filename="doc.pdf", content=b"%PDF-1.4", mime_type="application/pdf")
        client.media.get(_ASSET_ID)
        assert client.media.download(_ASSET_ID) == b"raw-bytes"
        assert client.media.delete(_ASSET_ID) == {}

        client.chat.query("cash runway", company_id=_COMPANY_ID)
        client.chat.history(company_id=_COMPANY_ID)
        client.chat.status()
        client.chat.list_threads(company_id=_COMPANY_ID)
        client.chat.create_thread(company_id=_COMPANY_ID, title="Q4")
        client.chat.get_thread(_THREAD_ID)
        client.chat.update_thread(_THREAD_ID, pinned=True)
        assert len(list(client.chat.stream_message(_THREAD_ID, query="hi"))) == 2
        client.chat.delete_thread(_THREAD_ID)

        client.voice.engines()
        client.voice.transcribe(filename="clip.wav", content=b"RIFF")
        assert client.voice.synthesize("Hello") == b"audio-bytes"
        assert len(list(client.voice.synthesize_stream("Hello"))) == 2
        client.voice.create_session(agent_id=_AGENT_ID, locale="en-IN", transport="ws")
        client.voice.list_sessions(agent_id=_AGENT_ID)
        client.voice.get_session(_SESSION_ID)
        client.voice.step_up(_SESSION_ID, action="verify_grant", grant_token="tok")
        client.voice.close_session(_SESSION_ID, save_recording_to_vault=True)

        client.memory.policy()
        client.memory.remember(subject="user:1", content="Net 30")
        client.memory.recall("user:1", query="net")
        client.memory.erase("user:1")
        client.memory.prune()

        client.evals.summary()
        client.evals.list_datasets()
        client.evals.create_dataset(name="smoke", cases=[{"input": "hi"}])
        client.evals.get_dataset(_DATASET_ID)
        client.evals.add_dataset_version(_DATASET_ID, cases=[{"input": "hi2"}])
        client.evals.run_dataset(_DATASET_ID, model="gpt-4o-mini")
        client.evals.list_runs(_DATASET_ID)
        client.evals.compare_models(_DATASET_ID)
        client.evals.get_run(_RUN_ID)
        client.evals.archive_dataset(_DATASET_ID)

        client.guardrails.status()
        client.guardrails.list_rules()
        client.guardrails.evaluate("hello", stage="input")
        client.guardrails.check("hello", direction="output")
        client.guardrails.content_safety_check("hello")

        client.approvals.list_pending()
        client.approvals.decide(_HITL_ID, decision="approve", notes="ok")

        client.tool_registry.list()
        client.tool_registry.register({"name": "demo", "description": "demo", "input_schema": {}})
        client.tool_registry.check("demo", {"x": 1})
        client.tool_registry.upsert_http_tool(
            "hook_1",
            {
                "description": "hook",
                "input_schema": {},
                "url": "https://api.example/hook",
                "method": "POST",
            },
        )
        client.tool_registry.get_http_tool("hook_1")
        client.tool_registry.invoke_http_tool("hook_1", {"x": 1})
        client.tool_registry.import_openapi({"openapi": "3.1.0", "paths": {}})

        client.spend.status()
        client.spend.coverage()
        client.spend.rollups()
        client.spend.gate("2026-12")

        client.agent_teams.list()
        client.agent_teams.create(name="Finance Ops")
        client.agent_teams.get(_TEAM_ID)

        client.traces.store(run_id="run_trace_1", payload={"step": 1})
        client.traces.get("run_trace_1")
        client.traces.delete("run_trace_1")

    _assert_calls_match_openapi(recorded)


@pytest.mark.asyncio
async def test_async_sdk_wave_1_to_6_contract_and_path_guards() -> None:
    recorded: list[dict[str, Any]] = []
    async with AsyncAgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_make_recorder_handler(recorded)),
    ) as client:
        await client.agents.list(domain="finance")
        await client.agents.get(_AGENT_ID)
        await client.agents.run(_AGENT_ID, inputs={"q": "hi"}, company_id=_COMPANY_ID)
        assert len(
            [e async for e in client.agents.stream(_AGENT_ID, replay_run_id=_RUN_ID, after_seq=1, last_event_id="1")]
        ) == 2
        await client.agents.delegate(_AGENT_ID, scopes=["finance:read"])

        assert (
            len([e async for e in client.a2a.stream_message("hello", agent_type="finance", company_id=_COMPANY_ID)])
            == 2
        )
        await client.a2a.get_task(_RUN_ID)
        await client.a2a.list_buyer_access("merchant-1")
        await client.a2a.revoke_buyer_access(_ACCESS_ID)
        await client.mcp.stream("tools/list", params={"limit": 5})

        await client.media.upload(filename="doc.pdf", content=b"%PDF-1.4", mime_type="application/pdf")
        await client.media.get(_ASSET_ID, company_id=_COMPANY_ID)
        assert await client.media.download(_ASSET_ID, company_id=_COMPANY_ID) == b"raw-bytes"
        assert await client.media.delete(_ASSET_ID, company_id=_COMPANY_ID) == {}

        await client.chat.query("cash runway", company_id=_COMPANY_ID, agent_id=_AGENT_ID)
        await client.chat.history(company_id=_COMPANY_ID, agent_id=_AGENT_ID)
        await client.chat.status()
        await client.chat.list_threads(company_id=_COMPANY_ID, agent_id=_AGENT_ID)
        await client.chat.create_thread(company_id=_COMPANY_ID, title="Async", agent_id=_AGENT_ID)
        await client.chat.get_thread(_THREAD_ID)
        await client.chat.update_thread(_THREAD_ID, title="Renamed", pinned=True, archived=False)
        assert len([e async for e in client.chat.stream_message(_THREAD_ID, query="hi")]) == 2
        await client.chat.delete_thread(_THREAD_ID)

        await client.voice.engines()
        await client.voice.transcribe(filename="clip.wav", content=b"RIFF", language="en")
        assert await client.voice.synthesize("Hello", voice="alloy") == b"audio-bytes"
        assert len([c async for c in client.voice.synthesize_stream("Hello", voice="alloy")]) == 2
        await client.voice.create_session(agent_id=_AGENT_ID, locale="en-IN", transport="ws")
        await client.voice.list_sessions(agent_id=_AGENT_ID, limit=10)
        await client.voice.get_session(_SESSION_ID)
        await client.voice.step_up(_SESSION_ID, action="verify_grant", grant_token="tok")
        await client.voice.close_session(_SESSION_ID, save_recording_to_vault=True)

        await client.memory.policy()
        await client.memory.remember(subject="user:1", content="Net 30", kind="fact", agent_id=_AGENT_ID)
        await client.memory.recall("user:1", query="net", agent_id=_AGENT_ID, limit=5)
        await client.memory.erase("user:1", agent_id=_AGENT_ID)
        await client.memory.prune()

        await client.evals.summary()
        await client.evals.list_datasets(include_archived=True)
        await client.evals.create_dataset(name="smoke", cases=[{"input": "hi"}], description="desc")
        await client.evals.get_dataset(_DATASET_ID)
        await client.evals.add_dataset_version(_DATASET_ID, cases=[{"input": "hi2"}])
        await client.evals.run_dataset(_DATASET_ID, model="gpt-4o-mini", agent_id=_AGENT_ID)
        await client.evals.list_runs(_DATASET_ID)
        await client.evals.compare_models(_DATASET_ID, version=1)
        await client.evals.get_run(_RUN_ID)
        await client.evals.archive_dataset(_DATASET_ID)

        await client.guardrails.status()
        await client.guardrails.list_rules(include_disabled=True)
        await client.guardrails.evaluate("hello", stage="input", agent_id=_AGENT_ID, use_case="support")
        await client.guardrails.check("hello", direction="output")
        await client.guardrails.content_safety_check("hello")

        await client.approvals.list(status="pending", domain="finance", priority="high", per_page=10)
        await client.approvals.list_pending()
        await client.approvals.decide(_HITL_ID, decision="approve", notes="ok")

        await client.tool_registry.list()
        await client.tool_registry.register({"name": "demo", "description": "demo", "input_schema": {}})
        await client.tool_registry.check("demo", {"x": 1})
        await client.tool_registry.upsert_http_tool(
            "hook_1",
            {
                "description": "hook",
                "input_schema": {},
                "url": "https://api.example/hook",
                "method": "POST",
            },
        )
        await client.tool_registry.get_http_tool("hook_1")
        await client.tool_registry.invoke_http_tool("hook_1", {"x": 1})
        await client.tool_registry.import_openapi({"openapi": "3.1.0", "paths": {}})

        await client.spend.status()
        await client.spend.coverage()
        await client.spend.rollups(start="2026-12-01T00:00:00Z", end="2026-12-19T00:00:00Z", group_by="provider")
        await client.spend.gate("2026-12")

        await client.agent_teams.list(domain="finance")
        await client.agent_teams.create(
            name="Finance Ops",
            domain="finance",
            members=[{"agent_id": _AGENT_ID}],
            routing_rules=[{"when": "invoice"}],
        )
        await client.agent_teams.get(_TEAM_ID)

        await client.traces.store(run_id="run_trace_2", payload={"ok": True}, agent_id=_AGENT_ID)
        await client.traces.get("run_trace_2")
        await client.traces.delete("run_trace_2")

        for bad in ("../admin", "a/b", "id?x=1", "id#frag", "..", ".", ""):
            with pytest.raises(ValueError):
                await client.media.get(bad)
            with pytest.raises(ValueError):
                await client.chat.get_thread(bad)
            with pytest.raises(ValueError):
                await client.voice.get_session(bad)
            with pytest.raises(ValueError):
                await client.tool_registry.upsert_http_tool(bad, {})
            with pytest.raises(ValueError):
                await client.traces.get(bad)

    _assert_calls_match_openapi(recorded)


@pytest.mark.asyncio
async def test_async_sdk_full_resource_surface(tmp_path: pathlib.Path) -> None:
    recorded: list[dict[str, Any]] = []

    def _surface_handler(request: httpx.Request) -> httpx.Response:
        recorded.append({"method": request.method, "path": request.url.path})
        if request.url.path == "/api/v1/mcp/tools":
            return httpx.Response(200, json={"tools": [{"name": "t1"}]})
        if request.url.path == "/api/v1/connectors":
            return httpx.Response(200, json={"connectors": []})
        if request.url.path == "/api/v1/a2a/agents":
            return httpx.Response(200, json={"agents": []})
        if request.url.path == "/api/v1/governed-cases":
            return httpx.Response(200, json={"cases": []})
        if request.url.path == "/api/v1/workflows/templates":
            return httpx.Response(200, json={"templates": []})
        if request.url.path == "/api/v1/workflows":
            return httpx.Response(200, json={"workflows": []})
        if request.url.path == "/api/v1/knowledge/search":
            return httpx.Response(200, json={"results": []})
        if request.url.path.startswith("/api/v1/voice/agents/") and request.url.path.endswith("/calls"):
            return httpx.Response(200, json={"calls": []})
        if request.url.path == "/api/v1/rpa/scripts":
            return httpx.Response(200, json={"scripts": []})
        if request.url.path == "/api/v1/rpa/history":
            return httpx.Response(200, json={"runs": []})
        if request.url.path == "/api/v1/bridges":
            return httpx.Response(200, json={"bridges": []})
        return httpx.Response(200, json={"ok": True, "id": _RUN_ID})

    sample_file = tmp_path / "sop.txt"
    sample_file.write_text("Step 1: Verify invoice.", encoding="utf-8")

    async with AsyncAgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_surface_handler),
    ) as client:
        await client.agents.create(name="Bot", domain="finance")
        await client.agents.generate("Automate invoice triage", deploy=True, company_id=_COMPANY_ID)

        await client.connectors.list(category="erp")
        await client.connectors.get("conn_1")
        await client.connectors.health("conn_1")
        await client.connectors.test("conn_1")

        await client.sop.parse_text("Verify invoice", domain_hint="finance", llm_model="gpt-4o-mini")
        await client.sop.upload(str(sample_file), domain_hint="finance")
        await client.sop.deploy({"name": "Invoice Bot"})

        await client.a2a.agent_card()
        await client.a2a.agents()
        await client.a2a.standard_agent_card()
        await client.a2a.extended_agent_card()
        await client.a2a.send_message("hello", agent_type="finance", company_id=_COMPANY_ID)
        await client.a2a.create_buyer_access(
            merchant_id="merchant-1",
            seller_agent_id=_AGENT_ID,
            buyer_agent_id="buyer_1",
            expires_days=30,
        )

        assert await client.mcp.tools() == [{"name": "t1"}]
        await client.mcp.call("t1", {"a": 1})

        await client.cases.submit({"applicant": "Acme Example"}, purpose="onboarding", policy_id="pol_1")
        await client.cases.list(state="open", limit=10)
        await client.cases.get("case_0123456789abcdef01234567")
        await client.cases.investigate("case_0123456789abcdef01234567")

        await client.workflows.templates(domain="finance")
        await client.workflows.list(page=1, per_page=10, company_id=_COMPANY_ID)
        await client.workflows.generate("Approve POs", deploy=True)
        await client.workflows.create(
            name="PO Flow",
            definition={"steps": [{"id": "s1"}]},
            domain="finance",
            company_id=_COMPANY_ID,
        )
        await client.workflows.get("wf_1")
        await client.workflows.run("wf_1", payload={"po": 1})
        await client.workflows.get_run(_RUN_ID)
        await client.workflows.cancel_run(_RUN_ID)

        await client.knowledge.search("refund policy", top_k=3)
        await client.knowledge.supported_types()
        await client.knowledge.upload(str(sample_file), duplicate_policy="reject")
        await client.knowledge.documents(page=1, per_page=10)
        await client.knowledge.delete("doc_1")
        await client.knowledge.health()
        await client.knowledge.stats()

        await client.voice.status(agent_id=_AGENT_ID)
        await client.voice.save_config({"provider": "deepgram"})
        await client.voice.test_connection("deepgram", {"api_key": "placeholder"})
        await client.voice.runtime_health(_AGENT_ID)
        await client.voice.calls(_AGENT_ID, limit=10)
        await client.voice.place_outbound_call(agent_id=_AGENT_ID, to_number="+15550100100")

        await client.rpa.scripts()
        await client.rpa.history(limit=10)
        await client.rpa.run("sync_erp", params={"dry_run": True})

        await client.bridges.list()
        await client.bridges.register({"name": "bridge-1", "endpoint": "https://bridge.example"})
        await client.bridges.status("br_1")
        await client.bridges.deregister("br_1")
        await client.bridges.route("erp", {"v": 1})

        await client.commerce.create_onboarding_packet({"merchant_id": "m_1"})
        await client.commerce.onboarding_packet("pkt_1")
        await client.commerce.configure_shopify({"shop_domain": "merchant.example"})
        await client.commerce.shopify_status("m_1")
        await client.commerce.sync_shopify({"merchant_id": "m_1"})
        await client.commerce.request_grantex_authority({"scope": "catalog:read"})
        await client.commerce.cache_artifacts([{"kind": "catalog"}], buyer_agent_id="buyer_1")
        await client.commerce.ask({"question": "shipping policy"})
        await client.commerce.products(merchant_id="m_1", seller_agent_id=_AGENT_ID, query="shoe")
        await client.commerce.protocol_adapters(merchant_id="m_1", seller_agent_id=_AGENT_ID, buyer_agent_id="buyer_1")
        await client.commerce.protocol_adapter(
            "ucp",
            merchant_id="m_1",
            seller_agent_id=_AGENT_ID,
            buyer_agent_id="buyer_1",
        )
        await client.commerce.bridge_surfaces()
        await client.commerce.verify_mandate_capability({"merchant_id": "m_1"})
        await client.commerce.prepare_purchase({"merchant_id": "m_1"})
        await client.commerce.offline_pos_readiness()
        await client.commerce.create_offline_pos_handoff({"merchant_id": "m_1"})
        await client.commerce.confirm_offline_pos_handoff({"handoff_id": "h_1"})
        await client.commerce.simulate_offline_pos_confirmation({"handoff_id": "h_1"})

    assert len(recorded) >= 60
