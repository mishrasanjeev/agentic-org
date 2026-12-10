# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Shared RPA schedule next-run calculation used by both API handlers and Celery tasks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def compute_next_run(cron_expression: str, *, now: datetime | None = None) -> datetime:
    """Compute the next execution timestamp for a preset or 5-field cron expression."""
    base = now or datetime.now(UTC)
    presets = {
        "every_5_minutes": timedelta(minutes=5),
        "every_15_minutes": timedelta(minutes=15),
        "hourly": timedelta(hours=1),
        "daily": timedelta(days=1),
        "weekly": timedelta(weeks=1),
        "monthly": timedelta(days=30),
    }
    if cron_expression in presets:
        return base + presets[cron_expression]
    try:
        from croniter import croniter  # type: ignore[import-untyped]

        return croniter(cron_expression, base).get_next(datetime)
    except (ImportError, ValueError, KeyError):
        return base + timedelta(days=1)


__all__ = ["compute_next_run"]
