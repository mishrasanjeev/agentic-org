# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for live E2E/synthetic httpx timeout and retry resilience.

Replays the post-deploy CI failure from AgenticOrg CI/CD run 49340427255, where
``tests/synthetic_data/test_synthetic_flows.py::_get_agent_id`` called bare
``httpx.get(...)`` with no ``timeout=`` (inheriting httpx's 5 s default) and no
transient retry, aborting ``TestResumeScreening::test_overqualified_hitl`` on a
transient ``httpx.ReadTimeout``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from tests.e2e import test_cxo_flows as cxo_mod
from tests.synthetic_data import test_synthetic_flows as synth_mod

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ok_response(url: str, payload: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        json=payload,
        request=httpx.Request("GET", url),
    )


def test_get_agent_id_recovers_from_read_timeout_and_passes_explicit_timeout(monkeypatch):
    """Replay run 49340427255: transient ReadTimeout on GET /agents must retry with >=30s timeout."""
    calls: list[dict] = []
    sleeps: list[float] = []

    def fake_get(url: str, **kwargs):
        calls.append({"url": url, **kwargs})
        if len(calls) == 1:
            raise httpx.ReadTimeout("The read operation timed out")
        return _ok_response(
            url,
            {
                "items": [
                    {
                        "id": "retired-1",
                        "agent_type": "talent_acquisition",
                        "status": "retired",
                        "employee_name": "E2E Talent Acquisition",
                    },
                    {
                        "id": "non-seeded-1",
                        "agent_type": "talent_acquisition",
                        "status": "shadow",
                        "employee_name": "Other TA",
                    },
                    {
                        "id": "seeded-ta-1",
                        "agent_type": "talent_acquisition",
                        "status": "shadow",
                        "employee_name": "E2E Talent Acquisition",
                    },
                ]
            },
        )

    monkeypatch.setattr(synth_mod, "BASE", "https://app.example.test/api/v1")
    monkeypatch.setattr(synth_mod.httpx, "get", fake_get)
    monkeypatch.setattr(synth_mod.time, "sleep", sleeps.append)

    agent_id = synth_mod._get_agent_id({"Authorization": "Bearer tok"}, "talent_acquisition")

    assert agent_id == "seeded-ta-1"
    assert len(calls) == 2
    assert all(call["timeout"] >= 30.0 for call in calls)
    assert sleeps == [2.0]


def test_get_agent_id_retries_transient_503_and_fails_closed_after_exhaustion(monkeypatch):
    """Transient 502/503/504 responses retry; persistent failures raise HTTPStatusError."""
    attempts = 0
    sleeps: list[float] = []

    def always_503(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, text="upstream unavailable", request=httpx.Request("GET", url))

    monkeypatch.setattr(synth_mod, "BASE", "https://app.example.test/api/v1")
    monkeypatch.setattr(synth_mod.httpx, "get", always_503)
    monkeypatch.setattr(synth_mod.time, "sleep", sleeps.append)

    with pytest.raises(httpx.HTTPStatusError):
        synth_mod._get_agent_id({"Authorization": "Bearer tok"}, "ap_processor")

    assert attempts == 3
    assert sleeps == [2.0, 4.0]


def test_get_agent_id_fails_closed_immediately_on_non_transient_http_error(monkeypatch):
    """Non-transient 401/403/500 errors must fail closed without retrying."""
    attempts = 0
    sleeps: list[float] = []

    def unauthorized(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, json={"detail": "unauthorized"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(synth_mod, "BASE", "https://app.example.test/api/v1")
    monkeypatch.setattr(synth_mod.httpx, "get", unauthorized)
    monkeypatch.setattr(synth_mod.time, "sleep", sleeps.append)

    with pytest.raises(httpx.HTTPStatusError):
        synth_mod._get_agent_id({"Authorization": "Bearer tok"}, "ap_processor")

    assert attempts == 1
    assert sleeps == []


def test_get_agent_id_fails_closed_when_read_timeout_exhausts_retries(monkeypatch):
    """Persistent ReadTimeout must propagate after bounded retries rather than returning ''."""
    attempts = 0
    sleeps: list[float] = []

    def always_timeout(url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(synth_mod, "BASE", "https://app.example.test/api/v1")
    monkeypatch.setattr(synth_mod.httpx, "get", always_timeout)
    monkeypatch.setattr(synth_mod.time, "sleep", sleeps.append)

    with pytest.raises(httpx.ReadTimeout):
        synth_mod._get_agent_id({"Authorization": "Bearer tok"}, "contract_intelligence")

    assert attempts == 3
    assert sleeps == [2.0, 4.0]


def test_fetch_auth_token_passes_explicit_timeout_and_retries_read_timeout(monkeypatch):
    """Sibling auth login call in test_synthetic_flows.py must pass >=30s timeout and retry."""
    calls: list[dict] = []
    sleeps: list[float] = []

    def fake_post(url: str, **kwargs):
        calls.append({"url": url, **kwargs})
        if len(calls) == 1:
            raise httpx.ReadTimeout("login timed out")
        return httpx.Response(
            200,
            json={"access_token": "tok-123"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(synth_mod.httpx, "post", fake_post)
    monkeypatch.setattr(synth_mod.time, "sleep", sleeps.append)

    token = synth_mod._fetch_auth_token(
        "https://app.example.test/api/v1",
        "ceo@example.test",
        "placeholder-pass",
    )

    assert token == "tok-123"
    assert len(calls) == 2
    assert all(call["timeout"] >= 30.0 for call in calls)
    assert sleeps == [2.0]


def test_cxo_live_get_with_retry_recovers_from_timeout_and_503(monkeypatch):
    """Sibling live KPI helper in test_cxo_flows.py uses >=30s timeout and bounded retries."""
    calls: list[dict] = []
    sleeps: list[float] = []

    def flaky_get(url: str, **kwargs):
        calls.append({"url": url, **kwargs})
        if len(calls) == 1:
            raise httpx.ReadTimeout("kpi timeout")
        if len(calls) == 2:
            return httpx.Response(503, text="restarting", request=httpx.Request("GET", url))
        return _ok_response(url, {"agent_count": 3})

    monkeypatch.setattr(cxo_mod.httpx, "get", flaky_get)
    monkeypatch.setattr(cxo_mod.time, "sleep", sleeps.append)

    resp = cxo_mod._live_get_with_retry(
        "https://app.example.test/api/v1/kpis/cmo",
        headers={"Authorization": "Bearer tok"},
    )

    assert resp.status_code == 200
    assert resp.json() == {"agent_count": 3}
    assert len(calls) == 3
    assert all(call["timeout"] >= 30.0 for call in calls)
    assert sleeps == [2.0, 4.0]


def test_cxo_live_get_with_retry_fails_closed_after_exhausted_timeouts(monkeypatch):
    """Sibling live KPI helper propagates persistent transport timeouts."""
    sleeps: list[float] = []

    def always_timeout(url: str, **kwargs):
        raise httpx.ConnectTimeout("connect timeout")

    monkeypatch.setattr(cxo_mod.httpx, "get", always_timeout)
    monkeypatch.setattr(cxo_mod.time, "sleep", sleeps.append)

    with pytest.raises(httpx.ConnectTimeout):
        cxo_mod._live_get_with_retry(
            "https://app.example.test/api/v1/kpis/cfo",
            headers={"Authorization": "Bearer tok"},
        )

    assert sleeps == [2.0, 4.0]


@pytest.mark.parametrize(
    "rel_path",
    [
        "tests/synthetic_data/test_synthetic_flows.py",
        "tests/e2e/test_cxo_flows.py",
        "tests/e2e/test_smoke.py",
        "tests/e2e/test_channel_workflows.py",
        "tests/e2e/test_spend_e2e.py",
        "scripts/seed_e2e_demo_agents.py",
    ],
)
def test_live_e2e_httpx_calls_always_specify_explicit_timeout(rel_path: str):
    """Guard against reintroducing bare httpx.<verb>/Client() calls with the 5s default timeout."""
    source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)

    http_verbs = {"get", "post", "put", "patch", "delete", "head", "options", "request", "Client"}
    missing_timeout: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "httpx"
            and func.attr in http_verbs
        ):
            has_timeout = any(kw.arg == "timeout" for kw in node.keywords)
            if not has_timeout:
                missing_timeout.append((node.lineno, f"httpx.{func.attr}"))

    assert missing_timeout == [], f"{rel_path} has bare httpx calls without timeout=: {missing_timeout}"
