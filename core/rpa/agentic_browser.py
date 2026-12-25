# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Agentic Browser Runtime with SSRF Route Guard, Session Vault & Human Co-Browse (``core/rpa/agentic_browser.py``).

Provides dynamic LLM-driven browser tools behind ``AGENTICORG_AGENTIC_BROWSER_ENABLED``:
- ``browser_navigate`` — pre-validates URL via ``validate_egress_url`` and installs
  ``apply_playwright_route_guard`` on live Playwright pages against DNS rebinding.
- ``browser_snapshot_dom`` — extracts compact accessibility / interactive DOM elements
  plus optional PNG vision screenshot stored in ``MediaVault``.
- ``browser_act`` — performs ``click``, ``fill``, ``select``, ``press``, or ``scroll``
  while detecting MFA / OTP / login / portal verification challenges and halting cleanly
  with ``status="human_cobrowse_required"`` (never attempting to solve or bypass
  anti-bot challenges or verification gates).
- ``browser_extract`` — extracts text / structured data screened through
  ``guard_retrieval_texts`` untrusted-content guardrails.
- ``browser_download`` — captures downloaded files into tenant-isolated ``MediaVault``
  and returns an ``ArtifactBlock``.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Literal

import httpx
import structlog

from core.config import settings
from core.crypto.tenant_secrets import decrypt_for_tenant, encrypt_for_tenant
from core.governance.guardrails.hooks import guard_retrieval_texts
from core.llm.blocks import ArtifactBlock
from core.media.vault import MediaVault
from core.security.egress import build_pinned_async_transport
from rpa.egress_guard import EgressBlocked, apply_playwright_route_guard, validate_egress_url

logger = structlog.get_logger()

try:
    from playwright.async_api import async_playwright  # type: ignore[import-not-found]

    _PLAYWRIGHT_AVAILABLE = True
except ImportError:
    _PLAYWRIGHT_AVAILABLE = False
    async_playwright = None  # type: ignore[assignment]

BrowserActionKind = Literal["click", "fill", "select", "press", "scroll"]

_CHALLENGE_PATTERNS = re.compile(
    r"\b(?:"
    r"verify\s+you\s+are\s+human|g-recaptcha|h-captcha|cf-turnstile|turnstile-wrapper|"
    r"two-factor\s+authentication|enter\s+verification\s+code|multi-factor\s+authentication|"
    r"enter\s+the\s+otp\s+sent"
    r")\b",
    re.IGNORECASE,
)


class AgenticBrowserDisabledError(RuntimeError):
    """Raised when ``AGENTICORG_AGENTIC_BROWSER_ENABLED`` is false."""


@dataclass
class DOMElementRef:
    ref: str
    tag: str
    role: str
    label: str
    href: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ref": self.ref,
            "tag": self.tag,
            "role": self.role,
            "label": self.label,
        }
        if self.href:
            out["href"] = self.href
        return out


class _CompactDOMParser(HTMLParser):
    """Lightweight HTML interactive-element & text extractor when running without Chromium or on fetched HTML."""

    _INTERACTIVE_TAGS = frozenset({"a", "button", "input", "select", "textarea", "h1", "h2", "h3", "th", "td"})

    def __init__(self, max_elements: int = 60) -> None:
        super().__init__()
        self.max_elements = max_elements
        self.title: str = ""
        self.elements: list[DOMElementRef] = []
        self.text_chunks: list[str] = []
        self._in_title = False
        self._in_ignored = 0
        self._active_tag: str | None = None
        self._active_attrs: dict[str, str] = {}
        self._active_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in {"script", "style", "noscript", "svg"}:
            self._in_ignored += 1
            return
        if self._in_ignored > 0:
            return
        if lower == "title":
            self._in_title = True
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if lower in {"input", "select", "textarea"} and len(self.elements) < self.max_elements:
            label = (
                attr_map.get("aria-label")
                or attr_map.get("placeholder")
                or attr_map.get("name")
                or attr_map.get("id")
                or lower
            ).strip()[:120]
            role = attr_map.get("type") or lower
            self.elements.append(
                DOMElementRef(
                    ref=f"e{len(self.elements) + 1}",
                    tag=lower,
                    role=role,
                    label=label,
                )
            )
        elif lower in self._INTERACTIVE_TAGS and len(self.elements) < self.max_elements:
            self._active_tag = lower
            self._active_attrs = attr_map
            self._active_text = []

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style", "noscript", "svg"} and self._in_ignored > 0:
            self._in_ignored -= 1
            return
        if lower == "title":
            self._in_title = False
            return
        if self._active_tag == lower:
            label = (
                " ".join("".join(self._active_text).split())
                or self._active_attrs.get("aria-label", "")
                or self._active_attrs.get("title", "")
            ).strip()[:140]
            if label and len(self.elements) < self.max_elements:
                role = "link" if lower == "a" else ("heading" if lower.startswith("h") else lower)
                href = self._active_attrs.get("href", "").strip()[:240] or None
                self.elements.append(
                    DOMElementRef(
                        ref=f"e{len(self.elements) + 1}",
                        tag=lower,
                        role=role,
                        label=label,
                        href=href,
                    )
                )
            self._active_tag = None
            self._active_attrs = {}
            self._active_text = []

    def handle_data(self, data: str) -> None:
        if self._in_ignored > 0:
            return
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self._in_title:
            self.title = f"{self.title} {cleaned}".strip()[:200]
            return
        self.text_chunks.append(cleaned)
        if self._active_tag is not None:
            self._active_text.append(cleaned)


