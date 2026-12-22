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
REPO = "ghcr.io/shiftez-ai/shiftez-public"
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
  if [[ "$*" == *RestartCount* ]]; then
    # One inspection before the soak loop, then one per poll.
    seen="$(grep -c "RestartCount.* ${cid}\\$" "${MOCK_LOG}")"
    if [[ "${cid}" == "cid-${MOCK_SOAK_BAD_SERVICE:-none}-${TARGET_HEX}" ]] && (( seen >= 3 )); then
      printf '%s\\n' "${MOCK_SOAK_BAD_STATE}"
    else
      printf 'running healthy 4\\n'
    fi
    exit 0
  fi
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
if [[ "$*" == */health/service ]]; then
  printf '%s\\n%s' "${MOCK_SERVICE_BODY-}" "${MOCK_SERVICE_CODE:-200}"
  [[ "${MOCK_SERVICE_CODE:-200}" == "200" ]] || exit 22
  exit 0
fi
if [[ -n "${MOCK_READY_FAIL_CODE:-}" && "${APP_IMAGE_SHA256:-}" == "${TARGET_HEX}" ]]; then
  # Call 1 is the initial readiness probe and call 2 the first soak poll.
  if (( $(grep -c '^curl .*/health/ready$' "${MOCK_LOG}") >= 3 )); then
    printf '%s' "${MOCK_READY_FAIL_CODE}"
    exit 22
  fi
fi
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
        (["--digest", "ghcr.io/shiftez-ai/shiftez-public:latest"], "sha256"),
        (["--digest", "sha256:short"], "Invalid target sha256"),
        (["--digest", TARGET_REF, "--expected-commit", "not-a-sha"], "40 lowercase hex"),
        (["--digest", TARGET_REF, "--confirm-destructive", "bad;rm -rf /"], "comma-separated migration IDs"),
        *(
            (["--digest", TARGET_REF, "--soak-seconds", bad], "soak-seconds must be")
            for bad in ("", "-1", "30s", "1.5", "1801", "10000", "3 0", "a[$(id)]")
        ),
        *(
            (["--digest", TARGET_REF, "--soak-interval", bad], "soak-interval must be")
            for bad in ("", "0", "-5", "5s", "1000")
        ),
        (["--digest", TARGET_REF, "--service-health-url", "ftp://x.invalid"], "service-health-url must be"),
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


