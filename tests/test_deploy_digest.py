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


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_help_clarifies_previous_digest_schema_pin():
    res = subprocess.run([BASH, str(SCRIPT), "--help"], capture_output=True, text=True, check=False)
    assert res.returncode == 2
    assert "--previous-digest" in res.stderr
    assert "schema" in res.stderr.lower()
    assert "PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER" in res.stderr


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_tier0_rollback_swaps_on_matching_schema_and_fails_closed_on_forward_schema(tmp_path):
    """Tier 0 rollback succeeds via api-next when schema matches, and fails closed before swap if DB moved forward."""
    # Case 1: DB schema matches rollback digest -> clean api-next swap and state file update.
    match_dir = tmp_path / "matching"
    match_dir.mkdir()
    compose_file, state_file, smoke_script, log_file, env = _setup_sandbox(
        match_dir,
        prior_digest=TARGET_DIGEST,
        prior_schema_rev="0148_current",
        rev_before="0148_current",
        rev_after="0148_current",
        repo_digests_override=f"{REPO}@{PRIOR_DIGEST}",
    )
    res_ok = subprocess.run(
        [
            BASH,
            str(SCRIPT),
            "--digest",
            f"{REPO}@{PRIOR_DIGEST}",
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
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stderr + res_ok.stdout
    assert state_file.read_text(encoding="utf-8").strip() == f"{PRIOR_DIGEST} 0148_current"
    calls = log_file.read_text(encoding="utf-8")
    assert "--profile swap up" in calls
    assert f"[APP={TARGET_HEX} SWAP={PRIOR_HEX}]" in calls

    # Case 2: DB schema moved forward incompatibly -> check-migrations fails closed before touching live services.
    incompat_dir = tmp_path / "incompatible"
    incompat_dir.mkdir()
    compose_file2, state_file2, _smoke2, log_file2, env2 = _setup_sandbox(
        incompat_dir,
        prior_digest=TARGET_DIGEST,
        prior_schema_rev="0149_newer",
        rev_before="0149_newer",
        rev_after="0149_newer",
        fail_on="check-migrations",
        repo_digests_override=f"{REPO}@{PRIOR_DIGEST}",
    )
    res_fail = subprocess.run(
        [
            BASH,
            str(SCRIPT),
            "--digest",
            f"{REPO}@{PRIOR_DIGEST}",
            "--compose-file",
            str(compose_file2),
            "--state-file",
            str(state_file2),
        ],
        env=env2,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode != 0
    assert state_file2.read_text(encoding="utf-8").strip() == f"{TARGET_DIGEST} 0149_newer"
    calls2 = log_file2.read_text(encoding="utf-8")
    assert "check-migrations" in calls2
    assert "api-next" not in calls2
    assert " up -d " not in calls2


def test_release_workflow_contracts_and_security_hygiene():
    workflow_files = sorted(p.name for p in WORKFLOWS_DIR.glob("*.yml"))
    assert workflow_files == ["ci.yml", "dependency-review.yml", "release.yml"]

    raw_release = RELEASE_WORKFLOW.read_bytes()
    assert b"\r" not in raw_release, "release.yml must use LF line endings"
    data = yaml.safe_load(raw_release.decode("utf-8"))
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
    assert "skip_deploy" in dispatch_inputs
    assert "promote_production" in dispatch_inputs
    assert "rollback_digest" in dispatch_inputs
    assert dispatch_inputs["rollback_digest"]["type"] == "string"
    assert dispatch_inputs["rollback_digest"]["required"] is False
    assert dispatch_inputs["rollback_digest"]["default"] == ""

    assert data["permissions"] == {"contents": "read"}

    jobs = data["jobs"]
    assert list(jobs.keys()) == [
        "plan-release",
        "build-and-publish",
        "deploy-staging",
        "deploy-production",
        "record-lkgr",
    ]

    # 1. plan-release: red-main fail-closed gate, rollback_digest validation & GHCR inspect, change-aware skip
    plan_job = jobs["plan-release"]
    assert "github.event.workflow_run.conclusion == 'success'" in plan_job["if"]
    assert "github.sha == github.event.workflow_run.head_sha" in plan_job["if"]
    assert plan_job["runs-on"] == "ubuntu-24.04"
    assert plan_job["permissions"] == {"contents": "read", "packages": "read"}
    plan_scripts = "\n".join(step.get("run", "") for step in plan_job["steps"])
    assert "^sha256:[0-9a-f]{64}$" in plan_scripts
    assert "docker buildx imagetools inspect" in plan_scripts
    assert "scripts/ci_change_scope.py" in plan_scripts
    assert "scripts/ci_lkgr_revert.py lkgr-check" in plan_scripts
    assert 'mode="skip_build"' in plan_scripts
    assert 'mode="rollback"' in plan_scripts
    plan_step = next(step for step in plan_job["steps"] if step.get("id") == "plan")
    assert plan_step["env"]["PRIOR_LKGR_JSON"] == "${{ vars.SHIFTEZ_LKGR_STATE }}"

    # 2. build-and-publish: depends on plan-release mode=build, preserves red-main gate & vX.Y.(Z+1) tag check
    build_job = jobs["build-and-publish"]
    assert build_job["needs"] == ["plan-release"]
    assert "needs.plan-release.outputs.mode == 'build'" in build_job["if"]
    assert "github.event.workflow_run.conclusion == 'success'" in build_job["if"]
    assert "github.sha == github.event.workflow_run.head_sha" in build_job["if"]
    assert build_job["runs-on"] == "ubuntu-24.04"
    checkout_step = build_job["steps"][0]
    assert checkout_step["with"]["ref"] == "${{ github.sha }}"
    tag_step = next(step for step in build_job["steps"] if step.get("name") == "Verify tag matches app version")
    assert "apps.api.version" in tag_step["run"]
    assert tag_step["if"] == "startsWith(github.ref, 'refs/tags/v')"

    # 3. deploy-staging: exact digest routing for both build and Tier 0 rollback modes
    stg_job = jobs["deploy-staging"]
    assert stg_job["needs"] == ["plan-release", "build-and-publish"]
    assert "!cancelled()" in stg_job["if"]
    assert "needs.plan-release.outputs.mode == 'build' && needs.build-and-publish.result == 'success'" in stg_job["if"]
    assert "needs.plan-release.outputs.mode == 'rollback' && needs.build-and-publish.result == 'skipped'" in stg_job["if"]
    assert stg_job["environment"] == "stg"
    assert stg_job["runs-on"] == "ubuntu-24.04"
    stg_deploy_step = next(step for step in stg_job["steps"] if "run" in step)
    assert "needs.plan-release.outputs.mode == 'rollback'" in stg_deploy_step["env"]["IMAGE_REF"]
    assert "needs.plan-release.outputs.mode == 'rollback'" in stg_deploy_step["env"]["DIGEST"]

    # 4. deploy-production: owner-approved prod environment, routes both build (tags/dispatch) & rollback + promote_production
    prod_job = jobs["deploy-production"]
    assert prod_job["needs"] == ["plan-release", "build-and-publish", "deploy-staging"]
    assert "!cancelled()" in prod_job["if"]
    assert "needs.deploy-staging.result == 'success'" in prod_job["if"]
    assert "needs.plan-release.outputs.mode == 'build' && needs.build-and-publish.result == 'success'" in prod_job["if"]
    assert "needs.plan-release.outputs.mode == 'rollback' && needs.build-and-publish.result == 'skipped'" in prod_job["if"]
    assert "startsWith(github.ref, 'refs/tags/v') && !contains(github.ref_name, '-rc.')" in prod_job["if"]
    assert "inputs.promote_production" in prod_job["if"]
    assert prod_job["environment"] == "prod"
    assert prod_job["runs-on"] == "ubuntu-24.04"
    prod_deploy_step = next(step for step in prod_job["steps"] if "run" in step)
    assert "needs.plan-release.outputs.mode == 'rollback'" in prod_deploy_step["env"]["IMAGE_REF"]
    assert "needs.plan-release.outputs.mode == 'rollback'" in prod_deploy_step["env"]["DIGEST"]

    # 5. record-lkgr: red-main fail-closed gate, runs after build+stg succeed OR skip_build skips both
    lkgr_job = jobs["record-lkgr"]
    assert lkgr_job["needs"] == ["plan-release", "build-and-publish", "deploy-staging"]
    assert lkgr_job["runs-on"] == "ubuntu-24.04"
    assert lkgr_job["permissions"] == {"contents": "read"}
    assert "!cancelled()" in lkgr_job["if"]
    assert "github.event_name == 'workflow_run'" in lkgr_job["if"]
    assert "github.event.workflow_run.conclusion == 'success'" in lkgr_job["if"]
    assert "github.event.workflow_run.head_branch == 'main'" in lkgr_job["if"]
    assert "github.sha == github.event.workflow_run.head_sha" in lkgr_job["if"]
    assert "needs.plan-release.outputs.mode == 'build'" in lkgr_job["if"]
    assert "needs.plan-release.outputs.mode == 'skip_build'" in lkgr_job["if"]
    lkgr_scripts = "\n".join(step.get("run", "") for step in lkgr_job["steps"])
    assert "scripts/ci_lkgr_revert.py" in lkgr_scripts
    assert "lkgr-advance" in lkgr_scripts
    assert "SHIFTEZ_LKGR_STATE" in lkgr_scripts
    upload_step = next(
        step for step in lkgr_job["steps"] if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert upload_step["with"]["name"] == "lkgr-state"
    assert upload_step["with"]["path"] == "lkgr-state.json"

    # Every action must be pinned to a full 40-char commit SHA, no run: block may interpolate ${{ }},
    # and every bash run: script must parse cleanly with bash -n.
    sha_pin_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?@[0-9a-f]{40}$")
    for job_name, job in jobs.items():
        assert job["runs-on"] == "ubuntu-24.04", f"Unexpected runner in {job_name}"
        for step in job["steps"]:
            if "uses" in step:
                assert sha_pin_re.fullmatch(step["uses"]), f"Unpinned action in {job_name}: {step['uses']}"
            if "run" in step:
                assert "${{" not in step["run"], f"Direct expression interpolation in {job_name} run step"
                if BASH:
                    syntax = subprocess.run(
                        [BASH, "-n"],
                        input=step["run"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert syntax.returncode == 0, f"Invalid bash syntax in {job_name}/{step.get('name')}: {syntax.stderr}"


def test_delivery_doc_covers_lkgr_schema_pinned_rollback_and_three_tier_runbook():
    delivery = (ROOT / "DELIVERY.md").read_text(encoding="utf-8")
    for required in (
        "SHIFTEZ_LKGR_STATE",
        "PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER",
        "3-Tier Hotfix & Emergency Rollback Runbook",
        "Tier 0",
        "rollback_digest",
        "Tier 1",
        "Tier 2",
        "release/vX.Y",
        "vX.Y.(Z+1)",
        "migrations/versions/",
    ):
        assert required in delivery, f"Expected {required!r} in DELIVERY.md"


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_release_workflow_plan_and_record_lkgr_scripts_execute_end_to_end(tmp_path):
    """Execute the actual plan-release and record-lkgr bash steps in a synthetic repo."""
    import json

    data = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    plan_script = next(s["run"] for s in data["jobs"]["plan-release"]["steps"] if s.get("id") == "plan")
    lkgr_script = next(s["run"] for s in data["jobs"]["record-lkgr"]["steps"] if s.get("id") == "lkgr")

    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Synthetic Tester",
        "GIT_AUTHOR_EMAIL": "tester@shiftez.invalid",
        "GIT_COMMITTER_NAME": "Synthetic Tester",
        "GIT_COMMITTER_EMAIL": "tester@shiftez.invalid",
    }

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=repo, env=git_env, text=True).strip()

    git("init", "-b", "main")
    (repo / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "ci_change_scope.py", repo / "scripts" / "ci_change_scope.py")
    shutil.copy2(ROOT / "scripts" / "ci_lkgr_revert.py", repo / "scripts" / "ci_lkgr_revert.py")
    (repo / "apps").mkdir()
    (repo / "apps" / "app.py").write_text("V = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("# v1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "initial commit")
    sha1 = git("rev-parse", "HEAD")

    # Docs-only commit
    (repo / "README.md").write_text("# v2 docs only\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-m", "docs only")
    sha2 = git("rev-parse", "HEAD")

    # Deployable commit
    (repo / "apps" / "app.py").write_text("V = 2\n", encoding="utf-8")
    git("add", "apps/app.py")
    git("commit", "-m", "deployable app change")
    sha3 = git("rev-parse", "HEAD")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "docker",
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == *"Manifest.Digest"* ]]; then
  printf '"%s"\\n' "{PRIOR_DIGEST}"
  exit 0
fi
if [[ "$*" == *"json .Image"* ]]; then
  printf '{{"config":{{"Labels":{{"org.opencontainers.image.revision":"%s"}}}}}}\\n' "{sha1}"
  exit 0
fi
exit 1
""",
    )
    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "IMAGE_NAME": REPO,
    }

    def run_bash(script: str, extra_env: dict[str, str], check: bool = True) -> tuple[subprocess.CompletedProcess[str], dict[str, str], str]:
        gh_out = tmp_path / "gh_out.txt"
        summary = tmp_path / "summary.md"
        gh_out.write_text("", encoding="utf-8")
        summary.write_text("", encoding="utf-8")
        env = {
            **base_env,
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_STEP_SUMMARY": str(summary),
            **extra_env,
        }
        proc = subprocess.run([BASH, "-c", script], cwd=repo, env=env, capture_output=True, text=True, check=False)
        if check:
            assert proc.returncode == 0, proc.stderr + proc.stdout
        kv = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
        return proc, kv, summary.read_text(encoding="utf-8")

    # 1. Unset SHIFTEZ_LKGR_STATE on workflow_run -> fail-closed mode=build
    git("checkout", "--quiet", sha1)
    _, kv1, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_run",
            "GITHUB_SHA": sha1,
            "EXPECTED_WORKFLOW_RUN_SHA": sha1,
            "ROLLBACK_DIGEST": "",
            "PRIOR_LKGR_JSON": "",
        },
    )
    assert kv1["mode"] == "build"
    assert kv1["deployable_changed"] == "true"
    assert kv1["lkgr_prior_valid"] == "false"

    # Record initial LKGR at sha1 / PRIOR_DIGEST
    run_bash(
        lkgr_script,
        {
            "CI_CONCLUSION": "success",
            "HEAD_BRANCH": "main",
            "COMMIT_SHA": sha1,
            "WORKFLOW_RUN_ID": "9001",
            "MODE": "build",
            "DEPLOYABLE_CHANGED": "true",
            "LKGR_PRIOR_VALID": "false",
            "PRIOR_LKGR_JSON": "",
            "BUILT_IMAGE_REF": f"{REPO}@{PRIOR_DIGEST}",
            "BUILT_DIGEST": PRIOR_DIGEST,
            "REUSED_IMAGE_REF": "",
            "REUSED_DIGEST": "",
        },
    )
    lkgr1_text = (repo / "lkgr-state.json").read_text(encoding="utf-8")
    lkgr1 = json.loads(lkgr1_text)
    assert lkgr1["commit_sha"] == sha1
    assert lkgr1["digest"] == PRIOR_DIGEST

    # 2. Docs-only green main commit (sha2) -> mode=skip_build & record-lkgr reuses PRIOR_DIGEST
    git("checkout", "--quiet", sha2)
    _, kv2, sum2 = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_run",
            "GITHUB_SHA": sha2,
            "EXPECTED_WORKFLOW_RUN_SHA": sha2,
            "ROLLBACK_DIGEST": "",
            "PRIOR_LKGR_JSON": lkgr1_text,
        },
    )
    assert kv2["mode"] == "skip_build"
    assert kv2["deployable_changed"] == "false"
    assert kv2["digest"] == PRIOR_DIGEST
    assert kv2["image_ref"] == f"{REPO}@{PRIOR_DIGEST}"
    assert "Change-Aware Release Skip" in sum2

    run_bash(
        lkgr_script,
        {
            "CI_CONCLUSION": "success",
            "HEAD_BRANCH": "main",
            "COMMIT_SHA": sha2,
            "WORKFLOW_RUN_ID": "9002",
            "MODE": "skip_build",
            "DEPLOYABLE_CHANGED": "false",
            "LKGR_PRIOR_VALID": "true",
            "PRIOR_LKGR_JSON": lkgr1_text,
            "BUILT_IMAGE_REF": "",
            "BUILT_DIGEST": "",
            "REUSED_IMAGE_REF": kv2["image_ref"],
            "REUSED_DIGEST": kv2["digest"],
        },
    )
    lkgr2_text = (repo / "lkgr-state.json").read_text(encoding="utf-8")
    lkgr2 = json.loads(lkgr2_text)
    assert lkgr2["commit_sha"] == sha2
    assert lkgr2["digest"] == PRIOR_DIGEST

    # 3. Deployable change (sha3) -> mode=build, record-lkgr advances digest & preserves previous_digest
    git("checkout", "--quiet", sha3)
    _, kv3, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_run",
            "GITHUB_SHA": sha3,
            "EXPECTED_WORKFLOW_RUN_SHA": sha3,
            "ROLLBACK_DIGEST": "",
            "PRIOR_LKGR_JSON": lkgr2_text,
        },
    )
    assert kv3["mode"] == "build"
    assert kv3["deployable_changed"] == "true"

    run_bash(
        lkgr_script,
        {
            "CI_CONCLUSION": "success",
            "HEAD_BRANCH": "main",
            "COMMIT_SHA": sha3,
            "WORKFLOW_RUN_ID": "9003",
            "MODE": "build",
            "DEPLOYABLE_CHANGED": "true",
            "LKGR_PRIOR_VALID": "true",
            "PRIOR_LKGR_JSON": lkgr2_text,
            "BUILT_IMAGE_REF": TARGET_REF,
            "BUILT_DIGEST": TARGET_DIGEST,
            "REUSED_IMAGE_REF": "",
            "REUSED_DIGEST": "",
        },
    )
    lkgr3 = json.loads((repo / "lkgr-state.json").read_text(encoding="utf-8"))
    assert lkgr3["commit_sha"] == sha3
    assert lkgr3["digest"] == TARGET_DIGEST
    assert lkgr3["previous_digest"] == PRIOR_DIGEST

    # 4. Tier 0 rollback via workflow_dispatch: malformed fails closed; valid routes exact verified digest + OCI rev
    bad_rb, _, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "EXPECTED_WORKFLOW_RUN_SHA": "",
            "ROLLBACK_DIGEST": "sha256:not-valid",
            "PRIOR_LKGR_JSON": lkgr2_text,
        },
        check=False,
    )
    assert bad_rb.returncode != 0
    assert "Invalid rollback_digest" in bad_rb.stderr

    _, kv_rb, sum_rb = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "EXPECTED_WORKFLOW_RUN_SHA": "",
            "ROLLBACK_DIGEST": PRIOR_DIGEST,
            "PRIOR_LKGR_JSON": lkgr2_text,
        },
    )
    assert kv_rb["mode"] == "rollback"
    assert kv_rb["digest"] == PRIOR_DIGEST
    assert kv_rb["image_ref"] == f"{REPO}@{PRIOR_DIGEST}"
    assert kv_rb["target_commit_sha"] == sha1
    assert kv_rb["checkout_sha"] == sha3
    assert "Tier 0 Instant Rollback Planned" in sum_rb