def parse_compact_dom(html: str, *, max_elements: int = 60) -> tuple[str, list[dict[str, Any]], str]:
    """Parse HTML into ``(page_title, interactive_elements, readable_text)``."""
    parser = _CompactDOMParser(max_elements=max(1, min(200, max_elements)))
    parser.feed(html or "")
    readable_text = " ".join(parser.text_chunks)[:16_000]
    return parser.title, [e.to_dict() for e in parser.elements], readable_text


def detect_cobrowse_challenge(html_or_text: str) -> str | None:
    """Detect MFA, OTP, or portal verification walls requiring human co-browse takeover."""
    match = _CHALLENGE_PATTERNS.search(html_or_text or "")
    if not match:
        return None
    return f"Portal presented an interactive verification challenge ({match.group(0)})"


async def seal_browser_storage_state(tenant_id: uuid.UUID, storage_state: dict[str, Any]) -> str:
    """Encrypt Playwright browser cookies/localStorage under the tenant's KEK."""
    payload = json.dumps({"tenant_id": str(tenant_id), "state": storage_state}, separators=(",", ":"))
    return await encrypt_for_tenant(payload, tenant_id)


def unseal_browser_storage_state(tenant_id: uuid.UUID, ciphertext: str) -> dict[str, Any]:
    """Decrypt and tenant-verify a sealed Playwright browser storage state."""
    raw = json.loads(decrypt_for_tenant(ciphertext))
    if not isinstance(raw, dict) or raw.get("tenant_id") != str(tenant_id):
        raise PermissionError("Browser session state tenant mismatch")
    state = raw.get("state")
    return state if isinstance(state, dict) else {}


@dataclass
class EphemeralPageSnapshot:
    url: str
    title: str
    html: str
    elements: list[dict[str, Any]] = field(default_factory=list)
    readable_text: str = ""
    screenshot_asset_id: str | None = None


async def _fetch_validated_html(url: str) -> tuple[str, str]:
    await validate_egress_url(url)
    async with httpx.AsyncClient(
        timeout=20.0,
        follow_redirects=False,
        transport=build_pinned_async_transport(require_dns=True),
        headers={"User-Agent": "AgenticOrgBrowserRuntime/1.0"},
    ) as client:
        resp = await client.get(url)
    if 300 <= resp.status_code < 400 and resp.headers.get("location"):
        next_url = str(httpx.URL(url).join(resp.headers["location"]))
        await validate_egress_url(next_url)
        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=False,
            transport=build_pinned_async_transport(require_dns=True),
            headers={"User-Agent": "AgenticOrgBrowserRuntime/1.0"},
        ) as client:
            resp = await client.get(next_url)
            url = next_url
    return url, resp.text[:500_000]