def _run_soak(tmp_path, *extra_args, mock_env=None, **sandbox_kwargs):
    compose_file, state_file, _smoke_script, log_file, env = _setup_sandbox(tmp_path, **sandbox_kwargs)
    res = subprocess.run(
        [
            BASH, str(SCRIPT),
            "--digest", TARGET_REF,
            "--compose-file", str(compose_file),
            "--state-file", str(state_file),
            "--health-url", "https://staging.example.invalid/health/ready",
            *extra_args,
        ],
        env={**env, "MOCK_SERVICE_BODY": '{"status":"ready"}', **(mock_env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return res, state_file.read_text(encoding="utf-8").strip(), log_file.read_text(encoding="utf-8").splitlines()


SERVICE_HEALTH_ARGS = ("--service-health-url", "https://staging.example.invalid/health/service")


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_soak_passes_after_sustained_health(tmp_path):
    # The leading zero must be read as decimal, not octal.
    res, state, calls = _run_soak(tmp_path, "--soak-seconds", "03", "--soak-interval", "1", *SERVICE_HEALTH_ARGS)
    assert res.returncode == 0, res.stderr + res.stdout
    assert "Soak check passed after 3s." in res.stdout
    assert state == f"{TARGET_DIGEST} 0148_current"
    ready = [line for line in calls if line.startswith("curl ") and line.endswith("/health/ready")]
    service = [line for line in calls if line.startswith("curl ") and line.endswith("/health/service")]
    assert len(service) >= 2
    assert len(ready) == len(service) + 1  # plus the initial readiness probe
    for name in ("api", "worker"):
        inspections = [line for line in calls if "RestartCount" in line and line.endswith(f"cid-{name}-{TARGET_HEX}")]
        assert len(inspections) == len(service) + 1  # plus the baseline


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("extra_args", [(), ("--soak-seconds", "0", *SERVICE_HEALTH_ARGS)])
def test_deploy_digest_soak_is_off_by_default(tmp_path, extra_args):
    res, state, calls = _run_soak(tmp_path, *extra_args)
    assert res.returncode == 0, res.stderr + res.stdout
    assert state == f"{TARGET_DIGEST} 0148_current"
    assert "soak check" not in res.stdout.lower()
    assert sum(line.startswith("curl ") for line in calls) == 1
    assert not any("RestartCount" in line for line in calls)


SOAK_FAILURES = [
    ({"MOCK_READY_FAIL_CODE": "500"}, "HTTP '500'"),
    ({"MOCK_READY_FAIL_CODE": "503"}, "HTTP '503'"),
    ({"MOCK_SOAK_BAD_SERVICE": "api", "MOCK_SOAK_BAD_STATE": "running healthy 5"}, "restarted or was replaced"),
    ({"MOCK_SOAK_BAD_SERVICE": "worker", "MOCK_SOAK_BAD_STATE": "running healthy 5"}, "restarted or was replaced"),
    ({"MOCK_SOAK_BAD_SERVICE": "worker", "MOCK_SOAK_BAD_STATE": "restarting unhealthy 4"}, "'worker' is not running and healthy"),
    ({"MOCK_SOAK_BAD_SERVICE": "api", "MOCK_SOAK_BAD_STATE": "running unhealthy 4"}, "'api' is not running and healthy"),
    ({"MOCK_SOAK_BAD_SERVICE": "api", "MOCK_SOAK_BAD_STATE": "exited none 4"}, "'api' is not running and healthy"),
    ({"MOCK_SERVICE_CODE": "503", "MOCK_SERVICE_BODY": ""}, "Service health URL probe failed (HTTP '503')"),
    ({"MOCK_SERVICE_BODY": '{"status":"unavailable"}'}, "did not report status 'ready'"),
    ({"MOCK_SERVICE_BODY": "<html>ok</html>"}, "did not report status 'ready'"),
]


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(("mock_env", "detail"), SOAK_FAILURES)
def test_deploy_digest_soak_failure_rolls_back_automatically(tmp_path, mock_env, detail):
    # The long window proves a failure ends the soak at once; the run itself times out at 60s.
    res, state, calls = _run_soak(
        tmp_path, "--soak-seconds", "1800", "--soak-interval", "1", *SERVICE_HEALTH_ARGS, mock_env=mock_env
    )
    assert res.returncode != 0
    assert detail in res.stdout + res.stderr
    assert "post-cutover soak check failed" in res.stderr
    assert f"automatic rollback to {PRIOR_DIGEST} succeeded" in res.stderr
    assert state == f"{PRIOR_DIGEST} 0148_current"
    assert any(f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and line.endswith("api worker") for line in calls)


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_deploy_digest_soak_failure_after_migration_requires_roll_forward(tmp_path):
    res, state, calls = _run_soak(
        tmp_path,
        "--soak-seconds", "1800", "--soak-interval", "1",
        mock_env={"MOCK_READY_FAIL_CODE": "503"},
        rev_before="0147_prev",
        rev_after="0148_next",
    )
    assert res.returncode != 0
    assert "ROLL-FORWARD REQUIRED" in res.stderr
    assert "post-cutover soak check failed" in res.stderr
    assert state == f"{PRIOR_DIGEST} 0147_prev"
    assert not any(f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and " up -d" in line for line in calls)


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
    release_text = raw_release.decode("utf-8")
    # P1 #1 regression guard: `&& 0 || 1` always evaluated to 1 in GitHub expressions because 0 is falsy.
    assert "&& 0 ||" not in release_text, "Falsy `&& 0 ||` expression is forbidden in release.yml"

    data = yaml.safe_load(release_text)
    # PyYAML parses top-level `on:` as boolean True under YAML 1.1.
    triggers = data.get("on", data.get(True))
    # A workflow_run release compared main's current head with the commit CI had verified, so it skipped every release
    # while pull requests merged faster than CI finished. ci.yml now calls this workflow for the commit it verified.
    assert set(triggers) == {"workflow_call", "push", "schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "17 */6 * * *"}]
    call_inputs = triggers["workflow_call"]["inputs"]
    assert {name: (spec["required"], spec["type"]) for name, spec in call_inputs.items()} == {
        "ci_run_id": (True, "string"),
        "ci_head_sha": (True, "string"),
    }
    assert "github.event.workflow_run" not in release_text
    # A called workflow sees its caller's event, so this comparison would never be true.
    assert "github.event_name == 'workflow_call'" not in release_text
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
    assert "rollback_target" in dispatch_inputs
    assert dispatch_inputs["rollback_target"]["type"] == "choice"
    assert dispatch_inputs["rollback_target"]["required"] is False
    assert dispatch_inputs["rollback_target"]["default"] == "stg"
    assert dispatch_inputs["rollback_target"]["options"] == ["stg", "prod", "dev", "all"]

    assert data["permissions"] == {"contents": "read"}

    jobs = data["jobs"]
    assert list(jobs.keys()) == [
        "plan-release",
        "build-and-publish",
        "deploy-dev",
        "deploy-staging",
        "deploy-production",
        "record-lkgr",
    ]

    # 1. plan-release: red-main fail-closed gate, fetch-depth: 0, rollback provenance verify, run_dev/stg/prod outputs
    plan_job = jobs["plan-release"]
    assert "github.ref == 'refs/heads/main'" in plan_job["if"]
    assert "github.sha == inputs.ci_head_sha" in plan_job["if"]
    assert plan_job["runs-on"] == "ubuntu-24.04"
    assert plan_job["permissions"] == {"contents": "read", "packages": "read", "attestations": "read"}
    plan_checkout = plan_job["steps"][0]
    assert plan_checkout["with"]["fetch-depth"] == 0
    for output_key in ("run_dev", "run_stg", "run_prod", "prior_lkgr_json"):
        assert output_key in plan_job["outputs"], f"Missing plan-release output {output_key}"
    plan_scripts = "\n".join(step.get("run", "") for step in plan_job["steps"])
    assert "^sha256:[0-9a-f]{64}$" in plan_scripts
    assert "docker buildx imagetools inspect" in plan_scripts
    assert 'gh attestation verify "oci://${IMAGE_NAME}@${ROLLBACK_DIGEST}" --repo "${GITHUB_REPOSITORY}"' in plan_scripts
    assert 'gh attestation verify "oci://${IMAGE_NAME}@${lkgr_prior_digest}" --repo "${GITHUB_REPOSITORY}"' in plan_scripts
    existing_digest = (
        "github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.rollback_digest != '')"
    )
    assert [step["if"] for step in plan_job["steps"] if step.get("uses", "").startswith("docker/")] == [existing_digest] * 2
    assert "2>/dev/null || true" not in plan_scripts, "OCI metadata inspection errors must not be swallowed"
    assert "scripts/ci_change_scope.py" in plan_scripts
    assert "scripts/ci_lkgr_revert.py lkgr-check" in plan_scripts
    assert 'mode="skip_build"' in plan_scripts
    assert 'mode="rollback"' in plan_scripts
    plan_step = next(step for step in plan_job["steps"] if step.get("id") == "plan")
    assert plan_step["env"]["PRIOR_LKGR_JSON"] == "${{ vars.SHIFTEZ_LKGR_STATE }}"
    assert plan_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "inputs.rollback_target" in plan_step["env"]["ROLLBACK_TARGET"]

    # 2. build-and-publish: depends on plan-release mode=build, preserves red-main gate & vX.Y.(Z+1) tag check
    build_job = jobs["build-and-publish"]
    assert build_job["needs"] == ["plan-release"]
    assert "needs.plan-release.outputs.mode == 'build'" in build_job["if"]
    assert "github.ref == 'refs/heads/main'" in build_job["if"]
    assert "github.sha == inputs.ci_head_sha" in build_job["if"]
    assert build_job["runs-on"] == "ubuntu-24.04"
    checkout_step = build_job["steps"][0]
    assert checkout_step["with"]["ref"] == "${{ github.sha }}"
    tag_step = next(step for step in build_job["steps"] if step.get("name") == "Verify tag matches app version")
    assert "apps.api.version" in tag_step["run"]
    assert tag_step["if"] == "startsWith(github.ref, 'refs/tags/v')"

    # 3. deploy-dev: exact digest routing for dev environment, skipped on v* tags and non-dev rollbacks
    dev_job = jobs["deploy-dev"]
    assert dev_job["needs"] == ["plan-release", "build-and-publish"]
    assert "always()" in dev_job["if"]
    assert "!cancelled()" in dev_job["if"]
    assert "needs.plan-release.result == 'success'" in dev_job["if"]
    assert "needs.plan-release.outputs.run_dev == 'true'" in dev_job["if"]
    assert "needs.plan-release.outputs.mode == 'build' && needs.build-and-publish.result == 'success'" in dev_job["if"]
    assert "needs.plan-release.outputs.mode == 'rollback' && needs.build-and-publish.result == 'skipped'" in dev_job["if"]
    assert dev_job["environment"] == "dev"
    assert dev_job["concurrency"] == {"group": "deploy-dev", "cancel-in-progress": False}
    assert dev_job["timeout-minutes"] == 45
    assert dev_job["runs-on"] == "ubuntu-24.04"
    assert dev_job["outputs"] == {
        name: f"${{{{ steps.deploy.outputs.{name} }}}}" for name in ("dev_deployed", "superseded", "deploy_seconds")
    }
    dev_deploy_step = next(step for step in dev_job["steps"] if step.get("id") == "deploy")
    assert dev_deploy_step["env"]["DEPLOY_ENV_NAME"] == "dev"
    assert "needs.plan-release.outputs.mode == 'rollback'" in dev_deploy_step["env"]["IMAGE_REF"]
    assert "needs.plan-release.outputs.mode == 'rollback'" in dev_deploy_step["env"]["DIGEST"]
    assert 'dev_deployed=false' in dev_deploy_step["run"]
    assert 'dev_deployed=true' in dev_deploy_step["run"]

    # 4. deploy-staging: exact digest routing after deploy-dev succeeded or was intentionally skipped
    stg_job = jobs["deploy-staging"]
    assert stg_job["needs"] == ["plan-release", "build-and-publish", "deploy-dev"]
    assert "always()" in stg_job["if"]
    assert "!cancelled()" in stg_job["if"]
    assert "needs.plan-release.result == 'success'" in stg_job["if"]
    assert "needs.plan-release.outputs.run_stg == 'true'" in stg_job["if"]
    assert "needs.plan-release.outputs.mode == 'build' && needs.build-and-publish.result == 'success'" in stg_job["if"]
    assert (
        "((needs.plan-release.outputs.mode == 'rollback' || needs.plan-release.outputs.mode == 'promote_lkgr') && "
        "needs.build-and-publish.result == 'skipped')"
    ) in " ".join(stg_job["if"].split())
    assert "needs.deploy-dev.result == 'success'" in stg_job["if"]
    assert "needs.plan-release.outputs.run_dev != 'true' && needs.deploy-dev.result == 'skipped'" in stg_job["if"]
    assert stg_job["environment"] == "stg"
    assert stg_job["concurrency"] == {"group": "deploy-stg", "cancel-in-progress": False}
    assert stg_job["timeout-minutes"] == 45
    assert stg_job["runs-on"] == "ubuntu-24.04"
    assert stg_job["outputs"] == {
        name: f"${{{{ steps.deploy.outputs.{name} }}}}" for name in ("staging_deployed", "superseded", "deploy_seconds")
    }
    stg_deploy_step = next(step for step in stg_job["steps"] if step.get("id") == "deploy")
    assert "needs.plan-release.outputs.mode == 'rollback'" in stg_deploy_step["env"]["IMAGE_REF"]
    assert "needs.plan-release.outputs.mode == 'rollback'" in stg_deploy_step["env"]["DIGEST"]
    for name in ("IMAGE_REF", "DIGEST"):
        assert "needs.plan-release.outputs.mode == 'promote_lkgr') && needs.plan-release" in stg_deploy_step["env"][name]
    assert stg_deploy_step["env"]["COMMIT_SHA"].startswith(
        "${{ needs.plan-release.outputs.mode == 'promote_lkgr' && needs.plan-release.outputs.image_revision || "
    )
    assert 'staging_deployed=false' in stg_deploy_step["run"]
    assert 'staging_deployed=true' in stg_deploy_step["run"]

    # 5. deploy-production: owner-approved prod environment, allows independent rollback_target=prod
    prod_job = jobs["deploy-production"]
    assert prod_job["needs"] == ["plan-release", "build-and-publish", "deploy-dev", "deploy-staging"]
    assert "always()" in prod_job["if"]
    assert "!cancelled()" in prod_job["if"]
    assert "needs.plan-release.result == 'success'" in prod_job["if"]
    assert "needs.plan-release.outputs.run_prod == 'true'" in prod_job["if"]
    assert "github.event_name != 'schedule'" in prod_job["if"]
    assert "promote_lkgr" not in prod_job["if"]
    assert "needs.deploy-dev.result == 'success'" in prod_job["if"]
    assert "needs.plan-release.outputs.run_dev != 'true' && needs.deploy-dev.result == 'skipped'" in prod_job["if"]
    assert "needs.deploy-staging.result == 'success'" in prod_job["if"]
    assert "needs.plan-release.outputs.run_stg != 'true' && needs.deploy-staging.result == 'skipped'" in prod_job["if"]
    assert "needs.plan-release.outputs.mode == 'build' && needs.build-and-publish.result == 'success'" in prod_job["if"]
    assert "needs.plan-release.outputs.mode == 'rollback' && needs.build-and-publish.result == 'skipped'" in prod_job["if"]
    assert "startsWith(github.ref, 'refs/tags/v') && !contains(github.ref_name, '-rc.')" in prod_job["if"]
    assert "inputs.promote_production" in prod_job["if"]
    assert "inputs.rollback_target == 'prod'" in prod_job["if"]
    assert prod_job["environment"] == "prod"
    assert prod_job["timeout-minutes"] == 45
    assert prod_job["runs-on"] == "ubuntu-24.04"
    prod_deploy_step = next(
        step for step in prod_job["steps"] if step.get("name") == "Promote verified digest to production"
    )
    assert "needs.plan-release.outputs.mode == 'rollback'" in prod_deploy_step["env"]["IMAGE_REF"]
    assert "needs.plan-release.outputs.mode == 'rollback'" in prod_deploy_step["env"]["DIGEST"]

    # 6. record-lkgr: red-main fail-closed gate, fetch-depth: 0, monotonicity check, explicit live-deploy metadata
    lkgr_job = jobs["record-lkgr"]
    assert lkgr_job["needs"] == ["plan-release", "build-and-publish", "deploy-dev", "deploy-staging"]
    assert lkgr_job["runs-on"] == "ubuntu-24.04"
    assert lkgr_job["permissions"] == {"contents": "read"}
    assert "always()" in lkgr_job["if"]
    assert "!cancelled()" in lkgr_job["if"]
    assert "inputs.ci_run_id != ''" in lkgr_job["if"]
    assert "github.event_name == 'push'" in lkgr_job["if"]
    assert "github.ref == 'refs/heads/main'" in lkgr_job["if"]
    assert "github.sha == inputs.ci_head_sha" in lkgr_job["if"]
    assert "needs.plan-release.outputs.mode == 'build'" in lkgr_job["if"]
    assert "needs.deploy-dev.result == 'success'" in lkgr_job["if"]
    assert "needs.deploy-staging.result == 'success'" not in lkgr_job["if"]
    assert "needs.plan-release.outputs.mode == 'skip_build'" in lkgr_job["if"]
    assert "needs.deploy-dev.result == 'skipped'" in lkgr_job["if"]
    assert "needs.deploy-staging.result == 'skipped'" in lkgr_job["if"]
    lkgr_checkout = lkgr_job["steps"][0]
    assert lkgr_checkout["with"]["fetch-depth"] == 0
    lkgr_step = next(step for step in lkgr_job["steps"] if step.get("id") == "lkgr")
    # P1 #6: must consume plan-release's snapshot, not re-read vars.SHIFTEZ_LKGR_STATE
    assert lkgr_step["env"]["WORKFLOW_RUN_ID"] == "${{ inputs.ci_run_id }}"
    assert lkgr_step["env"]["PRIOR_LKGR_JSON"] == "${{ needs.plan-release.outputs.prior_lkgr_json }}"
    assert lkgr_step["env"]["PRIOR_SHA"] == "${{ needs.plan-release.outputs.lkgr_prior_sha }}"
    # P1 #4: explicit live-deploy flags passed from deploy-dev and deploy-staging
    assert "needs.deploy-dev.outputs.dev_deployed" in lkgr_step["env"]["DEV_DEPLOYED"]
    assert "needs.deploy-staging.outputs.staging_deployed" in lkgr_step["env"]["STAGING_DEPLOYED"]
    lkgr_scripts = "\n".join(step.get("run", "") for step in lkgr_job["steps"])
    assert "git merge-base --is-ancestor" in lkgr_scripts
    assert "scripts/ci_lkgr_revert.py" in lkgr_scripts
    assert "lkgr-advance" in lkgr_scripts
    assert "lkgr-metadata.json" in lkgr_scripts
    assert "SHIFTEZ_LKGR_STATE" in lkgr_scripts
    upload_step = next(
        step for step in lkgr_job["steps"] if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    assert upload_step["if"] == "steps.lkgr.outputs.advanced == 'true'"
    assert upload_step["with"]["name"] == "lkgr-state"
    assert "lkgr-state.json" in upload_step["with"]["path"]
    assert "lkgr-metadata.json" in upload_step["with"]["path"]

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


def _eval_gha_expr(expr: str, ctx: dict[str, object]) -> bool:
    """Minimal safe evaluator for the boolean GitHub Actions job `if:` expressions in release.yml."""
    tokens = re.findall(
        r"&&|\|\||==|!=|!|\(|\)|,|'[^']*'|startsWith|contains|always|cancelled|[A-Za-z_][A-Za-z0-9_.-]*",
        expr,
    )
    pos = 0

    def peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def consume(expected: str | None = None) -> str:
        nonlocal pos
        tok = tokens[pos]
        if expected is not None and tok != expected:
            raise AssertionError(f"Expected {expected!r}, got {tok!r} at {pos}")
        pos += 1
        return tok

    def resolve(path: str) -> object:
        cur: object = ctx
        for part in path.split("."):
            if isinstance(cur, dict):
                cur = cur.get(part, "")
            else:
                return ""
        return cur

    def parse_or() -> object:
        val = parse_and()
        while peek() == "||":
            consume("||")
            rhs = parse_and()
            val = bool(val) or bool(rhs)
        return val

    def parse_and() -> object:
        val = parse_cmp()
        while peek() == "&&":
            consume("&&")
            rhs = parse_cmp()
            val = bool(val) and bool(rhs)
        return val

    def parse_cmp() -> object:
        val = parse_unary()
        if peek() in ("==", "!="):
            op = consume()
            rhs = parse_unary()
            return (val == rhs) if op == "==" else (val != rhs)
        return val

    def parse_unary() -> object:
        if peek() == "!":
            consume("!")
            return not bool(parse_unary())
        return parse_primary()

    def parse_primary() -> object:
        tok = peek()
        assert tok is not None
        if tok == "(":
            consume("(")
            val = parse_or()
            consume(")")
            return val
        if tok.startswith("'") and tok.endswith("'"):
            consume()
            return tok[1:-1]
        if tok in ("always", "cancelled", "startsWith", "contains"):
            fn = consume()
            consume("(")
            args: list[object] = []
            if peek() != ")":
                args.append(parse_or())
                while peek() == ",":
                    consume(",")
                    args.append(parse_or())
            consume(")")
            if fn == "always":
                return True
            if fn == "cancelled":
                return bool(ctx.get("_cancelled", False))
            if fn == "startsWith":
                return str(args[0]).startswith(str(args[1]))
            if fn == "contains":
                return str(args[1]) in str(args[0])
        ident = consume()
        return resolve(ident)

    result = bool(parse_or())
    assert pos == len(tokens), f"Unparsed tokens remaining: {tokens[pos:]}"
    return result


def test_release_workflow_job_graph_conditions_enforce_monotonicity_and_rollback_targets():
    """Verify deploy-dev, deploy-staging, deploy-production, and record-lkgr `if:` graphs across all modes."""
    jobs = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def make_ctx(
        *,
        event_name: str,
        ref: str = "refs/heads/main",
        ref_name: str = "main",
        mode: str = "build",
        run_dev: str = "true",
        run_stg: str = "true",
        run_prod: str = "false",
        skip_deploy: bool = False,
        promote_production: bool = False,
        rollback_target: str = "stg",
        plan_res: str = "success",
        build_res: str = "success",
        dev_res: str = "success",
        stg_res: str = "success",
        cancelled: bool = False,
        ci_run_id: str = "",
        ci_head_sha: str = "",
    ) -> dict[str, object]:
        return {
            "_cancelled": cancelled,
            "github": {
                "event_name": event_name,
                "ref": ref,
                "ref_name": ref_name,
                "sha": COMMIT_SHA,
            },
            "inputs": {
                "ci_run_id": ci_run_id,
                "ci_head_sha": ci_head_sha,
                "skip_deploy": skip_deploy,
                "promote_production": promote_production,
                "rollback_target": rollback_target,
            },
            "needs": {
                "plan-release": {
                    "result": plan_res,
                    "outputs": {
                        "mode": mode,
                        "run_dev": run_dev,
                        "run_stg": run_stg,
                        "run_prod": run_prod,
                    },
                },
                "build-and-publish": {"result": build_res},
                "deploy-dev": {"result": dev_res},
                "deploy-staging": {"result": stg_res},
            },
        }

    # 0. A call from ci.yml keeps the caller's push event. It releases only main, and only the verified commit.
    # It deploys dev and advances LKGR; staging waits for the schedule.
    from_ci = {"event_name": "push", "ci_run_id": "9001", "ci_head_sha": COMMIT_SHA, "run_stg": "false",
               "stg_res": "skipped"}
    released = ("plan-release", "build-and-publish", "deploy-dev", "record-lkgr")
    ci_ctx = make_ctx(**from_ci)
    assert [name for name in jobs if _eval_gha_expr(jobs[name]["if"], ci_ctx)] == list(released)
    for wrong in (
        {"ci_head_sha": "f" * 40},
        {"ci_head_sha": ""},
        {"ci_run_id": ""},
        {"ci_run_id": "", "ci_head_sha": ""},  # A plain push to main is not a release
        {"ref": "refs/heads/release/v0.1", "ref_name": "release/v0.1"},
        {"event_name": "pull_request"},
        {"event_name": "schedule"},
    ):
        wrong_ctx = make_ctx(**{**from_ci, **wrong})
        for name in ("plan-release", "record-lkgr"):
            assert _eval_gha_expr(jobs[name]["if"], wrong_ctx) is False, (name, wrong)
    for allowed in (
        {"event_name": "push", "ref": "refs/tags/v0.1.3", "ref_name": "v0.1.3"},
        {"event_name": "workflow_dispatch"},
        {"event_name": "workflow_dispatch", "ref": "refs/heads/release/v0.1", "ref_name": "release/v0.1"},
    ):
        for name in ("plan-release", "build-and-publish"):
            assert _eval_gha_expr(jobs[name]["if"], make_ctx(**allowed)) is True, (name, allowed)

    for failed in ({"build_res": "failure", "dev_res": "skipped"}, {"dev_res": "failure"}, {"dev_res": "skipped"},
                   {"stg_res": "failure"}):
        assert _eval_gha_expr(jobs["record-lkgr"]["if"], make_ctx(**{**from_ci, **failed})) is False, failed
    docs_only = make_ctx(**from_ci, mode="skip_build", run_dev="false", build_res="skipped", dev_res="skipped")
    assert [name for name in jobs if _eval_gha_expr(jobs[name]["if"], docs_only)] == ["plan-release", "record-lkgr"]

    # The schedule runs only on main and reaches staging only, whatever the plan outputs claim.
    promoted = {"event_name": "schedule", "mode": "promote_lkgr", "run_dev": "false", "build_res": "skipped",
                "dev_res": "skipped"}
    on_schedule = lambda **extra: [name for name in jobs if _eval_gha_expr(jobs[name]["if"], make_ctx(**{**promoted, **extra}))]
    assert on_schedule() == ["plan-release", "deploy-staging"]
    assert on_schedule(run_dev="true", run_prod="true", dev_res="success", promote_production=True) == [
        "plan-release", "deploy-staging"]
    assert on_schedule(mode="skip_build", run_stg="false", stg_res="skipped") == ["plan-release"]
    assert "plan-release" not in on_schedule(ref="refs/heads/release/v0.1", ref_name="release/v0.1")
    assert "deploy-production" not in on_schedule(mode="build", build_res="success", run_prod="true", ref="refs/tags/v0.1.3")

    # 1. Tier 2 backport / version tag push (v0.1.3): skips deploy-dev, runs deploy-staging -> deploy-production
    tag_ctx = make_ctx(
        event_name="push",
        ref="refs/tags/v0.1.3",
        ref_name="v0.1.3",
        mode="build",
        run_dev="false",
        run_stg="true",
        run_prod="true",
        dev_res="skipped",
        stg_res="success",
    )
    assert _eval_gha_expr(jobs["deploy-dev"]["if"], tag_ctx) is False
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], tag_ctx) is True
    assert _eval_gha_expr(jobs["deploy-production"]["if"], tag_ctx) is True
    assert _eval_gha_expr(jobs["record-lkgr"]["if"], tag_ctx) is False

    # 2. Pre-release tag push (v0.1.3-rc.1): skips deploy-dev, runs deploy-staging, skips deploy-production
    rc_ctx = make_ctx(
        event_name="push",
        ref="refs/tags/v0.1.3-rc.1",
        ref_name="v0.1.3-rc.1",
        mode="build",
        run_dev="false",
        run_stg="true",
        run_prod="false",
        dev_res="skipped",
    )
    assert _eval_gha_expr(jobs["deploy-dev"]["if"], rc_ctx) is False
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], rc_ctx) is True
    assert _eval_gha_expr(jobs["deploy-production"]["if"], rc_ctx) is False

    # 3. Tier 0 rollback_target=prod: build, deploy-dev, deploy-staging all skipped -> deploy-production runs directly!
    rb_prod_ctx = make_ctx(
        event_name="workflow_dispatch",
        mode="rollback",
        rollback_target="prod",
        promote_production=False,
        run_dev="false",
        run_stg="false",
        run_prod="true",
        build_res="skipped",
        dev_res="skipped",
        stg_res="skipped",
    )
    assert _eval_gha_expr(jobs["deploy-dev"]["if"], rb_prod_ctx) is False
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], rb_prod_ctx) is False
    assert _eval_gha_expr(jobs["deploy-production"]["if"], rb_prod_ctx) is True
    assert _eval_gha_expr(jobs["record-lkgr"]["if"], rb_prod_ctx) is False

    # 4. Tier 0 rollback_target=dev: only deploy-dev runs
    rb_dev_ctx = make_ctx(
        event_name="workflow_dispatch",
        mode="rollback",
        rollback_target="dev",
        run_dev="true",
        run_stg="false",
        run_prod="false",
        build_res="skipped",
        dev_res="success",
        stg_res="skipped",
    )
    assert _eval_gha_expr(jobs["deploy-dev"]["if"], rb_dev_ctx) is True
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], rb_dev_ctx) is False
    assert _eval_gha_expr(jobs["deploy-production"]["if"], rb_dev_ctx) is False

    # 5. Tier 0 rollback_target=all: dev -> stg -> prod all run in sequence
    rb_all_ctx = make_ctx(
        event_name="workflow_dispatch",
        mode="rollback",
        rollback_target="all",
        promote_production=False,
        run_dev="true",
        run_stg="true",
        run_prod="true",
        build_res="skipped",
        dev_res="success",
        stg_res="success",
    )
    assert _eval_gha_expr(jobs["deploy-dev"]["if"], rb_all_ctx) is True
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], rb_all_ctx) is True
    assert _eval_gha_expr(jobs["deploy-production"]["if"], rb_all_ctx) is True

    # 6. Failure propagation: if deploy-dev fails, deploy-staging, deploy-production, and record-lkgr are ALL blocked
    dev_failed_ctx = make_ctx(
        event_name="workflow_dispatch",
        mode="build",
        promote_production=True,
        run_dev="true",
        run_stg="true",
        run_prod="true",
        dev_res="failure",
        stg_res="skipped",
    )
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], dev_failed_ctx) is False
    assert _eval_gha_expr(jobs["deploy-production"]["if"], dev_failed_ctx) is False
    dev_failed_main_ctx = make_ctx(
        **from_ci,
        mode="build",
        run_dev="true",
        run_prod="false",
        dev_res="failure",
    )
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], dev_failed_main_ctx) is False
    assert _eval_gha_expr(jobs["record-lkgr"]["if"], dev_failed_main_ctx) is False

    # 7. Failure propagation: if deploy-staging fails, deploy-production and record-lkgr are blocked
    stg_failed_ctx = make_ctx(
        event_name="push",
        ref="refs/tags/v0.1.3",
        ref_name="v0.1.3",
        mode="build",
        run_dev="false",
        run_stg="true",
        run_prod="true",
        dev_res="skipped",
        stg_res="failure",
    )
    assert _eval_gha_expr(jobs["deploy-production"]["if"], stg_failed_ctx) is False

    # 8. Cancellation blocks every deploy job and record-lkgr even though always() is present
    cancelled_ctx = make_ctx(
        event_name="workflow_dispatch",
        mode="rollback",
        rollback_target="all",
        run_dev="true",
        run_stg="true",
        run_prod="true",
        build_res="skipped",
        dev_res="success",
        stg_res="success",
        cancelled=True,
    )
    assert _eval_gha_expr(jobs["deploy-dev"]["if"], cancelled_ctx) is False
    assert _eval_gha_expr(jobs["deploy-staging"]["if"], cancelled_ctx) is False
    assert _eval_gha_expr(jobs["deploy-production"]["if"], cancelled_ctx) is False
    assert _eval_gha_expr(jobs["record-lkgr"]["if"], make_ctx(**from_ci, cancelled=True)) is False


