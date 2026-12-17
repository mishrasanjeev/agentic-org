"""Provider health probes for BYO AI credentials.

Each provider exposes a cheap identity endpoint that proves a token
works without running a real completion. ``probe_provider`` routes a
credential to the matching probe and returns ``{ok, error, latency_ms,
raw_status}`` — never the token body or any response data past status.

Called from ``api/v1/tenant_ai_credentials.py::test_credential``.
"""

from __future__ import annotations

import re
import time
import uuid as _uuid
from typing import Any

import httpx
import structlog

from core.ai_providers.resolver import ProviderNotConfigured, get_provider_credential
from core.security.egress import (
    EgressValidationError,
    build_pinned_async_transport,
    validate_public_url_async,
)

logger = structlog.get_logger(__name__)

_PROBE_TIMEOUT_S = 10.0

# Azure OpenAI data-plane API version used when provider_config carries none.
_AZURE_OPENAI_DEFAULT_API_VERSION = "2024-10-21"
_AZURE_API_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(-preview)?$")


async def _probe_openai(credential: str, base_url: str | None = None) -> dict[str, Any]:
    """OpenAI + OpenAI-compatible: GET /v1/models (lists available models)."""
    url = await _openai_models_url(base_url)
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.get(url, headers={"Authorization": f"Bearer {credential}"})
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_azure_openai(
    credential: str,
    base_url: str,
    api_version: str | None = None,
) -> dict[str, Any]:
    """Azure OpenAI: GET {endpoint}/openai/models?api-version=... with ``api-key``.

    Bug sheet #40 (2026-09-14): Azure ignores ``Authorization: Bearer`` and
    does not serve ``/v1/models``, so routing Azure through the OpenAI
    probe returned 401/404 for perfectly valid keys.
    """
    url = await _azure_openai_models_url(base_url, api_version)
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.get(url, headers={"api-key": credential})
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_anthropic(credential: str) -> dict[str, Any]:
    """Anthropic: HEAD /v1/messages fails cheap on bad key (401)."""
    url = "https://api.anthropic.com/v1/messages"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        # POST with an empty body — Anthropic returns 400 for missing
        # required fields when auth is valid, 401 when auth is bad.
        resp = await client.post(
            url,
            headers={
                "x-api-key": credential,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={},
        )
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code in (400, 422):
        # Auth accepted; body validation fired — key is good.
        return {"ok": True, "latency_ms": latency_ms, "raw_status": resp.status_code}
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_gemini(credential: str) -> dict[str, Any]:
    """Gemini: list models with header authentication, never a token-bearing URL."""
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.get(url, headers={"x-goog-api-key": credential})
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_voyage(credential: str) -> dict[str, Any]:
    """Voyage embedding: a minimal embed call against the cheapest model."""
    url = "https://api.voyageai.com/v1/embeddings"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {credential}"},
            json={"input": ["ping"], "model": "voyage-3-lite"},
        )
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_cohere(credential: str) -> dict[str, Any]:
    """Cohere: GET /v1/models."""
    url = "https://api.cohere.ai/v1/models"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.get(url, headers={"Authorization": f"Bearer {credential}"})
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_deepgram(credential: str) -> dict[str, Any]:
    """Deepgram STT: GET /v1/projects verifies Token authentication without billing audio minutes."""
    url = "https://api.deepgram.com/v1/projects"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.get(url, headers={"Authorization": f"Token {credential}"})
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_sarvam(credential: str) -> dict[str, Any]:
    """Sarvam STT/TTS: POST /text-to-speech with empty body returns 400/422 on valid key, 401/403 on bad key."""
    url = "https://api.sarvam.ai/text-to-speech"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.post(
            url,
            headers={
                "api-subscription-key": credential,
                "Content-Type": "application/json",
            },
            json={},
        )
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code in (200, 400, 422):
        return {"ok": True, "latency_ms": latency_ms, "raw_status": resp.status_code}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


_AZURE_REGION_RE = re.compile(r"^[a-z0-9-]{2,32}$")


async def _probe_azure_speech(credential: str, region: str | None = None) -> dict[str, Any]:
    """Azure Speech STT/TTS: exchange subscription key against the regional STS issueToken endpoint."""
    clean_region = str(region or "centralindia").strip().lower()
    if not _AZURE_REGION_RE.match(clean_region):
        raise ValueError("Azure Speech provider_config.region is malformed")
    validated = await validate_public_url_async(
        f"https://{clean_region}.api.cognitive.microsoft.com/sts/v1.0/issueToken",
        allowed_schemes=("https",),
        require_dns=True,
    )
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.post(
            validated.url,
            headers={"Ocp-Apim-Subscription-Key": credential, "Content-Length": "0"},
        )
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_google_speech(credential: str) -> dict[str, Any]:
    """Google Cloud Speech-to-Text: POST /v1/speech:recognize with empty body checks API key auth."""
    url = "https://speech.googleapis.com/v1/speech:recognize"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.post(
            url,
            headers={"X-Goog-Api-Key": credential, "Content-Type": "application/json"},
            json={},
        )
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code in (200, 400):
        return {"ok": True, "latency_ms": latency_ms, "raw_status": resp.status_code}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_elevenlabs(credential: str) -> dict[str, Any]:
    """ElevenLabs TTS: GET /v1/user verifies xi-api-key."""
    url = "https://api.elevenlabs.io/v1/user"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.get(url, headers={"xi-api-key": credential})
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


