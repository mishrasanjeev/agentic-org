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


def test_sync_and_async_clients_expose_identical_29_resources() -> None:
    expected = {
        "runs",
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
        "companies",
        "idp",
        "audit",
        "operator_overrides",
        "webhooks",
        "prompt_templates",
    }
    sync_client = AgenticOrg(api_key="test-key", base_url="https://api.example.test")
    async_client = AsyncAgenticOrg(api_key="test-key", base_url="https://api.example.test")
    try:
        for attr in expected:
            assert hasattr(sync_client, attr), f"Sync AgenticOrg missing resource {attr}"
            assert hasattr(async_client, attr), f"AsyncAgenticOrg missing resource {attr}"
    finally:
        sync_client.close()


def test_sync_sdk_wave_1_to_6_contract_against_live_openapi(tmp_path: pathlib.Path) -> None:
    recorded: list[dict[str, Any]] = []
    sample_doc = tmp_path / "invoice.pdf"
    sample_doc.write_bytes(b"%PDF-1.4 sample")
    with AgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_make_recorder_handler(recorded)),
    ) as client:
        client.agents.list(domain="finance")
        client.agents.get(_AGENT_ID)
        client.agents.run(_AGENT_ID, inputs={"q": "hi"}, company_id=_COMPANY_ID)
        client.agents.update(_AGENT_ID, name="Updated Bot")
        client.agents.pause(_AGENT_ID)
        client.agents.resume(_AGENT_ID)
        client.agents.retire(_AGENT_ID)
        client.agents.promote(_AGENT_ID)
        client.agents.delete(_AGENT_ID)
        assert len(list(client.agents.stream(_AGENT_ID, replay_run_id=_RUN_ID, after_seq=1, last_event_id="1"))) == 2
        client.agents.delegate(_AGENT_ID, scopes=["finance:read"])

        client.runs.get(_RUN_ID)
        assert len(list(client.runs.stream(_RUN_ID, after="1", last_event_id="1"))) == 2
        client.runs.cancel(_RUN_ID)

        assert len(list(client.a2a.stream_message("hello"))) == 2
        client.a2a.get_task(_RUN_ID)
        client.a2a.list_buyer_access("merchant-1")
        client.a2a.revoke_buyer_access(_ACCESS_ID)
        client.mcp.stream("tools/list")
        assert len(list(client.mcp.stream_sse("tools/list", session_id="sess-1"))) == 2

        client.workflows.list_runs("wf_1")
        client.workflows.validate({"steps": []})
        client.workflows.graph("wf_1")
        client.workflows.delete("wf_1")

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

        client.companies.list(search="acme")
        client.companies.create(name="Acme Example", pan="AAAPL1234C")
        client.companies.get(_COMPANY_ID)
        client.companies.update(_COMPANY_ID, name="Acme Updated")
        client.companies.delete(_COMPANY_ID)

        client.idp.analyse(str(sample_doc))
        client.idp.document_types()
        client.idp.documents(limit=10)
        client.idp.get_document("doc_1")
        client.idp.classify_text("Invoice #101")

        client.audit.list(event_type="agent_run")
        client.audit.chain()
        client.audit.verify_chain(from_seq=1, limit=50)
        client.audit.enforce(result="allow")

        client.operator_overrides.list(include_released=True)
        client.operator_overrides.status()
        client.operator_overrides.create(target_kind="tenant", reason="maintenance")
        client.operator_overrides.release("ov_1")

        client.webhooks.list()

        client.prompt_templates.list(agent_type="ap_processor", domain="finance")
        client.prompt_templates.create(
            name="Invoice prompt",
            agent_type="ap_processor",
            domain="finance",
            template_text="Process {{invoice_id}}",
            variables=["invoice_id"],
        )
        client.prompt_templates.get("pt_1")
        client.prompt_templates.update("pt_1", template_text="Process {{invoice_id}} carefully")
        client.prompt_templates.history("pt_1")
        client.prompt_templates.render("pt_1", {"invoice_id": "INV-1"})
        client.prompt_templates.rollback("pt_1", history_id="hist_1")
        client.prompt_templates.delete("pt_1")

    _assert_calls_match_openapi(recorded)