def test_delivery_doc_covers_lkgr_schema_pinned_rollback_and_three_tier_runbook():
    delivery = (ROOT / "DELIVERY.md").read_text(encoding="utf-8")
    for required in (
        "SHIFTEZ_LKGR_STATE",
        "PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER",
        "dev >= stg >= prod",
        "deploy-dev",
        "dev_deployed",
        "staging_deployed",
        "git merge-base --is-ancestor",
        "gh attestation verify",
        "17 */6 * * *",
        "promote_lkgr",
        "3-Tier Hotfix & Emergency Rollback Runbook",
        "Tier 0",
        "rollback_digest",
        "rollback_target",
        "Tier 1",
        "Tier 2",
        "release/vX.Y",
        "vX.Y.(Z+1)",
        "migrations/versions/",
    ):
        assert required in delivery, f"Expected {required!r} in DELIVERY.md"


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_release_workflow_plan_and_record_lkgr_scripts_execute_end_to_end(tmp_path):
    """Execute the actual plan-release, deploy dry-run, and record-lkgr bash steps in a synthetic repo."""
    import json

    data = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    plan_script = next(s["run"] for s in data["jobs"]["plan-release"]["steps"] if s.get("id") == "plan")
    dev_deploy_script = next(s["run"] for s in data["jobs"]["deploy-dev"]["steps"] if s.get("id") == "deploy")
    stg_deploy_script = next(s["run"] for s in data["jobs"]["deploy-staging"]["steps"] if s.get("id") == "deploy")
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
  printf '"%s"\\n' "${{MOCK_REGISTRY_DIGEST:-{PRIOR_DIGEST}}}"
  exit 0
