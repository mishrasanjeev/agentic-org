# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for frontend Nginx WebSocket proxying, JSON API errors, Vite WS, and Docker parity."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
NGINX_CONFIGS = (
    REPO_ROOT / "ui" / "nginx.conf",
    REPO_ROOT / "ui" / "nginx.cloudrun.conf.template",
)


def _extract_location_block(text: str, header: str) -> str:
    pattern = re.compile(
        rf"^\s*{re.escape(header)}\s*\{{(?P<body>.*?)\n\s*\}}",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    assert match, f"missing location block: {header}"
    return match.group("body")


@pytest.mark.parametrize("config", NGINX_CONFIGS, ids=lambda p: p.name)
def test_nginx_proxies_api_v1_ws_before_api_prefix(config: Path) -> None:
    text = config.read_text(encoding="utf-8")
    ws_match = re.search(r"^\s*location \^~ /api/v1/ws/\s*\{", text, re.MULTILINE)
    api_match = re.search(r"^\s*location \^~ /api/\s*\{", text, re.MULTILINE)
    assert ws_match, f"{config.name} missing location ^~ /api/v1/ws/"
    assert api_match, f"{config.name} missing location ^~ /api/"
    assert ws_match.start() < api_match.start(), (
        f"{config.name}: location ^~ /api/v1/ws/ must appear before location ^~ /api/"
    )

    ws_block = _extract_location_block(text, "location ^~ /api/v1/ws/")
    assert "proxy_http_version 1.1;" in ws_block
    assert "proxy_set_header Upgrade $http_upgrade;" in ws_block
    assert 'proxy_set_header Connection "upgrade";' in ws_block
    assert "proxy_set_header X-Forwarded-Host $host;" in ws_block


@pytest.mark.parametrize("config", NGINX_CONFIGS, ids=lambda p: p.name)
def test_nginx_api_location_forwards_host_and_returns_json_gateway_errors(
    config: Path,
) -> None:
    text = config.read_text(encoding="utf-8")
    body = _extract_location_block(text, "location ^~ /api/")

    assert "proxy_set_header X-Forwarded-Host $host;" in body
    assert "error_page 502 =502 @api_502;" in body
    assert "error_page 503 =503 @api_503;" in body
    assert "error_page 504 =504 @api_504;" in body

    for code in ("502", "503", "504"):
        ebody = _extract_location_block(text, f"location @api_{code}")
        assert "default_type application/json;" in ebody
        assert f"return {code} " in ebody


def test_vite_proxy_enables_websocket_on_api_prefix() -> None:
    text = (REPO_ROOT / "ui" / "vite.config.ts").read_text(encoding="utf-8")
    assert re.search(r'"/api"\s*:\s*\{[^}]*\bws\s*:\s*true', text), (
        "ui/vite.config.ts must enable ws: true on the /api proxy rule"
    )


def test_dockerfile_ui_copies_billing_limits_matching_cloudrun() -> None:
    local_df = (REPO_ROOT / "Dockerfile.ui").read_text(encoding="utf-8")
    cloudrun_df = (REPO_ROOT / "Dockerfile.ui.cloudrun").read_text(encoding="utf-8")
    expected_copy = "COPY core/billing/limits.py ../core/billing/limits.py"
    assert expected_copy in cloudrun_df
    assert expected_copy in local_df


def test_globals_css_defines_card_popover_input_tokens_for_light_and_dark() -> None:
    css = (REPO_ROOT / "ui" / "src" / "globals.css").read_text(encoding="utf-8")
    root_match = re.search(r":root\s*\{(?P<body>[^}]*)\}", css)
    dark_match = re.search(r"\.dark\s*\{(?P<body>[^}]*)\}", css)
    assert root_match and dark_match
    for token in (
        "--card:",
        "--card-foreground:",
        "--popover:",
        "--popover-foreground:",
        "--input:",
        "--ring:",
    ):
        assert token in root_match.group("body"), f":root missing {token}"
        assert token in dark_match.group("body"), f".dark missing {token}"
