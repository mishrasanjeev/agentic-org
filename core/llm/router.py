"""LLM Router — Smart model selection with RouteLLM + tiered routing.

Routing tiers (cloud, default ``AGENTICORG_LLM_MODE=cloud``):

  - Tier 1 (simple):    ``gemini-3.5-flash-lite`` — high-volume
                        classification, extraction, simple Q&A.
  - Tier 2 (moderate):  ``gemini-3.5-flash-lite`` — multi-step reasoning,
                        light synthesis. Both tiers accept explicit overrides;
                        costs come from the maintained pricing registry.
  - Tier 3 (complex):   ``gemini-3.8-flash`` — heavy synthesis, deep
                        reasoning. Google retired ``gemini-2.5-pro`` on
                        2026-12-01 and routes it to this model.
                        ``AGENTICORG_LLM_TIER3`` overrides for hosted
                        Claude/GPT.

Air-gapped mode (``AGENTICORG_LLM_MODE=local``):
  - Tier 1: Ollama small model (e.g. llama3.2:3b)
  - Tier 2: Ollama medium model (e.g. llama3.1:8b)
  - Tier 3: vLLM large model (e.g. llama3.1:70b)

Routing modes (``AGENTICORG_LLM_ROUTING``):
  - ``auto``: RouteLLM similarity-weighted (or heuristic fallback).
  - ``tier1`` / ``tier2`` / ``tier3``: force that tier.
  - ``disabled``: use the agent's configured llm_model directly.

Hard cap (``AGENTICORG_GEMINI_DAILY_USD_CAP``, default ``10.0``):
  Before any Gemini call the router sums today's ``cost_usd`` from
  ``agent_task_results`` (UTC day). If the running total ≥ cap, the
  call is refused with :class:`DailyBudgetExceeded` (HTTP 429 surface)
  so a runaway workflow or shadow-batch cannot blow past the daily
  budget. Set the env var to ``0`` to disable (NOT recommended).
  Only the demo seeder writes ``agent_task_results``, so the cap trips on
  real usage only with ``AGENTICORG_RECORDED_SPEND_CONTROLS_ENABLED``: then
  every priced router call is recorded in ``llm_daily_spend`` and the cap
  sums that instead. Agent runs on the LangGraph runtime do not pass
  through this router; their spend is in ``agent_cost_ledger`` and is not
  part of this cap. A check without a tenant applies this cap to the
  platform-wide total, except the Telegram shopper, which with the flag on
  is held to ``AGENTICORG_GEMINI_PLATFORM_DAILY_USD_CAP`` only.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from core import spend
from core.config import external_keys, is_relaxed_env, settings
from core.governance.model_gateway import ModelGatewayRefused, RouteRequest
from core.governance.model_gateway import admit as gateway_admit
from core.governance.model_gateway import decide as gateway_decide
from core.governance.model_gateway import normalise_provider as gateway_provider
from core.governance.model_gateway import release as gateway_release
from core.governance.model_gateway_records import (
    content_digest,
    messages_digest,
    prompt_digest_of,
    record_model_call,
)
from core.governance.model_pricing import price_for
from core.governance.operator_override import OperatorOverrideBlocked
from core.governance.residency import ResidencyBlocked
from core.spend import context as spend_context

if TYPE_CHECKING:
    from core.pii.pseudonymiser import PseudonymSession

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# RouteLLM is optional. Do not import it at module import time: installed
# routellm imports OpenAI and can construct an OpenAI client during import.
# Production Gemini-only deployments must be able to start without OpenAI
# credentials.
# ---------------------------------------------------------------------------
_ROUTELLM_AVAILABLE: bool | None = None
RouteLLMController: type[Any] | None = None


class LLMProviderConfigurationError(RuntimeError):
    """Raised when an explicitly selected LLM provider is not configured."""


def _is_transient_llm_failure(exc: Exception) -> bool:
    """Retry only transport failures and rate-limit/server responses."""
    if isinstance(
        exc,
        (
            DailyBudgetExceeded,
            LLMProviderConfigurationError,
            ModelGatewayRefused,
            OperatorOverrideBlocked,
            ResidencyBlocked,
            ValueError,
            PermissionError,
        ),
    ):
        return False
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "code", None)
    if isinstance(status, int):
        return status == 429 or status >= 500
    try:
        import httpx

        if isinstance(exc, httpx.TransportError):
            return True
    except ImportError:
        pass
    # SDK connection errors do not all inherit from httpx.TransportError.
    for module_name, class_name in (
        ("openai", "APIConnectionError"),
        ("anthropic", "APIConnectionError"),
    ):
        try:
            module = __import__(module_name)
            if isinstance(exc, getattr(module, class_name)):
                return True
        except (ImportError, AttributeError):
            continue
    return False


def provider_of_model(model: str) -> str | None:
    """The provider family a model name dispatches to (``gemini``, ``claude`` or ``gpt``), or None."""
    return _model_provider(model)


def tier_model(tier: str) -> str:
    """The concrete model behind a cost tier in the deployment's current mode."""
    return smart_router._resolve_tier_model(tier)


def _model_provider(model: str) -> str | None:
    """Provider that serves *model*, matching ``LLMRouter._call_provider``."""
    for provider in ("gemini", "claude", "gpt"):
        if provider in model:
            return provider
    return None


