# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for Prometheus multiprocess Gauges, log scrubbing, and public health hygiene."""

from __future__ import annotations

import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog
from fastapi.responses import JSONResponse

from api.v1 import health as health_api
from api.v1 import knowledge as knowledge_api
from core.cases import push as case_push
from core.config import settings
from core.insights import telemetry as insights_telemetry
from core.logging_config import build_formatter, configure_logging, scrub_sensitive_fields
from observability import metrics as obs_metrics


class TestPrometheusMultiprocessGauges:
    def test_all_registered_gauges_use_live_multiprocess_mode(self) -> None:
        gauges = [
            obs_metrics.hitl_rate,
            obs_metrics.hitl_overdue,
            obs_metrics.confidence_avg,
            obs_metrics.tool_success_rate,
            obs_metrics.shadow_accuracy,
            obs_metrics.tool_error_rate,
            obs_metrics.circuit_breaker_state,
            obs_metrics.stp_rate,
            obs_metrics.agent_replicas,
            obs_metrics.spend_usage_pending,
            case_push.push_dead_letter_backlog,
            insights_telemetry.rollup_last_success,
        ]
        for gauge in gauges:
            mode = getattr(gauge, "_multiprocess_mode", "")
            assert mode.startswith("live"), f"Gauge {gauge._name} has non-live multiprocess_mode={mode!r}"


class TestStructuredLogScrubbing:
    def test_scrub_sensitive_fields_masks_keys_nested_payloads_and_inline_tokens(self) -> None:
        raw = {
            "event": "outbound_call failed with Bearer example-bearer-00000000 and api_key=example-key-00000000",
            "email": "user@example.com",
            "password": "example-password",
            "authorization": "Bearer example-header-00000000",
            "nested": {
                "client_secret": "example-secret-value",
                "safe_count": 42,
                "token_count": 128,
            },
            "token_count": 256,
            "api_key_prefix": "ao_example_",
        }
        cleaned = scrub_sensitive_fields(None, "info", dict(raw))

        assert cleaned["email"] == "[redacted]"
        assert cleaned["password"] == "[redacted]"
        assert cleaned["authorization"] == "[redacted]"
        assert cleaned["nested"]["client_secret"] == "[redacted]"
        # Safe operational diagnostic keys must stay intact.
        assert cleaned["nested"]["safe_count"] == 42
        assert cleaned["nested"]["token_count"] == 128
        assert cleaned["token_count"] == 256
        assert cleaned["api_key_prefix"] == "ao_example_"
        # Inline secrets in the event message must be redacted.
        assert "example-bearer-00000000" not in cleaned["event"]
        assert "example-key-00000000" not in cleaned["event"]
        assert "Bearer [redacted]" in cleaned["event"]
        assert "api_key=[redacted]" in cleaned["event"]

    def test_json_formatter_scrubs_structlog_and_stdlib_records(self) -> None:
        configure_logging()
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(build_formatter("json"))
        probe = logging.getLogger("tests.scrub_probe")
        probe.propagate = False
        probe.addHandler(handler)
        probe.setLevel(logging.INFO)
        try:
            slog = structlog.wrap_logger(probe, wrapper_class=structlog.stdlib.BoundLogger)
            slog.info("login_audit", email="alice@example.com", access_token="example-token-00000000")
            probe.warning("upstream rejected Basic AAAAAAAAAAAAAAAA on retry")
        finally:
            probe.removeHandler(handler)
            probe.propagate = True

        records = [json.loads(line) for line in buf.getvalue().splitlines()]
        assert len(records) == 2
        assert records[0]["email"] == "[redacted]"
        assert records[0]["access_token"] == "[redacted]"
        assert "alice@example.com" not in buf.getvalue()
        assert "example-token-00000000" not in buf.getvalue()
        assert "AAAAAAAAAAAAAAAA" not in buf.getvalue()
        assert "Basic [redacted]" in records[1]["event"]


class TestPublicHealthHardening:
    @pytest.mark.asyncio
    async def test_health_readiness_503_flag_defaults_off_and_returns_503_when_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            health_api,
            "_critical_dependency_checks",
            AsyncMock(return_value={"db": "unhealthy: OperationalError", "redis": "healthy"}),
        )

        # Default off: backwards-compatible dict payload (HTTP 200).
        monkeypatch.setattr(settings, "health_readiness_503_enabled", False)
        resp_default = await health_api.health_readiness()
        assert isinstance(resp_default, dict)
        assert resp_default["status"] == "unhealthy"

        # Enabled: returns HTTP 503 with the exact same JSON body.
        monkeypatch.setattr(settings, "health_readiness_503_enabled", True)
        resp_503 = await health_api.health_readiness()
        assert isinstance(resp_503, JSONResponse)
        assert resp_503.status_code == 503
        body = json.loads(resp_503.body.decode("utf-8"))
        assert body["status"] == "unhealthy"
        assert body["checks"]["db"] == "unhealthy: OperationalError"

        # Healthy stays dict (HTTP 200) even with flag enabled.
        monkeypatch.setattr(
            health_api,
            "_critical_dependency_checks",
            AsyncMock(return_value={"db": "healthy", "redis": "healthy"}),
        )
        resp_ok = await health_api.health_readiness()
        assert isinstance(resp_ok, dict)
        assert resp_ok["status"] == "healthy"

    @pytest.mark.asyncio
    async def test_knowledge_health_sanitizes_exception_and_caches_ragflow_probe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        knowledge_api._reset_knowledge_health_cache()
        monkeypatch.setattr(knowledge_api, "_RAGFLOW_URL", "https://ragflow-internal.example:9380")

        calls = 0

        class _FailingClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, *_args, **_kwargs):
                nonlocal calls
                calls += 1
                raise ConnectionError("internal secret host 10.9.8.7:9380 refused connection")

        monkeypatch.setattr(
            knowledge_api,
            "_httpx",
            SimpleNamespace(AsyncClient=_FailingClient, HTTPError=RuntimeError),
        )

        first = await knowledge_api.knowledge_health()
        second = await knowledge_api.knowledge_health()

        # Second call within TTL must reuse the cached probe instead of fanning out.
        assert calls == 1
        assert first["ragflow_reachable"] is False
        assert second["ragflow_reachable"] is False
        joined_notes = " ".join(first["notes"])
        assert "RAGFlow unreachable (ConnectionError)." in joined_notes
        assert "10.9.8.7" not in joined_notes
        assert "internal secret host" not in joined_notes
        knowledge_api._reset_knowledge_health_cache()
