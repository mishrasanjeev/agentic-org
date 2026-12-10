# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for thread-safe/async-safe lazy singletons, PluralApiClient OAuth cache reuse,
shared async Redis pool reuse in KPICache, and async hot-path offloading."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import core.agent_identity.guard as identity_guard
import core.async_redis as async_redis
import core.commerce.executors.plural as plural_mod
import core.content_safety.checker as checker_mod
import core.crypto.envelope as envelope_mod
import core.kpi_cache as kpi_cache_mod
import core.langgraph.grantex_auth as grantex_auth


class TestLazySingletonThreadAndAsyncSafety:
    def test_grantex_client_publishes_only_after_manifests_finish_loading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(grantex_auth, "_grantex_client", None)
        monkeypatch.setenv("GRANTEX_API_KEY", "example-key-placeholder")

        init_count = 0
        manifest_loaded_seen: list[bool] = []

        class _FakeGrantex:
            def __init__(self, *, api_key: str, base_url: str) -> None:
                nonlocal init_count
                init_count += 1
                self.manifests_loaded = False

        def _slow_load(client: _FakeGrantex) -> None:
            time.sleep(0.05)
            client.manifests_loaded = True

        monkeypatch.setattr(grantex_auth, "Grantex", _FakeGrantex)
        monkeypatch.setattr(grantex_auth, "_load_all_manifests", _slow_load)

        def _worker() -> None:
            client = grantex_auth.get_grantex_client()
            manifest_loaded_seen.append(bool(getattr(client, "manifests_loaded", False)))

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_worker) for _ in range(6)]
            for fut in futs:
                fut.result()

        assert init_count == 1
        assert manifest_loaded_seen == [True] * 6

    @pytest.mark.asyncio
    async def test_async_redis_publishes_only_after_ping_and_closes_failed_candidate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(async_redis, "_pool", None)
        closed_candidates = 0

        class _FailingClient:
            async def ping(self) -> None:
                raise OSError("refused")

            async def aclose(self) -> None:
                nonlocal closed_candidates
                closed_candidates += 1

        monkeypatch.setattr(async_redis.aioredis, "from_url", lambda *_a, **_kw: _FailingClient())
        assert await async_redis.get_async_redis() is None
        assert async_redis._pool is None
        assert closed_candidates == 1

        created = 0

        class _HealthyClient:
            def __init__(self) -> None:
                nonlocal created
                created += 1
                self.pinged = False

            async def ping(self) -> None:
                await asyncio.sleep(0.02)
                self.pinged = True

        monkeypatch.setattr(async_redis.aioredis, "from_url", lambda *_a, **_kw: _HealthyClient())
        clients = await asyncio.gather(*(async_redis.get_async_redis() for _ in range(5)))
        assert created == 1
        assert all(c is clients[0] and getattr(c, "pinged", False) for c in clients)

    def test_kms_and_identity_guard_and_toxicity_locks_prevent_double_init(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert isinstance(envelope_mod._kms_client_lock, type(threading.Lock()))
        assert isinstance(identity_guard._DEFAULT_LOCK, type(threading.Lock()))
        assert isinstance(checker_mod._toxicity_classifier_lock, type(threading.Lock()))

        monkeypatch.setattr(identity_guard, "_DEFAULT", None)
        monkeypatch.setattr(identity_guard, "enabled", lambda: True)
        created = 0

        class _FakeGuard:
            def __init__(self) -> None:
                nonlocal created
                time.sleep(0.02)
                created += 1

        monkeypatch.setattr(identity_guard, "AgentIdentityGuard", _FakeGuard)
        with ThreadPoolExecutor(max_workers=4) as pool:
            guards = [f.result() for f in [pool.submit(identity_guard.default_guard) for _ in range(4)]]
        assert created == 1
        assert len({id(g) for g in guards}) == 1


class TestPluralClientCacheAndSharedKpiRedis:
    def test_plural_checkout_executor_reuses_api_client_until_credentials_rotate(self) -> None:
        creds = plural_mod.PluralCredentials(
            base_url="https://plural.example",
            client_id="cid-1",
            client_secret="example-secret-1",
        )
        current: list[plural_mod.PluralCredentials | None] = [creds]
        executor = plural_mod.PluralExecutor(credentials=lambda: current[0], journal=MagicMock())

        c1 = executor._client()
        c2 = executor._client()
        assert c1 is not None
        assert c1 is c2

        current[0] = plural_mod.PluralCredentials(
            base_url="https://plural.example",
            client_id="cid-1",
            client_secret="example-secret-2",
        )
        c3 = executor._client()
        assert c3 is not None
        assert c3 is not c1

        current[0] = None
        assert executor._client() is None

    @pytest.mark.asyncio
    async def test_kpi_cache_reuses_shared_redis_pool_without_closing_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shared_client = SimpleNamespace(
            get=AsyncMock(return_value='{"value": {"mrr": 100}}'),
            aclose=AsyncMock(),
        )
        monkeypatch.setattr(async_redis, "_pool", shared_client)

        cache = kpi_cache_mod.KPICache()
        result = await cache.get("11111111-1111-1111-1111-111111111111", "cfo", "mrr")
        assert result == {"value": {"mrr": 100}}
        shared_client.aclose.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_content_safety_offloads_sync_checks_off_event_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        main_thread_id = threading.get_ident()
        observed_threads: list[int] = []

        def _fake_pii(_text: str):
            observed_threads.append(threading.get_ident())
            return 0.0, []

        def _fake_tox(_text: str, threshold: float = 0.7):
            observed_threads.append(threading.get_ident())
            return 0.0, []

        monkeypatch.setattr(checker_mod, "_check_pii", _fake_pii)
        monkeypatch.setattr(checker_mod, "_check_toxicity", _fake_tox)

        res = await checker_mod.check_content_safety("Clean status update", {"check_duplicates": False})
        assert res["safe"] is True
        assert len(observed_threads) == 2
        assert all(tid != main_thread_id for tid in observed_threads)

    def test_get_kms_and_toxicity_classifier_initialize_once_under_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys
        import types

        # Exercise core/crypto/envelope.py:_get_kms() under concurrency
        monkeypatch.setattr(envelope_mod, "_kms_client", None)
        kms_calls = 0

        class _FakeKMSClient:
            def __init__(self) -> None:
                nonlocal kms_calls
                time.sleep(0.01)
                kms_calls += 1

        fake_kms_mod = types.ModuleType("google.cloud.kms")
        fake_kms_mod.KeyManagementServiceClient = _FakeKMSClient  # type: ignore[attr-defined]
        fake_cloud_mod = types.ModuleType("google.cloud")
        fake_cloud_mod.kms = fake_kms_mod  # type: ignore[attr-defined]
        fake_google_mod = types.ModuleType("google")
        fake_google_mod.cloud = fake_cloud_mod  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "google", fake_google_mod)
        monkeypatch.setitem(sys.modules, "google.cloud", fake_cloud_mod)
        monkeypatch.setitem(sys.modules, "google.cloud.kms", fake_kms_mod)

        with ThreadPoolExecutor(max_workers=4) as pool:
            kms_clients = [f.result() for f in [pool.submit(envelope_mod._get_kms) for _ in range(4)]]
        assert kms_calls == 1
        assert len({id(c) for c in kms_clients}) == 1
        # Fast path returns cached singleton
        assert envelope_mod._get_kms() is kms_clients[0]

        # Exercise core/content_safety/checker.py:_get_toxicity_classifier() under concurrency
        monkeypatch.setattr(checker_mod, "_toxicity_classifier", None)
        monkeypatch.setattr(checker_mod, "_TRANSFORMERS_AVAILABLE", True)
        tox_calls = 0

        def _fake_pipeline(*_args, **_kwargs):
            nonlocal tox_calls
            time.sleep(0.01)
            tox_calls += 1
            return object()

        monkeypatch.setattr(checker_mod, "hf_pipeline", _fake_pipeline, raising=False)
        with ThreadPoolExecutor(max_workers=4) as pool:
            classifiers = [
                f.result() for f in [pool.submit(checker_mod._get_toxicity_classifier) for _ in range(4)]
            ]
        assert tox_calls == 1
        assert len({id(c) for c in classifiers}) == 1
        assert checker_mod._get_toxicity_classifier() is classifiers[0]
