# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Single source of truth for reading the packaged AgenticOrg version from pyproject.toml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def version_from_pyproject() -> str:
    """Read the version from pyproject.toml so no module drifts out of sync."""
    try:
        import tomllib
    except ImportError:  # Python <3.11 fallback
        import tomli as tomllib  # type: ignore[no-redef]
    root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


APP_VERSION: str = version_from_pyproject()

__all__ = ["APP_VERSION", "version_from_pyproject"]
