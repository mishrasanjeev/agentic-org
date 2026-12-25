# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Wave 3 tests: isolated Celery queues, bounded run_worker argv, channel durable
workflow polling & timeout budget clamping, durable provider-webhook requery &
approval feedback dispatch, and Cloud Run budget flags.
"""

from __future__ import annotations

import importlib.util
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.channels import runtime as channel_runtime
from core.tasks import celery_app

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_run_worker():
    path = REPO_ROOT / "scripts" / "run_worker.py"
    spec = importlib.util.spec_from_file_location("run_worker_wave3_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_celery_app_routes_isolated_workloads_and_defines_queue_budgets() -> None:
    routes = celery_app.app.conf.task_routes
    assert routes["core.tasks.agent_run_tasks.execute_interactive_agent_run"] == {"queue": "agents-interactive"}
    assert routes["core.tasks.agent_run_tasks.execute_long_agent_run"] == {"queue": "agents-long"}
    assert routes["core.tasks.rpa_tasks.execute_browser_session"] == {"queue": "rpa-browser"}
    assert routes["core.tasks.idp_tasks.*"] == {"queue": "idp-ocr"}
    assert routes["core.tasks.case_push_tasks.requery_provider_event"] == {"queue": "webhooks-outbox"}
    assert routes["core.tasks.case_push_tasks.dispatch_case_pushes"] == {"queue": "webhooks-outbox"}
    assert routes["core.tasks.workflow_tasks.analyze_approval_feedback"] == {"queue": "workflows"}

    for q_name, (soft, hard) in celery_app.CELERY_QUEUE_TIME_LIMITS.items():
        assert soft > 0 and hard > soft, f"invalid time limits for {q_name}"


def test_run_worker_builds_bounded_concurrency_recycling_and_all_queues() -> None:
    mod = _load_run_worker()
    argv = mod.build_celery_worker_argv({})
    assert "--concurrency=4" in argv
    assert "--max-tasks-per-child=200" in argv
    assert "--max-memory-per-child=524288" in argv
    queues = argv[argv.index("-Q") + 1].split(",")
    for expected in (
        "celery",
        "reports",
        "maintenance",
        "workflows",
        "delivery",
        "rpa",
        "agents-interactive",
        "agents-long",
        "rpa-browser",
        "idp-ocr",
        "webhooks-outbox",
    ):
        assert expected in queues

    custom = mod.build_celery_worker_argv(
        {
            "CELERY_QUEUES": "rpa-browser",
            "CELERY_CONCURRENCY": "2",
            "CELERY_MAX_TASKS_PER_CHILD": "0",
            "CELERY_MAX_MEMORY_PER_CHILD_KB": "0",
        }
    )
    assert "--concurrency=2" in custom
    assert custom[custom.index("-Q") + 1] == "rpa-browser"
    assert not any(a.startswith("--max-tasks-per-child") for a in custom)
    assert not any(a.startswith("--max-memory-per-child") for a in custom)


def test_every_declared_celery_queue_is_consumed_by_all_worker_entrypoints() -> None:
    """Prevent routed tasks (such as case push delivery on webhooks-outbox) from sitting unconsumed."""
    import re

    import yaml

    declared = {"celery"} | {
        route["queue"]
        for route in (celery_app.app.conf.task_routes or {}).values()
        if isinstance(route, dict) and route.get("queue")
    }
    assert "webhooks-outbox" in declared

    mod = _load_run_worker()
    run_worker_queues = set(mod.DEFAULT_QUEUES.split(","))
    assert declared <= run_worker_queues, f"scripts/run_worker.py missing {sorted(declared - run_worker_queues)}"

    for compose_name in ("docker-compose.yml", "docker-compose.dev.yml"):
        compose = yaml.safe_load((REPO_ROOT / compose_name).read_text(encoding="utf-8"))
        cmd = compose["services"]["worker"]["command"]
        queue_arg = cmd.split("-Q", maxsplit=1)[1].strip().split()[0]
        compose_queues = set(queue_arg.split(","))
        assert declared <= compose_queues, f"{compose_name} missing {sorted(declared - compose_queues)}"

    deploy_yml = (REPO_ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    m = re.search(r"--queues=([^\s\\]+)", deploy_yml)
    assert m is not None, "CI worker --queues flag not found in .github/workflows/deploy.yml"
    ci_queues = set(m.group(1).split(","))
    assert declared <= ci_queues, f"deploy.yml CI worker missing {sorted(declared - ci_queues)}"


def test_channel_execution_budget_is_clamped_below_celery_soft_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "channel_execution_timeout_seconds", 1800)
    monkeypatch.setenv("AGENTICORG_CELERY_SOFT_TIME_LIMIT_SECONDS", "600")
    assert channel_runtime._channel_execution_budget_seconds() == 540.0

    monkeypatch.setattr(cfg_mod.settings, "channel_execution_timeout_seconds", 120)
    assert channel_runtime._channel_execution_budget_seconds() == 120.0


@pytest.mark.asyncio
async def test_wait_for_durable_workflow_run_polls_short_sessions_until_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "channel_workflow_poll_interval_seconds", 0.05)

    tid = uuid.uuid4()
    run_id = uuid.uuid4()
    states = iter(
        [
            SimpleNamespace(id=run_id, status="running", result=None, error=None),
            SimpleNamespace(id=run_id, status="completed", result={"ok": True}, error=None),
        ]
    )
    sessions_opened = 0

    @asynccontextmanager
    async def _fake_session(_tid):
        nonlocal sessions_opened
        sessions_opened += 1
        session = MagicMock()
        session.scalar = AsyncMock(return_value=next(states))
        yield session

    monkeypatch.setattr(channel_runtime, "get_tenant_session", _fake_session)

    out = await channel_runtime._wait_for_durable_workflow_run(tid, run_id, timeout_seconds=5.0)
    assert sessions_opened == 2
    assert out == {"run_id": str(run_id), "status": "completed", "result": {"ok": True}, "error": False}


@pytest.mark.asyncio
async def test_wait_for_durable_workflow_run_raises_timeout_when_stuck_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import config as cfg_mod

    monkeypatch.setattr(cfg_mod.settings, "channel_workflow_poll_interval_seconds", 0.05)
    tid = uuid.uuid4()
    run_id = uuid.uuid4()

    @asynccontextmanager
    async def _fake_session(_tid):
        session = MagicMock()
        session.scalar = AsyncMock(return_value=SimpleNamespace(id=run_id, status="running", result=None, error=None))
        yield session

    monkeypatch.setattr(channel_runtime, "get_tenant_session", _fake_session)

    with pytest.raises(TimeoutError):
        await channel_runtime._wait_for_durable_workflow_run(tid, run_id, timeout_seconds=0.12)


@pytest.mark.asyncio
async def test_durable_dispatch_routes_case_push_requery_and_feedback_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import config as cfg_mod
    from core.tasks.case_push_tasks import requery_provider_event
    from core.tasks.workflow_tasks import analyze_approval_feedback, dispatch_durable_or_fallback

    monkeypatch.setattr(cfg_mod.settings, "durable_workflow_dispatch_enabled", True)
    req_delay = MagicMock()
    fb_delay = MagicMock()
    monkeypatch.setattr(requery_provider_event, "delay", req_delay)
    monkeypatch.setattr(analyze_approval_feedback, "delay", fb_delay)

    bg = MagicMock()
    tid = str(uuid.uuid4())
    dispatched_req = await dispatch_durable_or_fallback(
        background_tasks=bg,
        celery_task=requery_provider_event,
        celery_args=(tid, "case_1", "webhook", "provider_event"),
        fallback_fn=MagicMock(),
        fallback_args=(),
        task_label="requery_provider_event",
    )
    dispatched_fb = await dispatch_durable_or_fallback(
        background_tasks=bg,
        celery_task=analyze_approval_feedback,
        celery_args=("agent_1", tid),
        fallback_fn=MagicMock(),
        fallback_args=(),
        task_label="analyze_approval_feedback",
    )
    assert dispatched_req is True
    assert dispatched_fb is True
    req_delay.assert_called_once_with(tid, "case_1", "webhook", "provider_event")
    fb_delay.assert_called_once_with("agent_1", tid)
    bg.add_task.assert_not_called()


def test_deploy_cloud_run_script_passes_explicit_api_timeout_and_concurrency() -> None:
    script = (REPO_ROOT / "scripts" / "deploy_cloud_run.sh").read_text(encoding="utf-8")
    assert 'API_TIMEOUT="${API_TIMEOUT:-300}"' in script
    assert 'API_CONCURRENCY="${API_CONCURRENCY:-40}"' in script
    assert '--timeout="$API_TIMEOUT"' in script
    assert '--concurrency="$API_CONCURRENCY"' in script
    assert "DEPLOY_DB_SESSION_TIMEOUTS" in script
    assert "DEPLOY_DURABLE_WORKFLOW_DISPATCH" in script
    assert "DEPLOY_STREAMING_REDIS_REPLAY" in script
    assert "DEPLOY_LANGGRAPH_CHECKPOINTER" in script
