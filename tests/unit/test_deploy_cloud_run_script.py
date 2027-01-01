from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _deploy_script() -> str:
    return (REPO_ROOT / "scripts" / "deploy_cloud_run.sh").read_text(encoding="utf-8")


def test_cloud_run_deploy_stamps_api_and_ui_commit_metadata() -> None:
    script = _deploy_script()

    assert 'API_UPDATE_ENV_VARS="AGENTICORG_GIT_SHA=${DEPLOY_SHA}"' in script
    assert (
        'if [[ "${PRESERVE_CUSTOMER_FLAGS:-0}" != "1" ]]; then\n'
        '  API_UPDATE_ENV_VARS+=",AGENTICORG_COMMERCE_PUBLIC_DISCOVERY_ENABLED=${COMMERCE_PUBLIC_DISCOVERY_VALUE}"\n'
        'fi'
    ) in script
    assert 'COMMERCE_PUBLIC_DISCOVERY_VALUE="${AGENTICORG_COMMERCE_PUBLIC_DISCOVERY_ENABLED:-false}"' in script
    assert 'UI_UPDATE_ENV_VARS="GIT_SHA=${DEPLOY_SHA}"' in script
    assert '--update-env-vars="$env_vars"' in script
    assert '"$UI_IMAGE"' in script


def test_cloud_run_deploy_requires_a_clean_checkout_at_the_target_sha() -> None:
    script = _deploy_script()

    assert 'git rev-parse --verify "${DEPLOY_SHA}^{commit}"' in script
    assert '"$(git rev-parse HEAD)" != "$DEPLOY_SHA"' in script
    assert "git status --porcelain --untracked-files=all" in script
    assert script.index("Checkout has uncommitted or untracked files") < script.index("docker build \\")


def test_optional_model_rollout_preserves_or_updates_all_runtime_services() -> None:
    script = _deploy_script()
    block = script[script.index("# Optional model rollout:") : script.index("# End optional model rollout.")]
    git_bash = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"
    bash = str(git_bash) if os.name == "nt" and git_bash.is_file() else shutil.which("bash")
    assert bash is not None

    def run(primary: str = "", fallback: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [
                bash,
                "-c",
                "API_UPDATE_ENV_VARS=api; BACKGROUND_UPDATE_ENV_VARS=worker\n"
                + block
                + '\nprintf "%s\\n%s\\n" "$API_UPDATE_ENV_VARS" "$BACKGROUND_UPDATE_ENV_VARS"',
            ],
            env={**os.environ, "AGENTICORG_DEPLOY_LLM_PRIMARY": primary, "AGENTICORG_DEPLOY_LLM_FALLBACK": fallback},
            text=True,
            capture_output=True,
            check=False,
        )

    assert run().stdout == "api\nworker\n"
    changed = run("gemini-3.5-flash-lite", "gemini-3.5-flash-lite")
    assert changed.returncode == 0
    lines = changed.stdout.splitlines()
    assert len(lines) == 2
    for line in lines:
        assert "AGENTICORG_LLM_PRIMARY=gemini-3.5-flash-lite" in line
        assert "AGENTICORG_LLM_FALLBACK=gemini-3.5-flash-lite" in line
    for primary, fallback in [
        ("gemini-3.5-flash-lite", ""),
        ("", "gemini-3.5-flash-lite"),
        ("model,INJECTED=true", "model"),
        ("model\nINJECTED=true", "model"),
    ]:
        rejected = run(primary, fallback)
        assert rejected.returncode == 2
        assert not rejected.stdout


