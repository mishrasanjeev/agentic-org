# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Shared Insights history never lies in the future near the local day boundary."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.integration import test_insights_isolation_postgres as seed


@pytest.mark.parametrize("elapsed", [timedelta(), timedelta(microseconds=1), timedelta(seconds=1),
                                    timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=6),
                                    timedelta(minutes=7), timedelta(minutes=8), timedelta(hours=12)])
def test_all_seeded_history_precedes_the_seed_clock(monkeypatch, elapsed) -> None:
    midnight = datetime(2026, 12, 8, 18, 30, tzinfo=UTC)
    moment = midnight + elapsed

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    class RecordingWorld:
        def __init__(self):
            self.objects = []

        def add(self, *objects):
            self.objects.extend(objects)

    monkeypatch.setattr(seed, "datetime", Clock)
    world = RecordingWorld()
    tenant = seed._seed_tenant(world, "Alpha")
    seen = []
    for obj in world.objects:
        for field in ("started_at", "completed_at", "created_at", "decision_at", "called_at"):
            at = getattr(obj, field, None)
            if isinstance(at, datetime):
                assert midnight <= at <= moment, (type(obj).__name__, field, at, moment)
                seen.append(at)
    assert len(seen) == 17
    assert datetime.fromisoformat(tenant.failed_at) in seen
    assert tenant.today == moment.astimezone(seed.KOLKATA).date().isoformat()