@pytest.mark.asyncio
async def test_async_sdk_wave_1_to_6_contract_and_path_guards(tmp_path: pathlib.Path) -> None:
    recorded: list[dict[str, Any]] = []
    sample_doc = tmp_path / "invoice.pdf"
    sample_doc.write_bytes(b"%PDF-1.4 sample")
    async with AsyncAgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_make_recorder_handler(recorded)),
    ) as client:
        await client.agents.list(domain="finance")
        await client.agents.get(_AGENT_ID)
        await client.agents.run(_AGENT_ID, inputs={"q": "hi"}, company_id=_COMPANY_ID)
        await client.agents.update(_AGENT_ID, name="Updated Async")
        await client.agents.pause(_AGENT_ID)
        await client.agents.resume(_AGENT_ID)
        await client.agents.retire(_AGENT_ID)
        await client.agents.promote(_AGENT_ID)
        await client.agents.delete(_AGENT_ID)
        assert len(
            [e async for e in client.agents.stream(_AGENT_ID, replay_run_id=_RUN_ID, after_seq=1, last_event_id="1")]
        ) == 2
        await client.agents.delegate(_AGENT_ID, scopes=["finance:read"])

        await client.runs.get(_RUN_ID)
        assert len([e async for e in client.runs.stream(_RUN_ID, after="1", last_event_id="1")]) == 2
        await client.runs.cancel(_RUN_ID)

        assert (
            len([e async for e in client.a2a.stream_message("hello", agent_type="finance", company_id=_COMPANY_ID)])
            == 2
        )
        await client.a2a.get_task(_RUN_ID)
        await client.a2a.list_buyer_access("merchant-1")
        await client.a2a.revoke_buyer_access(_ACCESS_ID)
        await client.mcp.stream("tools/list", params={"limit": 5})
        assert len([e async for e in client.mcp.stream_sse("tools/list", session_id="sess-1")]) == 2

        await client.workflows.list_runs("wf_1")
        await client.workflows.validate({"steps": []})
        await client.workflows.graph("wf_1")
        await client.workflows.delete("wf_1")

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

        await client.companies.list(search="acme")
        await client.companies.create(name="Acme Async", pan="AAAPL1234C")
        await client.companies.get(_COMPANY_ID)
        await client.companies.update(_COMPANY_ID, name="Acme Async 2")
        await client.companies.delete(_COMPANY_ID)

        await client.idp.analyse(str(sample_doc))
        await client.idp.document_types()
        await client.idp.documents(limit=10)
        await client.idp.get_document("doc_1")
        await client.idp.classify_text("Invoice #202")

        await client.audit.list(event_type="agent_run")
        await client.audit.chain()
        await client.audit.verify_chain(from_seq=1, limit=50)
        await client.audit.enforce(result="allow")

        await client.operator_overrides.list(include_released=True)
        await client.operator_overrides.status()
        await client.operator_overrides.create(target_kind="tenant", reason="maintenance")
        await client.operator_overrides.release("ov_1")

        await client.webhooks.list()

        await client.prompt_templates.list(agent_type="ap_processor", domain="finance")
        await client.prompt_templates.create(
            name="Invoice prompt",
            agent_type="ap_processor",
            domain="finance",
            template_text="Process {{invoice_id}}",
            variables=["invoice_id"],
        )
        await client.prompt_templates.get("pt_1")
        await client.prompt_templates.update("pt_1", template_text="Process {{invoice_id}} carefully")
        await client.prompt_templates.history("pt_1")
        await client.prompt_templates.render("pt_1", {"invoice_id": "INV-1"})
        await client.prompt_templates.rollback("pt_1", history_id="hist_1")
        await client.prompt_templates.delete("pt_1")

        for bad in ("../admin", "a/b", "id?x=1", "id#frag", "..", ".", ""):
            with pytest.raises(ValueError):
                await client.runs.get(bad)
            with pytest.raises(ValueError):
                await client.companies.get(bad)
            with pytest.raises(ValueError):
                await client.idp.get_document(bad)
            with pytest.raises(ValueError):
                await client.operator_overrides.release(bad)
            with pytest.raises(ValueError):
                await client.prompt_templates.get(bad)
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
        if request.url.path == "/api/v1/rpa/scripts":
            return httpx.Response(200, json={"scripts": []})
        if request.url.path == "/api/v1/rpa/history":
            return httpx.Response(200, json={"runs": []})
        if request.url.path == "/api/v1/bridge/list":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"ok": True, "id": _RUN_ID})

    sample_file = tmp_path / "sop.txt"
    sample_file.write_text("Step 1: Verify invoice.", encoding="utf-8")

    async with AsyncAgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_surface_handler),
    ) as client:
        await client.agents.create(
            name="Bot",
            agent_type="ap_processor",
            domain="finance",
            company_id=_COMPANY_ID,
        )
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
        await client.voice.save_config(
            {
                "sip_provider": "twilio",
                "credentials": {"api_key": "placeholder"},
                "phone_number": "+15550100100",
                "stt_engine": "deepgram",
                "tts_engine": "sarvam",
            }
        )
        await client.voice.test_connection("twilio", {"api_key": "placeholder"})
        await client.voice.runtime_health(_AGENT_ID)
        await client.voice.calls(_AGENT_ID, limit=10)
        await client.voice.place_outbound_call(agent_id=_AGENT_ID, to_number="+15550100100")

        await client.rpa.scripts()
        await client.rpa.history(limit=10)
        await client.rpa.run("sync_erp", params={"dry_run": True})

        await client.bridges.list()
        await client.bridges.register(
            {"tenant_id": "t_1", "connector_type": "tally", "hostname": "bridge.example"}
        )
        await client.bridges.status("br_1")
        await client.bridges.deregister("br_1")
        await client.bridges.route("erp", {"v": 1})

        await client.commerce.create_onboarding_packet(
            {
                "merchant_id": "m_1",
                "seller_agent_id": _AGENT_ID,
                "merchant_display_name": "Merchant Example",
                "commerce_categories": ["retail"],
            }
        )
        await client.commerce.onboarding_packet("pkt_1")
        await client.commerce.configure_shopify({"merchant_id": "m_1", "shop_domain": "merchant.example"})
        await client.commerce.shopify_status("m_1")
        await client.commerce.sync_shopify({"packet_id": "pkt_1"})
        await client.commerce.request_grantex_authority({"packet_id": "pkt_1", "evidence_id": "ev_1"})
        await client.commerce.cache_artifacts([{"kind": "catalog"}], buyer_agent_id="buyer_1")
        await client.commerce.ask({"merchant_id": "m_1", "question": "shipping policy"})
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
        await client.commerce.prepare_purchase(
            {
                "merchant_id": "m_1",
                "seller_agent_id": _AGENT_ID,
                "product_ref_or_query": "canvas tote",
            }
        )
        await client.commerce.offline_pos_readiness()
        await client.commerce.create_offline_pos_handoff(
            {
                "merchant_id": "m_1",
                "seller_agent_id": _AGENT_ID,
                "buyer_session_ref": "bs_1",
                "product_ref_or_query": "canvas tote",
                "store_id": "store_1",
            }
        )
        await client.commerce.confirm_offline_pos_handoff(
            {"packet_id": "pkt_1", "confirmation_status": "confirmed"}
        )
        await client.commerce.simulate_offline_pos_confirmation({"packet_id": "pkt_1"})

    assert len(recorded) >= 60
    _assert_calls_match_openapi(recorded)