def test_deploy_source_guard_rejects_dirty_or_mismatched_checkout(tmp_path: Path) -> None:
    script = _deploy_script()
    guard = script[script.index("# 1. Resolve commit.") : script.index('SHORT_SHA="${DEPLOY_SHA:0:7}"')]
    git_bash = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"
    bash = str(git_bash) if os.name == "nt" and git_bash.is_file() else shutil.which("bash")
    assert bash is not None
    git_exe = shutil.which("git")
    assert git_exe is not None

    def git(*args: str) -> str:
        return subprocess.check_output([git_exe, *args], cwd=tmp_path, text=True).strip()  # noqa: S603

    git("init", "-q")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release-test@example.invalid")
    (tmp_path / "tracked.txt").write_text("original\n", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "-qm", "baseline")
    sha = git("rev-parse", "HEAD")

    def check(target: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [bash, "-c", guard],
            cwd=tmp_path,
            env={**os.environ, "DEPLOY_SHA": target},
            text=True,
            capture_output=True,
            check=False,
        )

    assert check(sha).returncode == 0
    (tmp_path / "tracked.txt").write_text("second commit\n", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "-qm", "second")
    current_sha = git("rev-parse", "HEAD")
    assert "Checkout HEAD must match" in check(sha).stderr
    (tmp_path / "untracked.txt").write_text("local edit\n", encoding="utf-8")
    assert "uncommitted or untracked" in check(current_sha).stderr


def test_cloud_run_deploy_does_not_force_enable_public_discovery() -> None:
    script = _deploy_script()

    assert "AGENTICORG_COMMERCE_PUBLIC_DISCOVERY_ENABLED=true" not in script
    assert '1|yes|on|enabled) COMMERCE_PUBLIC_DISCOVERY_VALUE="true"' in script
    assert '0|no|off|disabled|"") COMMERCE_PUBLIC_DISCOVERY_VALUE="false"' in script
    assert "must be true or false for deploys" in script


def test_ui_metadata_is_set_on_ui_service_update() -> None:
    script = _deploy_script()

    ui_update_calls = [
        line for line in script.splitlines() if 'update_service_no_traffic UI_NEW_REVISION "$UI_SERVICE"' in line
    ]

    assert len(ui_update_calls) >= 3
    for ui_update_call in ui_update_calls:
        assert '"$UI_IMAGE"' in ui_update_call
        assert '"$UI_UPDATE_ENV_VARS"' in ui_update_call
        assert '"$UI_IMAGE_DIGEST"' in ui_update_call
        assert '"GIT_SHA"' in ui_update_call


def test_pinned_traffic_is_detected_before_rollout() -> None:
    script = _deploy_script()

    assert "PREVIOUS_API_TRAFFIC_SUMMARY" in script
    assert "PREVIOUS_UI_TRAFFIC_SUMMARY" in script
    assert "PREVIOUS_API_TRAFFIC_SPEC" in script
    assert "PREVIOUS_UI_TRAFFIC_SPEC" in script
    assert 'traffic_summary "$API_SERVICE"' in script
    assert 'traffic_to_revisions "$API_SERVICE"' in script


def test_services_are_staged_without_traffic_before_shift() -> None:
    script = _deploy_script()

    assert "--no-traffic" in script
    assert 'update_service_no_traffic API_NEW_REVISION "$API_SERVICE"' in script
    assert 'update_service_no_traffic UI_NEW_REVISION "$UI_SERVICE"' in script
    assert "latest_created_revision" in script
    assert "wait_for_staged_revision_ready" in script


def test_staged_revision_readiness_uses_revision_object_not_latest_ready() -> None:
    script = _deploy_script()
    wait_start = script.index("wait_for_staged_revision_ready()")
    wait_end = script.index("update_service_no_traffic()", wait_start)
    wait_block = script[wait_start:wait_end]

    assert "revision_json" in wait_block
    assert "revision_ready_state" in wait_block
    assert "latest_ready_revision" not in wait_block
    assert "latestReadyRevisionName" not in wait_block
    assert "staged revision object" in wait_block


def test_deploy_script_uses_shell_safe_python_heredocs() -> None:
    script = _deploy_script()

    assert "python3 -c '" not in script
    assert 'python3 -c "' not in script
    assert "python -c '" not in script
    assert 'python -c "' not in script
    assert "<<'PY'" in script
    assert '"$PYTHON_BIN" - "$json_file"' in script


