# SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
"""Manual CI recovery retains release gates and never enables deployment."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _workflow() -> dict:
    source = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(source)
    # PyYAML 1.1 treats GitHub's literal "on" key as the boolean True.
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def _release_condition(job: dict) -> None:
    condition = " ".join(job["if"].split())
    assert condition.startswith(
        "(github.event_name != 'workflow_dispatch' || "
        "inputs.validate_release_artifacts == true) && "
    )
    assert "(github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v')) &&" in condition
    assert condition.endswith("needs.classify-changes.outputs.docs_only != 'true'")


def test_manual_release_recovery_and_production_e2e_are_separate_opt_ins() -> None:
    inputs = _workflow()["on"]["workflow_dispatch"]["inputs"]
    for name in ("validate_release_artifacts", "run_post_deploy_e2e", "deploy_production"):
        assert inputs[name]["type"] == "boolean"
        assert inputs[name]["default"] is False
        assert inputs[name]["required"] is False


@pytest.mark.parametrize("name", ["release-acceptance", "build"])
def test_recovery_requires_explicit_opt_in_main_or_tag_and_normal_dependencies(name: str) -> None:
    job = _workflow()["jobs"][name]
    _release_condition(job)
    expected = {
        "classify-changes", "frontend-validation", "frontend-quality",
        "unit-tests", "integration-tests", "security-scan",
    }
    if name == "build":
        expected.add("release-acceptance")
    assert set(job["needs"]) == expected


def test_recovery_does_not_enable_production_deployment_or_e2e() -> None:
    jobs = _workflow()["jobs"]
    deploy_job = jobs["deploy-production"]
    deploy_if = " ".join(deploy_job["if"].split())
    assert deploy_if == " && ".join(
        (
            "github.event_name == 'workflow_dispatch'",
            "github.ref == 'refs/heads/main'",
            "inputs.deploy_production == true",
            "inputs.validate_release_artifacts == true",
            "needs.classify-changes.outputs.docs_only != 'true'",
            "needs.build.result == 'success'",
            "needs.integration-tests.result == 'success'",
            "needs.security-scan.result == 'success'",
            "needs.approval-gate.result == 'success'",
        )
    )
    assert jobs["approval-gate"]["environment"] == {"name": "production-approval"}
    assert "inputs.deploy_production == true && inputs.validate_release_artifacts == true" in (
        " ".join(jobs["approval-gate"]["if"].split())
    )
    assert deploy_job["concurrency"] == {
        "group": "production-deploy",
        "cancel-in-progress": False,
    }
    assert deploy_job["permissions"] == {"id-token": "write", "contents": "read"}
    rollout_step = next(
        s for s in deploy_job["steps"] if s.get("name") == "Roll out Cloud Run production release"
    )
    assert rollout_step["env"]["CLOUD_RUN_REGION"] == "asia-southeast1"
    assert "GAR_REGION" in rollout_step["env"]
    assert rollout_step["env"]["BEAT_SERVICE"] == ""
    assert rollout_step["env"]["PRESERVE_CUSTOMER_FLAGS"] == "1"
    assert "scripts/deploy_cloud_run.sh" in rollout_step["run"]
    assert "--skip-build" in rollout_step["run"]
    assert "--with-migrations" in rollout_step["run"]
    assert "${{" not in rollout_step["run"]
    assert " ".join(jobs["e2e-tests"]["if"].split()) == " && ".join(
        (
            "needs.classify-changes.outputs.docs_only != 'true'",
            "github.event_name == 'workflow_dispatch'",
            "github.ref == 'refs/heads/main'",
            "inputs.run_post_deploy_e2e == true",
        )
    )
    assert jobs["build"]["permissions"] == {"id-token": "write", "contents": "read"}


@pytest.mark.parametrize("change", ["missing-opt-in", "wrong-branch", "missing-path-classification"])
def test_release_condition_contract_rejects_missing_guards(change: str) -> None:
    job = deepcopy(_workflow()["jobs"]["build"])
    old, new = {
        "missing-opt-in": (" || inputs.validate_release_artifacts == true", ""),
        "wrong-branch": ("refs/heads/main", "refs/heads/other"),
        "missing-path-classification": ("needs.classify-changes.outputs.docs_only != 'true'", "true"),
    }[change]
    assert old in job["if"]
    job["if"] = job["if"].replace(old, new)
    with pytest.raises(AssertionError):
        _release_condition(job)


def test_container_hygiene_contracts() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--start-period=60s" in dockerfile

    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "**/__pycache__/" in dockerignore
    assert "**/*.py[cod]" in dockerignore

    trivy = yaml.safe_load((ROOT / ".trivyignore.yaml").read_text(encoding="utf-8"))
    assert trivy.get("vulnerabilities") == []


def test_deploy_production_surfaces_gcloud_errors_and_has_sa_fallback() -> None:
    deploy_job = _workflow()["jobs"]["deploy-production"]
    steps = deploy_job["steps"]

    check_step = next(s for s in steps if s.get("id") == "prod_sa_check")
    assert "${{" not in check_step["run"]
    assert check_step["env"]["CLOUD_RUN_REGION"] == "asia-southeast1"
    assert "gcloud run services describe agenticorg-api" in check_step["run"]

    fallback_step = next(
        s for s in steps if s.get("name") == "Fallback to CI build service account if prod SA lacks Cloud Run access"
    )
    assert fallback_step["if"] == "steps.prod_sa_check.outputs.can_describe != 'true'"
    assert fallback_step["uses"] == "google-github-actions/auth@v3"
    assert fallback_step["with"]["service_account"] == "${{ secrets.GCP_SERVICE_ACCOUNT }}"

    script = (ROOT / "scripts/deploy_cloud_run.sh").read_text(encoding="utf-8")
    assert 'describe_err="$(gcloud run services describe' in script
    assert 'migrate_describe_err="$(gcloud run jobs describe' in script