async def _probe_cartesia(credential: str) -> dict[str, Any]:
    """Cartesia Sonic TTS: GET /voices verifies X-API-Key."""
    url = "https://api.cartesia.ai/voices"
    async with httpx.AsyncClient(
        timeout=_PROBE_TIMEOUT_S,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        start = time.time()
        resp = await client.get(
            url,
            headers={
                "X-API-Key": credential,
                "Cartesia-Version": "2024-11-13",
            },
        )
        latency_ms = int((time.time() - start) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency_ms, "raw_status": 200}
    return {
        "ok": False,
        "latency_ms": latency_ms,
        "raw_status": resp.status_code,
        "error": _classify_http_error(resp.status_code),
    }


def _classify_http_error(status_code: int) -> str:
    """Map HTTP status to a specific, actionable operator message."""
    if status_code == 401 or status_code == 403:
        return (
            f"Provider returned {status_code}: key is invalid, expired, or "
            "lacks required scopes."
        )
    if status_code == 429:
        return "Provider returned 429: rate-limited or quota exhausted."
    if 500 <= status_code < 600:
        return f"Provider returned {status_code}: upstream is unhealthy."
    return f"Provider returned unexpected status {status_code}."


async def _openai_models_url(base_url: str | None) -> str:
    endpoint = (base_url or "https://api.openai.com").rstrip("/")
    validated = await validate_public_url_async(
        f"{endpoint}/v1/models", allowed_schemes=("https",), require_dns=True
    )
    return validated.url


async def _azure_openai_models_url(base_url: str, api_version: str | None) -> str:
    version = str(api_version or "").strip() or _AZURE_OPENAI_DEFAULT_API_VERSION
    if not _AZURE_API_VERSION_RE.match(version):
        # Fail closed: a malformed version is an operator config error, not
        # something to paper over with the default.
        raise ValueError("Azure OpenAI provider_config.api_version is malformed")
    endpoint = base_url.rstrip("/")
    validated = await validate_public_url_async(
        f"{endpoint}/openai/models?api-version={version}",
        allowed_schemes=("https",),
        require_dns=True,
    )
    return validated.url


async def _validate_openai_probe_base(provider: str, base_url: str | None) -> str | None:
    clean = str(base_url or "").strip().rstrip("/")
    if provider in {"openai", "tts_openai", "realtime_openai"}:
        if clean and clean != "https://api.openai.com":
            raise ValueError("OpenAI provider probes may only target api.openai.com")
        return "https://api.openai.com"
    if provider in {"openai_compatible", "azure_openai"}:
        if not clean:
            raise ValueError(f"{provider} requires provider_config.base_url")
        await validate_public_url_async(clean, allowed_schemes=("https",), require_dns=True)
        return clean
    return clean or None


async def probe_provider(
    tenant_id: _uuid.UUID, provider: str, kind: str
) -> dict[str, Any]:
    """Resolve the tenant credential and run the provider's probe.

    Returns ``{ok, error?, latency_ms?, raw_status?}`` regardless of
    success. Never raises — callers expect a dict.
    """
    try:
        resolved = await get_provider_credential(tenant_id, provider, kind)
    except ProviderNotConfigured as exc:
        logger.warning(
            "provider_probe_resolver_refused",
            provider=provider,
            kind=kind,
            error_type=type(exc).__name__,
        )
        return {"ok": False, "error": type(exc).__name__}

    secret = resolved.secret
    provider_config = resolved.provider_config if isinstance(resolved.provider_config, dict) else {}
    base_url = provider_config.get("base_url")

    try:
        if provider in {"openai", "tts_openai", "realtime_openai"}:
            return await _probe_openai(secret, await _validate_openai_probe_base(provider, base_url))
        if provider == "openai_compatible":
            return await _probe_openai(secret, await _validate_openai_probe_base(provider, base_url))
        if provider == "azure_openai":
            # Azure shape needs endpoint + deployment; require base_url
            if not base_url:
                return {
                    "ok": False,
                    "error": (
                        "Azure OpenAI requires provider_config.base_url "
                        "(your Azure resource endpoint)."
                    ),
                }
            validated_base = await _validate_openai_probe_base(provider, base_url)
            return await _probe_azure_openai(
                secret,
                str(validated_base),
                provider_config.get("api_version"),
            )
        if provider == "anthropic":
            return await _probe_anthropic(secret)
        if provider in {"gemini", "realtime_gemini"}:
            return await _probe_gemini(secret)
        if provider == "voyage":
            return await _probe_voyage(secret)
        if provider == "cohere":
            return await _probe_cohere(secret)
        if provider == "stt_deepgram":
            return await _probe_deepgram(secret)
        if provider in {"stt_sarvam", "tts_sarvam"}:
            return await _probe_sarvam(secret)
        if provider in {"stt_azure", "tts_azure"}:
            return await _probe_azure_speech(secret, provider_config.get("region"))
        if provider == "stt_google":
            return await _probe_google_speech(secret)
        if provider == "tts_elevenlabs":
            return await _probe_elevenlabs(secret)
        if provider == "tts_cartesia":
            return await _probe_cartesia(secret)
        return {
            "ok": False,
            "error": (
                f"No probe implemented for provider={provider!r}. The "
                "credential is stored but cannot be health-tested."
            ),
        }
    except TimeoutError:
        return {"ok": False, "error": f"Probe timed out after {_PROBE_TIMEOUT_S}s."}
    except EgressValidationError:
        return {"ok": False, "error": "EgressValidationError"}
    except ValueError:
        return {"ok": False, "error": "ValueError"}
    # enterprise-gate: broad-except-ok reason=provider-health-probe-failure-returns-unhealthy-error
    except Exception as exc:
        logger.warning(
            "provider_probe_failed",
            provider=provider,
            kind=kind,
            error_type=type(exc).__name__,
        )
        return {"ok": False, "error": type(exc).__name__}