def test_revision_readiness_helper_is_safe_for_unknown_markers() -> None:
    script = _deploy_script()
    ready_start = script.index("revision_ready_state()")
    ready_end = script.index("wait_for_staged_revision_ready()", ready_start)
    ready_block = script[ready_start:ready_end]

    assert '"$PYTHON_BIN" - "$json_file"' in ready_block
    assert "<<'PY'" in ready_block
    assert "python3 -c" not in ready_block
    assert "python -c" not in ready_block
    assert "'<unknown>'" in ready_block
    assert '"<missing>"' in ready_block
    assert '"<none>"' in ready_block


def test_script_resolves_usable_python_for_git_bash_on_windows() -> None:
    script = _deploy_script()

    assert "resolve_python_bin()" in script
    assert 'PYTHON_BIN="$(resolve_python_bin)"' in script
    assert "for candidate in python3 python; do" in script
    assert "Missing: usable python3 or python" in script


def test_health_poll_json_parsing_uses_shell_safe_helper() -> None:
    script = _deploy_script()
    poll_start = script.index("poll_health_url()")
    poll_end = script.index("print_manual_traffic_commands()", poll_start)
    poll_block = script[poll_start:poll_end]

    assert "json_field_from_stdin" in script
    assert "python3 -c" not in poll_block
    assert "python -c" not in poll_block
    assert "json_field_from_stdin status" in poll_block
    assert "json_field_from_stdin commit" in poll_block


def test_retired_ready_staged_revision_is_accepted_when_target_matches() -> None:
    script = _deploy_script()
    ready_start = script.index("revision_ready_state()")
    ready_end = script.index("wait_for_staged_revision_ready()", ready_start)
    ready_block = script[ready_start:ready_end]

    assert 'ready_status == "True"' in ready_block
    assert "Active" not in ready_block
    assert "Retired" not in ready_block
    assert "image and commit metadata matched" in ready_block


def test_staged_revision_ready_false_surfaces_condition_message() -> None:
    script = _deploy_script()
    ready_start = script.index("revision_ready_state()")
    ready_end = script.index("wait_for_staged_revision_ready()", ready_start)
    ready_block = script[ready_start:ready_end]

    assert 'ready_status == "False"' in ready_block
    assert "ready_reason" in ready_block
    assert "ready_message" in ready_block
    assert "is not ready" in ready_block


def test_staged_revision_image_digest_and_commit_metadata_are_verified() -> None:
    script = _deploy_script()
    ready_start = script.index("revision_ready_state()")
    ready_end = script.index("wait_for_staged_revision_ready()", ready_start)
    ready_block = script[ready_start:ready_end]

    assert "image mismatch" in ready_block
    assert "commit metadata mismatch" in ready_block
    assert "image_digest" in ready_block
    assert "image_digests" in ready_block
    assert "extract_digest" in ready_block
    assert "expected_sha" in ready_block
    assert "serving.knative.dev/service" in ready_block


def test_deploy_script_accepts_cloud_run_platform_digest_from_manifest_list() -> None:
    script = _deploy_script()
    ready_start = script.index("revision_ready_state()")
    ready_end = script.index("wait_for_staged_revision_ready()", ready_start)
    ready_block = script[ready_start:ready_end]

    assert "image_acceptable_digests()" in script
    assert "docker buildx imagetools inspect" in script
    assert 'manifest.get("manifests"' in script
    assert "candidate_digest in image_digests" in ready_block
    assert "digest(s)" in ready_block
    assert 'API_IMAGE="${API_IMAGE%:*}@$API_IMAGE_DIGEST"' in script
    assert 'UI_IMAGE="${UI_IMAGE%:*}@$UI_IMAGE_DIGEST"' in script