def _count(obj: Any, name: str) -> int | None:
    """A token count from a provider usage object, or ``None`` when absent or malformed."""
    try:
        value = getattr(obj, name, None)
        return int(value) if value is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _gemini_raw(response: Any, usage: Any) -> dict[str, Any]:
    """The raw Gemini response kept on ``LLMResponse``; with spend intelligence on, its cache and thinking counts.

    Thoughts are billed as output and ``candidates_token_count`` excludes them;
    spend reads both counts from here. Off, the payload is unchanged.
    """
    raw: dict[str, Any] = {"candidates": str(response.candidates)}
    if spend.enabled():
        raw["usage"] = {
            "cached_content_token_count": _count(usage, "cached_content_token_count"),
            "thoughts_token_count": _count(usage, "thoughts_token_count"),
        }
    return raw


def _spend_usage(response: Any, exc: Exception | None, messages: Any, tenant_id: str | None) -> Any:
    """The call's usage for the spend meter (``None`` while spend intelligence is off); never raises."""
    try:
        return spend_context.call_usage("router", response=response, error=exc, messages=messages, tenant_id=tenant_id)
    # enterprise-gate: broad-except-ok reason=spend-usage-capture-failure-degrades-to-no-details-the-call-proceeds
    except Exception:
        return None


def _load_routellm_controller_cls() -> type[Any] | None:
    """Lazily import RouteLLM and return its controller when usable."""
    global RouteLLMController, _ROUTELLM_AVAILABLE

    if _ROUTELLM_AVAILABLE is not None:
        return RouteLLMController

    try:
        from openai import OpenAIError
    except ImportError:
        openai_error_types: tuple[type[BaseException], ...] = ()
    else:
        openai_error_types = (OpenAIError,)

    try:
        from routellm.controller import (  # type: ignore[import-not-found]
            Controller as RouteLLMControllerClass,
        )
    except ImportError as exc:
        logger.info("routellm_unavailable", error=str(exc))
        _ROUTELLM_AVAILABLE = False
        RouteLLMController = None
        return None
    except openai_error_types as exc:
        logger.warning(
            "routellm_unavailable_missing_optional_openai_config",
            error=str(exc),
        )
        _ROUTELLM_AVAILABLE = False
        RouteLLMController = None
        return None

    RouteLLMController = RouteLLMControllerClass
    _ROUTELLM_AVAILABLE = True
    return RouteLLMControllerClass


# ---------------------------------------------------------------------------
# Tier model definitions
# ---------------------------------------------------------------------------

# Cloud tiers remain configurable independently of the primary model.
# The default low/medium tiers use Flash-Lite. The high tier names the model
# Google now serves for gemini-2.5-pro requests (retired 2026-12-01).
CLOUD_TIERS: dict[str, str] = {
    "tier1": os.getenv("AGENTICORG_LLM_TIER1", "gemini-3.5-flash-lite"),
    "tier2": os.getenv("AGENTICORG_LLM_TIER2", "gemini-3.5-flash-lite"),
    "tier3": os.getenv("AGENTICORG_LLM_TIER3", "gemini-3.8-flash"),
}

# Air-gapped / local tier models (Ollama + vLLM)
LOCAL_TIERS: dict[str, str] = {
    "tier1": os.getenv("AGENTICORG_LOCAL_TIER1", "llama3.2:3b"),
    "tier2": os.getenv("AGENTICORG_LOCAL_TIER2", "llama3.1:8b"),
    "tier3": os.getenv("AGENTICORG_LOCAL_TIER3", "llama3.1:70b"),
}

# Display-only running estimates per 1K tokens (USD). Used by the
# ``llm_routing_decision`` log line so operators can sanity-check
# tier choices. Authoritative cost computation lives in
# ``GEMINI_PRICE_PER_1M`` below and is used by the per-call cost
# write to llm_daily_spend (recorded-spend controls).
TIER_COST_PER_1K: dict[str, float] = {
    "tier1": 0.002_50,  # gemini-3.5-flash-lite output
    "tier2": 0.002_50,  # gemini-3.5-flash-lite output
    "tier3": 0.007_50,  # gemini-3.8-flash output (2027 list price)
}

# Pricing matrix — per 1M tokens, USD. Keep this in sync with
# https://ai.google.dev/pricing as Google updates Gemini prices.
# When a new model is added, add an entry here AND update
# core/billing/spend.py if the model name introduces a new prefix.
GEMINI_PRICE_PER_1M: dict[str, dict[str, float]] = {
    # Standard text pricing, https://ai.google.dev/gemini-api/docs/pricing
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
    # 3.6 and 3.8 Flash list at $0.75 / $3.75 until 2026-12-31 and $1.50 / $7.50
    # from 2027-01-01. Budget caps must not under-count, so record the 2027 price.
    "gemini-3.8-flash": {"input": 1.50, "output": 7.50},
    "gemini-3.6-flash": {"input": 1.50, "output": 7.50},
    # Not deprecated; access limited to projects that already used 2.5 models.
    "gemini-2.5-flash-lite": {"input": 0.04, "output": 0.10},
    # Retired models are billed as the model Google routes them to
    # (https://ai.google.dev/gemini-api/docs/deprecations): since 2026-12-01
    # gemini-2.5-flash runs as gemini-3.5-flash-lite and gemini-2.5-pro as
    # gemini-3.8-flash. The 05-20 preview's named replacement is gemini-3.6-flash.
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
    "gemini-2.5-flash-preview-05-20": {"input": 1.50, "output": 7.50},
    "gemini-2.5-pro": {"input": 1.50, "output": 7.50},
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40},
}