def test_sdk_v06_hybrid_202_auto_follow_prefer_async_and_strict_uuid() -> None:
    from agenticorg import AgenticOrgTimeoutError

    polls = {"count": 0}
    paths_seen: list[tuple[str, str, dict[str, str]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        paths_seen.append((request.method, request.url.path, dict(request.headers)))
        if request.url.path == f"/api/v1/agents/{_AGENT_ID}/run":
            return httpx.Response(
                202,
                json={
                    "run_id": "run_follow_1",
                    "status": "queued",
                    "status_url": "/api/v1/runs/run_follow_1",
                    "stream_url": "/api/v1/runs/run_follow_1/stream",
                    "cancel_url": "/api/v1/runs/run_follow_1/cancel",
                },
            )
        if request.url.path == "/api/v1/runs/run_follow_1":
            polls["count"] += 1
            if polls["count"] == 1:
                return httpx.Response(200, json={"run_id": "run_follow_1", "status": "running"})
            return httpx.Response(
                200,
                json={
                    "run_id": "run_follow_1",
                    "status": "completed",
                    "result": {
                        "run_id": "run_follow_1",
                        "status": "completed",
                        "output": {"done": True},
                        "confidence": 0.98,
                    },
                },
            )
        if request.url.path == "/api/v1/runs/run_slow":
            return httpx.Response(200, json={"run_id": "run_slow", "status": "running"})
        if request.url.path == "/api/v1/a2a/tasks":
            if request.headers.get("prefer") == "respond-async":
                return httpx.Response(
                    202,
                    json={
                        "run_id": "run_async_1",
                        "status": "queued",
                        "status_url": "/api/v1/runs/run_async_1",
                        "stream_url": "/api/v1/runs/run_async_1/stream",
                        "cancel_url": "/api/v1/runs/run_async_1/cancel",
                    },
                )
            return httpx.Response(200, json={"run_id": "run_slug", "status": "completed", "output": {"slug": True}})
        return httpx.Response(404, json={"detail": "not found"})

    with AgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_handler),
    ) as client:
        # 1. Server-initiated 202 transparently auto-follows until completed
        followed = client.agents.run(_AGENT_ID, poll_interval=0.01)
        assert followed.status == "completed"
        assert followed.output == {"done": True}
        assert followed.is_pending is False
        assert polls["count"] == 2

        # 2. prefer_async=True returns 202 handle immediately with Prefer + Idempotency-Key
        pending = client.agents.run(
            "ap_processor",
            company_id=_COMPANY_ID,
            prefer_async=True,
            idempotency_key="idem-py-1",
        )
        assert pending.run_id == "run_async_1"
        assert pending.is_pending is True
        assert pending.status_url == "/api/v1/runs/run_async_1"

        # 3. 36-char non-UUID slug MUST route to /api/v1/a2a/tasks, not /agents/{id}/run
        long_slug = "custom-finance-reconciliation-agent1"
        assert len(long_slug) == 36
        slug_res = client.agents.run(long_slug, company_id=_COMPANY_ID)
        assert slug_res.output == {"slug": True}
        assert paths_seen[-1][1] == "/api/v1/a2a/tasks"

        # 4. runs.wait timeout raises AgenticOrgTimeoutError (subclass of httpx.TimeoutException)
        with pytest.raises(AgenticOrgTimeoutError) as exc_info:
            client.runs.wait("run_slow", timeout=0.05, poll_interval=0.01)
        assert isinstance(exc_info.value, httpx.TimeoutException)


