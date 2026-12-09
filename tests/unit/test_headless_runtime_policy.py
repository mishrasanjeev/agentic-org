# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from scripts import prune_headless_runtime as policy


def test_production_rpa_remains_headless() -> None:
    root = Path(__file__).resolve().parents[2]
    module = ast.parse((root / "core/rpa/executor.py").read_text())
    launches = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "launch"
    ]
    assert launches
    assert all(
        any(
            key.arg == "headless" and isinstance(key.value, ast.Constant) and key.value.value is True
            for key in call.keywords
        )
        for call in launches
    )
    dockerfile = (root / "Dockerfile").read_text()
    assert "RUN --network=none python /tmp/prune_headless_runtime.py" in dockerfile


def _packages(*, include_xserver: bool = True) -> dict[str, policy.Package]:
    packages = {name: policy.Package("1.0", False) for name in policy.REQUIRED_PACKAGES}
    packages.update({name: policy.Package("2.0", False) for name in ("gnupg", "gpg", "libfontenc1")})
    if include_xserver:
        packages.update({name: policy.Package("3.0", False) for name in policy.FORBIDDEN_PACKAGES})
    return packages


def _simulation(*names: str) -> str:
    return "\n".join(
        [f"Purg {name} [3.0]" for name in names]
        + [f"0 upgraded, 0 newly installed, {len(names)} to remove and 0 not upgraded."]
    )


def test_exact_xserver_plan_keeps_document_fonts_and_gpg() -> None:
    assert policy.planned_removals(_simulation(*sorted(policy.FORBIDDEN_PACKAGES))) == policy.FORBIDDEN_PACKAGES


@pytest.mark.parametrize("name", ["libreoffice-core", "poppler-utils", "tesseract-ocr", "gpg", "libfontenc1"])
def test_extra_removal_is_refused(name: str) -> None:
    with pytest.raises(RuntimeError, match="unapproved"):
        policy.planned_removals(_simulation("xvfb", name))


@pytest.mark.parametrize(
    "output",
    [
        "Purg xvfb [3.0]",
        "Purg xvfb [3.0]\n0 upgraded, 0 newly installed, 2 to remove.",
        "Purg xvfb [3.0]\n1 upgraded, 0 newly installed, 1 to remove.",
        "Purg xvfb [3.0]\n0 upgraded, 1 newly installed, 1 to remove.",
        "Purg xvfb [3.0]\nPurg xvfb [3.0]\n0 upgraded, 0 newly installed, 2 to remove.",
        "Inst libc6 [2.0]\n0 upgraded, 0 newly installed, 0 to remove.",
        "Conf libc6 [2.0]\n0 upgraded, 0 newly installed, 0 to remove.",
    ],
)
def test_ambiguous_or_mutating_plan_is_refused(output: str) -> None:
    with pytest.raises(RuntimeError):
        policy.planned_removals(output)


def test_arch_qualified_removal_is_normalized() -> None:
    assert policy.planned_removals(_simulation("libxfont2:amd64")) == {"libxfont2"}


def test_old_runtime_reproduces_unused_xserver_failure() -> None:
    with pytest.raises(RuntimeError, match="X-server packages remain"):
        policy.check_runtime(_packages())


def test_clean_runtime_checks_package_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(policy, "_command", lambda arguments: calls.append(arguments) or "")
    policy.check_runtime(_packages(include_xserver=False))
    assert calls == ["audit"]


def test_incomplete_package_operations_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy, "_command", lambda arguments: "unconfigured package")
    with pytest.raises(RuntimeError, match="incomplete package operations"):
        policy.check_runtime(_packages(include_xserver=False))


def test_document_runtime_cannot_be_missing() -> None:
    packages = _packages(include_xserver=False)
    del packages["libreoffice-impress"]
    with pytest.raises(RuntimeError, match="Required document/browser"):
        policy.check_runtime(packages)


def _mock_prune(monkeypatch: pytest.MonkeyPatch, before: dict, after: dict, simulation: str):
    inventories = iter([before, after])
    calls = []
    monkeypatch.setattr(policy.os, "geteuid", lambda: 0)
    monkeypatch.setattr(policy, "installed_packages", lambda: next(inventories))

    def command(operation: str) -> str:
        calls.append(operation)
        return simulation if operation == "simulate" else ""

    monkeypatch.setattr(policy, "_command", command)
    return calls


