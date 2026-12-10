# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Runtime stages must enforce the security-fixed package versions."""

from pathlib import Path

import pytest


def test_hosted_mcp_stages_use_reviewed_pinned_images() -> None:
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "mcp-server/Dockerfile.hosted").read_text(encoding="utf-8")
    images = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("FROM ")]
    builder = (
        "node:26.15.0-slim@sha256:"
        "d1bc497dd8ceb2b022365a924f667bca16d1cfe64079911ede70f426a8346818"
    )
    runtime = (
        "gcr.io/distroless/nodejs26-debian13:nonroot@sha256:"
        "98f3e55809fbef854a14bbcfc7a83e70906ff818643b60ff1c997a1c9ff49ac9"
    )
    assert images == [builder, runtime]


def test_hosted_mcp_builder_copies_registry_metadata_before_release_tests() -> None:
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "mcp-server/Dockerfile.hosted").read_text(encoding="utf-8")
    builder = dockerfile.split("\nFROM ", 2)[1]
    copies = [line for line in builder.splitlines() if line.startswith("COPY ")]
    manifest_copy = next(line for line in copies if "mcp-server/server.json" in line.split()[1:-1])
    assert builder.index(manifest_copy) < builder.index("RUN npm test && npm prune --omit=dev")


@pytest.mark.parametrize("dockerfile", ["Dockerfile.ui", "Dockerfile.ui.cloudrun"])
def test_ui_runtime_installs_fixed_security_packages(dockerfile: str) -> None:
    root = Path(__file__).resolve().parents[2]
    runtime = (root / dockerfile).read_text(encoding="utf-8").rsplit("FROM ", 1)[1]
    upgrade = next(line for line in runtime.splitlines() if line.startswith("RUN apk "))
    assert "--no-cache --upgrade" in upgrade
    for package in (
        "libexpat>=2.8.5-r0",
        "pcre2>=10.49-r0",
        "tiff>=4.7.2-r0",
        "libx11>=1.8.14-r0",
        "brotli-libs>=1.2.1-r0",
        "curl>=8.23.0-r0",
        "libcurl>=8.23.0-r0",
        "libxslt>=1.1.43-r4",
        "libxml2>=2.13.9-r3",
        "busybox>=1.37.0-r32",
        "busybox-binsh>=1.37.0-r32",
        "ssl_client>=1.37.0-r32",
    ):
        assert f"'{package}'" in upgrade, f"{dockerfile}: missing security floor for {package}"


@pytest.mark.parametrize(
    ("package", "minimum"),
    [
        ("apt", "3.0.4"),
        ("libapt-pkg7.0", "3.0.4"),
        ("zlib1g", "1:1.3.dfsg+really1.3.1-1+deb13u1"),
        ("libpcre2-8-0", "10.46-1~deb13u3"),
        ("libssl3t64", "3.5.7-1~deb13u3"),
        ("openssl", "3.5.7-1~deb13u3"),
        ("openssl-provider-legacy", "3.5.7-1~deb13u3"),
        ("libreoffice-core", "4:25.2.3-2+deb13u12"),
        ("fonts-opensymbol", "4:102.12+LibO25.2.3-2+deb13u12"),
    ],
)
def test_api_runtime_rejects_cached_vulnerable_packages(package: str, minimum: str) -> None:
    root = Path(__file__).resolve().parents[2]
    runtime = (root / "Dockerfile").read_text(encoding="utf-8").rsplit("FROM ", 1)[1]
    install = runtime.split("RUN apt-get update", 1)[1].split("\nRUN ", 1)[0]
    assert "apt-get upgrade -y" in install
    assert "apt-get update -o Acquire::Retries=0" in runtime
    assert "apt-get upgrade -y -o Acquire::Retries=0" in install
    check = f'dpkg --compare-versions "$(dpkg-query -W -f=\'${{Version}}\' {package})" ge \'{minimum}\''
    assert check in install, f"API runtime: missing security floor for {package}"


@pytest.mark.parametrize(
    ("package", "minimum"),
    [
        ("apt", "3.0.4"),
        ("libapt-pkg7.0", "3.0.4"),
        ("zlib1g", "1:1.3.dfsg+really1.3.1-1+deb13u1"),
        ("libzstd1", "1.5.7+dfsg-1+deb13u1"),
        ("libssl3t64", "3.5.10-1~deb13u1"),
        ("openssl-provider-legacy", "3.5.10-1~deb13u1"),
    ],
)
def test_mcp_runtime_requires_fixed_security_packages(package: str, minimum: str) -> None:
    root = Path(__file__).resolve().parents[2]
    runtime = (root / "mcp-server/Dockerfile.hosted").read_text(encoding="utf-8").rsplit("FROM ", 1)[1]
    audit = (root / "mcp-server/test/runtime-image.mjs").read_text(encoding="utf-8")
    assert "source=/app/test/runtime-image.mjs,target=/runtime-image.mjs" in runtime
    assert '["/nodejs/bin/node", "/runtime-image.mjs"]' in runtime
    assert runtime.index("USER 1000:1000") < runtime.index("RUN --mount=")
    if package in {"apt", "libapt-pkg7.0", "openssl-provider-legacy"}:
        exclusions = audit.split("const excludedPackages = [", 1)[1].split("];", 1)[0]
        assert f'"{package}"' in exclusions
        assert "assert.equal(packages.has(name), false" in audit
    else:
        assert f'["{package}", "{minimum}"]' in audit
        assert "assert.equal(packages.get(name), version" in audit
    assert "Do not remove scanner package metadata" in audit
    assert "rm " not in runtime


@pytest.mark.parametrize("filename", ["Dockerfile", "Dockerfile.tools"])
def test_debian_builders_bootstrap_without_vulnerable_apt_retries(filename: str) -> None:
    root = Path(__file__).resolve().parents[2]
    builder = (root / filename).read_text(encoding="utf-8").split("\nFROM ", 2)[1]
    install = builder.split("RUN apt-get update", 1)[1].split("\nCOPY ", 1)[0]
    update, packages = install.split("apt-get install", 1)
    assert "Acquire::Retries=0" in update
    assert "Acquire::Retries=0" in packages
    assert "dpkg-query -W -f='${Version}' zlib1g" in packages
    assert "ge '1:1.3.dfsg+really1.3.1-1+deb13u1'" in packages
