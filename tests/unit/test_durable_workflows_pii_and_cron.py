# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for durable workflow dispatch, PII redaction guards, event-wait payload parity,
resume_agent timeouts/nested interrupts, replan_on_failure in execute_next, Celery routing, and cron triggers."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.config import settings
from core.tasks import celery_app, workflow_tasks
from workflows.engine import WorkflowEngine
from workflows.event_waits import InMemoryWorkflowEventWaitRepository, WorkflowEventWaitStore
from workflows.state_store import InMemoryWorkflowStateRepository, WorkflowStateStore
from workflows.step_types import _strip_reserved_trigger_keys
from workflows.trigger import WorkflowTrigger, cron_matches


class TestTriggerCronSundayAndTimezone:
    def test_cron_matches_sunday_as_both_zero_and_seven(self) -> None:
        # 2026-12-06 is a Sunday
        sunday = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
        monday = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
        assert cron_matches("0 9 * * 0", sunday) is True
        assert cron_matches("0 9 * * 7", sunday) is True
        assert cron_matches("0 9 * * 5-7", sunday) is True
        assert cron_matches("0 9 * * 1,7", sunday) is True
        assert cron_matches("0 9 * * 7", monday) is False

    def test_schedule_trigger_honors_configured_iana_timezone(self) -> None:
        # 03:30 UTC == 09:00 Asia/Kolkata (UTC+05:30)
        trigger = WorkflowTrigger("schedule", {"cron": "0 9 * * *", "timezone": "Asia/Kolkata"})
        assert trigger.matches({"check_time": "2026-12-07T03:30:00+00:00"}) is True
        assert trigger.matches({"check_time": "2026-12-07T09:00:00+00:00"}) is False


