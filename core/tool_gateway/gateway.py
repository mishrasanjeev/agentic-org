"""Main Tool Gateway — validates and executes every agent tool call."""

from __future__ import annotations

import asyncio
import functools
import inspect
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

import structlog

from auth.grant_enforcement import EnforcementMode, GrantCallContext, enforce_connector_grant
from auth.run_grants import RunGrant, check_run_grant
from auth.scopes import check_scope
from core.config import is_strict_runtime_env, settings
from core.governance.action_policy import (
    ActionContext,
    ActionDomain,
    ActionRisk,
    CapabilityAuthorization,
    database_feature_flag_resolver,
    evaluate_action,
)
from core.pii.pseudonymiser import PseudonymisationError, PseudonymSession, refusal
from core.tool_gateway import registry as tool_registry
from core.tool_gateway.audit_logger import AuditLogger
from core.tool_gateway.idempotency import IdempotencyStore
from core.tool_gateway.pii_masker import mask_pii
from core.tool_gateway.provider_gateway import canonical_sha256
from core.tool_gateway.rate_limiter import RateLimiter

logger = structlog.get_logger()

# Set by ``execute`` when it answers from the idempotency store, so the recorder counts a replay, not a dispatch.
_replayed: ContextVar[bool] = ContextVar("agenticorg_tool_call_replayed", default=False)


