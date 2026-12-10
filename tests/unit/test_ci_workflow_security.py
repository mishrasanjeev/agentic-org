# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Regression tests for CI workflow security, DB env var alignment, Makefile .PHONY, and deploy script."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRETS_ROTATION_YML = REPO_ROOT / ".github" / "workflows" / "secrets-rotation.yml"
RAG_EVAL_YML = REPO_ROOT / ".github" / "workflows" / "rag-eval.yml"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy_cloud_run.sh"
BASH_BIN = shutil.which("bash") or "/bin/bash"
MAKE_BIN = shutil.which("make") or "/usr/bin/make"


def _load_workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _step_by_name(workflow: dict, job_id: str, step_name: str) -> dict:
    for step in workflow["jobs"][job_id]["steps"]:
        if step.get("name") == step_name:
            return step
    raise AssertionError(f"Step {step_name!r} not found in job {job_id!r}")


@pytest.mark.parametrize("workflow_path", [SECRETS_ROTATION_YML, RAG_EVAL_YML])
def test_no_untrusted_github_expressions_in_run_blocks(workflow_path: Path) -> None:
    """Inputs, step outputs, and secrets must pass through env:, never inline into bash run:."""
    wf = _load_workflow(workflow_path)
    expr_re = re.compile(r"\$\{\{\s*(?:inputs|steps|secrets|vars|github\.event)\.")
    for job_id, job in wf["jobs"].items():
        for step in job.get("steps", []):
            run_body = step.get("run")
            if not isinstance(run_body, str):
                continue
            matches = expr_re.findall(run_body)
            assert not matches, (
                f"{workflow_path.name} job={job_id} step={step.get('name')!r} "
                f"interpolates GitHub expressions directly in bash run: {matches}"
            )


def test_secrets_rotation_has_concurrency_lock() -> None:
    wf = _load_workflow(SECRETS_ROTATION_YML)
    conc = wf.get("concurrency")
    assert isinstance(conc, dict)
    assert conc.get("group") == "secrets-rotation"
    assert conc.get("cancel-in-progress") is False


@pytest.mark.parametrize(
    "blocked_secret",
    [
        "AGENTICORG_SECRET_KEY",
        "agenticorg-secret-key",
        "AGENTICORG_VAULT_KEY",
        "agenticorg-vault-key",
        "AGENTICORG_VAULT_KEYRING",
        "agenticorg-vault-keyring",
        "agenticorg-db-password",
        "AGENTICORG_DB_URL",
        "grantex-api-key",
        "stripe-secret-key",
        "CDC_WEBHOOK_SECRET_ZOHO;id",
        "CDC_WEBHOOK_SECRET_ZOHO$(whoami)",
        "CDC_WEBHOOK_SECRET_ZOHO\nmalicious=1",
    ],
)
def test_secrets_rotation_resolve_step_rejects_protected_and_malformed_ids(
    tmp_path: Path, blocked_secret: str
) -> None:
    """Execute the workflow's real resolve bash script against blocked/injection secret IDs."""
    wf = _load_workflow(SECRETS_ROTATION_YML)
    step = _step_by_name(wf, "rotate", "Resolve secrets to rotate")
    gh_out = tmp_path / "github_output"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "INPUT_SECRETS": blocked_secret,
        "GITHUB_OUTPUT": str(gh_out),
    }
    proc = subprocess.run(  # noqa: S603
        [BASH_BIN, "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, f"Expected refusal for {blocked_secret!r}, got stdout={proc.stdout!r}"


def test_secrets_rotation_resolve_step_accepts_valid_webhook_secrets(tmp_path: Path) -> None:
    wf = _load_workflow(SECRETS_ROTATION_YML)
    step = _step_by_name(wf, "rotate", "Resolve secrets to rotate")
    gh_out = tmp_path / "github_output"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "INPUT_SECRETS": " CDC_WEBHOOK_SECRET_ZOHO_BOOKS , cdc-webhook-secret-hubspot ",
        "GITHUB_OUTPUT": str(gh_out),
    }
    proc = subprocess.run(  # noqa: S603
        [BASH_BIN, "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert gh_out.read_text(encoding="utf-8").strip() == (
        "secrets=CDC_WEBHOOK_SECRET_ZOHO_BOOKS,cdc-webhook-secret-hubspot"
    )


def test_rag_eval_live_gate_exports_agenticorg_db_url_and_validates_uuid(tmp_path: Path) -> None:
    wf = _load_workflow(RAG_EVAL_YML)
    run_step = _step_by_name(wf, "live-gate", "Run live gate")
    env_block = run_step.get("env", {})
    assert "AGENTICORG_DB_URL" in env_block
    assert "AGENTICORG_DATABASE_URL" not in env_block

    resolve_step = _step_by_name(wf, "live-gate", "Resolve tenant UUID")
    gh_out = tmp_path / "github_output"
    bad = subprocess.run(  # noqa: S603
        [BASH_BIN, "-c", resolve_step["run"]],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "INPUT_TENANT": "11111111-1111-1111-1111-111111111111; id",
            "PROD_TENANT_UUID": "",
            "GITHUB_OUTPUT": str(gh_out),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0

    good = subprocess.run(  # noqa: S603
        [BASH_BIN, "-c", resolve_step["run"]],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "INPUT_TENANT": "11111111-1111-1111-1111-111111111111",
            "PROD_TENANT_UUID": "",
            "GITHUB_OUTPUT": str(gh_out),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert good.returncode == 0, good.stderr
    assert "tenant=11111111-1111-1111-1111-111111111111" in gh_out.read_text(encoding="utf-8")


def test_makefile_phony_includes_core_targets() -> None:
    proc = subprocess.run(  # noqa: S603
        [MAKE_BIN, "-p", "-n", "-f", str(MAKEFILE_PATH), "help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    phony_lines = [line for line in proc.stdout.splitlines() if line.startswith(".PHONY:")]
    phony_targets = set(" ".join(line.split(":", 1)[1] for line in phony_lines).split())
    for expected in ("help", "dev", "demo-case", "test", "test-unit", "check", "e2e", "coverage-gate"):
        assert expected in phony_targets, f"Target {expected!r} missing from .PHONY"


def test_deploy_cloud_run_migrate_job_update_preserves_env_vars() -> None:
    syntax = subprocess.run(  # noqa: S603
        [BASH_BIN, "-n", str(DEPLOY_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    src = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    update_block = re.search(
        r'gcloud run jobs update "\$MIGRATE_JOB"[\s\S]*?else',
        src,
    )
    assert update_block is not None
    assert '--update-env-vars="AGENTICORG_ENABLE_LEGACY_STARTUP_DDL=0"' in update_block.group(0)
    assert "--set-env-vars=" not in update_block.group(0)