def test_prune_only_changes_the_three_approved_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _mock_prune(
        monkeypatch, _packages(), _packages(include_xserver=False), _simulation(*sorted(policy.FORBIDDEN_PACKAGES))
    )
    assert policy.prune_runtime() == sorted(policy.FORBIDDEN_PACKAGES)
    assert calls == ["simulate", "purge", "audit"]


@pytest.mark.parametrize("change", ["missing", "version", "additional", "essential"])
def test_retained_package_graph_must_be_identical(monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    after = _packages(include_xserver=False)
    if change == "missing":
        del after["gpg"]
    elif change == "version":
        after["gpg"] = policy.Package("different", False)
    elif change == "additional":
        after["new-package"] = policy.Package("1.0", False)
    else:
        after["gpg"] = policy.Package("2.0", True)
    _mock_prune(monkeypatch, _packages(), after, _simulation(*sorted(policy.FORBIDDEN_PACKAGES)))
    with pytest.raises(RuntimeError, match="retained runtime package changed"):
        policy.prune_runtime()


def test_essential_target_blocks_before_apt(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _packages()
    before["xvfb"] = policy.Package("3.0", True)
    calls = _mock_prune(monkeypatch, before, _packages(include_xserver=False), "")
    with pytest.raises(RuntimeError, match="essential package"):
        policy.prune_runtime()
    assert not calls


def test_missing_planned_target_blocks_before_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _mock_prune(monkeypatch, _packages(), _packages(include_xserver=False), _simulation("xvfb"))
    with pytest.raises(RuntimeError, match="exactly the installed"):
        policy.prune_runtime()
    assert len(calls) == 1


def test_unprivileged_pruning_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy.os, "geteuid", lambda: 1000)
    with pytest.raises(RuntimeError, match="root-only"):
        policy.prune_runtime()


def test_already_pruned_runtime_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _mock_prune(monkeypatch, _packages(include_xserver=False), _packages(include_xserver=False), "")
    assert policy.prune_runtime() == []
    assert calls == ["audit"]


def test_apt_failure_is_not_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_prune(monkeypatch, _packages(), _packages(include_xserver=False), "")

    def fail(arguments: list[str]) -> str:
        raise subprocess.CalledProcessError(100, arguments)

    monkeypatch.setattr(policy, "_command", fail)
    with pytest.raises(subprocess.CalledProcessError):
        policy.prune_runtime()


@pytest.mark.parametrize("metadata", ["", "p\t1\tno\tinstalled\np\t1\tno\tinstalled\n", "p\t\tno\tinstalled\n"])
def test_invalid_installed_metadata_is_refused(monkeypatch: pytest.MonkeyPatch, metadata: str) -> None:
    monkeypatch.setattr(policy, "_command", lambda arguments: metadata)
    with pytest.raises(RuntimeError):
        policy.installed_packages()


def test_installed_metadata_retains_versions_and_essential_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        policy,
        "_command",
        lambda arguments: (
            "gpg:amd64\t2.4\tno\tinstalled\nlibc6:amd64\t2.41\tyes\tinstalled\nold\t1\tno\tconfig-files\n"
        ),
    )
    assert policy.installed_packages() == {"gpg": policy.Package("2.4", False), "libc6": policy.Package("2.41", True)}


def test_package_manager_commands_are_fixed_and_match_the_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = []

    def capture(arguments: list[str], **kwargs) -> str:
        commands.append(arguments)
        assert kwargs["env"]["LC_ALL"] == "C"
        assert kwargs["env"]["DEBIAN_FRONTEND"] == "noninteractive"
        assert kwargs["timeout"] == 180
        assert kwargs["text"] is True
        return ""

    monkeypatch.setattr(policy.subprocess, "check_output", capture)
    for operation in ("inventory", "simulate", "purge", "audit"):
        policy._command(operation)
    assert commands[0][0] == "/usr/bin/dpkg-query"
    assert commands[1][0] == commands[2][0] == "/usr/bin/apt-get"
    assert commands[1][-3:] == commands[2][-3:] == sorted(policy.FORBIDDEN_PACKAGES)
    assert commands[-1] == ["/usr/bin/dpkg", "--audit"]
    with pytest.raises(ValueError, match="Unsupported"):
        policy._command("untrusted")  # type: ignore[arg-type]
    assert len(commands) == 4
