#!/usr/bin/env python3
# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Remove the unused X server without changing the document/browser runtime."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from typing import Literal, NamedTuple

FORBIDDEN_PACKAGES = frozenset({"xvfb", "xserver-common", "libxfont2"})
REQUIRED_PACKAGES = frozenset(
    {
        "libjpeg62-turbo",
        "zlib1g",
        "tesseract-ocr",
        "tesseract-ocr-eng",
        "tesseract-ocr-osd",
        "tesseract-ocr-hin",
        "tesseract-ocr-ben",
        "tesseract-ocr-guj",
        "tesseract-ocr-kan",
        "tesseract-ocr-mal",
        "tesseract-ocr-mar",
        "tesseract-ocr-pan",
        "tesseract-ocr-tam",
        "tesseract-ocr-tel",
        "tesseract-ocr-urd",
        "poppler-utils",
        "libreoffice-core",
        "libreoffice-writer",
        "libreoffice-calc",
        "libreoffice-impress",
        "fonts-dejavu-core",
    }
)


class Package(NamedTuple):
    version: str
    essential: bool


def _command(operation: Literal["inventory", "simulate", "purge", "audit"]) -> str:
    environment = {**os.environ, "LC_ALL": "C", "DEBIAN_FRONTEND": "noninteractive"}
    if operation == "inventory":
        return subprocess.check_output(
            ["/usr/bin/dpkg-query", "-W", "-f", "${binary:Package}\t${Version}\t${Essential}\t${db:Status-Status}\n"],
            text=True,
            stderr=subprocess.PIPE,
            timeout=180,
            env=environment,
        )
    if operation == "simulate":
        return subprocess.check_output(
            [
                "/usr/bin/apt-get",
                "-s",
                "-o",
                "Debug::NoLocking=true",
                "--no-auto-remove",
                "purge",
                "libxfont2",
                "xserver-common",
                "xvfb",
            ],
            text=True,
            stderr=subprocess.PIPE,
            timeout=180,
            env=environment,
        )
    if operation == "purge":
        return subprocess.check_output(
            ["/usr/bin/apt-get", "purge", "-y", "--no-auto-remove", "libxfont2", "xserver-common", "xvfb"],
            text=True,
            stderr=subprocess.PIPE,
            timeout=180,
            env=environment,
        )
    if operation == "audit":
        return subprocess.check_output(
            ["/usr/bin/dpkg", "--audit"],
            text=True,
            stderr=subprocess.PIPE,
            timeout=180,
            env=environment,
        )
    raise ValueError("Unsupported package-manager operation")


def installed_packages() -> dict[str, Package]:
    output = _command("inventory")
    packages = {}
    for line in output.splitlines():
        name, version, essential, status = line.split("\t")
        if status != "installed":
            continue
        name = name.split(":", 1)[0]
        if name in packages or not version or essential not in {"yes", "no", ""}:
            raise RuntimeError("Ambiguous installed package metadata")
        packages[name] = Package(version, essential == "yes")
    if not packages:
        raise RuntimeError("Installed package inventory is empty")
    return packages


def require_document_runtime(packages: dict[str, Package]) -> None:
    missing = REQUIRED_PACKAGES - packages.keys()
    if missing:
        raise RuntimeError(f"Required document/browser packages missing: {sorted(missing)}")


def planned_removals(output: str) -> set[str]:
    removals: set[str] = set()
    summaries = []
    for line in output.splitlines():
        if line.startswith(("Purg ", "Remv ")):
            match = re.match(r"^(?:Purg|Remv) ([a-z0-9][a-z0-9+.-]*)(?::[a-z0-9]+)?(?:\s|$)", line)
            if not match or match[1] not in FORBIDDEN_PACKAGES or match[1] in removals:
                raise RuntimeError("APT proposed an unapproved or ambiguous package removal")
            removals.add(match[1])
        elif line.startswith(("Inst ", "Conf ")):
            raise RuntimeError("Runtime pruning must not install or upgrade packages")
        summary = re.match(r"^(\d+) upgraded, (\d+) newly installed, (\d+) to remove(?:\D|$)", line)
        if summary:
            summaries.append(tuple(int(value) for value in summary.groups()))
    if summaries != [(0, 0, len(removals))]:
        raise RuntimeError("APT removal summary did not match the exact proposed actions")
    return removals


def check_runtime(packages: dict[str, Package]) -> None:
    require_document_runtime(packages)
    present = FORBIDDEN_PACKAGES & packages.keys()
    if present:
        raise RuntimeError(f"Unused X-server packages remain installed: {sorted(present)}")
    if _command("audit").strip():
        raise RuntimeError("Runtime package database has incomplete package operations")


def prune_runtime() -> list[str]:
    if os.geteuid() != 0:
        raise RuntimeError("Package pruning is a root-only image-build operation")
    before = installed_packages()
    require_document_runtime(before)
    targets = sorted(FORBIDDEN_PACKAGES & before.keys())
    if any(before[name].essential for name in targets):
        raise RuntimeError("Refusing to remove an essential package")
    if targets:
        simulation = _command("simulate")
        if planned_removals(simulation) != set(targets):
            raise RuntimeError("APT did not propose exactly the installed X-server packages")
        _command("purge")
    after = installed_packages()
    if after != {name: package for name, package in before.items() if name not in targets}:
        raise RuntimeError("A retained runtime package changed during X-server removal")
    check_runtime(after)
    return targets


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true")
    arguments = parser.parse_args()
    if arguments.check_only:
        check_runtime(installed_packages())
        removed: list[str] = []
    else:
        removed = prune_runtime()
    print(json.dumps({"headless_runtime_verified": True, "removed": removed}))


if __name__ == "__main__":
    main()
