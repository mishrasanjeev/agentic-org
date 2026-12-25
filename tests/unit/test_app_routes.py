# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for walking FastAPI routes across lazy router representations."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute

from tests.app_routes import http_routes


def _sample_dep() -> str:
    return "ok"


def _sample_endpoint() -> dict[str, str]:
    return {"status": "ok"}


@dataclass(frozen=True)
class _FakeAPIRouteCandidate:
    """Mimics FastAPI 0.168.5 ``_APIRouteCandidate`` (lacks ``path`` and ``endpoint``)."""

    original_route: APIRoute
    compiled_path: str
    context: None = None


def test_http_routes_prefers_effective_route_contexts_over_api_route_candidates():
    """FastAPI 0.168.5 changed ``effective_candidates()`` to yield lightweight
    ``_APIRouteCandidate`` objects without ``.path`` or ``.endpoint`` while keeping
    full context objects on ``effective_route_contexts()``.
    """
    route = APIRoute("/items", _sample_endpoint, methods=["GET"], dependencies=[Depends(_sample_dep)])

    context = SimpleNamespace(
        original_route=route,
        path="/api/v1/items",
        methods=frozenset({"GET"}),
        endpoint=_sample_endpoint,
        dependant=route.dependant,
    )

    class _FakeIncludedRouter01685:
        def effective_candidates(self):
            return [_FakeAPIRouteCandidate(original_route=route, compiled_path="/api/v1/items")]

        def effective_route_contexts(self):
            return [context]

    fake_app = SimpleNamespace(routes=[_FakeIncludedRouter01685()])
    found = http_routes(fake_app)

    assert len(found) == 1
    assert found[0].path == "/api/v1/items"
    assert found[0].methods == frozenset({"GET"})
    assert found[0].endpoint is _sample_endpoint
    assert _sample_dep in found[0].dependency_calls


def test_http_routes_falls_back_to_effective_candidates_on_older_lazy_routers():
    route = APIRoute("/legacy", _sample_endpoint, methods=["POST"])
    context = SimpleNamespace(
        original_route=route,
        path="/api/v1/legacy",
        methods=frozenset({"POST"}),
        endpoint=_sample_endpoint,
        dependant=route.dependant,
    )

    class _FakeIncludedRouterLegacy:
        def effective_candidates(self):
            return [context]

    fake_app = SimpleNamespace(routes=[_FakeIncludedRouterLegacy()])
    found = http_routes(fake_app)

    assert len(found) == 1
    assert found[0].path == "/api/v1/legacy"
    assert found[0].methods == frozenset({"POST"})
    assert found[0].endpoint is _sample_endpoint


def test_http_routes_walks_real_fastapi_included_router_dependencies():
    def _router_dep() -> str:
        return "router"

    router = APIRouter(prefix="/v1", dependencies=[Depends(_router_dep)])
    router.add_api_route("/ping", _sample_endpoint, methods=["GET"], dependencies=[Depends(_sample_dep)])

    app = FastAPI()
    app.include_router(router, prefix="/api")

    found = [r for r in http_routes(app) if r.path == "/api/v1/ping"]
    assert len(found) == 1
    assert found[0].methods == frozenset({"GET"})
    assert found[0].endpoint is _sample_endpoint
    assert _router_dep in found[0].dependency_calls
    assert _sample_dep in found[0].dependency_calls