def test_sdk_v06_retries_typed_errors_and_w3c_sse_stream() -> None:
    from agenticorg import (
        AgenticOrgError,
        AuthenticationError,
        NotFoundError,
        PermissionDeniedError,
        RateLimitError,
        ServerError,
        ValidationError,
    )

    counts = {"get_429": 0, "post_no_idem": 0, "post_idem": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/webhooks":
            counts["get_429"] += 1
            if counts["get_429"] == 1:
                return httpx.Response(
                    429,
                    json={"error": {"code": "rate_limited", "message": "wait"}},
                    headers={"Retry-After": "0"},
                )
            return httpx.Response(200, json={"items": [{"id": "wh_1"}]})
        if request.url.path == "/api/v1/companies" and request.method == "POST":
            if request.headers.get("idempotency-key"):
                counts["post_idem"] += 1
                if counts["post_idem"] == 1:
                    return httpx.Response(503, json={"detail": "transient"})
                return httpx.Response(201, json={"id": "co_ok"})
            counts["post_no_idem"] += 1
            return httpx.Response(503, json={"detail": "transient"})
        if request.url.path == "/api/v1/companies/401":
            return httpx.Response(401, json={"detail": "bad key"})
        if request.url.path == "/api/v1/companies/403":
            return httpx.Response(403, json={"error": {"code": "scope_denied", "message": "no scope"}})
        if request.url.path == "/api/v1/companies/404":
            return httpx.Response(404, json={"detail": "missing"})
        if request.url.path == "/api/v1/companies/422":
            return httpx.Response(422, json={"detail": "invalid"})
        if request.url.path == "/api/v1/companies/429":
            return httpx.Response(429, json={"detail": "slow"}, headers={"Retry-After": "3"})
        if request.url.path == "/api/v1/runs/r_sse/stream":
            sse = (
                ": keepalive\n\n"
                "id: evt-1\n"
                "event: run.progress\n"
                "data: {\n"
                'data:   "pct": 50\n'
                "data: }\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if request.url.path == "/api/v1/runs/r_denied/stream":
            return httpx.Response(403, json={"error": {"code": "tenant_mismatch", "message": "forbidden"}})
        return httpx.Response(500, json={"detail": "boom"})

    with AgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        max_retries=2,
        retry_base_delay=0.001,
        transport=httpx.MockTransport(_handler),
    ) as client:
        # GET 429 retries once and succeeds
        assert client.webhooks.list()["items"][0]["id"] == "wh_1"
        assert counts["get_429"] == 2

        # Non-idempotent POST 503 does NOT retry and raises ServerError
        with pytest.raises(ServerError) as s_err:
            client.companies.create(name="NoRetry", pan="AAAPL1234C")
        assert counts["post_no_idem"] == 1
        assert isinstance(s_err.value, httpx.HTTPStatusError)
        assert isinstance(s_err.value, AgenticOrgError)

        # Typed status error classes
        with pytest.raises(AuthenticationError):
            client.companies.get("401")
        with pytest.raises(PermissionDeniedError) as p_err:
            client.companies.get("403")
        assert p_err.value.code == "scope_denied"
        with pytest.raises(NotFoundError):
            client.companies.get("404")
        with pytest.raises(ValidationError):
            client.companies.get("422")

        # Multi-line W3C SSE frame parsing + dict & attribute access + stream 403 body reading
        events = list(client.runs.stream("r_sse"))
        assert len(events) == 1
        assert events[0].event == "run.progress"
        assert events[0].id == "evt-1"
        assert events[0]["pct"] == 50
        assert events[0].data == {"pct": 50}

        with pytest.raises(PermissionDeniedError) as stream_err:
            list(client.runs.stream("r_denied"))
        assert stream_err.value.code == "tenant_mismatch"

    # RateLimitError exposes parsed retry_after when max_retries=0
    with AgenticOrg(
        api_key="test-key",
        base_url="https://api.example.test",
        max_retries=0,
        transport=httpx.MockTransport(_handler),
    ) as no_retry_client:
        with pytest.raises(RateLimitError) as rl_err:
            no_retry_client.companies.get("429")
        assert rl_err.value.retry_after == 3.0


def test_sdk_v06_cli_runs_and_grantex_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import agenticorg
    from agenticorg import StreamEvent, cli

    captured: dict[str, Any] = {}

    class _FakeRuns:
        def get(self, run_id: str) -> dict[str, Any]:
            captured["run_id"] = run_id
            return {"run_id": run_id, "status": "completed"}

        def stream(
            self,
            run_id: str,
            *,
            after: str | None = None,
            last_event_id: str | None = None,
        ) -> list[StreamEvent]:
            captured["stream_args"] = (run_id, after, last_event_id)
            return [StreamEvent({"pct": 100}, event="run.completed", event_id="evt-9")]

        def wait(self, run_id: str, *, timeout: float | None = None, poll_interval: float = 1.0) -> dict[str, Any]:
            captured["wait_args"] = (run_id, timeout, poll_interval)
            return {"run_id": run_id, "status": "completed"}

        def cancel(self, run_id: str) -> dict[str, Any]:
            return {"run_id": run_id, "status": "cancelled"}

    class _FakeCompanies:
        def list(self, *, page: int = 1, per_page: int = 20, search: str | None = None) -> dict[str, Any]:
            return {"items": [{"id": "co_1"}], "page": page, "per_page": per_page, "search": search}

        def get(self, company_id: str) -> dict[str, Any]:
            return {"id": company_id}

    class _FakeChat:
        def query(self, query: str, **kwargs: Any) -> dict[str, Any]:
            captured["chat_kwargs"] = kwargs
            return {"answer": query}

    class _FakeApprovals:
        def list(self, *, status: str | None = None) -> dict[str, Any]:
            return {"items": [], "status": status}

        def decide(self, approval_id: str, *, decision: str, notes: str = "") -> dict[str, Any]:
            return {"id": approval_id, "decision": decision, "notes": notes}

    class _FakeAudit:
        def list(self, **kwargs: Any) -> dict[str, Any]:
            return {"items": [], **kwargs}

        def verify_chain(self) -> dict[str, Any]:
            return {"valid": True}

    class _FakeOverrides:
        def list(self, *, include_released: bool = False) -> dict[str, Any]:
            return {"items": [], "include_released": include_released}

        def status(self) -> dict[str, Any]:
            return {"active": False}

    class _FakeAgents:
        def run(self, agent_type: str, **kwargs: Any) -> dict[str, Any]:
            captured["agent_run"] = (agent_type, kwargs)
            return {"status": "queued", "run_id": "run_q1"}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured["init"] = kwargs
            self.runs = _FakeRuns()
            self.companies = _FakeCompanies()
            self.chat = _FakeChat()
            self.approvals = _FakeApprovals()
            self.audit = _FakeAudit()
            self.operator_overrides = _FakeOverrides()
            self.agents = _FakeAgents()

        def close(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr(agenticorg, "AgenticOrg", _FakeClient)

    cli.main(["--grantex-token", "gtx-tok", "runs", "get", "run_cli_1"])
    out = json.loads(capsys.readouterr().out)
    assert out["run_id"] == "run_cli_1"
    assert captured["init"]["grantex_token"] == "gtx-tok"
    assert captured["closed"] is True

    cli.main(["--api-key", "k1", "runs", "stream", "run_cli_1", "--after", "e0", "--last-event-id", "e1"])
    assert json.loads(capsys.readouterr().out)["event"] == "run.completed"
    assert captured["stream_args"] == ("run_cli_1", "e0", "e1")

    cli.main(["--api-key", "k1", "runs", "wait", "run_cli_1", "--timeout", "10", "--poll-interval", "0.5"])
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
    assert captured["wait_args"] == ("run_cli_1", 10.0, 0.5)

    cli.main(["--api-key", "k1", "runs", "cancel", "run_cli_1"])
    assert json.loads(capsys.readouterr().out)["status"] == "cancelled"

    cli.main(["--api-key", "k1", "companies", "list", "--page", "2", "--per-page", "5", "--search", "acme"])
    assert json.loads(capsys.readouterr().out)["search"] == "acme"

    cli.main(["--api-key", "k1", "companies", "get", "co_1"])
    assert json.loads(capsys.readouterr().out)["id"] == "co_1"

    cli.main(
        [
            "--api-key",
            "k1",
            "chat",
            "query",
            "summarize",
            "--async",
            "--no-wait",
            "--idempotency-key",
            "ik-chat",
        ]
    )
    assert json.loads(capsys.readouterr().out)["answer"] == "summarize"
    assert captured["chat_kwargs"]["prefer_async"] is True
    assert captured["chat_kwargs"]["wait"] is False
    assert captured["chat_kwargs"]["idempotency_key"] == "ik-chat"

    cli.main(["--api-key", "k1", "approvals", "list", "--status", "pending"])
    assert json.loads(capsys.readouterr().out)["status"] == "pending"

    cli.main(["--api-key", "k1", "approvals", "decide", "ap_1", "--decision", "approved", "--notes", "ok"])
    assert json.loads(capsys.readouterr().out)["decision"] == "approved"

    cli.main(["--api-key", "k1", "audit", "list", "--event-type", "tool.call", "--page", "1"])
    assert json.loads(capsys.readouterr().out)["event_type"] == "tool.call"

    cli.main(["--api-key", "k1", "audit", "verify-chain"])
    assert json.loads(capsys.readouterr().out)["valid"] is True

    cli.main(["--api-key", "k1", "operator-overrides", "list", "--include-released"])
    assert json.loads(capsys.readouterr().out)["include_released"] is True

    cli.main(["--api-key", "k1", "operator-overrides", "status"])
    assert json.loads(capsys.readouterr().out)["active"] is False

    cli.main(
        [
            "--api-key",
            "k1",
            "agents",
            "run",
            "ap_processor",
            "--async",
            "--no-wait",
            "--idempotency-key",
            "ik-agent",
        ]
    )
    assert json.loads(capsys.readouterr().out)["run_id"] == "run_q1"
    assert captured["agent_run"][1]["prefer_async"] is True
    assert captured["agent_run"][1]["wait"] is False
    assert captured["agent_run"][1]["idempotency_key"] == "ik-agent"


@pytest.mark.asyncio
async def test_sdk_v06_error_and_transport_edge_cases() -> None:
    from agenticorg import AgenticOrgTimeoutError, APIError, PermissionDeniedError
    from agenticorg._transport import (
        SSEParser,
        compute_retry_delay,
        request_async,
        request_sync,
        should_wait_for_202,
        unwrap_completed_run,
    )
    from agenticorg.errors import araise_for_status_stream, parse_retry_after, raise_for_status

    # parse_retry_after edge cases (empty, whitespace, HTTP-date, invalid)
    assert parse_retry_after("") is None
    assert parse_retry_after("   ") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0
    assert parse_retry_after("not-a-date") is None

    # compute_retry_delay backoff path without Retry-After
    delay = compute_retry_delay(1, base_delay=0.01, max_delay=1.0)
    assert 0.02 <= delay <= 1.0

    # should_wait_for_202 & unwrap_completed_run fallbacks
    assert should_wait_for_202(prefer_async=True, wait=True) is True
    assert should_wait_for_202(prefer_async=False, wait=False) is False
    assert unwrap_completed_run({"status": "running", "run_id": "r1"}) == {"status": "running", "run_id": "r1"}
    assert unwrap_completed_run({"status": "completed", "run_id": "r2", "result": {"ok": True}}) == {
        "ok": True,
        "run_id": "r2",
    }

    # SSEParser last_event_id & non-JSON data fallback
    parser = SSEParser()
    parser.feed_line("id: c-1")
    parser.feed_line("data: plain text line")
    ev = parser.feed_line("")
    assert ev is not None
    assert ev.id == "c-1"
    assert parser.last_event_id == "c-1"
    assert ev["raw"] == "plain text line"

    # Error detail extraction variants (str error, dict detail, plain text, 418 generic APIError)
    req = httpx.Request("GET", "https://api.example.test/x")
    with pytest.raises(APIError) as err_str:
        raise_for_status(httpx.Response(418, json={"error": "teapot", "message": "short"}, request=req))
    assert err_str.value.code == "teapot"
    assert err_str.value.status_code == 418

    with pytest.raises(APIError) as err_dict_detail:
        raise_for_status(
            httpx.Response(
                409,
                json={"detail": {"reason_code": "conflict_code", "message": "already exists"}},
                request=req,
            )
        )
    assert err_dict_detail.value.code == "conflict_code"

    with pytest.raises(APIError) as err_plain:
        raise_for_status(httpx.Response(409, text="plain error text", request=req))
    assert "plain error text" in str(err_plain.value)

    # Async streaming error body read
    async def _async_stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"code": "stream_denied", "message": "nope"}})

    async with httpx.AsyncClient(
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_async_stream_handler),
    ) as ahttp:
        async with ahttp.stream("GET", "/api/v1/runs/r1/stream") as resp:
            with pytest.raises(PermissionDeniedError) as a_stream_err:
                await araise_for_status_stream(resp)
            assert a_stream_err.value.code == "stream_denied"

    # Sync & async timeout and transport retry + exhaustion
    sync_calls = {"timeout": 0, "conn": 0}

    def _sync_flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/timeout":
            sync_calls["timeout"] += 1
            raise httpx.ReadTimeout("slow", request=request)
        sync_calls["conn"] += 1
        raise httpx.ConnectError("down", request=request)

    with httpx.Client(base_url="https://api.example.test", transport=httpx.MockTransport(_sync_flaky)) as shttp:
        with pytest.raises(AgenticOrgTimeoutError):
            request_sync(shttp, "GET", "/timeout", max_retries=1, retry_base_delay=0.001)
        assert sync_calls["timeout"] == 2
        with pytest.raises(httpx.ConnectError):
            request_sync(shttp, "GET", "/conn", max_retries=1, retry_base_delay=0.001)
        assert sync_calls["conn"] == 2

    async_calls = {"timeout": 0, "conn": 0, "429": 0}

    async def _async_flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/timeout":
            async_calls["timeout"] += 1
            raise httpx.ReadTimeout("slow", request=request)
        if request.url.path == "/conn":
            async_calls["conn"] += 1
            raise httpx.ConnectError("down", request=request)
        async_calls["429"] += 1
        if async_calls["429"] == 1:
            return httpx.Response(429, json={"detail": "wait"}, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        base_url="https://api.example.test",
        transport=httpx.MockTransport(_async_flaky),
    ) as ahttp:
        with pytest.raises(AgenticOrgTimeoutError):
            await request_async(ahttp, "GET", "/timeout", max_retries=1, retry_base_delay=0.001)
        assert async_calls["timeout"] == 2
        with pytest.raises(httpx.ConnectError):
            await request_async(ahttp, "GET", "/conn", max_retries=1, retry_base_delay=0.001)
        assert async_calls["conn"] == 2
        ok_resp = await request_async(ahttp, "GET", "/rate", max_retries=1, retry_base_delay=0.001)
        assert ok_resp.json()["ok"] is True
        assert async_calls["429"] == 2