async def browser_navigate(
    url: str,
    *,
    tenant_id: str | None = None,
    max_elements: int = 50,
    capture_screenshot: bool = False,
) -> dict[str, Any]:
    """Navigate to a validated public URL under SSRF & DNS-rebinding guards and return compact DOM state."""
    if not getattr(settings, "agentic_browser_enabled", False):
        raise AgenticBrowserDisabledError(
            "Agentic browser runtime is disabled (AGENTICORG_AGENTIC_BROWSER_ENABLED=false)"
        )
    try:
        await validate_egress_url(url)
    except EgressBlocked as exc:
        return {"ok": False, "error": "egress_blocked", "reason": exc.reason, "detail": exc.detail}

    screenshot_png: bytes | None = None
    if _PLAYWRIGHT_AVAILABLE and async_playwright is not None:
        from core.rpa.executor import _RPA_CAPACITY
        from core.runtime_capacity import CapacityLimitError

        try:
            async with _RPA_CAPACITY.slot():
                async with async_playwright() as pw:
                    browser = await pw.chromium.launch(headless=True)
                    try:
                        context = await browser.new_context()
                        page = await context.new_page()
                        await apply_playwright_route_guard(page)
                        await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                        final_url = page.url
                        html = await page.content()
                        if capture_screenshot:
                            screenshot_png = await page.screenshot(type="png")
                    finally:
                        await browser.close()
        except CapacityLimitError as exc:
            return {"ok": False, "error": "rpa_busy", "message": str(exc)}
    else:
        final_url, html = await _fetch_validated_html(url)

    challenge = detect_cobrowse_challenge(html)
    title, elements, readable_text = parse_compact_dom(html, max_elements=max_elements)

    screenshot_asset_id: str | None = None
    if screenshot_png and tenant_id and getattr(settings, "media_vault_enabled", False):
        stored = await MediaVault().store_bytes(
            tenant_id=uuid.UUID(str(tenant_id)),
            data=screenshot_png,
            filename="browser-viewport.png",
            declared_mime="image/png",
            source="browser_screenshot",
        )
        screenshot_asset_id = str(stored.id)

    if challenge:
        return {
            "ok": False,
            "status": "human_cobrowse_required",
            "reason": challenge,
            "url": final_url,
            "title": title,
            "screenshot_asset_id": screenshot_asset_id,
        }

    screened = await guard_retrieval_texts(
        [readable_text[:4000]],
        tenant_id=str(tenant_id or ""),
        use_case="browser_navigate",
    )
    safe_preview = screened[0] or "[Content withheld by retrieval guardrail]"

    return {
        "ok": True,
        "status": "loaded",
        "url": final_url,
        "title": title,
        "elements": elements,
        "text_preview": safe_preview,
        "screenshot_asset_id": screenshot_asset_id,
        "_untrusted": True,
    }


