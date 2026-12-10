# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Unit tests for shared core helpers extracted to remove core -> api layer inversions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from api.deps import get_user_domains as deps_get_user_domains
from api.deps import get_user_role as deps_get_user_role
from api.v1.health import APP_VERSION as HEALTH_APP_VERSION
from api.v1.product_facts import _version_from_pyproject as pf_version_fn
from api.v1.rpa_schedules import _compute_next_run as api_compute_next_run
from core.auth_domains import get_user_domains, get_user_role
from core.rpa.schedules import compute_next_run
from core.version import APP_VERSION, version_from_pyproject


def _req(claims: dict, *, auth_mode: str | None = "jwt", scopes: list[str] | None = None):
    return SimpleNamespace(
        state=SimpleNamespace(
            claims=claims,
            auth_mode=auth_mode,
            scopes=scopes if scopes is not None else claims.get("grantex:scopes", []),
        )
    )


def test_auth_domains_reexports_preserve_function_identity_for_dependency_overrides() -> None:
    assert deps_get_user_domains is get_user_domains
    assert deps_get_user_role is get_user_role


def test_auth_domains_fail_closed_and_role_derivation() -> None:
    assert get_user_domains(_req({"agenticorg:domains": ["finance"]})) == ["finance"]
    assert get_user_domains(_req({}, auth_mode="api_key")) is None
    assert get_user_domains(_req({}, auth_mode="grantex")) is None
    assert get_user_domains(_req({"grantex:scopes": ["agenticorg:admin"]})) is None
    assert get_user_domains(_req({"role": "cfo"})) == ["finance"]
    assert get_user_domains(_req({"role": "analyst", "domain": "ops"})) == ["ops"]
    assert get_user_domains(_req({})) == []
    assert get_user_role(_req({"role": "admin"})) == "admin"
    assert get_user_role(_req({})) == ""


def test_version_module_matches_api_reexports() -> None:
    assert pf_version_fn is version_from_pyproject
    assert HEALTH_APP_VERSION == APP_VERSION
    assert APP_VERSION == version_from_pyproject()
    assert APP_VERSION.count(".") >= 2


def test_rpa_compute_next_run_presets_cron_and_fallback() -> None:
    import sys
    from types import ModuleType
    from unittest.mock import patch

    assert api_compute_next_run is compute_next_run
    fixed = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    assert compute_next_run("every_5_minutes", now=fixed) == fixed + timedelta(minutes=5)
    assert compute_next_run("every_15_minutes", now=fixed) == fixed + timedelta(minutes=15)
    assert compute_next_run("hourly", now=fixed) == fixed + timedelta(hours=1)
    assert compute_next_run("daily", now=fixed) == fixed + timedelta(days=1)
    assert compute_next_run("weekly", now=fixed) == fixed + timedelta(weeks=1)
    assert compute_next_run("monthly", now=fixed) == fixed + timedelta(days=30)

    expected_cron = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    fake_croniter_mod = ModuleType("croniter")

    class _FakeCroniter:
        def __init__(self, expr: str, base: datetime) -> None:
            if expr == "not a cron":
                raise ValueError("bad cron")
            self._expr = expr
            self._base = base

        def get_next(self, _ret_type: object) -> datetime:
            return expected_cron

    fake_croniter_mod.croniter = _FakeCroniter  # type: ignore[attr-defined]
    with patch.dict(sys.modules, {"croniter": fake_croniter_mod}):
        assert compute_next_run("0 12 * * *", now=fixed) == expected_cron
        assert compute_next_run("not a cron", now=fixed) == fixed + timedelta(days=1)