fi
if [[ "$*" == *"json .Image"* ]]; then
  if [[ "${{MOCK_IMAGE_INSPECT_FAIL:-0}}" == "1" ]]; then
    echo "simulated OCI image inspect failure" >&2
    exit 1
  fi
  printf '{{"config":{{"Labels":{{"org.opencontainers.image.revision":"%s"}}}}}}\\n' "${{MOCK_REVISION-{sha1}}}"
  exit 0
fi
exit 1
""",
    )
    gh_log = tmp_path / "gh.log"
    _write_executable(
        bin_dir / "gh",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "{gh_log}"
if [[ "${{MOCK_GH_ATTEST_FAIL:-0}}" == "1" ]]; then
  echo "no attestations found for foreign repository" >&2
  exit 1
fi
exit 0
""",
    )
    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "IMAGE_NAME": REPO,
        "GITHUB_REPOSITORY": "ShiftEZ-ai/shiftez",
        "GH_TOKEN": "synthetic-token",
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

    # 1. Unset SHIFTEZ_LKGR_STATE on a call from ci.yml -> fail-closed mode=build, dev only
    git("checkout", "--quiet", sha1)
    _, kv1, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_call",
            "GITHUB_SHA": sha1,
            "EXPECTED_CI_HEAD_SHA": sha1,
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": "",
        },
    )
    assert kv1["mode"] == "build"
    assert kv1["deployable_changed"] == "true"
    assert kv1["lkgr_prior_valid"] == "false"
    assert kv1["run_dev"] == "true"
    assert kv1["run_stg"] == "false"
    assert kv1["run_prod"] == "false"

    # P1 #4: Dry-run deploy-dev and deploy-staging explicitly output dev_deployed=false and staging_deployed=false
    _, dev_dry_kv, dev_dry_sum = run_bash(
        dev_deploy_script,
        {
            "DEPLOY_ENV_NAME": "dev",
            "DEPLOY_MODE": "build",
            "DEPLOY_ENABLED": "false",
            "IMAGE_REF": f"{REPO}@{PRIOR_DIGEST}",
            "DIGEST": PRIOR_DIGEST,
            "COMMIT_SHA": sha1,
            "RELEASE_TAG": "",
        },
    )
    assert dev_dry_kv["dev_deployed"] == "false"
    assert "Dev Deployment Summary" in dev_dry_sum

    _, stg_dry_kv, stg_dry_sum = run_bash(
        stg_deploy_script,
        {
            "DEPLOY_ENV_NAME": "stg",
            "DEPLOY_MODE": "build",
            "DEPLOY_ENABLED": "false",
            "IMAGE_REF": f"{REPO}@{PRIOR_DIGEST}",
            "DIGEST": PRIOR_DIGEST,
            "COMMIT_SHA": sha1,
            "RELEASE_TAG": "",
        },
    )
    assert stg_dry_kv["staging_deployed"] == "false"
    assert "Staging Deployment Summary" in stg_dry_sum

    # Record initial LKGR at sha1 / PRIOR_DIGEST with explicit dev_deployed / staging_deployed metadata
    _, lkgr1_kv, lkgr1_sum = run_bash(
        lkgr_script,
        {
            "CI_CONCLUSION": "success",
            "HEAD_BRANCH": "main",
            "COMMIT_SHA": sha1,
            "GITHUB_SHA": sha1,
            "WORKFLOW_RUN_ID": "9001",
            "MODE": "build",
            "DEPLOYABLE_CHANGED": "true",
            "LKGR_PRIOR_VALID": "false",
            "PRIOR_SHA": "",
            "PRIOR_LKGR_JSON": "",
            "BUILT_IMAGE_REF": f"{REPO}@{PRIOR_DIGEST}",
            "BUILT_DIGEST": PRIOR_DIGEST,
            "REUSED_IMAGE_REF": "",
            "REUSED_DIGEST": "",
            "DEV_DEPLOYED": "false",
            "STAGING_DEPLOYED": "true",
        },
    )
    lkgr1_text = (repo / "lkgr-state.json").read_text(encoding="utf-8")
    lkgr1 = json.loads(lkgr1_text)
    assert lkgr1["commit_sha"] == sha1
    assert lkgr1["digest"] == PRIOR_DIGEST
    meta1 = json.loads((repo / "lkgr-metadata.json").read_text(encoding="utf-8"))
    assert meta1["dev_deployed"] is False
    assert meta1["staging_deployed"] is True
    assert lkgr1_kv["dev_deployed"] == "false"
    assert lkgr1_kv["staging_deployed"] == "true"
    assert "Dev Live Deploy:** `false`" in lkgr1_sum
    assert "Staging Live Deploy:** `true`" in lkgr1_sum

    # 2. Docs-only green main commit (sha2) -> mode=skip_build, skips dev & stg, snapshots prior_lkgr_json
    git("checkout", "--quiet", sha2)
    _, kv2, sum2 = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_call",
            "GITHUB_SHA": sha2,
            "EXPECTED_CI_HEAD_SHA": sha2,
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr1_text,
        },
    )
    assert kv2["mode"] == "skip_build"
    assert kv2["deployable_changed"] == "false"
    assert kv2["run_dev"] == "false"
    assert kv2["run_stg"] == "false"
    assert kv2["run_prod"] == "false"
    assert kv2["digest"] == PRIOR_DIGEST
    assert kv2["image_ref"] == f"{REPO}@{PRIOR_DIGEST}"
    assert json.loads(kv2["prior_lkgr_json"])["commit_sha"] == sha1
    assert "Change-Aware Release Skip" in sum2

    run_bash(
        lkgr_script,
        {
            "CI_CONCLUSION": "success",
            "HEAD_BRANCH": "main",
            "COMMIT_SHA": sha2,
            "GITHUB_SHA": sha2,
            "WORKFLOW_RUN_ID": "9002",
            "MODE": "skip_build",
            "DEPLOYABLE_CHANGED": "false",
            "LKGR_PRIOR_VALID": "true",
            "PRIOR_SHA": kv2["lkgr_prior_sha"],
            "PRIOR_LKGR_JSON": kv2["prior_lkgr_json"],
            "BUILT_IMAGE_REF": "",
            "BUILT_DIGEST": "",
            "REUSED_IMAGE_REF": kv2["image_ref"],
            "REUSED_DIGEST": kv2["digest"],
            "DEV_DEPLOYED": "false",
            "STAGING_DEPLOYED": "false",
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
            "EVENT_NAME": "workflow_call",
            "GITHUB_SHA": sha3,
            "EXPECTED_CI_HEAD_SHA": sha3,
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr2_text,
        },
    )
    assert kv3["mode"] == "build"
    assert kv3["deployable_changed"] == "true"
    assert kv3["run_dev"] == "true"
    assert kv3["run_stg"] == "false"
    assert kv3["run_prod"] == "false"

    run_bash(
        lkgr_script,
        {
            "CI_CONCLUSION": "success",
            "HEAD_BRANCH": "main",
            "COMMIT_SHA": sha3,
            "GITHUB_SHA": sha3,
            "WORKFLOW_RUN_ID": "9003",
            "MODE": "build",
            "DEPLOYABLE_CHANGED": "true",
            "LKGR_PRIOR_VALID": "true",
            "PRIOR_SHA": kv3["lkgr_prior_sha"],
            "PRIOR_LKGR_JSON": kv3["prior_lkgr_json"],
            "BUILT_IMAGE_REF": TARGET_REF,
            "BUILT_DIGEST": TARGET_DIGEST,
            "REUSED_IMAGE_REF": "",
            "REUSED_DIGEST": "",
            "DEV_DEPLOYED": "true",
            "STAGING_DEPLOYED": "true",
        },
    )
    lkgr3_text = (repo / "lkgr-state.json").read_text(encoding="utf-8")
    lkgr3 = json.loads(lkgr3_text)
    assert lkgr3["commit_sha"] == sha3
    assert lkgr3["digest"] == TARGET_DIGEST
    assert lkgr3["previous_digest"] == PRIOR_DIGEST

    # P1 #6: Older slower run (sha1) MUST NOT move LKGR backwards when PRIOR_SHA is newer descendant (sha3)
    _, backwards_kv, backwards_sum = run_bash(
        lkgr_script,
        {
            "CI_CONCLUSION": "success",
            "HEAD_BRANCH": "main",
            "COMMIT_SHA": sha1,
            "GITHUB_SHA": sha1,
            "WORKFLOW_RUN_ID": "9004",
            "MODE": "build",
            "DEPLOYABLE_CHANGED": "true",
            "LKGR_PRIOR_VALID": "true",
            "PRIOR_SHA": sha3,
            "PRIOR_LKGR_JSON": json.dumps(lkgr3, separators=(",", ":")),
            "BUILT_IMAGE_REF": f"{REPO}@{PRIOR_DIGEST}",
            "BUILT_DIGEST": PRIOR_DIGEST,
            "REUSED_IMAGE_REF": "",
            "REUSED_DIGEST": "",
            "DEV_DEPLOYED": "true",
            "STAGING_DEPLOYED": "true",
        },
    )
    assert backwards_kv["advanced"] == "false"
    assert backwards_kv["reason"] == "prior_lkgr_not_ancestor"
    assert "No Backwards Movement" in backwards_sum
    # Existing lkgr-state.json must still point at sha3, untouched!
    assert json.loads((repo / "lkgr-state.json").read_text(encoding="utf-8"))["commit_sha"] == sha3

    # 4. Push tag v0.1.3 (and Tier 2 backport v0.1.4): skips deploy-dev, promotes stg -> prod
    _, kv_tag, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "push",
            "GITHUB_SHA": sha3,
            "GITHUB_REF": "refs/tags/v0.1.4",
            "GITHUB_REF_NAME": "v0.1.4",
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr3_text,
        },
    )
    assert kv_tag["mode"] == "build"
    assert kv_tag["run_dev"] == "false"
    assert kv_tag["run_stg"] == "true"
    assert kv_tag["run_prod"] == "true"

    _, kv_rc, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "push",
            "GITHUB_SHA": sha3,
            "GITHUB_REF": "refs/tags/v0.1.4-rc.1",
            "GITHUB_REF_NAME": "v0.1.4-rc.1",
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr3_text,
        },
    )
    assert kv_rc["run_dev"] == "false"
    assert kv_rc["run_stg"] == "true"
    assert kv_rc["run_prod"] == "false"

    # 5. Manual workflow_dispatch on main vs non-main branch (non-rollback)
    _, kv_disp_main, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "GITHUB_REF": "refs/heads/main",
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "true",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr3_text,
        },
    )
    assert kv_disp_main["mode"] == "build"
    assert kv_disp_main["run_dev"] == "true"
    assert kv_disp_main["run_stg"] == "true"
    assert kv_disp_main["run_prod"] == "true"

    _, kv_disp_rel, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "GITHUB_REF": "refs/heads/release/v0.1",
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "true",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr3_text,
        },
    )
    assert kv_disp_rel["run_dev"] == "false"
    assert kv_disp_rel["run_stg"] == "true"
    assert kv_disp_rel["run_prod"] == "true"

    # 6. Tier 0 rollback via workflow_dispatch: malformed digest/target, attestation verify, OCI error, & all 4 targets
    bad_rb, _, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "sha256:not-valid",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr2_text,
        },
        check=False,
    )
    assert bad_rb.returncode != 0
    assert "Invalid rollback_digest" in bad_rb.stderr

    bad_target, _, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": PRIOR_DIGEST,
            "ROLLBACK_TARGET": "invalid-env",
            "PRIOR_LKGR_JSON": lkgr2_text,
        },
        check=False,
    )
    assert bad_target.returncode != 0
    assert "Invalid rollback_target" in bad_target.stderr

    # P1 #5: Unverified / foreign-repo provenance attestation must fail closed
    bad_attest, _, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": PRIOR_DIGEST,
            "ROLLBACK_TARGET": "prod",
            "PRIOR_LKGR_JSON": lkgr2_text,
            "MOCK_GH_ATTEST_FAIL": "1",
        },
        check=False,
    )
    assert bad_attest.returncode != 0
    assert "foreign repository" in bad_attest.stderr

    # P2: OCI image metadata inspection failure must surface loudly (not swallowed)
    bad_oci, _, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": PRIOR_DIGEST,
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr2_text,
            "MOCK_IMAGE_INSPECT_FAIL": "1",
        },
        check=False,
    )
    assert bad_oci.returncode != 0
    assert "simulated OCI image inspect failure" in bad_oci.stderr

    for target, expected_flags in (
        ("dev", ("true", "false", "false")),
        ("stg", ("false", "true", "false")),
        ("prod", ("false", "false", "true")),
        ("all", ("true", "true", "true")),
    ):
        _, kv_rb, sum_rb = run_bash(
            plan_script,
            {
                "EVENT_NAME": "workflow_dispatch",
                "GITHUB_SHA": sha3,
                "EXPECTED_CI_HEAD_SHA": "",
                "SKIP_DEPLOY": "false",
                "PROMOTE_PRODUCTION": "false",
                "ROLLBACK_DIGEST": PRIOR_DIGEST,
                "ROLLBACK_TARGET": target,
                "PRIOR_LKGR_JSON": lkgr2_text,
            },
        )
        assert kv_rb["mode"] == "rollback"
        assert (kv_rb["run_dev"], kv_rb["run_stg"], kv_rb["run_prod"]) == expected_flags
        assert kv_rb["digest"] == PRIOR_DIGEST
        assert kv_rb["image_ref"] == f"{REPO}@{PRIOR_DIGEST}"
        assert kv_rb["target_commit_sha"] == sha1
        assert kv_rb["checkout_sha"] == sha3
        assert "Tier 0 Instant Rollback Planned" in sum_rb
        assert f"Rollback Target:** `{target}`" in sum_rb

    # 7. Schedule: promotes the verified LKGR digest to staging only, and never builds, deploys dev or deploys production
    gh_log.unlink()
    scheduled = {
        "EVENT_NAME": "schedule",
        "GITHUB_SHA": sha3,
        "GITHUB_REF": "refs/heads/main",
        "EXPECTED_CI_HEAD_SHA": "",
        "SKIP_DEPLOY": "false",
        # The workflow never passes these two on a schedule; even if it did, they must change nothing.
        "PROMOTE_PRODUCTION": "true",
        "ROLLBACK_DIGEST": TARGET_DIGEST,
        "ROLLBACK_TARGET": "all",
    }
    for missing in ("", "not json", json.dumps({**lkgr2, "digest": "sha256:bad"})):
        _, kv_none, sum_none = run_bash(plan_script, {**scheduled, "PRIOR_LKGR_JSON": missing})
        assert kv_none["mode"] == "skip_build"
        assert kv_none["change_reason"] == "schedule_skipped_no_valid_lkgr"
        assert (kv_none["run_dev"], kv_none["run_stg"], kv_none["run_prod"]) == ("false", "false", "false")
        assert "Scheduled Staging Promotion Skipped" in sum_none
    assert not gh_log.exists()

    # lkgr2 is the docs-only record: commit sha2 with the image that was built from sha1.
    _, kv_sched, sum_sched = run_bash(plan_script, {**scheduled, "PRIOR_LKGR_JSON": lkgr2_text})
    assert kv_sched["mode"] == "promote_lkgr"
    assert kv_sched["change_reason"] == "scheduled_staging_promotion"
    assert (kv_sched["run_dev"], kv_sched["run_stg"], kv_sched["run_prod"]) == ("false", "true", "false")
    assert (kv_sched["digest"], kv_sched["image_ref"]) == (PRIOR_DIGEST, f"{REPO}@{PRIOR_DIGEST}")
    assert kv_sched["target_commit_sha"] == kv_sched["lkgr_prior_sha"] == sha2
    assert kv_sched["image_revision"] == sha1
    assert kv_sched["checkout_sha"] == sha2, "deploy helpers must come from the verified commit, not main's head"
    assert "Scheduled Staging Promotion Planned" in sum_sched
    assert gh_log.read_text(encoding="utf-8") == (
        f"attestation verify oci://{REPO}@{PRIOR_DIGEST} --repo ShiftEZ-ai/shiftez\n"
    )

    for broken, message in (
        ({"MOCK_REGISTRY_DIGEST": TARGET_DIGEST}, "does not match the LKGR digest"),
        ({"MOCK_GH_ATTEST_FAIL": "1"}, "foreign repository"),
        ({"MOCK_IMAGE_INSPECT_FAIL": "1"}, "simulated OCI image inspect failure"),
        ({"MOCK_REVISION": ""}, "no valid revision label"),
        ({"MOCK_REVISION": sha3}, "not in the history"),
    ):
        proc_bad, kv_bad, _ = run_bash(plan_script, {**scheduled, "PRIOR_LKGR_JSON": lkgr2_text, **broken}, check=False)
        assert proc_bad.returncode != 0, broken
        assert message in proc_bad.stderr
        assert kv_bad == {}, "a failed check must not produce a plan"

    gh_calls = gh_log.read_text(encoding="utf-8")
    assert f"attestation verify oci://{REPO}@{PRIOR_DIGEST} --repo ShiftEZ-ai/shiftez" in gh_calls