def _records_tool_call(
    execute: Callable[..., Awaitable[dict[str, Any]]],
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Record every outcome of ``execute`` as a ``tool_calls`` row in the background (core/insights/runtime_counters).

    Recording never changes or delays the result: the row is written by a background task, and an exception from
    ``execute`` propagates after it is recorded as a failure.
    """
    signature = inspect.signature(execute)

    @functools.wraps(execute)
    async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started = time.monotonic()
        token = _replayed.set(False)
        result: Any = {"error": {"code": "E1001"}}
        try:
            result = await execute(*args, **kwargs)
            return result
        finally:
            replayed = _replayed.get()
            _replayed.reset(token)
            try:
                from core.insights.runtime_counters import schedule_tool_call

                bound = signature.bind_partial(*args, **kwargs).arguments
                schedule_tool_call(
                    tenant_id=bound.get("tenant_id"),
                    agent_id=bound.get("agent_id"),
                    tool_name=bound.get("tool_name"),
                    connector_name=bound.get("connector_name"),
                    result=result,
                    started=started,
                    idempotency_key=bound.get("idempotency_key"),
                    replayed=replayed,
                )
            # enterprise-gate: broad-except-ok reason=tool-call-record-never-fails-the-tool-call
            except Exception as exc:
                logger.warning("tool_call_write_failed", error_type=type(exc).__name__)

    return wrapper


class ToolGateway:
    """Central gateway for all agent tool calls."""

    def __init__(
        self,
        rate_limiter: RateLimiter | None = None,
        idempotency_store: IdempotencyStore | None = None,
        audit_logger: AuditLogger | None = None,
        circuit_breaker: Any | None = None,
    ):
        self.rate_limiter = rate_limiter
        self.idempotency = idempotency_store
        self.audit = audit_logger
        self.circuit_breaker = circuit_breaker
        # P1.3: Cache keyed by (tenant_id, connector_name) to prevent
        # cross-tenant credential confusion. Per-key asyncio.Lock prevents
        # races when concurrent requests load the same connector.
        self._connectors: dict[tuple[str, str | None, str], Any] = {}
        self._connector_meta: dict[tuple[str, str | None, str], tuple[float, str | None, int]] = {}
        self._connector_locks: dict[tuple[str, str | None, str], asyncio.Lock] = {}
        self._bulkheads: dict[tuple[str, str], asyncio.Semaphore] = {}
        self._global_lock = asyncio.Lock()  # protects _connector_locks and _bulkheads

        from core.connectors.cache_invalidation import register_tool_gateway

        register_tool_gateway(self)

    def register_connector(
        self,
        name: str,
        connector: Any,
        tenant_id: str = "_global",
        company_id: str | None = None,
    ) -> None:
        """Register an instance for one exact tenant/company scope.

        Global instances remain available to company-less legacy calls but
        are never inherited by a company-scoped execution.
        """
        key = (tenant_id, company_id, name)
        self._connectors[key] = connector
        self._connector_meta.pop(key, None)

    async def _evict_and_disconnect(self, key: tuple[str, str | None, str]) -> Any | None:
        """Remove a cached connector, scrub in-memory secrets, and disconnect."""
        instance = self._connectors.pop(key, None)
        self._connector_meta.pop(key, None)
        if instance is None:
            return None
        scrub = getattr(instance, "scrub_credentials", None)
        if callable(scrub) and not inspect.iscoroutinefunction(scrub):
            scrub()
        disconnect = getattr(instance, "disconnect", None)
        if callable(disconnect):
            try:
                await disconnect()
            # enterprise-gate: broad-except-ok reason=connector-cache-eviction-disconnect-is-best-effort
            except Exception as exc:
                logger.warning(
                    "connector_disconnect_failed_on_evict",
                    connector=key[2] if len(key) == 3 else "unknown",
                    error=str(exc),
                )
        return instance

    async def _get_cached_connector(
        self,
        tenant_id: str,
        company_id: str | None,
        connector_name: str,
    ) -> Any | None:
        """Return a live cached connector only if within TTL and matching remote epoch."""
        key = (tenant_id, company_id, connector_name)
        instance = self._connectors.get(key)
        if instance is None:
            return None
        meta = self._connector_meta.get(key)
        if meta is None:
            # Explicitly registered connector (e.g. unit fixtures / static registry)
            return instance
        expires_at, cached_epoch, _cached_ver = meta
        if time.monotonic() >= expires_at:
            await self._evict_and_disconnect(key)
            return None
        from core.connectors.cache_invalidation import get_remote_credential_epoch

        remote_epoch = await get_remote_credential_epoch(tenant_id, company_id, connector_name)
        if remote_epoch is not None and remote_epoch != cached_epoch:
            await self._evict_and_disconnect(key)
            return None
        # Refresh LRU position
        self._connectors[key] = self._connectors.pop(key)
        return instance

    async def issue_broker_handle(
        self,
        *,
        tenant_id: str,
        company_id: str | None = None,
        connector_name: str,
        grant_id: str = "",
        scopes: list[str] | tuple[str, ...] = (),
        ttl_seconds: int = 120,
    ) -> Any:
        """Issue an opaque Tier-3 CredentialBroker handle without exposing raw secrets."""
        from core.tool_gateway.credential_broker import get_credential_broker

        broker = get_credential_broker()
        return await broker.issue_handle_for_connector(
            tenant_id=tenant_id,
            company_id=company_id,
            connector_name=connector_name,
            grant_id=grant_id,
            scopes=scopes,
            ttl_seconds=ttl_seconds,
        )

    async def _get_connector_lock(
        self,
        tenant_id: str,
        company_id: str | None,
        connector_name: str,
    ) -> asyncio.Lock:
        """Get or create per-connector lock atomically."""
        key = (tenant_id, company_id, connector_name)
        async with self._global_lock:
            if key not in self._connector_locks:
                self._connector_locks[key] = asyncio.Lock()
            return self._connector_locks[key]

    async def _get_connector_bulkhead(
        self,
        tenant_id: str,
        connector_name: str,
    ) -> asyncio.Semaphore:
        """Get or create a bounded per-(tenant, connector) concurrency semaphore."""
        key = (tenant_id, connector_name)
        limit = max(1, int(getattr(settings, "tool_connector_concurrency_limit", 16)))
        async with self._global_lock:
            sem = self._bulkheads.get(key)
            if sem is None:
                if len(self._bulkheads) >= 2048:
                    self._bulkheads.pop(next(iter(self._bulkheads)))
                sem = asyncio.Semaphore(limit)
                self._bulkheads[key] = sem
            return sem

    @_records_tool_call
    async def execute(
        self,
        tenant_id: str,
        agent_id: str,
        agent_scopes: list[str],
        connector_name: str,
        tool_name: str,
        params: dict[str, Any],
        idempotency_key: str | None = None,
        amount: float | None = None,
        grant_token: str | None = None,
        company_id: str | None = None,
        domain: ActionDomain | str | None = None,
        capability_authorization: CapabilityAuthorization | None = None,
        *,
        run_grant: RunGrant | None,
        agent_type: str = "",
        pseudonymiser: PseudonymSession | None = None,
    ) -> dict[str, Any]:
        """Execute a tool call through the gateway pipeline.

        ``pseudonymiser`` restores pseudonymised model arguments before any
        check or dispatch; a call whose pseudonyms cannot all be restored is
        refused and audited, never dispatched.

        PRD F-1: with a ``run_grant`` in ``warn`` or ``deny`` the grant check
        (``auth/grant_enforcement.py``) runs first, and then every legacy check
        below runs exactly as in ``off`` - including strict enforcement of a
        token passed to the gateway - so enforcement never skips or downgrades
        a check ``off`` makes. ``run_grant`` is required so the grant check
        cannot be left out by omission; only tests that exercise the legacy
        checks alone pass ``auth.run_grants.NO_RUN_GRANT_FOR_TESTS``.
        """
        start_time = time.monotonic()

        if pseudonymiser is not None:
            try:
                params = await pseudonymiser.restore_arguments(params)
            except PseudonymisationError as exc:
                if self.audit:
                    await self.audit.log(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        action="pseudonym_restore_failed",
                        outcome="blocked",
                        details={"reason": exc.reason},
                    )
                return refusal(exc)

        # Operator override: a halted or throttled agent, connector, tool or
        # the whole pipeline is refused before any other check.
        from core.governance.operator_override import check as check_operator_override

        override = await check_operator_override(
            tenant_id, agent_id=agent_id, connector=connector_name, tool=tool_name, throttle_unit="tool"
        )
        if override.blocked:
            if self.audit:
                await self.audit.log(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    tool_name=tool_name,
                    action="operator_override",
                    outcome="blocked",
                    details={
                        "reason": override.reason,
                        "override": override.override.to_dict() if override.override else None,
                    },
                )
            return override.to_error()

        if connector_name.startswith("mcp_"):
            from core.langgraph.tool_adapter import execute_agent_tool
            from core.remote_mcp import authorized_descriptor
            from core.remote_mcp_transport import RemoteMCPError

            try:
                _, _, remote_agent = await authorized_descriptor(tenant_id, agent_id, connector_name, tool_name)
            except (RemoteMCPError, ValueError):
                return {"error": {"code": "E1007", "message": "MCP tool is not available to this agent"}}
            effective_token = grant_token or getattr(self, "_current_grant_token", None)
            if not effective_token and (run_grant is None or run_grant.mode is EnforcementMode.OFF):
                permitted, _ = check_scope(agent_scopes, connector_name, "write", tool_name, amount)
                if not permitted:
                    return {"error": {"code": "E1007", "message": "MCP tool scope is missing"}}
            result = await execute_agent_tool(
                connector_name,
                tool_name,
                params,
                tenant_id=tenant_id,
                company_id=company_id,
                domain=domain,
                authorized_tools=remote_agent.authorized_tools,
                grant_token=effective_token,
                run_grant=run_grant,
                agent_id=agent_id,
                runtime="tool_gateway",
                agent_type=agent_type,
            )
            if pseudonymiser is not None:
                return await pseudonymiser.pseudonymise_value(result)
            return mask_pii(result)

        # In strict runtimes every tool dispatch must carry exact company and
        # domain context. Relaxed runtimes preserve legacy callers unless they
        # opt into governance context, which keeps local/unit fixtures usable
        # while production remains fail closed.
        governance_decision = None
        if is_strict_runtime_env(settings.env) or company_id is not None or domain is not None:
            governance_decision = await evaluate_action(
                f"{connector_name}:{tool_name}",
                context=ActionContext(
                    tenant_id=tenant_id,
                    company_id=company_id,
                    domain=domain,
                    runtime_env=settings.env,
                ),
                capability_authorization=capability_authorization,
                feature_flags=database_feature_flag_resolver,
            )
            if not governance_decision.dispatch_allowed:
                details = governance_decision.to_dict()
                if self.audit:
                    await self.audit.log(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        action="action_contained",
                        outcome="blocked",
                        details=details,
                    )
                return {
                    "error": {
                        "code": "E1011",
                        "message": f"action_contained: {governance_decision.reason}",
                    },
                    "governance": details,
                }

        # 1. Validate scope via Grantex enforce: the grant JWT is verified against Grantex's
        # JWKS, the tool against its manifest, and revocation as the client is configured.
        effective_token = grant_token or getattr(self, "_current_grant_token", None)
        # What authorised the dispatch, for the execute audit row: the grant id is never the token.
        authorization: dict[str, Any] = {"authorized_by": "", "grant_id": None}
        if run_grant is not None and run_grant.mode is not EnforcementMode.OFF:
            check = await check_run_grant(
                run_grant,
                connector=connector_name,
                tool=tool_name,
                amount=amount,
                context=GrantCallContext(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    agent_type=agent_type,
                    runtime="tool_gateway",
                    grant_source=run_grant.source,
                ),
            )
            if not check.dispatch_allowed and check.denial is not None:
                if self.audit:
                    await self.audit.log(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        action="scope_denied",
                        outcome="blocked",
                        details={
                            "reason": f"grant_denied: {check.denial.reason.value}",
                            "sub_reason": check.denial.sub_reason,
                            "grant_id": check.denial.grant_id,
                        },
                    )
                return {
                    "error": {
                        "code": "E1007",
                        "message": f"grant_denied: {check.denial.reason.value}",
                        "reason": check.denial.reason.value,
                        "sub_reason": check.denial.sub_reason,
                    }
                }
            if run_grant.grant_id:
                authorization = {"authorized_by": "run_grant", "grant_id": run_grant.grant_id}

        if effective_token:
            from core.langgraph.grantex_auth import get_grantex_client

            grantex = get_grantex_client()
            # ``enforce`` verifies the grant JWT against Grantex's JWKS with a
            # synchronous HTTPS fetch; run it off the event loop. A grant held
            # under another id of a deprecated connector and its replacement counts too.
            result = await asyncio.to_thread(
                enforce_connector_grant,
                grantex,
                grant_token=effective_token,
                connector=connector_name,
                tool=tool_name,
                amount=amount,
            )
            if not result.allowed:
                if self.audit:
                    await self.audit.log(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        action="scope_denied",
                        outcome="blocked",
                        details={"reason": result.reason},
                    )
                return {"error": {"code": "E1007", "message": f"scope_denied: {result.reason}"}}
            verified_grant_id = str(getattr(result, "grant_id", "") or "") or None
            run_grant_id = authorization["grant_id"]
            authorization = {"authorized_by": "grant", "grant_id": verified_grant_id or run_grant_id}
            if run_grant_id and verified_grant_id and run_grant_id != verified_grant_id:
                authorization["run_grant_id"] = run_grant_id
        elif agent_scopes:
            # Legacy fallback for HS256 tokens without Grantex
            resource = tool_name.split("_", 1)[-1] if "_" in tool_name else tool_name
            if governance_decision is not None:
                permission = "read" if governance_decision.risk is ActionRisk.READ else "write"
            else:
                # Relaxed-only compatibility path. Strict runtimes can never
                # reach this heuristic because governance context is required.
                permission = (
                    "write"
                    if any(
                        word in tool_name
                        for word in (
                            "create",
                            "post",
                            "update",
                            "delete",
                            "send",
                            "file",
                            "initiate",
                            "queue",
                        )
                    )
                    else "read"
                )
            allowed, reason = check_scope(agent_scopes, connector_name, permission, resource, amount)
            if not allowed:
                if "cap_exceeded" in reason:
                    code, action_type = "E1008", "cap_exceeded"
                else:
                    code, action_type = "E1007", "scope_denied"
                if self.audit:
                    await self.audit.log(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        action=action_type,
                        outcome="blocked",
                        details={"reason": reason},
                    )
                return {"error": {"code": code, "message": f"{action_type}: {reason}"}}
            if not authorization["authorized_by"]:
                authorization["authorized_by"] = "legacy_scopes"
        else:
            # A missing grant must never turn into an authorization bypass.
            # Legacy callers remain supported only when they provide an
            # explicit, non-empty scope set that can be evaluated above.
            reason = "missing_grant_and_legacy_scopes"
            if self.audit:
                await self.audit.log(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    tool_name=tool_name,
                    action="scope_denied",
                    outcome="blocked",
                    details={"reason": reason},
                )
            return {
                "error": {
                    "code": "E1007",
                    "message": f"scope_denied: {reason}",
                }
            }

        # 2. Check rate limit
        if self.rate_limiter:
            rl_result = await self.rate_limiter.check(tenant_id, connector_name)
            if not rl_result.allowed:
                return {
                    "error": {
                        "code": "E1003",
                        "message": "Rate limit exceeded",
                        "retry_after_seconds": rl_result.retry_after_seconds,
                    }
                }

        # 3. Reserve the idempotency key (SET NX) so two concurrent calls with
        # the same key cannot both pass a check-then-store race and execute
        # the side effect twice. The reservation is released on any failure.
        scoped_idempotency_key = f"{company_id or '_global'}:{idempotency_key}" if idempotency_key else None
        reserved = False
        if scoped_idempotency_key and self.idempotency:
            reserved, cached = await self.idempotency.reserve(tenant_id, scoped_idempotency_key)
            if cached is not None:
                _replayed.set(True)
                return cached
            if not reserved:
                return {
                    "error": {
                        "code": "E1009",
                        "message": "idempotent_request_in_progress: a call with this key is already executing",
                    }
                }

        async def _release_reservation() -> None:
            if reserved and scoped_idempotency_key and self.idempotency:
                await self.idempotency.release(tenant_id, scoped_idempotency_key)

        async def _mark_indeterminate() -> None:
            if reserved and scoped_idempotency_key and self.idempotency:
                mark = getattr(self.idempotency, "mark_indeterminate", None)
                if callable(mark):
                    await mark(tenant_id, scoped_idempotency_key)

        dispatched = False
        try:
            # 4. Resolve connector — tenant-scoped + global fallback
            connector = await self._get_cached_connector(tenant_id, company_id, connector_name)
            # Tool registry: a registered tool's inputs are checked against its schema before the call
            # leaves the gateway; a refused call (including one whose registrations could not be read)
            # is audited and never dispatched.
            registry_check = await tool_registry.screen_call(tenant_id, connector_name, tool_name, params)
            if registry_check is not None and registry_check.refused:
                await _release_reservation()
                if self.audit:
                    await self.audit.log(
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        tool_name=tool_name,
                        action="input_rejected",
                        outcome="blocked",
                        details={
                            "errors": registry_check.errors[:5],
                            "unregistered": registry_check.unregistered,
                            "unavailable": registry_check.unavailable,
                        },
                    )
                return tool_registry.refusal(registry_check, tool_name)
            if connector is None and company_id is None:
                connector = self._connectors.get(("_global", None, connector_name))
            if not connector:
                connector = await self._resolve_connector(tenant_id, company_id, connector_name)
            if not connector:
                await _release_reservation()
                return {"error": {"code": "E1005", "message": f"Connector not found: {connector_name}"}}

            # Wave 2: opt-in per-(tenant, connector) circuit breaker.
            cb = self.circuit_breaker if getattr(settings, "circuit_breaker_enabled", False) else None
            if cb is not None and not await cb.can_execute(connector_name, tenant_id=tenant_id):
                await _release_reservation()
                return {
                    "error": {
                        "code": "E1008",
                        "message": f"Circuit breaker open for connector: {connector_name}",
                    }
                }

            # Execute with RAW params — connectors need the real values
            # (account numbers, emails, identifiers) to perform the business
            # action. The audit row below carries only their digests.
            bulkhead = await self._get_connector_bulkhead(tenant_id, connector_name)
            async with bulkhead:
                dispatched = True
                if registry_check is not None and registry_check.registration is not None:
                    # The registered envelope: a timeout, an output cap, the output schema, untrusted output.
                    result = await tool_registry.enveloped(
                        registry_check.registration,
                        lambda: connector.execute_tool(tool_name, params),
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                    )
                elif getattr(settings, "tool_timeout_enforce_enabled", False):
                    timeout_s = float(getattr(settings, "tool_default_timeout_seconds", 30.0))
                    result = await asyncio.wait_for(
                        connector.execute_tool(tool_name, params),
                        timeout=timeout_s,
                    )
                else:
                    result = await connector.execute_tool(tool_name, params)
            latency_ms = int((time.monotonic() - start_time) * 1000)

            if cb is not None:
                if isinstance(result, dict) and result.get("error"):
                    await cb.record_failure(connector_name, tenant_id=tenant_id)
                else:
                    await cb.record_success(connector_name, tenant_id=tenant_id)

            # 5. Store idempotency result (unmasked — it's server-side).
            # An error payload is not a completed side effect: release the
            # reservation so a retry with the same key can run.
            if scoped_idempotency_key and self.idempotency:
                if isinstance(result, dict) and result.get("error"):
                    await _release_reservation()
                else:
                    await self.idempotency.store(tenant_id, scoped_idempotency_key, result)

            # 6. Audit log. The hashes are SHA-256 over the canonical JSON of what the
            # connector received and returned (the digest the governed-case evidence
            # records use), so a row can be matched to its evidence ``tool_call``.
            # Only digests and the grant id are recorded, never the values.
            if self.audit:
                await self.audit.log(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    tool_name=tool_name,
                    action="execute",
                    outcome="success",
                    details={"latency_ms": latency_ms, **authorization},
                    digests={"input_hash": canonical_sha256(params), "output_hash": canonical_sha256(result)},
                )

            return result

        except asyncio.CancelledError:
            # Release pre-dispatch reservations immediately; mark post-dispatch
            # cancellations indeterminate so retries cannot double-execute a
            # side effect that may already have committed downstream.
            cleanup = _mark_indeterminate() if dispatched else _release_reservation()
            try:
                await asyncio.shield(cleanup)
            # enterprise-gate: broad-except-ok reason=logs-store-failure-and-reraises-cancellation
            except Exception:
                logger.warning("idempotency_cancel_cleanup_failed", connector=connector_name, tool=tool_name)
            raise
        # enterprise-gate: broad-except-ok reason=tool-execution-boundary-returns-explicit-error-result
        except Exception as e:
            latency_ms = int((time.monotonic() - start_time) * 1000)
            if getattr(settings, "circuit_breaker_enabled", False) and self.circuit_breaker is not None and dispatched:
                await self.circuit_breaker.record_failure(connector_name, tenant_id=tenant_id)
            if isinstance(e, TimeoutError) and dispatched:
                await _mark_indeterminate()
            else:
                await _release_reservation()
            if self.audit:
                await self.audit.log(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    tool_name=tool_name,
                    action="execute",
                    outcome="error",
                    details={"error": str(e), "latency_ms": latency_ms, **authorization},
                    digests={"input_hash": canonical_sha256(params)},
                )
            return {"error": {"code": "E1001", "message": str(e)}}

    async def _resolve_connector(
        self,
        tenant_id: str,
        company_id: str | None,
        connector_name: str,
    ) -> Any | None:
        """Dynamically resolve and connect a connector from registry + DB config.

        P1.3: Uses per-connector asyncio.Lock to prevent races where two
        concurrent requests load the same connector with different configs.
        Cache is keyed by (tenant_id, connector_name) to prevent cross-tenant
        credential confusion.
        """
        from connectors.registry import ConnectorRegistry
        from core.connectors.cache_invalidation import get_remote_credential_epoch

        cache_key = (tenant_id, company_id, connector_name)
        lock = await self._get_connector_lock(tenant_id, company_id, connector_name)

        async with lock:
            # Double-check after acquiring lock — another task may have populated the cache
            cached = await self._get_cached_connector(tenant_id, company_id, connector_name)
            if cached is not None:
                return cached

            connector_cls = ConnectorRegistry.get(connector_name)
            if not connector_cls:
                return None

            # Load config from the ENCRYPTED connector_configs table first
            # (credentials_encrypted JSONB). Decryption happens at execution
            # time only via async wrapper + AAD context binding.
            # Exact encrypted config is mandatory. Any lookup/decryption
            # failure returns unavailable instead of constructing a provider
            # with empty defaults.
            config: dict[str, Any] = {}
            cred_version = 1
            remote_epoch: str | None = None
            try:
                import json as _json
                import uuid as _uuid

                from sqlalchemy import select

                from core.database import get_tenant_session
                from core.models.company import Company
                from core.models.connector import Connector
                from core.models.connector_config import ConnectorConfig

                tid = _uuid.UUID(tenant_id) if isinstance(tenant_id, str) else tenant_id
                company_uuid = _uuid.UUID(company_id) if company_id else None
                if company_uuid is not None:
                    async with get_tenant_session(tid) as tenant_session:
                        company_result = await tenant_session.execute(
                            select(Company.id).where(
                                Company.id == company_uuid,
                                Company.tenant_id == tid,
                            )
                        )
                        if company_result.scalar_one_or_none() is None:
                            logger.warning(
                                "connector_company_scope_invalid",
                                tenant_id=str(tid),
                                company_id=str(company_uuid),
                                connector=connector_name,
                            )
                            return None
                remote_epoch = await get_remote_credential_epoch(tenant_id, company_id, connector_name)
                async with get_tenant_session(tid, company_uuid) as session:
                    conn_status_result = await session.execute(
                        select(Connector.status).where(
                            Connector.tenant_id == tid,
                            Connector.name == connector_name,
                        )
                    )
                    conn_status = conn_status_result.scalar_one_or_none()
                    if isinstance(conn_status, str) and conn_status.lower() == "deleted":
                        logger.warning(
                            "connector_deleted_refused",
                            tenant_id=str(tid),
                            connector=connector_name,
                        )
                        return None
                    # Preferred: encrypted connector config
                    cc_result = await session.execute(
                        select(ConnectorConfig).where(
                            ConnectorConfig.tenant_id == tid,
                            (
                                ConnectorConfig.company_id == company_uuid
                                if company_uuid is not None
                                else ConnectorConfig.company_id.is_(None)
                            ),
                            ConnectorConfig.connector_name == connector_name,
                        )
                    )
                    cc = cc_result.scalar_one_or_none()
                    if cc and str(getattr(cc, "status", "") or "").lower() in {"deleted", "revoked", "disabled"}:
                        logger.warning(
                            "connector_config_revoked_refused",
                            tenant_id=str(tid),
                            connector=connector_name,
                        )
                        return None
                    if cc and cc.credentials_encrypted:
                        cred_version = int(getattr(cc, "credential_version", 1) or 1)
                        creds = cc.credentials_encrypted
                        if isinstance(creds, str):
                            creds = _json.loads(creds)
                        # Decrypt if wrapped by tenant-aware encryption
                        if isinstance(creds, dict) and "_encrypted" in creds:
                            from core.crypto import connector_config_aad, decrypt_for_tenant_async

                            raw = await decrypt_for_tenant_async(
                                creds["_encrypted"],
                                tenant_id=tid,
                                aad=connector_config_aad(tid, company_uuid, connector_name),
                            )
                            creds = _json.loads(raw)
                        # Merge non-secret config with decrypted creds
                        config = {**(cc.config or {}), **(creds or {})}
                    else:
                        return None
                    # No fallback to plaintext Connector.auth_config — all
                    # secrets must be in encrypted ConnectorConfig after backfill.
            # enterprise-gate: broad-except-ok reason=connector-config-load-failure-returns-unavailable
            except Exception as e:
                logger.warning("connector_config_load_failed", connector=connector_name, error=str(e))
                return None

            connector = connector_cls(config=config)
            connector._tenant_id = str(tid)
            try:
                await connector.connect()
                # P1.3 + Tier 1: Only cache on successful connect, with bounded LRU + short TTL + Redis epoch.
                max_size = max(1, int(getattr(settings, "connector_cache_max_size", 256)))
                while len(self._connectors) >= max_size and self._connector_meta:
                    oldest_key = next(iter(self._connector_meta))
                    await self._evict_and_disconnect(oldest_key)
                ttl_seconds = max(1, int(getattr(settings, "connector_cache_ttl_seconds", 300)))
                self._connectors[cache_key] = connector
                self._connector_meta[cache_key] = (
                    time.monotonic() + ttl_seconds,
                    remote_epoch,
                    cred_version,
                )
                return connector
            # enterprise-gate: broad-except-ok reason=connector-connect-failure-returns-unavailable-not-broken-connector
            except Exception as e:
                # Critical Analysis #6: Do NOT return a broken connector.
                # Returning it would cause silent downstream failures.
                scrub = getattr(connector, "scrub_credentials", None)
                if callable(scrub):
                    scrub()
                logger.warning(
                    "connector_connect_failed",
                    connector=connector_name,
                    error=str(e),
                )
                return None

    async def invalidate_connector(
        self,
        tenant_id: str,
        connector_name: str,
        company_id: str | None = None,
    ) -> int:
        """Evict cached connector instance(s) for a tenant, scrub secrets, and disconnect."""
        matching_keys = [
            key
            for key in list(self._connectors)
            if isinstance(key, tuple)
            and len(key) == 3
            and key[0] == tenant_id
            and key[2] == connector_name
            and (company_id is None or key[1] == company_id)
        ]
        evicted = 0
        for key in matching_keys:
            if await self._evict_and_disconnect(key) is not None:
                evicted += 1
        return evicted
