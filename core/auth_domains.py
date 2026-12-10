# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Caller domain and role extraction shared between API dependencies and core services."""

from __future__ import annotations

from fastapi import Request

from core.rbac import get_allowed_domains, has_admin_scope


def get_user_domains(request: Request) -> list[str] | None:
    """Domains the caller may access; ``None`` means unrestricted.

    Fails closed (QA sheet 2026-09-14 #26): a human session whose token has
    no ``agenticorg:domains`` claim is NOT treated as unrestricted. The list
    is re-derived from the role/domain claims, and a token with no role gets
    no domain at all. Machine credentials (API keys, Grantex agent tokens)
    are tenant-scoped by construction and carry neither claim; their access
    is bounded by scopes, so they keep the unrestricted domain semantic.
    """
    claims = getattr(request.state, "claims", None) or {}
    if "agenticorg:domains" in claims:
        return claims.get("agenticorg:domains")
    if getattr(request.state, "auth_mode", None) in {"api_key", "grantex"}:
        return None
    scopes = getattr(request.state, "scopes", None) or claims.get("grantex:scopes") or []
    if has_admin_scope(scopes):
        # The admin scope already bypasses every scope check (require_scope);
        # a role-less admin token must not collapse to "no domains".
        return None
    role = claims.get("role")
    if not role:
        return []
    return get_allowed_domains(str(role), claims.get("domain"))


def get_user_role(request: Request) -> str:
    claims = getattr(request.state, "claims", {})
    return claims.get("role", "")


__all__ = ["get_user_domains", "get_user_role"]
