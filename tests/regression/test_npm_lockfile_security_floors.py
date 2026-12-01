# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""npm lockfiles must resolve security-fixed versions of flagged transitive packages."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# GHSA-ghv9-86vm-4v8m: cross-spawn >=7.0.0 <7.1.0 allows command injection on Windows
# when spawning batch files. The hosted MCP image ships mcp-server's runtime copy.
FLOORS = {"cross-spawn": (7, 1, 0)}


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("-", 1)[0].split("."))


@pytest.mark.parametrize("lockfile", ["mcp-server/package-lock.json", "ui/package-lock.json"])
@pytest.mark.parametrize(("package", "minimum"), sorted(FLOORS.items()))
def test_lockfile_meets_security_floor(lockfile: str, package: str, minimum: tuple[int, ...]) -> None:
    packages = json.loads((ROOT / lockfile).read_text(encoding="utf-8"))["packages"]
    found = {
        path: entry["version"]
        for path, entry in packages.items()
        if path.endswith(f"node_modules/{package}") and "version" in entry
    }
    assert found, f"{lockfile}: {package} not found; update this floor if it was removed"
    for path, version in found.items():
        assert _version(version) >= minimum, f"{lockfile}: {path} is {version}, below the security floor"
