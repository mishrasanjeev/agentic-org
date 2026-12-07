# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Keep the shared dependency and browser-runner contracts coherent."""

import json
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]


def test_browser_runner_images_match_the_locked_playwright_version() -> None:
    lock = json.loads((ROOT / "ui/package-lock.json").read_text(encoding="utf-8"))
    version = lock["packages"]["node_modules/@playwright/test"]["version"]
    compose = yaml.safe_load((ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8"))
    for service in ("e2e", "e2e-decisions"):
        image = compose["services"][service]["image"]
        assert image.startswith(f"mcr.microsoft.com/playwright:v{version}-noble@sha256:")
        assert len(image.rsplit("sha256:", 1)[1]) == 64


def test_channel_browser_runner_uses_the_same_reviewed_image() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8"))
    source = (ROOT / "testing/channels/Dockerfile.browser").read_text(encoding="utf-8")
    image = next(line.split()[1] for line in source.splitlines() if line.startswith("FROM "))
    assert image == compose["services"]["e2e"]["image"]
    assert image == compose["services"]["e2e-decisions"]["image"]


def test_exact_observability_pins_move_as_one_release_family() -> None:
    requirements = {}
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            requirement = Requirement(line)
            requirements[requirement.name] = requirement
    names = ("opentelemetry-api", "opentelemetry-sdk", "opentelemetry-exporter-otlp")
    pins = {str(requirements[name].specifier) for name in names}
    assert len(pins) == 1
    assert next(iter(pins)).startswith("==")
    core_pin = next(iter(requirements["langchain-core"].specifier))
    assert core_pin.operator == "=="
    assert Version(core_pin.version) >= Version("1.6.9")


def test_project_ranges_exclude_the_opentelemetry_release_fastapi_cannot_call() -> None:
    # OpenTelemetry 1.46.0 / 0.67b0 changed opentelemetry._logs.get_logger; FastAPI's
    # native telemetry still passes (name, version, provider), so every request fails
    # with a TypeError. Lift these caps only together with a FastAPI that supports it.
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ranges = {Requirement(r).name: Requirement(r).specifier for r in project["project"]["dependencies"]}
    for name in ("opentelemetry-api", "opentelemetry-sdk", "opentelemetry-exporter-otlp"):
        assert ranges[name].contains("1.45.3"), name
        assert not ranges[name].contains("1.46.0"), name
    instrumentation = ranges["opentelemetry-instrumentation-fastapi"]
    assert instrumentation.contains("0.66b3", prereleases=True)
    assert not instrumentation.contains("0.67b0", prereleases=True)


def test_images_install_reviewed_requirements_in_the_project_resolver() -> None:
    for filename, project_input in (
        ("Dockerfile", '".[v4]"'),
        ("Dockerfile.tools", "-r requirements-project.txt"),
    ):
        source = (ROOT / filename).read_text(encoding="utf-8")
        assert any(
            line.startswith("COPY ") and "requirements.txt" in line.split()
            for line in source.splitlines()
        ), filename
        install = next(
            line for line in source.splitlines()
            if "pip install --no-cache-dir" in line and project_input in line
        )
        assert "-r requirements.txt " in install, filename