def priced_cost_usd(
    provider: str, model: str, *, input_tokens: int | None, output_tokens: int | None, tokens: int, fallback: float
) -> float:
    """The call's cost at the model's price, behind ``model_pricing_for_router_costs``; else ``fallback``.

    Off (the default) the historical flat rate stands, so a deployment can
    validate the priced figures before its cost counters and budget controls
    change (FINDINGS A-116).
    """
    if not settings.model_pricing_for_router_costs:
        return fallback
    price = price_for(provider, model)
    if price is None:
        logger.warning("model_unknown_pricing", provider=provider, model=model)
        return fallback
    return price.cost_usd(input_tokens=input_tokens, output_tokens=output_tokens, tokens=tokens)


def gemini_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Return USD cost for a single Gemini call.

    Falls back to the Flash price when the model is unknown — the
    fallback is intentionally non-zero so an unknown model never
    silently writes ``cost_usd=0`` (which would make budget alerts
    blind to that traffic). The unknown-model log line lets ops
    catch the gap and add a row to ``GEMINI_PRICE_PER_1M``.
    """
    if model in GEMINI_PRICE_PER_1M:
        rates = GEMINI_PRICE_PER_1M[model]
    else:
        logger.warning("gemini_unknown_model_pricing", model=model)
        rates = GEMINI_PRICE_PER_1M["gemini-2.5-flash"]
    return (input_tokens * rates["input"] + output_tokens * rates["output"]) / 1_000_000


# ---------------------------------------------------------------------------
# Hard daily cap (env-tunable)
# ---------------------------------------------------------------------------


class DailyBudgetExceeded(RuntimeError):  # noqa: N818 — surface name; "Error" suffix would be redundant
    """Raised when today's Gemini spend has hit ``AGENTICORG_GEMINI_DAILY_USD_CAP``.

    Surfaced as HTTP 429 by the API layer. Protects against runaway
    workflows / shadow-batches that would otherwise keep spending
    past the daily budget alert.
    """


def _gemini_daily_cap_usd() -> float:
    """Return the configured daily cap. Default $10."""
    raw = (os.getenv("AGENTICORG_GEMINI_DAILY_USD_CAP") or "10.0").strip()
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "gemini_daily_cap_invalid",
            value=raw,
            using_default=10.0,
        )
        return 10.0


def _gemini_platform_daily_cap_usd() -> float:
    """Platform-wide daily cap across all tenants. Default $100; ``0`` disables."""
    raw = (os.getenv("AGENTICORG_GEMINI_PLATFORM_DAILY_USD_CAP") or "100.0").strip()
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "gemini_platform_daily_cap_invalid",
            value=raw,
            using_default=100.0,
        )
        return 100.0


async def _todays_gemini_spend_usd(tenant_id: str | None = None) -> float:
    """Sum today's (UTC) Gemini ``cost_usd``.

    With ``tenant_id`` the SUM is restricted to that tenant so one
    tenant's spend cannot exhaust the cap for everyone; without it the
    SUM is platform-wide. Read-only, single SELECT. Database lookup
    failure fails closed so the cap cannot be bypassed by treating
    unknown spend as zero.

    The source is ``agent_task_results``, or ``llm_daily_spend`` (written by
    :func:`_record_daily_spend` for every priced router call) with
    ``recorded_spend_controls_enabled``. Both are FORCE-RLS protected: a raw
    session with no tenant GUC sums zero rows and the cap silently never
    trips. The per-tenant SUM therefore runs inside ``get_tenant_session``
    (an unbindable tenant id is a lookup failure → refused), and the
    platform-wide SUM uses an aggregate-only function owned by a restricted
    NOLOGIN role. The application never disables RLS or receives tenant rows.
    """
    try:
        from datetime import UTC, datetime

        from sqlalchemy import text as _text
        from sqlalchemy.exc import SQLAlchemyError

        from core.database import async_session_factory, get_tenant_session

        params: dict[str, Any]
        if settings.recorded_spend_controls_enabled:
            sql = "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_daily_spend WHERE day = :day AND provider = 'gemini'"
            params = {"day": datetime.now(UTC).date()}
            platform_sql = "SELECT public.gemini_daily_ledger_spend()"
        else:
            utc_today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            sql = (
                "SELECT COALESCE(SUM(cost_usd), 0) FROM agent_task_results "
                "WHERE created_at >= :since AND llm_model LIKE 'gemini%'"
            )
            params = {"since": utc_today}
            platform_sql = "SELECT public.gemini_daily_platform_spend()"
        if tenant_id:
            sql += " AND tenant_id = CAST(:tenant_id AS uuid)"
            params["tenant_id"] = str(tenant_id)
            async with get_tenant_session(tenant_id) as session:  # type: ignore[arg-type]
                row: float | None = (await session.execute(_text(sql), params)).scalar_one()
        else:
            async with async_session_factory() as session:
                row = (await session.execute(_text(platform_sql))).scalar_one()
        from math import isfinite
        if row is None:
            raise ValueError("Missing spend total")
        spent = float(row)
        if not isfinite(spent) or spent < 0:
            raise ValueError("Invalid spend total")
        return spent
    except (SQLAlchemyError, ValueError) as exc:
        logger.warning(
            "gemini_daily_spend_lookup_failed",
            error_type=type(exc).__name__,
            scope="tenant" if tenant_id else "platform",
        )
        raise DailyBudgetExceeded(
            "Gemini daily spend lookup unavailable; refusing request to "
            "avoid bypassing AGENTICORG_GEMINI_DAILY_USD_CAP."
        ) from exc


async def _record_daily_spend(tenant_id: str, provider: str | None, model: str, cost_usd: float) -> None:
    """Add one finished router call's cost to the tenant's ``llm_daily_spend`` row for today (UTC).

    Calls that cost nothing write nothing. A cost that is not a finite,
    non-negative number is logged and not written, so one bad price cannot
    make every later cap lookup fail. Never raises: it runs inside the
    router's success path, where an exception would count the answered call
    as failed and could send a second, billed call to the fallback model. A
    write failure is logged and the answer kept; the money is already spent,
    and the next cap check still reads the table and refuses when it cannot.
    """
    import uuid
    from datetime import UTC, datetime
    from math import isfinite

    from sqlalchemy import func as _func
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from core.database import get_tenant_session
    from core.models.llm_daily_spend import LlmDailySpend

    try:
        cost = float(cost_usd or 0.0)
    except (TypeError, ValueError):
        cost = float("nan")
    if not isfinite(cost) or cost < 0:
        logger.warning("llm_daily_spend_invalid_cost", provider=provider, model=model)
        return
    if cost == 0:
        return
    try:
        statement = pg_insert(LlmDailySpend).values(
            id=uuid.uuid4(),
            tenant_id=uuid.UUID(str(tenant_id)),
            day=datetime.now(UTC).date(),
            provider=provider or "unknown",
            model=(model or "unknown")[:128],
            call_count=1,
            cost_usd=cost,
        )
        statement = statement.on_conflict_do_update(
            constraint="uq_llm_daily_spend_key",
            set_={
                "call_count": LlmDailySpend.call_count + 1,
                "cost_usd": LlmDailySpend.cost_usd + statement.excluded.cost_usd,
                "updated_at": _func.now(),
            },
        )
        async with get_tenant_session(tenant_id) as session:  # type: ignore[arg-type]
            await session.execute(statement)
    # enterprise-gate: broad-except-ok reason=daily-spend-write-failure-is-logged-the-answered-call-is-kept
    except Exception as exc:
        logger.error("llm_daily_spend_write_failed", error_type=type(exc).__name__, provider=provider)


async def assert_under_gemini_cap(estimated_cost_usd: float = 0.0, tenant_id: str | None = None) -> None:
    """Refuse the call when today's spend + estimate would exceed a cap.

    Two caps apply: ``AGENTICORG_GEMINI_DAILY_USD_CAP`` is per tenant
    (scoped by ``tenant_id``; without a tenant it is applied to the
    platform-wide SUM, fail closed) and
    ``AGENTICORG_GEMINI_PLATFORM_DAILY_USD_CAP`` is platform-wide.

    Call sites: :class:`LLMRouter._call_gemini` invokes this BEFORE
    making the upstream API call so we never mint a charge that
    pushes us past the cap. Set a cap to ``0`` to disable it.
    """
    cap = _gemini_daily_cap_usd()
    if cap > 0:
        spent = await _todays_gemini_spend_usd(tenant_id)
        if spent + estimated_cost_usd >= cap:
            raise DailyBudgetExceeded(
                f"Gemini daily spend cap reached: spent ${spent:.4f} of "
                f"${cap:.2f}/day. Set AGENTICORG_GEMINI_DAILY_USD_CAP higher "
                "or wait for the UTC day to roll over."
            )
    await assert_under_gemini_platform_cap(estimated_cost_usd)


async def assert_under_gemini_platform_cap(estimated_cost_usd: float = 0.0) -> None:
    """Refuse the call when today's platform-wide spend + estimate would exceed
    ``AGENTICORG_GEMINI_PLATFORM_DAILY_USD_CAP``.

    For a caller that belongs to no tenant and should not be held to the
    per-tenant cap: the Telegram shopper uses it while
    ``AGENTICORG_RECORDED_SPEND_CONTROLS_ENABLED`` is on. Fails closed like
    :func:`assert_under_gemini_cap`. Set the cap to ``0`` to disable it.
    """
    platform_cap = _gemini_platform_daily_cap_usd()
    if platform_cap > 0:
        platform_spent = await _todays_gemini_spend_usd()
        if platform_spent + estimated_cost_usd >= platform_cap:
            raise DailyBudgetExceeded(
                f"Gemini platform daily spend cap reached: spent ${platform_spent:.4f} of "
                f"${platform_cap:.2f}/day. Set AGENTICORG_GEMINI_PLATFORM_DAILY_USD_CAP "
                "higher or wait for the UTC day to roll over."
            )


# ---------------------------------------------------------------------------
# Smart routing logic
# ---------------------------------------------------------------------------


class SmartLLMRouter:
    """Route queries to the optimal LLM tier based on complexity.

    Usage::

        router = SmartLLMRouter()
        model_name = router.route(query="What is 2+2?", config={})
        # -> "gemini-2.5-flash"
    """

    def __init__(self) -> None:
        self._routing_mode: str = settings.llm_routing  # auto|tier1|tier2|tier3|disabled
        self._llm_mode: str = settings.llm_mode  # cloud|local|auto
        self._routellm_controller: Any | None = None
        self._routellm_init_attempted: bool = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def route(self, query: str, config: dict[str, Any] | None = None) -> str:
        """Select the best model for *query* given *config*.

        Args:
            query: The user/task query text.
            config: Optional dict; may contain ``routing`` key to override
                    the global routing mode (e.g. from agent's ``llm_config``).

        Returns:
            Model name string suitable for ``create_chat_model()``.
        """
        config = config or {}

        # Per-agent override takes precedence over global setting
        mode = config.get("routing", self._routing_mode).lower().strip()

        # "disabled" => bypass routing entirely; caller uses agent's own model
        if mode == "disabled":
            agent_model = config.get("llm_model", "")
            logger.info(
                "llm_routing_decision",
                tier="disabled",
                model=agent_model or "(agent default)",
                reason="routing disabled",
            )
            return agent_model

        # Forced tier
        if mode in ("tier1", "tier2", "tier3"):
            model = self._resolve_tier_model(mode)
            logger.info(
                "llm_routing_decision",
                tier=mode,
                model=model,
                reason=f"forced tier ({mode})",
            )
            return model

        # Auto mode — classify query complexity
        tier = self._classify_query(query)
        model = self._resolve_tier_model(tier)
        logger.info(
            "llm_routing_decision",
            tier=tier,
            model=model,
            reason="auto-classified",
            query_length=len(query),
        )
        return model

    # ------------------------------------------------------------------
    # Tier resolution
    # ------------------------------------------------------------------

    def _resolve_tier_model(self, tier: str) -> str:
        """Return the concrete model name for *tier*, respecting LLM mode."""
        is_local = self._is_local_mode()
        tiers = LOCAL_TIERS if is_local else CLOUD_TIERS
        return tiers.get(tier, tiers["tier1"])

    def _is_local_mode(self) -> bool:
        """Detect whether we should use local (air-gapped) models."""
        mode = self._llm_mode.lower().strip()
        if mode == "local":
            return True
        if mode == "cloud":
            return False
        # "auto" — detect from env
        if os.getenv("OLLAMA_HOST") or os.getenv("VLLM_API_BASE"):
            return True
        return False

    # ------------------------------------------------------------------
    # Query classification
    # ------------------------------------------------------------------

    def _classify_query(self, query: str) -> str:
        """Classify *query* complexity into tier1/tier2/tier3.

        Uses RouteLLM's similarity-weighted router when available,
        otherwise falls back to a simple length-based heuristic.
        """
        if _ROUTELLM_AVAILABLE is not False:
            try:
                return self._classify_with_routellm(query)
            # enterprise-gate: broad-except-ok reason=routellm-classification-failure-falls-back-to-heuristic
            except Exception as exc:  # noqa: BLE001
                logger.warning("routellm_classify_failed", error=str(exc))
                # Fall through to heuristic

        return self._classify_heuristic(query)

    def _classify_with_routellm(self, query: str) -> str:
        """Use RouteLLM's similarity-weighted (SW) router to score complexity."""
        controller_cls = _load_routellm_controller_cls()
        if controller_cls is None:
            return self._classify_heuristic(query)

        if not self._routellm_init_attempted:
            self._routellm_init_attempted = True
            try:
                self._routellm_controller = controller_cls(
                    routers=["sw_ranking"],
                    strong_model=CLOUD_TIERS["tier3"],
                    weak_model=CLOUD_TIERS["tier1"],
                )
            # enterprise-gate: broad-except-ok reason=routellm-init-failure-falls-back-to-heuristic
            except Exception as exc:  # noqa: BLE001
                logger.warning("routellm_init_failed", error=str(exc))
                self._routellm_controller = None

        if self._routellm_controller is None:
            return self._classify_heuristic(query)

        # RouteLLM returns the model name; map back to tier
        routed_model = self._routellm_controller.route(
            prompt=query,
            router="sw_ranking",
            threshold=0.5,
        )
        if routed_model == CLOUD_TIERS["tier3"]:
            return "tier3"
        if routed_model == CLOUD_TIERS["tier1"]:
            return "tier1"
        return "tier2"

    @staticmethod
    def _classify_heuristic(query: str) -> str:
        """Simple heuristic fallback when RouteLLM is not installed.

        Rules:
          - query < 100 chars  => tier1 (simple lookup / formatting)
          - query < 500 chars  => tier2 (moderate analysis)
          - query >= 500 chars => tier3 (complex reasoning)
        """
        length = len(query.strip())
        if length < 100:
            return "tier1"
        if length < 500:
            return "tier2"
        return "tier3"


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------
smart_router = SmartLLMRouter()


# ===================================================================
# Legacy LLMRouter (backward-compatible) — kept for core.agents.base
# ===================================================================


@dataclass
class LLMResponse:
    """Standardized LLM response."""

    content: str
    model: str
    tokens_used: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    raw: dict[str, Any] = field(default_factory=dict)
    # The provider's split, when it reports one; ``tokens_used`` is their sum.
    input_tokens: int | None = None
    output_tokens: int | None = None


class LLMRouter:
    """Route LLM calls to primary/fallback models.

    Default config uses Gemini Flash (free tier) as primary with
    Gemini Pro as fallback. Switch to Claude/GPT-4o when you have
    paying customers by changing AGENTICORG_LLM_PRIMARY.

    Supported model patterns:
      - "gemini-*"  -> Google Generative AI API (free tier available)
      - "claude-*"  -> Anthropic API
      - "gpt-*"     -> OpenAI API
    """

    def __init__(self) -> None:
        self.primary_model = settings.llm_primary
        self.fallback_model = settings.llm_fallback
        self.temperature = settings.llm_temperature

    async def _provider_secret(self, provider: str, tenant_id: str | None) -> str:
        """Resolve provider credentials with tenant context when available."""
        if tenant_id:
            from core.ai_providers.resolver import (
                ProviderNotConfigured,
                get_provider_credential,
            )

            try:
                resolved = await get_provider_credential(tenant_id, provider, "llm")
            except ProviderNotConfigured as exc:
                raise LLMProviderConfigurationError(str(exc)) from exc
            spend_context.note_credential(provider, resolved.source)
            return resolved.secret

        env_secret = {
            "gemini": external_keys.google_gemini_api_key,
            "anthropic": external_keys.anthropic_api_key,
            "openai": external_keys.openai_api_key,
        }.get(provider)
        if not env_secret:
            raise LLMProviderConfigurationError(f"{provider.title()} provider is not configured")
        # The platform's key paid: noted too, so an earlier tenant-key note in this task is not inherited.
        spend_context.note_credential(provider, "platform_env")
        return env_secret

    async def complete(
        self,
        messages: list[dict[str, str]],
        model_override: str | None = None,
        temperature: float | None = None,
        max_tokens: int = 4096,
        tenant_id: str | None = None,
        pseudonymiser: PseudonymSession | None = None,
        thinking_level: str | None = None,
    ) -> LLMResponse:
        """Send completion request with automatic failover.

        With ``pseudonymiser`` (flag ``pseudonymisation.pre_model``) every
        message, the system prompt included, is pseudonymised before the
        primary or fallback model sees it. The response keeps the tokens; the
        caller restores them at the tool boundary and in its final output. A
        pseudonymisation failure raises before any model is called.
        """
        async with asyncio.timeout(settings.llm_complete_timeout_seconds):
            if pseudonymiser is not None:
                messages = await pseudonymiser.pseudonymise_router_messages(messages)
            model = model_override or self.primary_model
            lease = None
            decision = None
            admission_wait_ms = None
            if tenant_id:
                # The model gateway may replace the model from the tenant's routing
                # policy; its choice is an explicit selection, so failover below
                # stays within that provider. A refusal is not retried.
                decision = await gateway_decide(
                    RouteRequest(
                        tenant_id=tenant_id,
                        use_case="completion",
                        requested_provider=_model_provider(model),
                        requested_model=model,
                    )
                )
                if decision.applied:
                    # This router dispatches by model family (gemini, claude, gpt)
                    # and has no endpoint for the other catalogue providers; a
                    # policy that names one is refused here rather than being
                    # sent to the family's public API.
                    family = gateway_provider(_model_provider(decision.model))
                    if decision.provider and decision.provider != family:
                        raise ModelGatewayRefused(
                            f"Model gateway: the direct router cannot reach provider {decision.provider} "
                            f"for model {decision.model}; route this use case through an agent run.",
                            correlation_id=decision.correlation_id,
                            policy_id=decision.policy_id,
                            policy_name=decision.policy_name,
                        )
                    model = decision.model
                    model_override = model
                # Per-model limits apply just before the call; the concurrency
                # slot is released when the call (or its fallback) ends.
                admitted_at = time.monotonic()
                lease = await gateway_admit(decision)
                admission_wait_ms = int((time.monotonic() - admitted_at) * 1000)
            temp = temperature if temperature is not None else self.temperature
            # Only forward tenant_id when set so existing _call_model call shapes stay stable.
            scope = {"tenant_id": tenant_id} if tenant_id else {}
            if thinking_level is not None:
                scope["thinking_level"] = thinking_level
            # Tamper-evident records: digests of the prompt and of what the
            # model is sent (after pseudonymisation), never the content.
            prompt_digest = prompt_digest_of(messages)
            request_digest = messages_digest(messages)

            # Whether the call in flight was recorded, and which model it is: a call the
            # outer timeout cancels skips _record, and spend counts it as cancelled.
            recorded = False
            in_flight = model

            async def _record(
                called: str,
                outcome: str,
                started: float,
                response: LLMResponse | None,
                exc: Exception | None,
                fallback_from: str | None,
            ) -> None:
                nonlocal recorded
                recorded = True
                await record_model_call(
                    decision,
                    provider=_model_provider(called),
                    model=called,
                    outcome=outcome,
                    latency_ms=response.latency_ms
                    if response is not None
                    else int((time.monotonic() - started) * 1000),
                    tokens=response.tokens_used if response is not None else 0,
                    input_tokens=response.input_tokens if response is not None else None,
                    output_tokens=response.output_tokens if response is not None else None,
                    cost_usd=response.cost_usd if response is not None else 0.0,
                    error_type=type(exc).__name__ if exc is not None else None,
                    fallback_from=fallback_from,
                    admission_wait_ms=admission_wait_ms if fallback_from is None else None,
                    use_case="completion",
                    prompt_digest=prompt_digest,
                    request_digest=request_digest,
                    response_digest=content_digest(response.content) if response is not None else None,
                    spend_usage=_spend_usage(response, exc, messages, tenant_id),
                )
                # The daily caps read this ledger once recorded-spend controls are on.
                if tenant_id and response is not None and settings.recorded_spend_controls_enabled:
                    await _record_daily_spend(tenant_id, _model_provider(called), called, response.cost_usd)

            started = time.monotonic()
            try:
                async with asyncio.timeout(
                    settings.llm_complete_timeout_seconds * settings.llm_primary_timeout_fraction
                ):
                    response = await self._call_model(model, messages, temp, max_tokens, **scope)
                await _record(model, "completed", started, response, None, None)
                return response
            # enterprise-gate: broad-except-ok reason=llm-transient-primary-failure-only-may-fall-back
            except Exception as exc:
                await _record(model, "failed", started, None, exc, None)
                logger.warning(
                    "llm_primary_failed",
                    model=model,
                    error_type=type(exc).__name__,
                    status_code=getattr(exc, "status_code", None),
                )
                if (
                    model == self.fallback_model
                    or not _is_transient_llm_failure(exc)
                    or (
                        model_override is not None
                        and _model_provider(model_override) != _model_provider(self.fallback_model)
                    )
                ):
                    # An explicitly selected model may fall back only within its
                    # own provider, so a transient outage never silently moves an
                    # agent's data to a different provider.
                    raise
                logger.info("llm_falling_back", fallback=self.fallback_model)
                started = time.monotonic()
                recorded = False
                in_flight = self.fallback_model
                try:
                    response = await self._call_model(self.fallback_model, messages, temp, max_tokens, **scope)
                # enterprise-gate: broad-except-ok reason=a-failed-fallback-is-recorded-then-raised-unchanged
                except Exception as fallback_exc:
                    await _record(self.fallback_model, "failed", started, None, fallback_exc, model)
                    raise
                await _record(self.fallback_model, "completed", started, response, None, model)
                return response
            finally:
                if not recorded and tenant_id:
                    spend.note("cancelled", tenant_id, provider=_model_provider(in_flight))
                await gateway_release(lease)

    async def _call_model(
        self,
        model: str,
        messages: list[dict],
        temperature: float,
        max_tokens: int,
        tenant_id: str | None = None,
        thinking_level: str | None = None,
    ) -> LLMResponse:
        start = time.monotonic()
        from core.llm.gemini_config import validate_thinking_level

        validate_thinking_level(model, thinking_level)
        profile = {"thinking_level": thinking_level} if thinking_level is not None else {}

        # Validate the model name FIRST so the fake LLM preserves
        # the same contract as the real providers. Without this,
        # a test asserting "unsupported model raises ValueError"
        # would silently pass under the fake — exactly the false-
        # green pattern Foundation #8 forbids.
        if not any(prefix in model for prefix in ("gemini", "claude", "gpt")):
            raise ValueError(f"Unsupported model: {model}")

        # Operator override: a halted or throttled provider or model is refused
        # before any provider call, and never falls back to another model.
        from core.governance.operator_override import check as check_operator_override

        override = await check_operator_override(
            tenant_id, provider=_model_provider(model), model=model, throttle_unit="model"
        )
        if override.blocked:
            logger.warning("llm_call_refused_operator_override", model=model, reason=override.reason)
            raise OperatorOverrideBlocked(override)

        # Foundation #7 PR-A: hermetic-CI seam. When the env flag is
        # set, short-circuit ALL providers to the deterministic fake
        # so PR CI never makes a real LLM call. The fake is keyed by
        # prompt fingerprint so cost-cap and routing tests stay
        # reproducible. See docs/hermetic_test_doubles.md.
        from core import model_replay  # noqa: PLC0415 — local import keeps prod cold-path lean
        from core.test_doubles import fake_llm  # noqa: PLC0415 — local import keeps prod cold-path lean

        fake_active = fake_llm.is_active() and is_relaxed_env(settings.env)

        # Record/replay (docs/testing/record-replay.md). An explicit
        # AGENTICORG_MODEL_MODE always applies; the CI replay default yields
        # to the fake LLM when that hermetic seam is already on.
        mode = model_replay.current_mode(hermetic_fallback=fake_active)
        if mode is not model_replay.ModelMode.LIVE:

            async def _live_call() -> dict[str, Any]:
                response = await self._call_provider(
                    model, messages, temperature, max_tokens, start, tenant_id, **profile
                )
                return asdict(response)

            payload = await model_replay.replay_router_call(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                live_call=_live_call,
                mode=mode,
                **profile,
            )
            return LLMResponse(**payload)

        # Relaxed-runtime gate: a leaked AGENTICORG_TEST_FAKE_LLM flag must
        # never route production traffic to the deterministic fake.
        if fake_active:
            payload = fake_llm.fake_complete(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return LLMResponse(**payload)

        return await self._call_provider(model, messages, temperature, max_tokens, start, tenant_id, **profile)

    async def _call_provider(
        self,
        model: str,
        messages: list[dict],
        temperature: float,
        max_tokens: int,
        start: float,
        tenant_id: str | None,
        thinking_level: str | None = None,
    ) -> LLMResponse:
        if "gemini" in model:
            profile = {"thinking_level": thinking_level} if thinking_level is not None else {}
            return await self._call_gemini(
                model, messages, temperature, max_tokens, start, tenant_id=tenant_id, **profile
            )
        elif "claude" in model:
            return await self._call_claude(model, messages, temperature, max_tokens, start, tenant_id=tenant_id)
        else:  # gpt
            return await self._call_openai(model, messages, temperature, max_tokens, start, tenant_id=tenant_id)

    async def _call_gemini(
        self,
        model,
        messages,
        temperature,
        max_tokens,
        start,
        tenant_id: str | None = None,
        thinking_level: str | None = None,
    ) -> LLMResponse:
        """Call Google Gemini via the google.genai SDK.

        Free tier: 15 RPM, 1M tokens/day for Flash and Flash-Lite.
        Cost beyond free tier: see ``GEMINI_PRICE_PER_1M``.

        Refuses the call when today's spend has already hit
        ``AGENTICORG_GEMINI_DAILY_USD_CAP`` (default $10/day) so a
        runaway workflow can't keep charging past the budget.
        """
        from google import genai

        # Hard daily cap — fail-closed BEFORE we mint a new charge.
        await assert_under_gemini_cap(tenant_id=tenant_id)

        api_key = await self._provider_secret("gemini", tenant_id)
        # SDK 3 defaults to v1, which does not serve the existing preview models.
        # Preserve the previous default without overriding explicit SDK settings.
        http_options = {}
        vertex = os.getenv("GOOGLE_GENAI_USE_ENTERPRISE", os.getenv("GOOGLE_GENAI_USE_VERTEXAI", ""))
        if not os.getenv("GOOGLE_GENAI_API_VERSION") and vertex.lower() not in (
            "true",
            "1",
        ):
            http_options["api_version"] = "v1beta"
        client = genai.Client(api_key=api_key, http_options=http_options)

        # Separate system instruction from conversation
        system_instruction = None
        contents = []
        for m in messages:
            if m["role"] == "system":
                system_instruction = m["content"]
            elif m["role"] == "user":
                contents.append({"role": "user", "parts": [{"text": m["content"]}]})
            elif m["role"] == "assistant":
                contents.append({"role": "model", "parts": [{"text": m["content"]}]})

        from core.llm.gemini_config import generation_config

        config = generation_config(model, temperature, max_tokens, thinking_level)
        if system_instruction:
            config["system_instruction"] = system_instruction

        response = await client.aio.models.generate_content(
            model=model,
            contents=contents,
            config=config,
        )

        latency = int((time.monotonic() - start) * 1000)

        # Extract token counts
        usage = getattr(response, "usage_metadata", None)
        input_tokens = getattr(usage, "prompt_token_count", 0) or 0
        output_tokens = getattr(usage, "candidates_token_count", 0) or 0
        thoughts_tokens = max(0, _count(usage, "thoughts_token_count") or 0)
        total_tokens = input_tokens + output_tokens + thoughts_tokens

        # Cost — looked up from GEMINI_PRICE_PER_1M so flash-lite,
        # flash, and pro each get their actual price (the previous
        # branch counted flash-lite at flash prices, ~2x reality).
        # Keep candidate output separate: the optional detailed spend meter adds
        # thoughts from raw usage, while this legacy cost must include them too.
        cost = gemini_cost_usd(model, input_tokens, output_tokens + thoughts_tokens)

        return LLMResponse(
            content=response.text,
            model=model,
            tokens_used=total_tokens,
            cost_usd=cost,
            latency_ms=latency,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            raw=_gemini_raw(response, usage),
        )

    async def _call_claude(
        self, model, messages, temperature, max_tokens, start, tenant_id: str | None = None
    ) -> LLMResponse:
        """Call Anthropic Claude API using the current Messages contract."""
        import anthropic

        api_key = await self._provider_secret("anthropic", tenant_id)
        client = anthropic.AsyncAnthropic(api_key=api_key)

        system_msg = ""
        user_msgs = []
        for m in messages:
            if m["role"] == "system":
                system_msg = m["content"]
            else:
                user_msgs.append(m)

        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system_msg,
            "messages": user_msgs,
        }
        # Anthropic 0.x accepts temperature directly; 1.x removed that keyword.
        # Preserve caller control when the installed SDK advertises support.
        try:
            supports_temperature = "temperature" in inspect.signature(client.messages.create).parameters
        except (TypeError, ValueError):
            supports_temperature = False
        if supports_temperature:
            request["temperature"] = temperature

        response = await client.messages.create(**request)
        latency = int((time.monotonic() - start) * 1000)
        tokens = response.usage.input_tokens + response.usage.output_tokens
        cost = priced_cost_usd(
            "anthropic",
            model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            tokens=tokens,
            fallback=(response.usage.input_tokens * 3 + response.usage.output_tokens * 15) / 1_000_000,
        )
        return LLMResponse(
            content=response.content[0].text,
            model=model,
            tokens_used=tokens,
            cost_usd=cost,
            latency_ms=latency,
            raw=response.model_dump(),
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )

    async def _call_openai(
        self, model, messages, temperature, max_tokens, start, tenant_id: str | None = None
    ) -> LLMResponse:
        """Call OpenAI API."""
        import openai

        api_key = await self._provider_secret("openai", tenant_id)
        client = openai.AsyncOpenAI(api_key=api_key)
        response = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        latency = int((time.monotonic() - start) * 1000)
        usage = response.usage
        tokens = usage.total_tokens if usage else 0
        cost = priced_cost_usd(
            "openai",
            model,
            input_tokens=getattr(usage, "prompt_tokens", None) if usage else None,
            output_tokens=getattr(usage, "completion_tokens", None) if usage else None,
            tokens=tokens,
            fallback=tokens * 10 / 1_000_000,
        )
        return LLMResponse(
            content=response.choices[0].message.content or "",
            model=model,
            tokens_used=tokens,
            cost_usd=cost,
            latency_ms=latency,
            raw=response.model_dump(),
            input_tokens=getattr(usage, "prompt_tokens", None) if usage else None,
            output_tokens=getattr(usage, "completion_tokens", None) if usage else None,
        )


llm_router = LLMRouter()