async def browser_snapshot_dom(
    url: str,
    *,
    max_elements: int = 60,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Capture an updated compact DOM accessibility snapshot and optional vision screenshot for ``url``."""
    return await browser_navigate(
        url,
        tenant_id=tenant_id,
        max_elements=max_elements,
        capture_screenshot=True,
    )


async def browser_act(
    url: str,
    action: BrowserActionKind,
    selector: str,
    *,
    value: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Execute a governed Playwright browser action (click, fill, select, press, scroll) with co-browse guard."""
    if not getattr(settings, "agentic_browser_enabled", False):
        raise AgenticBrowserDisabledError(
            "Agentic browser runtime is disabled (AGENTICORG_AGENTIC_BROWSER_ENABLED=false)"
        )
    if action not in {"click", "fill", "select", "press", "scroll"}:
        return {"ok": False, "error": "invalid_action", "message": f"Unsupported browser action: {action!r}"}
    try:
        await validate_egress_url(url)
    except EgressBlocked as exc:
        return {"ok": False, "error": "egress_blocked", "reason": exc.reason, "detail": exc.detail}

    if not _PLAYWRIGHT_AVAILABLE or async_playwright is None:
        return {
            "ok": False,
            "error": "playwright_unavailable",
            "message": "Interactive browser actions require Playwright Chromium installed in the worker runtime.",
        }

    from core.rpa.executor import _RPA_CAPACITY
    from core.runtime_capacity import CapacityLimitError

    try:
        async with _RPA_CAPACITY.slot():
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                try:
                    context = await browser.new_context()
                    page = await context.new_page()
                    await apply_playwright_route_guard(page)
                    await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                    initial_html = await page.content()
                    challenge = detect_cobrowse_challenge(initial_html)
                    if challenge:
                        return {
                            "ok": False,
                            "status": "human_cobrowse_required",
                            "reason": challenge,
                            "url": page.url,
                        }

                    if action == "click":
                        await page.click(selector, timeout=10_000)
                    elif action == "fill":
                        await page.fill(selector, str(value or ""), timeout=10_000)
                    elif action == "select":
                        await page.select_option(selector, str(value or ""), timeout=10_000)
                    elif action == "press":
                        await page.press(selector, str(value or "Enter"), timeout=10_000)
                    elif action == "scroll":
                        await page.evaluate("window.scrollBy(0, 600)")

                    after_html = await page.content()
                    post_challenge = detect_cobrowse_challenge(after_html)
                    if post_challenge:
                        return {
                            "ok": False,
                            "status": "human_cobrowse_required",
                            "reason": post_challenge,
                            "url": page.url,
                        }
                    title, elements, readable = parse_compact_dom(after_html, max_elements=50)
                    screened = await guard_retrieval_texts(
                        [readable[:4000]], tenant_id=str(tenant_id or ""), use_case="browser_act"
                    )
                    return {
                        "ok": True,
                        "action": action,
                        "url": page.url,
                        "title": title,
                        "elements": elements,
                        "text_preview": screened[0] or "[Content withheld by retrieval guardrail]",
                        "_untrusted": True,
                    }
                finally:
                    await browser.close()
    except CapacityLimitError as exc:
        return {"ok": False, "error": "rpa_busy", "message": str(exc)}


async def browser_extract(
    url: str,
    *,
    max_chars: int = 8000,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Extract clean readable text and interactive elements from a public web page under retrieval guardrails."""
    if not getattr(settings, "agentic_browser_enabled", False):
        raise AgenticBrowserDisabledError(
            "Agentic browser runtime is disabled (AGENTICORG_AGENTIC_BROWSER_ENABLED=false)"
        )
    try:
        final_url, html = await _fetch_validated_html(url)
    except EgressBlocked as exc:
        return {"ok": False, "error": "egress_blocked", "reason": exc.reason, "detail": exc.detail}

    challenge = detect_cobrowse_challenge(html)
    if challenge:
        return {"ok": False, "status": "human_cobrowse_required", "reason": challenge, "url": final_url}

    title, elements, readable_text = parse_compact_dom(html, max_elements=40)
    capped = readable_text[: max(200, min(16_000, max_chars))]
    screened = await guard_retrieval_texts([capped], tenant_id=str(tenant_id or ""), use_case="browser_extract")
    if screened[0] is None:
        return {"ok": False, "error": "guardrail_blocked", "url": final_url}
    return {
        "ok": True,
        "url": final_url,
        "title": title,
        "content": screened[0],
        "element_count": len(elements),
        "_untrusted": True,
    }


async def browser_download(
    url: str,
    *,
    filename: str = "downloaded-document.bin",
    tenant_id: str | None = None,
    company_id: str | None = None,
) -> dict[str, Any]:
    """Download a public portal document under SSRF pinning straight into tenant-isolated MediaVault."""
    if not getattr(settings, "agentic_browser_enabled", False):
        raise AgenticBrowserDisabledError(
            "Agentic browser runtime is disabled (AGENTICORG_AGENTIC_BROWSER_ENABLED=false)"
        )
    if not tenant_id:
        return {"ok": False, "error": "missing_tenant", "message": "Authenticated tenant context is required"}
    try:
        await validate_egress_url(url)
    except EgressBlocked as exc:
        return {"ok": False, "error": "egress_blocked", "reason": exc.reason, "detail": exc.detail}

    max_bytes = int(getattr(settings, "media_max_upload_bytes", 26_214_400))
    chunks = bytearray()
    declared_mime: str | None = None
    async with httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=False,
        transport=build_pinned_async_transport(require_dns=True),
    ) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code >= 400:
                return {"ok": False, "error": f"Download returned HTTP {resp.status_code}"}
            raw_len = (resp.headers.get("content-length") or "").strip()
            if raw_len.isdigit() and int(raw_len) > max_bytes:
                return {"ok": False, "error": "download_too_large"}
            declared_mime = (resp.headers.get("content-type") or "").split(";", 1)[0].strip() or None
            async for chunk in resp.aiter_bytes():
                if len(chunks) + len(chunk) > max_bytes:
                    return {"ok": False, "error": "download_too_large"}
                chunks.extend(chunk)
    if not chunks:
        return {"ok": False, "error": "Download returned empty response"}

    comp_uuid = uuid.UUID(company_id) if company_id else None
    stored = await MediaVault().store_bytes(
        tenant_id=uuid.UUID(str(tenant_id)),
        data=bytes(chunks),
        filename=filename,
        declared_mime=declared_mime,
        source="browser_download",
        company_id=comp_uuid,
    )
    artifact = ArtifactBlock(
        artifact_type="file",
        title=stored.filename,
        asset_id=str(stored.id),
        spec={
            "filename": stored.filename,
            "mime_type": stored.mime_type,
            "size_bytes": stored.size_bytes,
            "download_url": f"/api/v1/media/{stored.id}/download",
        },
    )
    return {
        "ok": True,
        "asset_id": str(stored.id),
        "filename": stored.filename,
        "mime_type": stored.mime_type,
        "size_bytes": stored.size_bytes,
        "artifacts": [artifact.model_dump()],
    }