@pytest.mark.parametrize("case", ["index", "manifest", "missing", "ambiguous", "transport"])
def test_manifest_resolution_pins_only_the_verified_platform(tmp_path: Path, case: str) -> None:
    git_bash = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"
    bash = str(git_bash) if os.name == "nt" and git_bash.is_file() else shutil.which("bash")
    assert bash is not None
    script = _deploy_script()
    helper = script[script.index("image_acceptable_digests()") : script.index("require_image_digest()")]
    index_type = "application/vnd.oci.image.index.v1+json"
    manifest_type = "application/vnd.oci.image.manifest.v1+json"
    root_digest, amd64_digest, arm_digest, attestation = ("sha256:" + c * 64 for c in "abcd")
    candidates = [
        {"mediaType": manifest_type, "platform": {"os": os_name, "architecture": arch}, "digest": digest}
        for os_name, arch, digest in (
            ("linux", "amd64", amd64_digest),
            ("linux", "arm64", arm_digest),
            ("unknown", "unknown", attestation),
        )
    ]
    payload = {"schemaVersion": 2, "mediaType": index_type, "manifests": candidates}
    if case == "manifest":
        payload = {"schemaVersion": 2, "mediaType": manifest_type, "config": {"digest": root_digest}, "layers": []}
    elif case == "missing":
        payload["manifests"] = candidates[1:]
    elif case == "ambiguous":
        payload["manifests"] = [*candidates, candidates[0]]
    (tmp_path / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    path = tmp_path / "resolve.sh"
    path.write_text(
        """set -eu
image_digest() { printf '%s\\n' "$ROOT_DIGEST"; }
docker() {
  [[ "$*" = "buildx imagetools inspect registry.example/agenticorg@$ROOT_DIGEST --raw" ]] || exit 97
  [[ "$CASE" != transport ]] || return 98
  cat manifest.json
}
"""
        + helper
        + 'image_acceptable_digests "registry.example/agenticorg:tested"\n',
        encoding="utf-8",
    )
    result = subprocess.run(  # noqa: S603
        [bash, path.name],
        cwd=tmp_path,
        env={**os.environ, "ROOT_DIGEST": root_digest, "PYTHON_BIN": sys.executable.replace("\\", "/"), "CASE": case},
        capture_output=True,
        text=True,
        check=False,
    )
    if case in {"index", "manifest"}:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == (amd64_digest if case == "index" else root_digest)
    else:
        assert result.returncode != 0
        assert not result.stdout


def test_deploy_script_supports_noninteractive_yes_confirmation() -> None:
    script = _deploy_script()

    assert "-y, --yes" in script
    assert "ASSUME_YES" in script
    assert "-y|--yes) ASSUME_YES=1" in script
    assert "read -rp" in script
    assert "confirm=\"${confirm//$'\\r'/}\"" in script


def test_dry_run_reports_planned_traffic_changes() -> None:
    script = _deploy_script()

    assert "[dry-run] would update $API_SERVICE image/env with --no-traffic" in script
    assert "[dry-run] would route API traffic 100% to $API_NEW_REVISION" in script
    assert "[dry-run] would stage and route UI traffic 100% to $UI_NEW_REVISION only after API health passes" in script
    assert (
        "[dry-run] would check staged API/UI readiness from revision objects, not service latestReadyRevisionName"
        in script
    )


def test_traffic_modes_are_explicit_and_preserve_reports_not_deployed() -> None:
    script = _deploy_script()

    assert "--traffic <mode>" in script
    assert "latest|preserve|manual" in script
    assert "NOT DEPLOYED: --traffic preserve staged revisions" in script
    assert "NOT DEPLOYED: --traffic manual staged revisions" in script
    assert "print_manual_traffic_commands" in script


def test_normal_mode_routes_traffic_to_captured_target_revisions() -> None:
    script = _deploy_script()

    assert 'move_traffic_to_revision "$API_SERVICE" "$API_NEW_REVISION"' in script
    assert 'move_traffic_to_revision "$UI_SERVICE" "$UI_NEW_REVISION"' in script
    assert '--to-revisions="$revision=100"' in script
    assert "DEPLOYED: API=$API_NEW_REVISION UI=$UI_NEW_REVISION" in script


def test_api_failure_rolls_back_ui_traffic_plan() -> None:
    script = _deploy_script()
    failure_start = script.index('if ! poll_health_url "$HEALTH_URL"')
    failure_end = script.index('if ! move_traffic_to_revision "$UI_SERVICE"', failure_start)
    failure_block = script[failure_start:failure_end]

    assert 'rollback_service_traffic "$API_SERVICE" "$PREVIOUS_API_TRAFFIC_SPEC"' in failure_block
    assert 'rollback_service_traffic "$UI_SERVICE" "$PREVIOUS_UI_TRAFFIC_SPEC"' in failure_block


def test_ui_is_staged_only_after_api_public_health_in_latest_mode() -> None:
    script = _deploy_script()

    api_stage = script.index('update_service_no_traffic API_NEW_REVISION "$API_SERVICE"')
    public_health = script.index('poll_health_url "$HEALTH_URL" "public API" 30')
    ui_stage = script.index('update_service_no_traffic UI_NEW_REVISION "$UI_SERVICE"', public_health)
    ui_traffic = script.index('move_traffic_to_revision "$UI_SERVICE" "$UI_NEW_REVISION"')

    assert api_stage < public_health < ui_stage < ui_traffic


def test_script_refuses_success_when_public_health_reports_old_sha() -> None:
    script = _deploy_script()

    assert 'poll_health_url "$HEALTH_URL" "public API" 30' in script
    assert "health did not converge to $SHORT_SHA" in script
    assert "commit=${commit:-?} (want $SHORT_SHA)" in script
    assert script.index('poll_health_url "$HEALTH_URL" "public API" 30') < script.index(
        "DEPLOYED: API=$API_NEW_REVISION"
    )


_FAKE_GCLOUD = """#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_GCLOUD_LOG"
case "$*" in
  *"run services describe"*"--format=json"*)
    printf '{"status":{"traffic":[{"revisionName":"fake-00001","percent":100}],'
    printf '"latestReadyRevisionName":"fake-00001"}}\n'
    ;;
  *"run services describe"*) echo "fake-00001" ;;
  *) echo "fake gcloud refuses: $*" >&2; exit 97 ;;
esac
"""

_REFUSING_TOOL = """#!/usr/bin/env bash
echo "fake tool refuses: $*" >&2
exit 97
"""


def _dry_run_plan(
    tmp_path: Path, overrides: dict[str, str | None], traffic: str = "latest"
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the real script with --dry-run against stub gcloud/docker/curl.

    The stubs answer read-only ``services describe`` calls and refuse anything
    else; the gcloud config dir and project are throwaway values, so nothing
    can reach a real Cloud Run project.
    """
    git_bash = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"
    bash = str(git_bash) if os.name == "nt" and git_bash.is_file() else shutil.which("bash")
    assert bash is not None
    git_exe = shutil.which("git")
    assert git_exe is not None

    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output([git_exe, *args], cwd=checkout, text=True).strip()  # noqa: S603

    git("init", "-q")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release-test@example.invalid")
    (checkout / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "-qm", "baseline")
    sha = git("rev-parse", "HEAD")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name, body in (("gcloud", _FAKE_GCLOUD), ("docker", _REFUSING_TOOL), ("curl", _REFUSING_TOOL)):
        tool = fake_bin / name
        tool.write_text(body, encoding="utf-8", newline="\n")
        tool.chmod(0o755)
    gcloud_log = tmp_path / "gcloud.log"
    gcloud_log.touch()
    gcloud_config = tmp_path / "gcloud-config"
    gcloud_config.mkdir()

    env = {k: v for k, v in os.environ.items() if k not in {"WORKER_SERVICE", "BEAT_SERVICE"}}
    env.update(
        {
            "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_GCLOUD_LOG": gcloud_log.as_posix(),
            "CLOUDSDK_CONFIG": gcloud_config.as_posix(),
            "GCP_PROJECT_ID": "dry-run-test-project",
            "PYTHON_BIN": Path(sys.executable).as_posix(),
        }
    )
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value

    result = subprocess.run(  # noqa: S603
        [
            bash,
            (REPO_ROOT / "scripts" / "deploy_cloud_run.sh").as_posix(),
            "--dry-run",
            "--skip-build",
            "--sha",
            sha,
            "--traffic",
            traffic,
        ],
        cwd=checkout,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=120,
    )
    return result, gcloud_log.read_text(encoding="utf-8")


_BACKGROUND_SERVICES = {
    "BEAT_SERVICE": ("agenticorg-beat", "beat svc    :"),
    "WORKER_SERVICE": ("agenticorg-worker", "worker svc  :"),
}


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    ("skipped", "traffic"),
    [
        ((), "latest"),
        (("BEAT_SERVICE",), "manual"),
        (("WORKER_SERVICE",), "manual"),
        (("BEAT_SERVICE", "WORKER_SERVICE"), "latest"),
    ],
)
def test_dry_run_plan_skips_background_services_set_to_empty(
    tmp_path: Path, skipped: tuple[str, ...], traffic: str
) -> None:
    """Unset rolls the default worker/beat; an empty value skips every step for it."""
    overrides: dict[str, str | None] = {var: ("" if var in skipped else None) for var in _BACKGROUND_SERVICES}
    result, gcloud_calls = _dry_run_plan(tmp_path, overrides, traffic=traffic)

    assert result.returncode == 0, result.stderr
    for variable, (default_name, plan_label) in _BACKGROUND_SERVICES.items():
        if variable in skipped:
            assert f"{plan_label} <skipped>" in result.stdout
            assert default_name not in result.stdout
            assert default_name not in gcloud_calls
        else:
            assert f"{plan_label} {default_name}" in result.stdout
            assert f"[dry-run] would update {default_name} to " in result.stdout
            assert f"run services describe {default_name} " in gcloud_calls
            if traffic == "manual":
                assert f'gcloud run services update "{default_name}"' in result.stdout


def test_resilience_and_agent_os_deploy_flags_preserve_unset_validate_and_apply() -> None:
    """Validated DEPLOY_* switches preserve env when unset, apply to API+worker, and reject invalid values."""
    script = _deploy_script()
    block = script[
        script.index("# Optional Wave 2/4 resilience and Wave 3-6 Agent OS switches:") : script.index(
            "# End optional resilience and Agent OS rollout switches."
        )
    ]
    git_bash = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"
    bash = str(git_bash) if os.name == "nt" and git_bash.is_file() else shutil.which("bash")
    assert bash is not None

    def run_block(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("DEPLOY_")}
        env.update(extra_env)
        return subprocess.run(  # noqa: S603
            [
                bash,
                "-c",
                "API_UPDATE_ENV_VARS=api; BACKGROUND_UPDATE_ENV_VARS=worker\n"
                + block
                + '\nprintf "%s\\n%s\\n" "$API_UPDATE_ENV_VARS" "$BACKGROUND_UPDATE_ENV_VARS"',
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    # Unset preserves existing Cloud Run service configuration untouched.
    preserved = run_block({})
    assert preserved.returncode == 0, preserved.stderr
    assert preserved.stdout == "api\nworker\n"

    # Valid true/false values apply consistently to both API and worker env vars.
    applied = run_block(
        {
            "DEPLOY_TOOL_TIMEOUT_ENFORCE": "true",
            "DEPLOY_CIRCUIT_BREAKER": "true",
            "DEPLOY_HYBRID_ASYNC_RUNS": "true",
            "DEPLOY_TWILIO_ASYNC_WEBHOOK": "true",
            "DEPLOY_COGNITIVE_MEMORY_HYBRID": "true",
            "DEPLOY_LIVE_COST_CIRCUIT_BREAKER": "false",
            "DEPLOY_BYOK_DISABLE_DEK_CACHE": "true",
            "DEPLOY_CREDENTIAL_BROKER": "true",
            "DEPLOY_PLATFORM_KEK": (
                "projects/example-proj/locations/asia-south1/keyRings/agenticorg/cryptoKeys/platform-kek"
            ),
        }
    )
    assert applied.returncode == 0, applied.stderr
    api_line, worker_line = applied.stdout.splitlines()
    for line in (api_line, worker_line):
        assert "AGENTICORG_TOOL_TIMEOUT_ENFORCE_ENABLED=true" in line
        assert "AGENTICORG_CIRCUIT_BREAKER_ENABLED=true" in line
        assert "AGENTICORG_HYBRID_ASYNC_RUNS_ENABLED=true" in line
        assert "AGENTICORG_TWILIO_ASYNC_WEBHOOK_ENABLED=true" in line
        assert "AGENTICORG_COGNITIVE_MEMORY_HYBRID_ENABLED=true" in line
        assert "AGENTICORG_LIVE_COST_CIRCUIT_BREAKER_ENABLED=false" in line
        assert "AGENTICORG_BYOK_DISABLE_DEK_CACHE=true" in line
        assert "AGENTICORG_CREDENTIAL_BROKER_ENABLED=true" in line
        assert (
            "AGENTICORG_PLATFORM_KEK=projects/example-proj/locations/asia-south1/"
            "keyRings/agenticorg/cryptoKeys/platform-kek"
        ) in line

    # Invalid values fail closed before touching any Cloud Run service.
    rejected = run_block({"DEPLOY_HYBRID_ASYNC_RUNS": "yes,INJECTED=true"})
    assert rejected.returncode == 1
    assert "DEPLOY_HYBRID_ASYNC_RUNS must be true or false" in rejected.stderr

    rejected_kek = run_block({"DEPLOY_PLATFORM_KEK": "not-a-kms-key,INJECTED=1"})
    assert rejected_kek.returncode == 1
    assert "DEPLOY_PLATFORM_KEK must be a valid Cloud KMS CryptoKey resource name" in rejected_kek.stderr


def test_deploy_workflow_enables_production_safe_flags_and_excludes_unsafe_flags() -> None:
    """Production deploy workflow enables resilience/Agent OS switches and never turns on demo/live-money flags."""
    import yaml

    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8"))
    rollout_step = next(
        s
        for s in workflow["jobs"]["deploy-production"]["steps"]
        if s.get("name") == "Roll out Cloud Run production release"
    )
    env = rollout_step["env"]
    for key in (
        "DEPLOY_DB_SESSION_TIMEOUTS",
        "DEPLOY_DURABLE_WORKFLOW_DISPATCH",
        "DEPLOY_STREAMING_REDIS_REPLAY",
        "DEPLOY_TOOL_TIMEOUT_ENFORCE",
        "DEPLOY_CIRCUIT_BREAKER",
        "DEPLOY_HYBRID_ASYNC_RUNS",
        "DEPLOY_TWILIO_ASYNC_WEBHOOK",
        "DEPLOY_CHANNEL_MEDIA",
        "DEPLOY_CODE_SANDBOX",
        "DEPLOY_AGENTIC_BROWSER",
        "DEPLOY_DYNAMIC_TOOL_SEARCH",
        "DEPLOY_RAG_VLM_CAPTIONING",
        "DEPLOY_RAG_CROSS_ENCODER_RERANK",
        "DEPLOY_CUSTOM_HTTP_TOOLS",
        "DEPLOY_COGNITIVE_MEMORY_HYBRID",
        "DEPLOY_MEMORY_REFLECTOR",
        "DEPLOY_CONTEXT_COMPACTION",
        "DEPLOY_AGENT_SWARM_DELEGATION",
        "DEPLOY_WORKFLOW_PARALLEL_WAVEFRONTS",
        "DEPLOY_A2A_STREAMING",
        "DEPLOY_MCP_STREAMABLE_HTTP",
        "DEPLOY_SEMANTIC_GUARDRAILS",
        "DEPLOY_TRACE_PAYLOAD_VAULT",
        "DEPLOY_LIVE_COST_CIRCUIT_BREAKER",
        "DEPLOY_BYOK_DISABLE_DEK_CACHE",
        "DEPLOY_CREDENTIAL_BROKER",
    ):
        assert env.get(key) == "true", f"Expected {key}=true in deploy.yml"
    assert env.get("DEPLOY_LANGGRAPH_CHECKPOINTER") == "postgres"
    for forbidden in (
        "AGENTICORG_OACP_DEMO_MERCHANT_ENABLED",
        "PLURAL_PINE_LIVE_EXECUTION_ENABLED",
        "AGENTICORG_MEDIA_MALWARE_SCAN_ENABLED",
        "AGENTICORG_LIVEKIT_SIP_ENABLED",
        "DEPLOY_REQUIRE_KMS_ENVELOPE",
        "DEPLOY_CRYPTO_REQUIRE_AAD",
        "DEPLOY_BYOK_STRICT_KEK_MATCH",
    ):
        assert forbidden not in env

