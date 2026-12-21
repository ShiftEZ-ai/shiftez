"""Unit tests for scripts/deploy_digest.sh and .github/workflows/release.yml."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_digest.sh"
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
BASH = shutil.which("bash")

PRIOR_HEX = "1" * 64
TARGET_HEX = "2" * 64
PRIOR_DIGEST = f"sha256:{PRIOR_HEX}"
TARGET_DIGEST = f"sha256:{TARGET_HEX}"
REPO = "ghcr.io/shiftez-ai/shiftez"
TARGET_REF = f"{REPO}@{TARGET_DIGEST}"
COMMIT_SHA = "a" * 40


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


def _setup_sandbox(
    tmp_path: Path,
    *,
    prior_digest: str | None = PRIOR_DIGEST,
    prior_schema_rev: str | None = None,
    fail_on: str = "",
    unhealthy_service: str = "",
    curl_behavior: str = "always_200",
    smoke_exit: int = 0,
    rev_before: str = "0148_current",
    rev_after: str | None = None,
    repo_digests_override: str | None = None,
    revision_label_override: str | None = None,
    consume_stdin_on_run: bool = False,
) -> tuple[Path, Path, Path, Path, dict[str, str]]:
    """Create mocked docker, curl, compose file, state file, and smoke script."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    migrated_flag = tmp_path / "migrated.flag"
    compose_file = tmp_path / "compose.yml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    state_file = tmp_path / "active-digest"
    if prior_digest is not None:
        recorded_rev = rev_before if prior_schema_rev is None else prior_schema_rev
        if recorded_rev:
            state_file.write_text(f"{prior_digest} {recorded_rev}\n", encoding="utf-8")
        else:
            state_file.write_text(f"{prior_digest}\n", encoding="utf-8")

    smoke_script = tmp_path / "smoke.py"
    smoke_script.write_text(
        "import sys\n"
        f"open({str(log_file)!r}, 'a', encoding='utf-8').write('smoke ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        f"raise SystemExit({smoke_exit})\n",
        encoding="utf-8",
    )

    docker_mock = _write_executable(
        bin_dir / "docker",
        """#!/usr/bin/env bash
set -euo pipefail
printf 'docker [APP=%s SWAP=%s] %s\\n' "${APP_IMAGE_SHA256:-}" "${SWAP_IMAGE_SHA256:-}" "$*" >> "${MOCK_LOG}"

if [[ "${MOCK_CONSUME_STDIN:-0}" == "1" ]]; then
  cat >/dev/null
fi

cmd="${1:-}"
if [[ "${cmd}" == "pull" ]]; then
  [[ "${MOCK_FAIL_ON:-}" == "pull" ]] && exit 1
  exit 0
fi

if [[ "${cmd}" == "image" && "${2:-}" == "inspect" ]]; then
  [[ "${MOCK_FAIL_ON:-}" == "image_inspect" ]] && exit 1
  fmt="${4:-}"
  target="${5:-}"
  case "${fmt}" in
    *RepoDigests*)
      printf '%s\\n' "${MOCK_REPO_DIGESTS:-${target}}"
      ;;
    *org.opencontainers.image.revision*)
      printf '%s\\n' "${MOCK_REVISION_LABEL}"
      ;;
    '{{.Id}}')
      printf 'sha256:%s\\n' "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
      ;;
    *)
      exit 98
      ;;
  esac
  exit 0
fi

if [[ "${cmd}" == "inspect" ]]; then
  cid="${@: -1}"
  if [[ -n "${MOCK_UNHEALTHY_SERVICE:-}" && "${cid}" == "cid-${MOCK_UNHEALTHY_SERVICE}-${TARGET_HEX}" ]]; then
    printf 'unhealthy\\n'
    exit 0
  fi
  printf 'healthy\\n'
  exit 0
fi

if [[ "${cmd}" == "compose" ]]; then
  args="$*"
  if [[ "${args}" == *"check-migrations"* ]]; then
    [[ "${MOCK_FAIL_ON:-}" == "check-migrations" ]] && exit 1
    exit 0
  fi
  if [[ "${args}" == *"MigrationContext"* ]]; then
    if [[ -f "${MOCK_MIGRATED_FLAG}" ]]; then
      printf '%s\\n' "${MOCK_REV_AFTER}"
    else
      printf '%s\\n' "${MOCK_REV_BEFORE}"
    fi
    exit 0
  fi
  if [[ "${args}" == *"scripts/manage.py migrate"* ]]; then
    [[ "${MOCK_FAIL_ON:-}" == "migrate" ]] && exit 1
    touch "${MOCK_MIGRATED_FLAG}"
    exit 0
  fi
  if [[ "${args}" == *" ps -q "* ]]; then
    svc="${@: -1}"
    if [[ "${svc}" == "api-next" ]]; then
      printf 'cid-%s-%s\\n' "${svc}" "${SWAP_IMAGE_SHA256:-}"
    else
      printf 'cid-%s-%s\\n' "${svc}" "${APP_IMAGE_SHA256:-}"
    fi
    exit 0
  fi
  if [[ "${args}" == *" up "* && "${args}" == *" api-next"* ]]; then
    [[ "${MOCK_FAIL_ON:-}" == "api-next-up" ]] && exit 1
    exit 0
  fi
  if [[ "${args}" == *" up "* && "${args}" == *" api"* && "${args}" != *" worker"* ]]; then
    [[ "${MOCK_FAIL_ON:-}" == "api-up" ]] && exit 1
    exit 0
  fi
  if [[ "${args}" == *" up "* && "${args}" == *" worker"* && "${args}" != *" api "* ]]; then
    [[ "${MOCK_FAIL_ON:-}" == "worker-up" ]] && exit 1
    exit 0
  fi
  exit 0
fi

exit 0
""",
    )

    curl_mock = _write_executable(
        bin_dir / "curl",
        """#!/usr/bin/env bash
set -euo pipefail
printf 'curl [APP=%s] %s\\n' "${APP_IMAGE_SHA256:-}" "$*" >> "${MOCK_LOG}"
case "${MOCK_CURL_BEHAVIOR:-always_200}" in
  always_200)
    printf '200'
    exit 0
    ;;
  fail_on_target)
    if [[ "${APP_IMAGE_SHA256:-}" == "${TARGET_HEX}" ]]; then
      printf '503'
      exit 22
    fi
    printf '200'
    exit 0
    ;;
  always_fail)
    printf '503'
    exit 22
    ;;
esac
""",
    )

    env = {
        **os.environ,
        "DOCKER_BIN": str(docker_mock),
        "CURL_BIN": str(curl_mock),
        "PYTHON_BIN": sys.executable,
        "MOCK_LOG": str(log_file),
        "MOCK_MIGRATED_FLAG": str(migrated_flag),
        "MOCK_FAIL_ON": fail_on,
        "MOCK_UNHEALTHY_SERVICE": unhealthy_service,
        "MOCK_CURL_BEHAVIOR": curl_behavior,
        "MOCK_REV_BEFORE": rev_before,
        "MOCK_REV_AFTER": rev_before if rev_after is None else rev_after,
        "MOCK_REPO_DIGESTS": TARGET_REF if repo_digests_override is None else repo_digests_override,
        "MOCK_REVISION_LABEL": COMMIT_SHA if revision_label_override is None else revision_label_override,
        "MOCK_CONSUME_STDIN": "1" if consume_stdin_on_run else "0",
        "TARGET_HEX": TARGET_HEX,
        "DEPLOY_HEALTH_ATTEMPTS": "2",
        "DEPLOY_HEALTH_RETRY_SLEEP": "0",
    }
    return compose_file, state_file, smoke_script, log_file, env


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_syntax_and_no_private_literals():
    raw = SCRIPT.read_bytes()
    assert b"\r" not in raw, "deploy_digest.sh must use LF line endings"
    res = subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    text = SCRIPT.read_text(encoding="utf-8")
    assert "BEGIN " not in text and "PRIVATE KEY" not in text
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text), "No IPv4 literals belong in generic deploy script"


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_happy_path_zero_downtime_swap_and_smoke(tmp_path):
    compose_file, state_file, smoke_script, log_file, env = _setup_sandbox(tmp_path)
    res = subprocess.run(
        [
            BASH,
            str(SCRIPT),
            "--digest",
            TARGET_REF,
            "--compose-file",
            str(compose_file),
            "--project-name",
            "shiftez-stg",
            "--state-file",
            str(state_file),
            "--health-url",
            "https://staging.example.invalid/health/ready",
            "--expected-commit",
            COMMIT_SHA,
            "--smoke-base-url",
            "https://staging.example.invalid",
            "--smoke-script",
            str(smoke_script),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert state_file.read_text(encoding="utf-8").strip() == f"{TARGET_DIGEST} 0148_current"

    calls = log_file.read_text(encoding="utf-8").splitlines()
    idx_pull = next(i for i, line in enumerate(calls) if f"pull {TARGET_REF}" in line)
    idx_check = next(i for i, line in enumerate(calls) if "check-migrations" in line)
    idx_migrate = next(i for i, line in enumerate(calls) if "scripts/manage.py migrate" in line)
    idx_next_up = next(i for i, line in enumerate(calls) if "--profile swap up" in line and "api-next" in line)
    idx_api_up = next(i for i, line in enumerate(calls) if "up -d --no-deps --wait" in line and line.endswith(" api"))
    idx_next_stop = next(i for i, line in enumerate(calls) if "--profile swap stop api-next" in line)
    idx_next_rm = next(i for i, line in enumerate(calls) if "--profile swap rm -f api-next" in line)
    idx_worker_up = next(i for i, line in enumerate(calls) if "up -d --no-deps --wait" in line and line.endswith(" worker"))
    idx_curl = next(i for i, line in enumerate(calls) if line.startswith("curl "))
    idx_smoke = next(i for i, line in enumerate(calls) if line.startswith("smoke "))

    assert idx_pull < idx_check < idx_migrate < idx_next_up < idx_api_up < idx_next_stop < idx_next_rm < idx_worker_up < idx_curl < idx_smoke
    assert f"[APP={PRIOR_HEX} SWAP={TARGET_HEX}]" in calls[idx_next_up]
    assert f"[APP={TARGET_HEX} SWAP={TARGET_HEX}]" in calls[idx_api_up]
    assert f"[APP={TARGET_HEX} SWAP={TARGET_HEX}]" in calls[idx_worker_up]
    assert f"--expected-commit {COMMIT_SHA}" in calls[idx_smoke]


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_piped_via_bash_s_survives_docker_consuming_stdin(tmp_path):
    """Regression test for P0-1: ssh ... bash -s -- ... < scripts/deploy_digest.sh."""
    compose_file, state_file, smoke_script, log_file, env = _setup_sandbox(
        tmp_path,
        consume_stdin_on_run=True,
    )
    res = subprocess.run(
        [
            BASH,
            "-s",
            "--",
            "--digest",
            TARGET_REF,
            "--compose-file",
            str(compose_file),
            "--state-file",
            str(state_file),
            "--health-url",
            "https://staging.example.invalid/health/ready",
            "--expected-commit",
            COMMIT_SHA,
            "--smoke-base-url",
            "https://staging.example.invalid",
            "--smoke-script",
            str(smoke_script),
        ],
        input=SCRIPT.read_text(encoding="utf-8"),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert state_file.read_text(encoding="utf-8").strip() == f"{TARGET_DIGEST} 0148_current"
    calls = log_file.read_text(encoding="utf-8")
    for expected in (
        "check-migrations",
        "scripts/manage.py migrate",
        "--profile swap up",
        "api-next",
        " worker",
        "curl ",
        "smoke ",
    ):
        assert expected in calls, f"Expected step {expected!r} to execute when piped into bash -s"


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("fail_step", ["check-migrations", "migrate"])
def test_deploy_digest_pre_swap_migration_failure_leaves_running_services_untouched(tmp_path, fail_step):
    compose_file, state_file, _smoke_script, log_file, env = _setup_sandbox(tmp_path, fail_on=fail_step)
    res = subprocess.run(
        [
            BASH,
            str(SCRIPT),
            "--digest",
            TARGET_REF,
            "--compose-file",
            str(compose_file),
            "--state-file",
            str(state_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert state_file.read_text(encoding="utf-8").strip() == f"{PRIOR_DIGEST} 0148_current"
    calls = log_file.read_text(encoding="utf-8")
    assert "api-next" not in calls
    assert " up -d " not in calls


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    ("sandbox_kwargs", "expected_reason"),
    [
        ({"fail_on": "api-next-up"}, "api-next startup failed"),
        ({"unhealthy_service": "api-next"}, "api-next health check failed"),
        ({"unhealthy_service": "worker"}, "worker heartbeat health check failed"),
        ({"curl_behavior": "fail_on_target"}, "post-swap /health/ready probe failed"),
        ({"smoke_exit": 1}, "post-swap synthetic smoke gate failed"),
    ],
)
def test_deploy_digest_automatic_rollback_when_no_migration_applied(tmp_path, sandbox_kwargs, expected_reason):
    compose_file, state_file, smoke_script, log_file, env = _setup_sandbox(
        tmp_path,
        rev_before="0148_same",
        rev_after="0148_same",
        **sandbox_kwargs,
    )
    args = [
        BASH,
        str(SCRIPT),
        "--digest",
        TARGET_REF,
        "--compose-file",
        str(compose_file),
        "--state-file",
        str(state_file),
        "--health-url",
        "https://staging.example.invalid/health/ready",
    ]
    if "smoke_exit" in sandbox_kwargs:
        args.extend(
            [
                "--expected-commit",
                COMMIT_SHA,
                "--smoke-base-url",
                "https://staging.example.invalid",
                "--smoke-script",
                str(smoke_script),
            ]
        )
    res = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
    assert res.returncode != 0
    assert expected_reason in res.stderr
    assert f"automatic rollback to {PRIOR_DIGEST} succeeded" in res.stderr
    assert state_file.read_text(encoding="utf-8").strip() == f"{PRIOR_DIGEST} 0148_same"

    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert any("--profile swap stop api-next" in line for line in calls)
    assert any(
        f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and "up -d --no-deps --wait" in line and line.endswith("api worker")
        for line in calls
    )


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    ("sandbox_kwargs", "expected_reason"),
    [
        ({"unhealthy_service": "worker"}, "worker heartbeat health check failed"),
        ({"curl_behavior": "fail_on_target"}, "post-swap /health/ready probe failed"),
        ({"smoke_exit": 1}, "post-swap synthetic smoke gate failed"),
    ],
)
def test_deploy_digest_refuses_incompatible_rollback_after_migration_applied(tmp_path, sandbox_kwargs, expected_reason):
    """Regression test for P0-2: after alembic upgrades DB, prior image cannot pass /health/ready."""
    compose_file, state_file, smoke_script, log_file, env = _setup_sandbox(
        tmp_path,
        rev_before="0147_prev",
        rev_after="0148_next",
        **sandbox_kwargs,
    )
    args = [
        BASH,
        str(SCRIPT),
        "--digest",
        TARGET_REF,
        "--compose-file",
        str(compose_file),
        "--state-file",
        str(state_file),
        "--health-url",
        "https://staging.example.invalid/health/ready",
    ]
    if "smoke_exit" in sandbox_kwargs:
        args.extend(
            [
                "--expected-commit",
                COMMIT_SHA,
                "--smoke-base-url",
                "https://staging.example.invalid",
                "--smoke-script",
                str(smoke_script),
            ]
        )
    res = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
    assert res.returncode != 0
    assert "ROLL-FORWARD REQUIRED" in res.stderr
    assert "0147_prev -> 0148_next" in res.stderr
    assert expected_reason in res.stderr
    assert state_file.read_text(encoding="utf-8").strip() == f"{PRIOR_DIGEST} 0147_prev"

    calls = log_file.read_text(encoding="utf-8").splitlines()
    # Must clean up api-next, and must NOT roll api/worker back to PRIOR_HEX!
    assert any("--profile swap stop api-next" in line for line in calls)
    assert not any(
        f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and "up -d" in line
        for line in calls
    )


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_rerun_after_migrated_failure_still_refuses_incompatible_rollback(tmp_path):
    """Regression test for P0-2 Round 2: Run 1 migrates 0147->0148 and fails; Run 2 (0148==0148) must still refuse rollback to 0147."""
    compose_file, state_file, smoke_script, log_file, env = _setup_sandbox(
        tmp_path,
        prior_schema_rev="0147_prev",
        rev_before="0147_prev",
        rev_after="0148_next",
        smoke_exit=1,
    )
    args = [
        BASH,
        str(SCRIPT),
        "--digest",
        TARGET_REF,
        "--compose-file",
        str(compose_file),
        "--state-file",
        str(state_file),
        "--expected-commit",
        COMMIT_SHA,
        "--smoke-base-url",
        "https://staging.example.invalid",
        "--smoke-script",
        str(smoke_script),
    ]

    # Run 1: migrates 0147_prev -> 0148_next, then fails smoke -> refuses rollback.
    run1 = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
    assert run1.returncode != 0
    assert "ROLL-FORWARD REQUIRED" in run1.stderr
    assert state_file.read_text(encoding="utf-8").strip() == f"{PRIOR_DIGEST} 0147_prev"

    # Run 2: DB is already on 0148_next (migrated_flag exists, so SCHEMA_REV_BEFORE == SCHEMA_REV_AFTER == 0148_next).
    log_file.write_text("", encoding="utf-8")
    run2 = subprocess.run(args, env={**env, "MOCK_REV_BEFORE": "0148_next", "MOCK_REV_AFTER": "0148_next"}, capture_output=True, text=True, check=False)
    assert run2.returncode != 0
    assert "ROLL-FORWARD REQUIRED" in run2.stderr
    assert "0147_prev" in run2.stderr and "0148_next" in run2.stderr
    assert state_file.read_text(encoding="utf-8").strip() == f"{PRIOR_DIGEST} 0147_prev"
    run2_calls = log_file.read_text(encoding="utf-8").splitlines()
    assert not any(f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and "up -d" in line for line in run2_calls)


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_legacy_state_file_without_schema_rev_refuses_rollback(tmp_path):
    """Legacy single-token state file (no recorded schema rev) fails closed rather than guessing compatibility."""
    compose_file, state_file, _smoke_script, log_file, env = _setup_sandbox(
        tmp_path,
        prior_schema_rev="",
        rev_before="0148_same",
        rev_after="0148_same",
        unhealthy_service="worker",
    )
    res = subprocess.run(
        [BASH, str(SCRIPT), "--digest", TARGET_REF, "--compose-file", str(compose_file), "--state-file", str(state_file)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "ROLL-FORWARD REQUIRED" in res.stderr
    assert "<unknown>" in res.stderr
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert not any(f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and "up -d" in line for line in calls)


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_preserves_healthy_api_next_when_primary_api_fails_after_migration(tmp_path):
    """P1 hardening: when primary api fails after a migration, keep healthy api-next serving instead of tearing it down."""
    compose_file, state_file, _smoke_script, log_file, env = _setup_sandbox(
        tmp_path,
        prior_schema_rev="0147_prev",
        rev_before="0147_prev",
        rev_after="0148_next",
        fail_on="api-up",
    )
    res = subprocess.run(
        [BASH, str(SCRIPT), "--digest", TARGET_REF, "--compose-file", str(compose_file), "--state-file", str(state_file)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "ROLL-FORWARD REQUIRED" in res.stderr
    assert "Preserving healthy api-next" in res.stdout
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert not any("--profile swap stop api-next" in line for line in calls)
    assert not any("--profile swap rm -f api-next" in line for line in calls)
    assert not any(f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and "up -d" in line for line in calls)


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    ("sandbox_kwargs", "extra_args", "error_fragment"),
    [
        ({"repo_digests_override": f"{REPO}@sha256:{'9' * 64}"}, ["--digest", TARGET_REF], "RepoDigests"),
        (
            {"revision_label_override": "b" * 40},
            ["--digest", TARGET_REF, "--expected-commit", COMMIT_SHA],
            "OCI revision label",
        ),
    ],
)
def test_deploy_digest_verifies_repo_digest_and_oci_revision_before_migrations(
    tmp_path, sandbox_kwargs, extra_args, error_fragment
):
    compose_file, state_file, _smoke_script, log_file, env = _setup_sandbox(tmp_path, **sandbox_kwargs)
    res = subprocess.run(
        [BASH, str(SCRIPT), "--compose-file", str(compose_file), "--state-file", str(state_file), *extra_args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert error_fragment in res.stderr
    calls = log_file.read_text(encoding="utf-8")
    assert "check-migrations" not in calls
    assert "scripts/manage.py migrate" not in calls


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    ("extra_args", "error_fragment"),
    [
        (["--digest", "ghcr.io/shiftez-ai/shiftez:latest"], "sha256"),
        (["--digest", "sha256:short"], "Invalid target sha256"),
        (["--digest", TARGET_REF, "--expected-commit", "not-a-sha"], "40 lowercase hex"),
        (["--digest", TARGET_REF, "--confirm-destructive", "bad;rm -rf /"], "comma-separated migration IDs"),
    ],
)
def test_deploy_digest_rejects_invalid_inputs_before_docker(tmp_path, extra_args, error_fragment):
    compose_file, state_file, _smoke_script, log_file, env = _setup_sandbox(tmp_path)
    res = subprocess.run(
        [BASH, str(SCRIPT), "--compose-file", str(compose_file), "--state-file", str(state_file), *extra_args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert error_fragment in res.stderr
    assert not log_file.exists()


def test_release_workflow_contracts_and_security_hygiene():
    workflow_files = sorted(p.name for p in WORKFLOWS_DIR.glob("*.yml"))
    assert workflow_files == ["ci.yml", "dependency-review.yml", "release.yml"]

    data = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    # PyYAML parses top-level `on:` as boolean True under YAML 1.1.
    triggers = data.get("on", data.get(True))
    assert "workflow_run" in triggers
    assert triggers["workflow_run"]["workflows"] == ["CI"]
    assert triggers["workflow_run"]["types"] == ["completed"]
    assert triggers["workflow_run"]["branches"] == ["main"]
    assert triggers["push"]["tags"] == ["v*"]
    assert "workflow_dispatch" in triggers
    # P0-3: inputs.ref must not exist so workflow_dispatch cannot mismatch GITHUB_SHA provenance.
    dispatch_inputs = triggers["workflow_dispatch"].get("inputs", {})
    assert "ref" not in dispatch_inputs

    assert data["permissions"] == {"contents": "read"}

    jobs = data["jobs"]
    build_job = jobs["build-and-publish"]
    assert "github.event.workflow_run.conclusion == 'success'" in build_job["if"]
    assert "github.sha == github.event.workflow_run.head_sha" in build_job["if"]
    assert build_job["runs-on"] == "ubuntu-24.04"
    checkout_step = build_job["steps"][0]
    assert checkout_step["with"]["ref"] == "${{ github.sha }}"

    stg_job = jobs["deploy-staging"]
    assert stg_job["needs"] == ["build-and-publish"]
    assert stg_job["environment"] == "stg"
    assert stg_job["runs-on"] == "ubuntu-24.04"

    prod_job = jobs["deploy-production"]
    assert prod_job["needs"] == ["build-and-publish", "deploy-staging"]
    assert prod_job["environment"] == "prod"
    assert prod_job["runs-on"] == "ubuntu-24.04"

    # Every action must be pinned to a full 40-char commit SHA, and no run: block may interpolate ${{ }}.
    sha_pin_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?@[0-9a-f]{40}$")
    for job_name, job in jobs.items():
        for step in job["steps"]:
            if "uses" in step:
                assert sha_pin_re.fullmatch(step["uses"]), f"Unpinned action in {job_name}: {step['uses']}"
            if "run" in step:
                assert "${{" not in step["run"], f"Direct expression interpolation in {job_name} run step"