class TestPiiAndTriggerPayloadSanitization:
    def test_strip_reserved_trigger_keys_removes_nested_shadow_fixture_origin(self) -> None:
        raw = {
            "action": "shadow_sample",
            "shadow_fixture_origin": True,
            "inputs": {
                "shadow_fixture_origin": True,
                "shadow_prompt": "My email is alice@example.com",
                "nested": [{"shadow_fixture_origin": True, "ok": 1}],
            },
        }
        cleaned = _strip_reserved_trigger_keys(raw)
        assert "shadow_fixture_origin" not in cleaned
        assert "shadow_fixture_origin" not in cleaned["inputs"]
        assert cleaned["inputs"]["nested"] == [{"ok": 1}]
        assert cleaned["inputs"]["shadow_prompt"] == "My email is alice@example.com"

    @pytest.mark.asyncio
    async def test_run_agent_refuses_disabled_pii_in_staging_strict_runtime(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from core.langgraph import runner

        monkeypatch.setenv("AGENTICORG_ENV", "staging")
        monkeypatch.setenv("AGENTICORG_PII_REDACTION_MODE", "disabled")
        with (
            patch.object(runner, "get_checkpointer", AsyncMock(return_value=MagicMock())),
            patch.object(runner, "PIIRedactor", return_value=SimpleNamespace(mode="disabled")),
            patch("core.langgraph.runner.long_term_memory.enabled", return_value=False),
            patch("core.async_redis.get_async_redis", AsyncMock(return_value=None)),
            patch("core.governance.operator_override.check", AsyncMock(return_value=SimpleNamespace(blocked=False))),
            patch("core.billing.usage_tracker.get_usage", AsyncMock(return_value={"runs": 0})),
            pytest.raises(RuntimeError, match="PII redaction is disabled in strict runtime"),
        ):
            await runner.run_agent(
                agent_id=str(uuid.uuid4()),
                agent_type="custom",
                domain="ops",
                system_prompt="You are a test agent.",
                authorized_tools=[],
                task_input={"query": "hello"},
                tenant_id=str(uuid.uuid4()),
            )


class TestEventWaitPayloadAndCeleryRouting:
    def test_celery_routes_resume_halted_workflow_and_sets_time_limits(self) -> None:
        routes = celery_app.app.conf.task_routes
        assert routes["resume_halted_workflow"] == {"queue": "workflows"}
        assert routes["core.tasks.workflow_tasks.*"] == {"queue": "workflows"}
        assert celery_app.app.conf.task_soft_time_limit >= 60
        assert celery_app.app.conf.task_time_limit > celery_app.app.conf.task_soft_time_limit

    @pytest.mark.asyncio
    async def test_resume_workflow_wait_preserves_matched_event_payload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tenant_id = uuid.uuid4()
        fake_redis = SimpleNamespace(set=AsyncMock(), delete=AsyncMock(), aclose=AsyncMock())
        state_repo = InMemoryWorkflowStateRepository()
        state_store = WorkflowStateStore(repository=state_repo, redis=fake_redis)  # type: ignore[arg-type]
        state_store.init = AsyncMock()  # type: ignore[method-assign]
        await state_store.save(
            {
                "id": "eng-ev-1",
                "tenant_id": str(tenant_id),
                "status": "waiting_event",
                "waiting_step_id": "wait-email",
                "definition": {"steps": [{"id": "wait-email", "type": "wait_for_event"}]},
                "step_results": {},
                "steps_completed": 0,
            },
            actor="test",
        )

        event_repo = InMemoryWorkflowEventWaitRepository()
        event_store = WorkflowEventWaitStore(repository=event_repo, redis=fake_redis)  # type: ignore[arg-type]
        await event_store.register(
            engine_run_id="eng-ev-1",
            step_id="wait-email",
            event_type="email_clicked",
            match_criteria={"campaign_id": "camp-42"},
            tenant_id=tenant_id,
        )
        await event_store.claim_matching_waits(
            event_types=["email_clicked"],
            event_fields={"campaign_id": "camp-42", "email": "buyer@example.com", "url": "https://merchant.example/p"},
            tenant_id=tenant_id,
            matched_event_id="evt-99",
        )

        monkeypatch.setattr(workflow_tasks, "_state_store", lambda: state_store)
        monkeypatch.setattr(workflow_tasks, "_event_wait_store", lambda: event_store)
        monkeypatch.setattr(workflow_tasks, "_drive_engine_and_sync", AsyncMock(return_value={"status": "completed"}))

        result = await workflow_tasks._resume_workflow_wait_async("eng-ev-1", "wait-email")
        assert result["status"] == "resumed"

        updated = await state_store.load("eng-ev-1")
        assert updated is not None
        out = updated["step_results"]["wait-email"]["output"]
        assert out["resumed"] is True
        assert out["status"] == "event_received"
        assert out["event"]["campaign_id"] == "camp-42"
        assert out["event"]["url"] == "https://merchant.example/p"


class TestDurableWorkflowDispatchAndReplanParity:
    @pytest.mark.asyncio
    async def test_dispatch_durable_or_fallback_respects_feature_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bg = MagicMock()
        celery_task = MagicMock()
        fallback_fn = MagicMock()

        monkeypatch.setattr(settings, "durable_workflow_dispatch_enabled", False)
        used_celery = await workflow_tasks.dispatch_durable_or_fallback(
            background_tasks=bg,
            celery_task=celery_task,
            celery_args=("a", "b"),
            fallback_fn=fallback_fn,
            fallback_args=("x",),
            task_label="test_task",
        )
        assert used_celery is False
        celery_task.delay.assert_not_called()
        bg.add_task.assert_called_once_with(fallback_fn, "x")

        bg.reset_mock()
        monkeypatch.setattr(settings, "durable_workflow_dispatch_enabled", True)
        used_celery = await workflow_tasks.dispatch_durable_or_fallback(
            background_tasks=bg,
            celery_task=celery_task,
            celery_args=("a", "b"),
            fallback_fn=fallback_fn,
            fallback_args=("x",),
            task_label="test_task",
        )
        assert used_celery is True
        celery_task.delay.assert_called_once_with("a", "b")
        bg.add_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_execute_next_invokes_replan_on_failure_like_execute(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state_repo = InMemoryWorkflowStateRepository()
        state_store = WorkflowStateStore(repository=state_repo)
        engine = WorkflowEngine(state_store)
        run_id = await engine.start_run(
            {
                "replan_on_failure": True,
                "steps": [{"id": "s1", "type": "agent", "agent": "custom"}],
            },
            trigger_payload={},
            tenant_id=str(uuid.uuid4()),
        )

        monkeypatch.setattr("workflows.engine._HAS_REPLANNER", True)
        monkeypatch.setattr(engine, "_execute_with_retry", AsyncMock(side_effect=RuntimeError("boom")))
        replan_mock = AsyncMock(return_value=[{"id": "s1_alt", "type": "transform"}])
        monkeypatch.setattr(engine, "_attempt_replan", replan_mock)

        res = await engine.execute_next(run_id)
        assert res == {"status": "replanned", "step_id": "s1"}
        replan_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_resume_agent_enforces_duration_timeout_and_nested_interrupt_in_non_debug_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from core.langgraph import runner
        from core.langgraph.thread_ids import scoped_thread_id

        tid = str(uuid.uuid4())
        aid = str(uuid.uuid4())
        thread_id = scoped_thread_id(tid, f"{aid}:test")

        async def _hang(*_args, **_kwargs):
            await asyncio.sleep(5)
            return {}

        fake_checkpointer = SimpleNamespace(aget_tuple=AsyncMock(return_value=None))
        compiled_hang = SimpleNamespace(ainvoke=_hang, aget_state=AsyncMock(return_value=None))
        graph_hang = SimpleNamespace(compile=lambda **_kw: compiled_hang)
        fake_route = SimpleNamespace(
            provider="openai",
            model="gpt-4o-mini",
            correlation_id="corr-1",
            gated=False,
            applied=True,
        )

        with (
            patch.object(runner, "get_checkpointer", AsyncMock(return_value=fake_checkpointer)),
            patch.object(runner, "route_for_agent", AsyncMock(return_value=fake_route)),
            patch.object(runner, "prefetch_llm_credential", AsyncMock(return_value=None)),
            patch.object(runner, "build_agent_graph", return_value=graph_hang),
            patch.object(
                runner,
                "resolve_run_grant",
                AsyncMock(return_value=SimpleNamespace(mode=runner.EnforcementMode.OFF, token="")),
            ),
            patch("core.langgraph.runner.pseudonymisation.pseudonymisation_enabled", AsyncMock(return_value=False)),
            patch("core.langgraph.runner.timeline.persist", AsyncMock()),
            patch(
                "core.governance.operator_override.check",
                AsyncMock(return_value=SimpleNamespace(blocked=False)),
            ),
            patch.object(
                runner.execution_limits,
                "effective",
                return_value=SimpleNamespace(max_duration_seconds=0.05),
            ),
        ):
            res = await runner.resume_agent(
                agent_id=aid,
                thread_id=thread_id,
                decision={"decision": "approve"},
                system_prompt="Test",
                authorized_tools=[],
                domain="ops",
                tenant_id=tid,
                limits={"max_duration_seconds": 1},
            )
        assert res["status"] == "failed"
        assert res["reason"] == "duration_limit"

        compiled_interrupt = SimpleNamespace(
            ainvoke=AsyncMock(
                return_value={
                    "__interrupt__": [SimpleNamespace(value={"trigger": "second_approval_needed"})],
                    "messages": [],
                    "output": {"step": 2},
                    "confidence": 0.6,
                    "reasoning_trace": [],
                    "tool_calls_log": [],
                }
            ),
            aget_state=AsyncMock(return_value=None),
        )
        graph_interrupt = SimpleNamespace(compile=lambda **_kw: compiled_interrupt)
        with (
            patch.object(runner, "get_checkpointer", AsyncMock(return_value=fake_checkpointer)),
            patch.object(runner, "route_for_agent", AsyncMock(return_value=fake_route)),
            patch.object(runner, "prefetch_llm_credential", AsyncMock(return_value=None)),
            patch.object(runner, "build_agent_graph", return_value=graph_interrupt),
            patch.object(
                runner,
                "resolve_run_grant",
                AsyncMock(return_value=SimpleNamespace(mode=runner.EnforcementMode.OFF, token="")),
            ),
            patch("core.langgraph.runner.pseudonymisation.pseudonymisation_enabled", AsyncMock(return_value=False)),
            patch("core.langgraph.runner.timeline.persist", AsyncMock()),
            patch(
                "core.governance.operator_override.check",
                AsyncMock(return_value=SimpleNamespace(blocked=False)),
            ),
        ):
            res2 = await runner.resume_agent(
                agent_id=aid,
                thread_id=thread_id,
                decision={"decision": "approve"},
                system_prompt="Test",
                authorized_tools=[],
                domain="ops",
                tenant_id=tid,
            )
        assert res2["status"] == "hitl_triggered"
        assert "second_approval_needed" in str(res2["hitl_trigger"])


class TestDurableCeleryTasks:
    def test_execute_workflow_run_task_success_and_error(self) -> None:
        tid = str(uuid.uuid4())
        rid = str(uuid.uuid4())
        bg_ok = AsyncMock()
        with patch("api.v1.workflows._execute_workflow_bg", bg_ok):
            res = workflow_tasks.execute_workflow_run.run(
                tid,
                rid,
                {"steps": []},
                {"k": "v"},
                {"agent_id": "agt_1"},
                workflow_id="wf_1",
            )
        assert res == {"status": "completed", "run_id": rid}
        bg_ok.assert_awaited_once()

        with (
            patch("api.v1.workflows._execute_workflow_bg", AsyncMock(side_effect=RuntimeError("boom"))),
            pytest.raises(RuntimeError, match="boom"),
        ):
            workflow_tasks.execute_workflow_run.run(tid, rid, {"steps": []}, {})

    def test_resume_workflow_after_hitl_and_resume_approved_agent_tasks(self) -> None:
        tid = str(uuid.uuid4())
        rid = str(uuid.uuid4())
        hid = str(uuid.uuid4())

        resume_wf = AsyncMock()
        with patch("api.v1.approvals._resume_workflow_bg", resume_wf):
            res = workflow_tasks.resume_workflow_after_hitl.run(tid, rid, {"decision": "approve"}, "eng-1")
        assert res == {"status": "resumed", "workflow_run_id": rid}
        resume_wf.assert_awaited_once()

        with (
            patch("api.v1.approvals._resume_workflow_bg", AsyncMock(side_effect=RuntimeError("wf fail"))),
            pytest.raises(RuntimeError, match="wf fail"),
        ):
            workflow_tasks.resume_workflow_after_hitl.run(tid, rid, {"decision": "approve"})

        resume_agent_mock = AsyncMock()
        with patch("core.approvals.agent_run_resume.resume_approved_agent_run", resume_agent_mock):
            res2 = workflow_tasks.resume_approved_agent.run(tid, hid)
        assert res2 == {"status": "resumed", "hitl_id": hid}
        resume_agent_mock.assert_awaited_once()

        with (
            patch(
                "core.approvals.agent_run_resume.resume_approved_agent_run",
                AsyncMock(side_effect=RuntimeError("agent fail")),
            ),
            pytest.raises(RuntimeError, match="agent fail"),
        ):
            workflow_tasks.resume_approved_agent.run(tid, hid)

    def test_investigate_governed_case_task_completed_refused_and_error(self) -> None:
        from core.cases.states import CaseError

        tid = str(uuid.uuid4())
        with patch("core.cases.runtime.investigate_case", AsyncMock()):
            res = workflow_tasks.investigate_governed_case.run(tid, "CASE-1", actor="usr_1")
        assert res == {"status": "completed", "case_ref": "CASE-1"}

        with patch(
            "core.cases.runtime.investigate_case",
            AsyncMock(side_effect=CaseError("not_allowed", "refused")),
        ):
            res_refused = workflow_tasks.investigate_governed_case.run(tid, "CASE-1")
        assert res_refused["status"] == "refused"
        assert res_refused["reason"] == "not_allowed"

        with (
            patch("core.cases.runtime.investigate_case", AsyncMock(side_effect=RuntimeError("db down"))),
            pytest.raises(RuntimeError, match="db down"),
        ):
            workflow_tasks.investigate_governed_case.run(tid, "CASE-1")

