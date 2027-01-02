"""Unit tests for scripts/deploy_digest.sh and .github/workflows/release.yml."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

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
    prior_schema_check: str = "",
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
  if [[ "${args}" == *"require_current_schema"* ]]; then
    # Only the prior image can say whether it runs on this schema. A refusal is an error exit without an answer.
    [[ "${APP_IMAGE_SHA256:-}" == "${PRIOR_HEX}" && -n "${MOCK_PRIOR_SCHEMA_CHECK:-}" ]] || exit 1
    printf '%s\\n' "${MOCK_PRIOR_SCHEMA_CHECK}"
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
        "MOCK_PRIOR_SCHEMA_CHECK": prior_schema_check,
        "PRIOR_HEX": PRIOR_HEX,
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
@pytest.mark.parametrize("agent_exit", [0, 1])
def test_hosted_agent_check_follows_commit_smoke_and_gates_digest(tmp_path, agent_exit):
    compose, state, smoke, log, env = _setup_sandbox(tmp_path)
    # Observe the process boundary without sending credentials to a network endpoint.
    probe = _write_executable(tmp_path / "python", """#!/usr/bin/env bash
set -eu
if [[ "$1" == "-m" ]]; then
  [[ "$2" == scripts.check_agent_access && "$3" == --base-url && "$4" == "$AGENT_ACCESS_BASE_URL" ]]
  [[ "$AGENT_ACCESS_USERNAME" == synthetic && "$AGENT_ACCESS_PASSWORD" == synthetic-secret ]]
  [[ "$5" == --expected-commit && "$6" == "$MOCK_REVISION_LABEL" ]]
  if [[ "${7:-}" == --check-config ]]; then
    echo preflight >> "$MOCK_LOG"
    exit 0
  fi
  echo agent >> "$MOCK_LOG"
  exit "$AGENT_EXIT"
fi
[[ -z "${AGENT_ACCESS_USERNAME+x}" && -z "${AGENT_ACCESS_PASSWORD+x}" ]]
exec "$REAL_PYTHON" "$@"
""")
    env.update(PYTHON_BIN=str(probe), REAL_PYTHON=sys.executable, AGENT_EXIT=str(agent_exit),
               AGENT_ACCESS_USERNAME="synthetic", AGENT_ACCESS_PASSWORD="synthetic-secret",
               AGENT_ACCESS_BASE_URL="https://staging.example.invalid")
    args = [BASH, str(SCRIPT), "--digest", TARGET_REF, "--compose-file", str(compose),
            "--state-file", str(state), "--expected-commit", COMMIT_SHA, "--smoke-script", str(smoke)]
    missing = subprocess.run(args, env=env, capture_output=True, text=True)
    assert missing.returncode != 0 and "requires both" in missing.stderr and not log.exists()
    res = subprocess.run([*args, "--smoke-base-url", env["AGENT_ACCESS_BASE_URL"]],
                         env=env, capture_output=True, text=True)
    calls = log.read_text().splitlines()
    assert calls[0] == "preflight"
    assert next(i for i, line in enumerate(calls) if line.startswith("smoke ")) < calls.index("agent")
    assert (res.returncode == 0) == (agent_exit == 0)
    assert state.read_text().split()[0] == (PRIOR_DIGEST if agent_exit else TARGET_DIGEST)
    assert "synthetic-secret" not in res.stdout + res.stderr + log.read_text()


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("settings,reason", [
    ({"DEPLOY_AGENT_ACCESS_REQUIRED": "true"}, "requires both"),
    ({"DEPLOY_AGENT_ACCESS_REQUIRED": "yes"}, "must be true or false"),
    ({"AGENT_ACCESS_BASE_URL": "https://staging.example.invalid"}, "AGENT_ACCESS_SCHEDULE_START"),
    ({"AGENT_ACCESS_USERNAME": "synthetic"}, "requires both"),
])
def test_incomplete_hosted_qualification_fails_before_deployment(tmp_path, settings, reason):
    compose, state, smoke, log, env = _setup_sandbox(tmp_path)
    env = {key: value for key, value in env.items() if not key.startswith(("AGENT_ACCESS_", "DEPLOY_AGENT_ACCESS_"))}
    res = subprocess.run([BASH, str(SCRIPT), "--digest", TARGET_REF, "--compose-file", str(compose),
                          "--state-file", str(state), "--expected-commit", COMMIT_SHA, "--smoke-script", str(smoke),
                          "--smoke-base-url", "https://staging.example.invalid"],
                         env={**env, **settings}, capture_output=True, text=True)
    assert res.returncode != 0 and reason in res.stderr
    assert not log.exists() and state.read_text().split()[0] == PRIOR_DIGEST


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


def _failed_deploy(tmp_path, **sandbox_kwargs):
    compose_file, state_file, _smoke_script, log_file, env = _setup_sandbox(
        tmp_path, prior_schema_rev="0147_prev", **{"rev_before": "0147_prev", "rev_after": "0148_next", **sandbox_kwargs})
    res = subprocess.run(
        [BASH, str(SCRIPT), "--digest", TARGET_REF, "--compose-file", str(compose_file), "--state-file", str(state_file),
         "--health-url", "https://staging.example.invalid/health/ready"],
        env=env, capture_output=True, text=True, check=False)
    assert res.returncode != 0
    # A failed deploy never becomes the recorded release.
    assert state_file.read_text(encoding="utf-8").strip() == f"{PRIOR_DIGEST} 0147_prev"
    calls = log_file.read_text(encoding="utf-8").splitlines()
    rolled_back = any(f"[APP={PRIOR_HEX} SWAP={PRIOR_HEX}]" in line and line.endswith("api worker") for line in calls)
    return res, calls, rolled_back


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(("sandbox_kwargs", "reason"), [
    ({"fail_on": "api-next-up"}, "api-next startup failed"),
    ({"unhealthy_service": "api-next"}, "api-next health check failed"),
    ({"fail_on": "api-up"}, "primary api rollout failed"),
    ({"unhealthy_service": "worker"}, "worker heartbeat health check failed"),
    ({"curl_behavior": "fail_on_target"}, "post-swap /health/ready probe failed"),
    # A second attempt finds the schema already migrated by the first.
    ({"fail_on": "api-next-up", "rev_before": "0148_next"}, "api-next startup failed"),
])
def test_deploy_digest_rolls_back_after_a_migration_the_prior_image_accepts(tmp_path, sandbox_kwargs, reason):
    res, calls, rolled_back = _failed_deploy(tmp_path, prior_schema_check="accepted 0148_next", **sandbox_kwargs)
    assert rolled_back, res.stderr
    assert reason in res.stderr and f"automatic rollback to {PRIOR_DIGEST} succeeded" in res.stderr
    assert any("--profile swap stop api-next" in line for line in calls)
    # The prior image is asked after the migration and before any container is replaced.
    asked = next(i for i, line in enumerate(calls) if "require_current_schema" in line)
    migrated = next(i for i, line in enumerate(calls) if "manage.py migrate" in line)
    assert migrated < asked < next(i for i, line in enumerate(calls) if " up -d " in line)


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("fail_on", ["api-next-up", "api-up"])
@pytest.mark.parametrize("answer", ["", "accepted", "accepted 0147_prev", "accepted 0149_other", "0148_next", "refused 0148_next"])
def test_deploy_digest_refuses_rollback_unless_the_prior_image_accepts_this_exact_schema(tmp_path, answer, fail_on):
    res, _calls, rolled_back = _failed_deploy(tmp_path, prior_schema_check=answer, fail_on=fail_on)
    assert not rolled_back
    assert "ROLL-FORWARD REQUIRED" in res.stderr and "0147_prev -> 0148_next" in res.stderr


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
    ({"MOCK_SERVICE_BODY": '{"status":"ready","faults":["synthetic fault"]}'}, "non-empty faults"),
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


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("http,expected,expect_ok", [
    ("200", ["GET", "PATCH"], True),
    ("404", ["GET", "POST"], True),
    ("newer", ["GET"], True),
    ("429", ["GET"], False),
    ("503", ["GET"], False),
    ("000", ["GET"], False),
    ("malformed", ["GET"], False),
])
def test_release_preserves_lkgr_on_ambiguous_live_reads(tmp_path, http, expected, expect_ok):
    job = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["record-lkgr"]
    update = next(s for s in job["steps"] if s.get("name", "").startswith("Optionally update"))
    secret_token = "ghp_synthetic_lkgr_token_987654"
    _write_executable(tmp_path / "curl", """#!/usr/bin/env bash
set -eu
printf '%s\n' "$*" >> curl_args
method=GET
while (( $# )); do
  case "$1" in
    -o) out="$2"; shift ;;
    -X) method="$2"; shift ;;
  esac
  shift
done
echo "$method" >> calls
if [[ "$method" != GET ]]; then echo 204; exit 0; fi
case "$HTTP" in
  000) echo 000; exit 28 ;;
  404) echo 404; exit 22 ;;
  429|503) echo "$HTTP"; exit 22 ;;
  malformed) echo '{}' > "$out"; echo 200 ;;
  newer|200) cp live "$out"; echo 200 ;;
  *) echo "$HTTP"; exit 22 ;;
esac
""")
    _write_executable(tmp_path / "git", """#!/usr/bin/env bash
[[ "$*" == "merge-base --is-ancestor $LIVE_SHA $COMMIT_SHA" && "$HTTP" != newer ]]
""")
    live_sha = "b" * 40
    (tmp_path / "live").write_text(json.dumps({"value": json.dumps({"commit_sha": live_sha})}))
    (tmp_path / "lkgr-state.json").write_text(json.dumps({"commit_sha": COMMIT_SHA}))
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "LIVE_SHA": live_sha, "HTTP": http,
           "LKGR_VAR_TOKEN": secret_token, "GH_REPO": "synthetic/repo", "COMMIT_SHA": COMMIT_SHA}
    proc = subprocess.run([BASH, "-c", update["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert (proc.returncode == 0) is expect_ok, proc.stderr
    assert (tmp_path / "calls").read_text().splitlines() == expected
    recorded_args = (tmp_path / "curl_args").read_text()
    for required_flag in ("--fail", "--show-error", "--connect-timeout", "--max-time", "--retry "):
        assert required_flag in recorded_args
    assert secret_token not in recorded_args
    assert secret_token not in proc.stdout + proc.stderr


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("write_status,write_rc", [("403", 22), ("503", 22), ("000", 28)])
def test_release_lkgr_write_failure_fails_loudly_without_leaking_token(tmp_path, write_status, write_rc):
    job = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["record-lkgr"]
    update = next(s for s in job["steps"] if s.get("name", "").startswith("Optionally update"))
    secret_token = "ghp_synthetic_write_fail_token_654321"
    _write_executable(tmp_path / "curl", f"""#!/usr/bin/env bash
set -eu
method=GET
while (( $# )); do
  case "$1" in
    -o) out="$2"; shift ;;
    -X) method="$2"; shift ;;
  esac
  shift
done
if [[ "$method" == GET ]]; then
  cp live "$out"
  echo 200
  exit 0
fi
echo "{write_status}"
exit {write_rc}
""")
    _write_executable(tmp_path / "git", "#!/usr/bin/env bash\nexit 0\n")
    live_sha = "b" * 40
    (tmp_path / "live").write_text(json.dumps({"value": json.dumps({"commit_sha": live_sha})}))
    (tmp_path / "lkgr-state.json").write_text(json.dumps({"commit_sha": COMMIT_SHA}))
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
           "LKGR_VAR_TOKEN": secret_token, "GH_REPO": "synthetic/repo", "COMMIT_SHA": COMMIT_SHA}
    proc = subprocess.run([BASH, "-c", update["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert proc.returncode == 1
    assert "::error::Failed to update repository variable SHIFTEZ_LKGR_STATE" in proc.stderr
    assert f"HTTP {write_status}" in proc.stderr
    assert secret_token not in proc.stdout + proc.stderr


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_release_trivy_uses_mirror_retry_and_never_retries_vulnerabilities(tmp_path):
    steps = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["build-and-publish"]["steps"]
    scan = next(s for s in steps if s.get("name") == "Scan image with Trivy")
    sbom = next(s for s in steps if s.get("name") == "Generate SPDX SBOM with Trivy")
    assert "aquasec/trivy:0.77.0" not in scan["run"]
    assert "aquasec/trivy:0.77.0" not in sbom["run"]
    assert scan["env"]["TRIVY_IMAGE"] == "ghcr.io/aquasecurity/trivy:0.77.0"
    assert scan["env"]["TRIVY_MIRROR_IMAGE"] == "mirror.gcr.io/aquasec/trivy:0.77.0"
    assert sbom["env"]["TRIVY_IMAGE"] == "ghcr.io/aquasecurity/trivy:0.77.0"

    def run_trivy(step, mode):
        case_dir = tmp_path / mode
        case_dir.mkdir()
        _write_executable(case_dir / "docker", """#!/usr/bin/env bash
set -eu
echo "$*" >> docker_calls
cmd="$1"
count_file="count_${cmd}"
n=$(( $(cat "$count_file" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$count_file"
if [[ "$cmd" == "pull" ]]; then
  case "$MODE" in
    mirror_fallback)
      [[ "$2" == "$TRIVY_MIRROR_IMAGE" ]] && exit 0
      exit 1
      ;;
    pull_exhausted)
      exit 1
      ;;
    *)
      exit 0
      ;;
  esac
elif [[ "$cmd" == "tag" ]]; then
  exit 0
elif [[ "$cmd" == "run" ]]; then
  case "$MODE" in
    vuln_found)
      exit 2
      ;;
    scan_recovers)
      (( n < 3 )) && exit 1
      exit 0
      ;;
    scan_exhausted)
      exit 1
      ;;
    sbom_recovers)
      (( n < 3 )) && exit 1
      echo '{"spdxVersion":"SPDX-2.3"}' > "$GITHUB_WORKSPACE/sbom.spdx.json"
      exit 0
      ;;
    sbom_exhausted)
      exit 1
      ;;
    *)
      exit 0
      ;;
  esac
fi
""")
        env = {
            **os.environ,
            "PATH": f"{case_dir}:{os.environ['PATH']}",
            "LOCAL_TAG": "ghcr.io/shiftez-ai/shiftez-public:scan-abc123",
            "TRIVY_IMAGE": scan["env"]["TRIVY_IMAGE"],
            "TRIVY_MIRROR_IMAGE": scan["env"]["TRIVY_MIRROR_IMAGE"],
            "TRIVY_RETRY_DELAY": "0",
            "RUNNER_TEMP": str(case_dir / "temp"),
            "GITHUB_WORKSPACE": str(case_dir),
            "MODE": mode,
        }
        proc = subprocess.run([BASH, "-c", step["run"]], cwd=case_dir, env=env, capture_output=True, text=True, timeout=10)
        calls = (case_dir / "docker_calls").read_text().splitlines()
        return proc, calls

    # 1. Primary GHCR pull fails 3x -> falls back to mirror.gcr.io, tags locally, and scans cleanly.
    proc, calls = run_trivy(scan, "mirror_fallback")
    assert proc.returncode == 0, proc.stderr
    assert calls[:5] == [
        "pull ghcr.io/aquasecurity/trivy:0.77.0",
        "pull ghcr.io/aquasecurity/trivy:0.77.0",
        "pull ghcr.io/aquasecurity/trivy:0.77.0",
        "pull mirror.gcr.io/aquasec/trivy:0.77.0",
        "tag mirror.gcr.io/aquasec/trivy:0.77.0 ghcr.io/aquasecurity/trivy:0.77.0",
    ]

    # 2. Both registries fail -> fails loudly without running scan.
    proc, calls = run_trivy(scan, "pull_exhausted")
    assert proc.returncode == 1
    assert "::error::Failed to pull Trivy image" in proc.stderr
    assert all(line.startswith("pull ") for line in calls) and len(calls) == 6

    # 3. Real CRITICAL/HIGH vulnerability (exit 2) fails immediately on attempt 1 (ZERO retries).
    proc, calls = run_trivy(scan, "vuln_found")
    assert proc.returncode == 2
    assert "::error::Trivy found CRITICAL/HIGH vulnerabilities" in proc.stderr
    assert sum(1 for line in calls if line.startswith("run ")) == 1

    # 4. Operational scan failure (exit 1, e.g., DB CDN blip) retries and recovers on attempt 3.
    proc, calls = run_trivy(scan, "scan_recovers")
    assert proc.returncode == 0, proc.stderr
    assert sum(1 for line in calls if line.startswith("run ")) == 3

    # 5. Exhausted operational scan failures fail loudly.
    proc, calls = run_trivy(scan, "scan_exhausted")
    assert proc.returncode == 1
    assert "::error::Trivy scan failed after 3 attempts" in proc.stderr
    assert sum(1 for line in calls if line.startswith("run ")) == 3

    # 6. SBOM generation recovers after transient failures and fails loudly if exhausted.
    proc, calls = run_trivy(sbom, "sbom_recovers")
    assert proc.returncode == 0, proc.stderr
    assert len(calls) == 3
    proc, calls = run_trivy(sbom, "sbom_exhausted")
    assert proc.returncode == 1
    assert "::error::Trivy SBOM generation failed after 3 attempts" in proc.stderr
    assert len(calls) == 3


def test_release_workflow_contracts_and_security_hygiene():
    workflow_files = sorted(p.name for p in WORKFLOWS_DIR.glob("*.yml"))
    assert workflow_files == ["ci.yml", "dependency-review.yml", "release-trigger.yml", "release.yml", "review-gate.yml"]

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
    # Scheduled staging promotion belongs to the private deploy repository.
    assert set(triggers) == {"workflow_call", "push", "workflow_dispatch"}
    call_inputs = triggers["workflow_call"]["inputs"]
    assert {name: (spec["required"], spec["type"]) for name, spec in call_inputs.items()} == {
        "ci_run_id": (True, "string"),
        "ci_head_sha": (True, "string"),
        "ci_branch": (True, "string"),
    }
    assert "github.event.workflow_run.head_sha" in release_text  # trusted same-repository workflow_run provenance
    assert triggers["push"]["tags"] == ["v*"]
    assert "workflow_dispatch" in triggers

    # P0-3: inputs.ref must not exist so workflow_dispatch cannot mismatch GITHUB_SHA provenance.
    dispatch_inputs = triggers["workflow_dispatch"].get("inputs", {})
    assert "ref" not in dispatch_inputs
    assert "skip_deploy" in dispatch_inputs
    assert "promote_production" in dispatch_inputs
    assert "rollback_digest" in dispatch_inputs
    assert "attested_digest" in dispatch_inputs and "release_tag" in dispatch_inputs
    assert "release_notes" in dispatch_inputs
    assert dispatch_inputs["release_notes"]["type"] == "string"
    assert dispatch_inputs["release_notes"]["required"] is False
    assert dispatch_inputs["release_notes"]["default"] == ""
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
        "publish-attested-release",
        "agent_access",
        "dispatch-deploy",
        "record-lkgr",
        "github-release",
    ]

    # 1. plan-release: red-main fail-closed gate, fetch-depth: 0, rollback provenance verify, run_dev/stg/prod outputs
    plan_job = jobs["plan-release"]
    assert "inputs.ci_branch == 'main'" in plan_job["if"]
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
    rollback_only = "github.event_name == 'workflow_dispatch' && (inputs.rollback_digest != '' || inputs.attested_digest != '')"
    assert [step["if"] for step in plan_job["steps"] if step.get("uses", "").startswith("docker/")] == [rollback_only] * 2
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
    assert "inputs.ci_branch == 'main'" in build_job["if"]
    assert "inputs.ci_head_sha != ''" in build_job["if"]
    assert build_job["runs-on"] == "ubuntu-24.04"
    checkout_step = build_job["steps"][0]
    # CI identifies one immutable revision. Manual and tag runs leave ref empty (the event checkout).
    for job in (plan_job, build_job):
        checkout = job["steps"][0]["with"]
        assert checkout["ref"] == "${{ inputs.ci_head_sha }}"
        assert checkout["persist-credentials"] is False
        assert not any("git fetch" in step.get("run", "") for step in job["steps"])
    assert checkout_step["with"].get("fetch-depth", 1) == 1
    assert "sparse-checkout" not in checkout_step["with"]
    verify_checkout = next(step for step in build_job["steps"] if step.get("name") == "Check out the verified CI commit")
    assert verify_checkout["if"] == "inputs.ci_run_id != ''"
    assert verify_checkout["env"]["CI_HEAD_SHA"] == "${{ inputs.ci_head_sha }}"
    assert '[[ "$(git rev-parse HEAD)" == "${CI_HEAD_SHA}" ]]' in verify_checkout["run"]
    tag_step = next(step for step in build_job["steps"] if step.get("name") == "Verify tag matches app version")
    assert "apps.api.version" in tag_step["run"]
    assert tag_step["if"] == "startsWith(github.ref, 'refs/tags/v')"

    # 3. dispatch-deploy: hands the exact digest to the private repository and touches nothing else
    dispatch_job = jobs["dispatch-deploy"]
    assert dispatch_job["needs"] == ["plan-release", "build-and-publish", "agent_access"]
    assert dispatch_job["runs-on"] == "ubuntu-24.04"
    assert dispatch_job["timeout-minutes"] == 5
    assert dispatch_job["permissions"] == {"contents": "read"}
    assert dispatch_job["outputs"] == {"dispatched": "${{ steps.dispatch.outputs.dispatched }}"}
    (dispatch_step,) = dispatch_job["steps"]
    assert dispatch_step["env"]["PRIVATE_DEPLOY_EVENT_TYPE"] == "${{ vars.PRIVATE_DEPLOY_EVENT_TYPE || 'shiftez-release' }}"
    for name, rolled_back, built in (
        ("IMAGE_REF", "image_ref", "image_ref"), ("DIGEST", "digest", "digest"), ("COMMIT_SHA", "target_commit_sha", "commit_sha"),
    ):
        assert dispatch_step["env"][name] == (
            f"${{{{ needs.plan-release.outputs.mode == 'rollback' && needs.plan-release.outputs.{rolled_back} "
            f"|| needs.build-and-publish.outputs.{built} }}}}")

    # 4. record-lkgr: red-main fail-closed gate, fetch-depth: 0, monotonicity check, explicit dispatch metadata
    lkgr_job = jobs["record-lkgr"]
    assert lkgr_job["needs"] == ["plan-release", "build-and-publish", "dispatch-deploy"]
    assert lkgr_job["runs-on"] == "ubuntu-24.04"
    assert lkgr_job["permissions"] == {"contents": "read"}
    assert "always()" in lkgr_job["if"]
    assert "!cancelled()" in lkgr_job["if"]
    assert "inputs.ci_run_id != ''" in lkgr_job["if"]
    assert "github.event_name == 'push'" in lkgr_job["if"]
    assert "inputs.ci_branch == 'main'" in lkgr_job["if"]
    assert "inputs.ci_head_sha != ''" in lkgr_job["if"]
    assert "needs.plan-release.outputs.mode == 'build'" in lkgr_job["if"]
    assert "needs.dispatch-deploy.result == 'success'" in lkgr_job["if"]
    assert "needs.plan-release.outputs.mode == 'skip_build'" in lkgr_job["if"]
    assert "needs.dispatch-deploy.result == 'skipped'" in lkgr_job["if"]
    lkgr_checkout = lkgr_job["steps"][0]
    assert lkgr_checkout["with"]["fetch-depth"] == 0
    lkgr_step = next(step for step in lkgr_job["steps"] if step.get("id") == "lkgr")
    # P1 #6: must consume plan-release's snapshot, not re-read vars.SHIFTEZ_LKGR_STATE
    assert lkgr_step["env"]["WORKFLOW_RUN_ID"] == "${{ inputs.ci_run_id }}"
    assert lkgr_step["env"]["PRIOR_LKGR_JSON"] == "${{ needs.plan-release.outputs.prior_lkgr_json }}"
    assert lkgr_step["env"]["PRIOR_SHA"] == "${{ needs.plan-release.outputs.lkgr_prior_sha }}"
    assert "needs.dispatch-deploy.outputs.dispatched" in lkgr_step["env"]["DISPATCHED"]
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


def test_release_workflow_job_graph_conditions_dispatch_only_verified_images():
    """Verify which jobs run for every trigger and mode, and that failures and cancellation stop the hand-off."""
    jobs = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def running(
        event_name: str,
        *,
        ref: str = "refs/heads/main",
        mode: str = "build",
        targets: str = "",
        skip_deploy: bool = False,
        rollback_digest: str = "",
        plan_res: str = "success",
        build_res: str = "success",
        dispatch_res: str = "success",
        agent_res: str = "success",
        checkout_sha: str = COMMIT_SHA,
        built_sha: str = COMMIT_SHA,
        cancelled: bool = False,
        ci_run_id: str = "",
        ci_head_sha: str = "",
        ci_branch: str = "main",
        source: dict[str, object] | None = None,
    ) -> list[str]:
        ctx: dict[str, object] = {
            "_cancelled": cancelled,
            "github": {"event_name": event_name, "ref": ref, "ref_name": ref.split("/", 2)[2], "sha": COMMIT_SHA,
                       "repository": "synthetic/repo", "event": {"workflow_run": source}},
            "inputs": {"ci_run_id": ci_run_id, "ci_head_sha": ci_head_sha, "ci_branch": ci_branch, "skip_deploy": skip_deploy,
                       "rollback_digest": rollback_digest},
            "needs": {
                "plan-release": {"result": plan_res, "outputs": {
                    "checkout_sha": checkout_sha,
                    "mode": mode, **{f"run_{name}": str(name in targets.split()).lower() for name in ("dev", "stg", "prod")}}},
                "build-and-publish": {"result": build_res, "outputs": {"commit_sha": built_sha}},
                "dispatch-deploy": {"result": dispatch_res},
                "agent_access": {"result": agent_res},
            },
        }
        return [name for name in jobs if _eval_gha_expr(jobs[name]["if"], ctx)]

    plan, build, publish, dispatch, record = ("plan-release", "build-and-publish", "github-release",
                                             "dispatch-deploy", "record-lkgr")

    # workflow_run's default-branch SHA can advance while the verified image is in flight.
    source = {"head_branch": "main", "head_sha": "b" * 40, "conclusion": "success",
              "event": "push", "head_repository": {"full_name": "synthetic/repo"}}
    ci = {"event_name": "workflow_run", "ci_head_sha": source["head_sha"], "ci_run_id": "42",
          "targets": "dev", "built_sha": source["head_sha"], "checkout_sha": source["head_sha"]}
    assert running(**ci, source=source) == [plan, build, dispatch, record]
    for wrong in ({"event": "pull_request"}, {"conclusion": "failure"}, {"conclusion": "cancelled"},
                  {"head_sha": COMMIT_SHA}, {"head_repository": {"full_name": "fork/repo"}}):
        assert plan not in running(**ci, source={**source, **wrong})
    for result in ("failure", "cancelled", "skipped", "in_progress"):
        assert running(**ci, source=source, build_res=result) == [plan, build]
    assert running(**{**ci, "targets": ""}, source=source, mode="already_verified") == [plan]

    # A call from ci.yml keeps the caller's push event. It releases only main or release/*, and only the verified commit.
    from_ci = {"event_name": "push", "ci_run_id": "9001", "ci_head_sha": COMMIT_SHA, "ci_branch": "main", "targets": "dev"}
    assert running(**from_ci) == [plan, build, dispatch, record]
    for wrong in (
        {"ci_head_sha": "f" * 40},
        {"ci_head_sha": ""},
        {"ci_run_id": ""},
        {"ci_run_id": "", "ci_head_sha": ""},  # A plain push to main is not a release
        {"ci_branch": "feature"},
        {"ci_branch": "releases"},
        {"ci_branch": "refs/tags/release/v0.1"},
        {"event_name": "pull_request"},
        {"event_name": "schedule"},
    ):
        assert not {plan, record} & set(running(**{**from_ci, **wrong})), wrong
    assert plan not in running("schedule")

    # A hotfix branch is built and attested, but requests no deploy and never moves LKGR, whatever its other jobs report.
    hotfix = {**from_ci, "ref": "refs/heads/release/v0.1", "ci_branch": "release/v0.1", "targets": ""}
    for dispatch_res in ("skipped", "success"):
        assert running(**hotfix, dispatch_res=dispatch_res) == [plan, build]
    assert running(**{**hotfix, "mode": "skip_build", "build_res": "skipped", "dispatch_res": "skipped"}) == [plan]
    for wrong in ({"ci_head_sha": "f" * 40}, {"ci_run_id": ""}, {"event_name": "pull_request"}):
        assert not {plan, record} & set(running(**{**hotfix, **wrong})), wrong
    assert build not in running(**{**hotfix, "ci_head_sha": "f" * 40})

    docs_only = {**from_ci, "mode": "skip_build", "targets": "", "build_res": "skipped", "dispatch_res": "skipped"}
    assert running(**docs_only) == [plan, record]

    # LKGR advances only when the image was published and the hand-off did not fail.
    for failed in ({"build_res": "failure", "dispatch_res": "skipped"}, {"dispatch_res": "failure"},
                   {"dispatch_res": "skipped"}, {"dispatch_res": "cancelled"}, {"plan_res": "failure"}):
        assert record not in running(**{**from_ci, **failed}), failed
    assert record not in running(**{**docs_only, "build_res": "failure"})

    # Tags and manual builds hand off but never move LKGR.
    for tag, targets in (("v0.1.3", "stg prod"), ("v0.1.3-rc.1", "stg")):
        assert running("push", ref=f"refs/tags/{tag}", targets=targets) == [plan, build, "agent_access", dispatch, publish]
        for result in ("skipped", "cancelled", "failure"):
            assert dispatch not in running("push", ref=f"refs/tags/{tag}", targets=targets, agent_res=result)
        # No release without a published image, but a failed hand-off does not hold it back.
        for stop in ({"build_res": "failure"}, {"build_res": "cancelled"}, {"build_res": "skipped"}, {"mode": "rollback"}):
            assert publish not in running("push", ref=f"refs/tags/{tag}", targets=targets, **stop), stop
        assert publish in running("push", ref=f"refs/tags/{tag}", targets=targets, dispatch_res="failure")
    assert publish not in running("workflow_dispatch", ref="refs/tags/v0.1.3", targets="stg")
    # ci.yml grants the permission to its call for main and release/*, so a call must never reach this job.
    for ref in ("refs/heads/main", "refs/heads/release/v0.1", "refs/tags/v0.1.3"):
        assert publish not in running(**{**from_ci, "ref": ref}), ref
    for ref in ("refs/heads/main", "refs/heads/release/v0.1"):
        assert running("workflow_dispatch", ref=ref, targets="stg") == [plan, build, "agent_access", dispatch]
    assert running("workflow_dispatch", skip_deploy=True) == [plan, build]
    assert dispatch not in running("workflow_dispatch", skip_deploy=True, targets="dev stg prod")

    # CalVer post-live tags are a strict no-op: only plan-release runs.
    calver_noop = running(
        "push",
        ref="refs/tags/v2026.12.30.1",
        mode="calver_tag_noop",
        targets="",
        build_res="skipped",
    )
    assert calver_noop == [plan]

    # Only a tag or manual staging build may run candidate code, even if a CI call requests staging.
    for event in ("workflow_run", "push", "pull_request", "schedule"):
        assert "agent_access" not in running(**{**from_ci, "event_name": event, "targets": "stg"})
    for event, ref in (("push", "refs/tags/v0.1.3"), ("workflow_dispatch", "refs/heads/main")):
        for sha in ("", "f" * 40):
            jobs_run = running(event, ref=ref, targets="stg", checkout_sha=sha, agent_res="skipped")
            assert "agent_access" not in jobs_run and dispatch not in jobs_run
            assert dispatch not in running(event, ref=ref, targets="stg", built_sha=sha)

    # A Tier 0 rollback skips the build and needs only one target.
    rollback = {"event_name": "workflow_dispatch", "mode": "rollback", "rollback_digest": PRIOR_DIGEST, "build_res": "skipped"}
    for targets in ("dev", "stg", "prod", "dev stg prod"):
        assert running(**rollback, targets=targets) == [plan, dispatch], targets
    assert running(**rollback) == [plan]

    # An unpublished or unverified image, an unexpected mode, and a cancelled run are never handed off.
    for base in (from_ci, {**rollback, "targets": "prod"}):
        for stop in ({"plan_res": "failure"}, {"build_res": "failure"}, {"build_res": "cancelled"}, {"cancelled": True},
                     {"mode": "promote_lkgr"}, {"mode": "skip_build"}, {"mode": ""}):
            assert dispatch not in running(**{**base, **stop}), (base, stop)
    assert record not in running(**from_ci, cancelled=True)


def _github_release_step(job: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    checkout, step = job["steps"]  # type: ignore[misc]
    return checkout, step


def _run_github_release(tmp_path: Path, *, view: tuple[int, str] = (1, "release not found"), **overrides: str):
    """Run the real release step with a stub gh whose view gives this exit code and message; returns the process, calls, and rendered notes."""
    _, step = _github_release_step(yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["github-release"])
    case = Path(tempfile.mkdtemp(dir=tmp_path))
    calls = case / "calls"
    notes_copy = case / "notes.md"
    _write_executable(case / "gh", f"""#!/usr/bin/env bash
printf '%s\\0' "$@" >> "{calls}"
printf '\\n\\0' >> "{calls}"
if [[ "$2" == view ]]; then printf '%s\\n' "$VIEW_MESSAGE" >&2; exit {view[0]}; fi
if [[ "$2" == create ]]; then
  prev=""
  for arg in "$@"; do
    if [[ "$prev" == "--notes-file" ]]; then cp "$arg" "{notes_copy}"; fi
    prev="$arg"
  done
fi
""")
    env = {**os.environ, "PATH": f"{case}{os.pathsep}{os.environ['PATH']}", "IMAGE_NAME": REPO, "TAG": "v0.1.9",
           "DIGEST": TARGET_DIGEST, "COMMIT_SHA": COMMIT_SHA, "GH_REPO": "synthetic/repo", "GH_TOKEN": "synthetic",
           "VIEW_MESSAGE": view[1], **overrides}
    result = subprocess.run([BASH or "bash", "-c", step["run"]], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    recorded = calls.read_text(encoding="utf-8").split("\n\0")[:-1] if calls.exists() else []
    notes = notes_copy.read_text(encoding="utf-8") if notes_copy.exists() else ""
    return result, [call.split("\0")[:-1] for call in recorded], notes


def test_github_release_job_is_the_only_one_that_may_write_contents():
    jobs = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    job = jobs["github-release"]
    assert job["permissions"] == {"contents": "write"}
    assert [name for name, other in jobs.items() if other["permissions"].get("contents") == "write"] == ["publish-attested-release", "github-release"]
    assert job["needs"] == ["plan-release", "build-and-publish"]
    assert "github.event_name == 'push'" in job["if"] and "startsWith(github.ref, 'refs/tags/v')" in job["if"]
    assert not [name for name, other in jobs.items() if "github-release" in other.get("needs", [])]
    checkout, step = _github_release_step(job)
    outputs = "needs.build-and-publish.outputs"
    assert str(checkout.get("uses", "")).startswith("actions/checkout@")
    assert checkout["with"] == {"ref": f"${{{{ {outputs}.commit_sha }}}}", "fetch-depth": 0, "persist-credentials": False}
    assert step["name"] == "Create the release unless it exists"
    assert step["env"] == {
        "TAG": f"${{{{ {outputs}.release_tag }}}}", "DIGEST": f"${{{{ {outputs}.digest }}}}",
        "COMMIT_SHA": f"${{{{ {outputs}.commit_sha }}}}",
        "GH_REPO": "${{ github.repository }}", "GH_TOKEN": "${{ github.token }}"}
    assert "${{" not in step["run"]


@pytest.mark.parametrize("tag,prerelease", [("v0.1.9", False), ("v0.1.9-rc.1", True), ("v0.1.9-beta", True)])
def test_github_release_names_the_digest_and_commit_above_the_generated_notes(tmp_path, tag, prerelease):
    result, calls, notes = _run_github_release(tmp_path, TAG=tag)
    assert result.returncode == 0, result.stderr
    view, create = calls
    assert view == ["release", "view", tag] and create[:3] == ["release", "create", tag]
    assert {"--notes-file", "--verify-tag"} <= set(create) and "--generate-notes" not in create
    assert ("--prerelease" in create) == prerelease
    assert notes.startswith(f"**Image:** `{TARGET_REF}`\n\n**Commit:** `{COMMIT_SHA}`\n\n")
    assert "### New\n\n" in notes and not re.search(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_-]+", notes)


def test_github_release_leaves_an_existing_release_alone(tmp_path):
    result, calls, _ = _run_github_release(tmp_path, view=(0, ""))
    assert result.returncode == 0 and calls == [["release", "view", "v0.1.9"]]
    assert "Release v0.1.9 already exists" in result.stdout


@pytest.mark.parametrize("code,message", [
    (1, "non-200 OK status code: 401 Unauthorized"), (1, "HTTP 403: Resource not accessible by integration"),
    (1, "HTTP 500: Internal Server Error"), (1, "HTTP 404: Not Found"), (1, "error connecting to api.github.com"), (1, ""),
    (2, "release not found"), (2, ""), (4, "To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN variable"),
    (127, "gh: command not found")])
def test_github_release_creates_nothing_when_github_does_not_clearly_say_it_is_missing(tmp_path, code, message):
    result, calls, _ = _run_github_release(tmp_path, view=(code, message))
    assert result.returncode == 1 and calls == [["release", "view", "v0.1.9"]]
    assert f"::error::Could not tell whether release v0.1.9 exists (gh exit {code})" in result.stdout
    assert message in result.stderr


@pytest.mark.parametrize("name,value", [
    ("TAG", ""), ("TAG", "main"), ("TAG", "v1 --draft"), ("DIGEST", ""), ("DIGEST", "sha256:abc"), ("COMMIT_SHA", "abc")])
def test_github_release_refuses_unverified_values(tmp_path, name, value):
    result, calls, _ = _run_github_release(tmp_path, **{name: value})
    assert result.returncode == 1 and calls == [] and "Invalid" in result.stderr


def test_release_notes_use_the_labels_of_this_repository():
    notes = yaml.safe_load((ROOT / ".github/release.yml").read_text(encoding="utf-8"))["changelog"]
    assert {"kind:ci", "kind:test"} <= set(notes["exclude"]["labels"])
    assert [label for category in notes["categories"] for label in category["labels"]] == [
        "kind:safety", "kind:privacy", "kind:bug", "kind:gap", "kind:perf", "kind:design", "kind:data", "*"]


PRIVATE_REPO = "synthetic-owner/synthetic-private.repo"
DISPATCH_TOKEN = "synthetic-dispatch-token"


def _run_dispatch(tmp_path: Path, *, http: str = "204", curl_exit: int = 0, **overrides: str):
    """Run the real dispatch step with a stub curl; returns the process, outputs, summary and the request (or None)."""
    data = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    (step,) = data["jobs"]["dispatch-deploy"]["steps"]
    case = Path(tempfile.mkdtemp(dir=tmp_path))
    bin_dir, temp_dir, sent = case / "bin", case / "tmp", case / "sent"
    for directory in (bin_dir, temp_dir, sent):
        directory.mkdir()
    # Like the real API and curl, the stub names the private repository in its response and errors.
    _write_executable(bin_dir / "curl", f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" > "{sent}/args"
out=""
while (( $# )); do
  case "$1" in
    -o) out="$2"; shift ;;
    -H) [[ "$2" != @* ]] || {{ cp "${{2#@}}" "{sent}/auth"; stat -c %a "${{2#@}}" > "{sent}/mode"; }}; shift ;;
    --data-binary) cp "${{2#@}}" "{sent}/payload"; shift ;;
  esac
  shift
done
if [[ -n "$out" ]]; then echo "{PRIVATE_REPO}" > "$out"; else echo "{PRIVATE_REPO}"; fi
echo "curl: {PRIVATE_REPO}" >&2
printf '%s' "{http}"
exit {curl_exit}
""")
    output, summary = case / "output", case / "summary"
    output.touch()
    summary.touch()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TMPDIR": str(temp_dir),
        "IMAGE_NAME": data["env"]["IMAGE_NAME"],
        "PRIVATE_DEPLOY_REPO": PRIVATE_REPO,
        "PRIVATE_DEPLOY_DISPATCH_TOKEN": DISPATCH_TOKEN,
        "PRIVATE_DEPLOY_EVENT_TYPE": "shiftez-release",
        "DEPLOY_MODE": "build",
        "RUN_DEV": "true",
        "RUN_STG": "false",
        "RUN_PROD": "false",
        "IMAGE_REF": TARGET_REF,
        "DIGEST": TARGET_DIGEST,
        "COMMIT_SHA": COMMIT_SHA,
        "RELEASE_TAG": "",
        "GITHUB_RUN_ID": "42",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        **overrides,
    }
    assert set(step["env"]) <= set(env)
    proc = subprocess.run([BASH, "-e", "-c", step["run"]], cwd=case, env=env, capture_output=True, text=True,
                          check=False, timeout=60)
    summary_text = summary.read_text(encoding="utf-8")
    # Whatever the outcome, the public log and summary never name the repository or the token, and no token file stays.
    public = proc.stdout + proc.stderr + summary_text + output.read_text(encoding="utf-8")
    assert not list(temp_dir.iterdir())
    for private in (env["PRIVATE_DEPLOY_REPO"], env["PRIVATE_DEPLOY_DISPATCH_TOKEN"]):
        assert not private or private not in public
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    request = {path.name: path.read_text(encoding="utf-8") for path in sent.iterdir()} or None
    return proc, outputs, summary_text, request


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    "overrides,mode",
    [
        ({}, "deploy"),
        ({"RUN_DEV": "false", "RUN_STG": "true", "RUN_PROD": "true", "RELEASE_TAG": "v1.2.3"}, "deploy"),
        ({"DEPLOY_MODE": "rollback", "RUN_DEV": "false", "RUN_PROD": "true"}, "rollback"),
        ({"DEPLOY_MODE": "rollback", "COMMIT_SHA": ""}, "rollback"),
        ({"PRIVATE_DEPLOY_EVENT_TYPE": "synthetic.event_1"}, "deploy"),
    ],
)
def test_dispatch_sends_only_public_artifact_metadata(tmp_path, overrides, mode):
    proc, outputs, summary, request = _run_dispatch(tmp_path, **overrides)
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"dispatched": "true"}
    want = {"RUN_DEV": "true", "RUN_STG": "false", "RUN_PROD": "false", "COMMIT_SHA": COMMIT_SHA, "RELEASE_TAG": "", **overrides}
    assert json.loads(request["payload"]) == {
        "event_type": overrides.get("PRIVATE_DEPLOY_EVENT_TYPE", "shiftez-release"),
        "client_payload": {
            "digest": TARGET_DIGEST,
            "image_ref": TARGET_REF,
            "commit_sha": want["COMMIT_SHA"],
            "release_tag": want["RELEASE_TAG"],
            "mode": mode,
            "run_dev": want["RUN_DEV"],
            "run_stg": want["RUN_STG"],
            "run_prod": want["RUN_PROD"],
            "source_run_id": "42",
        },
    }
    args = request["args"].splitlines()
    assert args[-1] == f"https://api.github.com/repos/{PRIVATE_REPO}/dispatches"
    assert args[args.index("--proto") + 1] == "=https"
    assert args[args.index("-X") + 1] == "POST"
    assert args[args.index("-o") + 1] == "/dev/null"
    assert not {"-L", "--location", "--retry"} & set(args), "a repeated or redirected request could deploy twice"
    assert DISPATCH_TOKEN not in request["args"]
    assert request["auth"] == f"Authorization: Bearer {DISPATCH_TOKEN}\n"
    assert request["mode"] == "600\n"
    for shown in (TARGET_REF, f"`{TARGET_DIGEST}`", f"**Mode:** `{mode}`", want["COMMIT_SHA"] or "<not-labeled>",
                  want["RELEASE_TAG"] or "<none>", *(f"`run_{name}={want[f'RUN_{name.upper()}']}`" for name in ("dev", "stg", "prod"))):
        assert shown in summary


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("missing", [("PRIVATE_DEPLOY_REPO",), ("PRIVATE_DEPLOY_DISPATCH_TOKEN",),
                                     ("PRIVATE_DEPLOY_REPO", "PRIVATE_DEPLOY_DISPATCH_TOKEN")])
def test_dispatch_is_skipped_cleanly_until_it_is_configured(tmp_path, missing):
    proc, outputs, summary, request = _run_dispatch(tmp_path, **dict.fromkeys(missing, ""))
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"dispatched": "false"}
    assert request is None
    assert "Private deploy dispatch not configured; immutable image published and verified" in summary
    assert TARGET_REF in summary


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    "bad",
    [
        {"PRIVATE_DEPLOY_REPO": "synthetic-private"},
        {"PRIVATE_DEPLOY_REPO": "synthetic/private/extra"},
        {"PRIVATE_DEPLOY_REPO": "synthetic/private?x=1"},
        {"PRIVATE_DEPLOY_REPO": "synthetic/private\nsecond"},
        {"PRIVATE_DEPLOY_DISPATCH_TOKEN": "synthetic\nX-Injected: 1"},
        {"PRIVATE_DEPLOY_EVENT_TYPE": "Bad Event"},
        {"PRIVATE_DEPLOY_EVENT_TYPE": "a" * 65},
        {"DIGEST": "sha256:bad"},
        {"DIGEST": ""},
        {"DIGEST": PRIOR_DIGEST},
        {"IMAGE_REF": f"ghcr.io/other/image@{TARGET_DIGEST}"},
        {"COMMIT_SHA": ""},
        {"COMMIT_SHA": "A" * 40},
        {"COMMIT_SHA": "abc", "DEPLOY_MODE": "rollback"},
        {"RELEASE_TAG": 'v1","mode":"rollback'},
        {"RELEASE_TAG": "1.2.3"},
        {"RUN_PROD": ""},
        {"RUN_PROD": "yes"},
        {"DEPLOY_MODE": "skip_build"},
        {"DEPLOY_MODE": ""},
    ],
)
def test_dispatch_rejects_invalid_values_before_any_request(tmp_path, bad):
    proc, outputs, summary, request = _run_dispatch(tmp_path, **bad)
    assert proc.returncode != 0
    assert (outputs, summary, request) == ({}, "", None)
    assert proc.stderr.count("\n") == 1, proc.stderr


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    "http,curl_exit,shown",
    [("200", 0, "200"), ("202", 0, "202"), ("307", 0, "307"), ("401", 0, "401"), ("404", 0, "404"), ("422", 0, "422"),
     ("500", 0, "500"), ("000", 6, "000"), ("", 28, "000"), (PRIVATE_REPO, 0, "000")],
)
def test_dispatch_fails_closed_unless_github_accepts_it(tmp_path, http, curl_exit, shown):
    proc, outputs, summary, request = _run_dispatch(tmp_path, http=http, curl_exit=curl_exit)
    assert proc.returncode != 0
    assert request is not None
    assert (outputs, summary) == ({}, "")
    assert f"was not accepted (HTTP {shown})" in proc.stderr


def _run_upload_limit(tmp_path: Path, *, existing: str | None, docker_exit: int = 0):
    """Run the real upload limit step on a config only the stub sudo can read. Returns process, calls, config text."""
    data = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    (step,) = [step for step in data["jobs"]["build-and-publish"]["steps"]
               if step.get("name") == "Limit Docker concurrent layer uploads"]
    assert step["env"] == {"DAEMON_CONFIG": "/etc/docker/daemon.json"}
    assert "/etc/" not in step["run"]
    bin_dir, calls, config = tmp_path / "bin", tmp_path / "calls", tmp_path / "docker" / "daemon.json"
    bin_dir.mkdir()
    calls.touch()
    if existing is not None:
        config.parent.mkdir()
        config.write_text(existing, encoding="utf-8")
        config.chmod(0o000)
    # Like root, the stub sudo can open the config; without it the file stays closed to the script.
    _write_executable(bin_dir / "sudo", f"""#!/usr/bin/env bash
echo "sudo $1" >> "{calls}"
if [[ -e "{config}" ]]; then chmod 600 "{config}"; fi
"$@"
code=$?
if [[ -e "{config}" ]]; then chmod 000 "{config}"; fi
exit "$code"
""")
    for name, exit_code in (("systemctl", 0), ("docker", docker_exit)):
        _write_executable(bin_dir / name, f'#!/usr/bin/env bash\necho "{name} $*" >> "{calls}"\nexit {exit_code}\n')
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TMPDIR": str(tmp_path),
           "DAEMON_CONFIG": str(config)}
    proc = subprocess.run([BASH, "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True,
                          check=False, timeout=60)
    config.chmod(0o600)
    return proc, calls.read_text(encoding="utf-8").splitlines(), config.read_text(encoding="utf-8")


def test_docker_upload_limit_runs_before_any_other_docker_step():
    steps = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["build-and-publish"]["steps"]
    (index,) = [i for i, step in enumerate(steps) if step.get("name") == "Limit Docker concurrent layer uploads"]
    (buildx,) = [i for i, step in enumerate(steps) if step.get("uses", "").startswith("docker/setup-buildx-action@")]
    assert index < buildx
    assert not any("docker" in step.get("run", "") + step.get("uses", "") for step in steps[:index])


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("docker_exit", [0, 1])
@pytest.mark.parametrize(
    "existing", [None, '{"exec-opts": ["native.cgroupdriver=cgroupfs"], "max-concurrent-uploads": 5}'])
def test_docker_upload_limit_updates_a_root_only_config(tmp_path, existing, docker_exit):
    proc, calls, config = _run_upload_limit(tmp_path, existing=existing, docker_exit=docker_exit)
    # The job stops when Docker does not come back.
    assert (proc.returncode == 0) == (docker_exit == 0), proc.stderr
    assert json.loads(config) == {**json.loads(existing or "{}"), "max-concurrent-uploads": 1}
    read = ["sudo cat"] if existing else []
    assert calls == ["sudo test", *read, "sudo install", "sudo systemctl", "systemctl restart docker", "docker info"]


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("existing", ["not json", "", "[]", "null", '"text"'])
def test_docker_upload_limit_leaves_an_invalid_config_alone(tmp_path, existing):
    proc, calls, config = _run_upload_limit(tmp_path, existing=existing)
    assert proc.returncode != 0
    assert config == existing
    assert calls == ["sudo test", "sudo cat"]


def _run_image_push(tmp_path: Path, *, failures: int, digest: str = TARGET_DIGEST):
    """Run the real push step; the stub docker fails the first `failures` pushes. Returns process, calls, outputs."""
    data = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    (step,) = [step for step in data["jobs"]["build-and-publish"]["steps"]
               if step.get("name") == "Tag and push exact built image"]
    bin_dir, calls, output = tmp_path / "bin", tmp_path / "calls", tmp_path / "output"
    bin_dir.mkdir()
    output.touch()
    _write_executable(bin_dir / "docker", f"""#!/usr/bin/env bash
echo "docker $*" >> "{calls}"
case "$1" in
  push)
    echo "layer progress"
    if (( $(grep -c '^docker push' "{calls}") <= {failures} )); then echo "unknown blob" >&2; exit 1; fi ;;
  buildx) echo '"{digest}"' ;;
esac
""")
    _write_executable(bin_dir / "sleep", f"""#!/usr/bin/env bash
echo "sleep $*" >> "{calls}"
""")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "IMAGE_NAME": REPO,
        "LOCAL_TAG": "local:built",
        "PRIMARY_TAG": f"{REPO}:one",
        "TAGS": f"{REPO}:one,{REPO}:two",
        "GITHUB_OUTPUT": str(output),
    }
    assert set(step["env"]) <= set(env)
    proc = subprocess.run([BASH, "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True,
                          check=False, timeout=60)
    return proc, calls.read_text(encoding="utf-8").splitlines(), output.read_text(encoding="utf-8").splitlines()


PUSH_ONE = f"docker push {REPO}:one"
PUSH_TWO_AND_INSPECT = [
    f"docker tag local:built {REPO}:two",
    f"docker push {REPO}:two",
    f"docker buildx imagetools inspect {REPO}:one --format {{{{json .Manifest.Digest}}}}",
]


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("failures", [0, 1, 3])
def test_image_push_retries_only_the_push_of_the_built_image(tmp_path, failures):
    proc, calls, outputs = _run_image_push(tmp_path, failures=failures)
    assert proc.returncode == 0, proc.stderr
    retries = [call for delay in (5, 10, 20)[:failures] for call in (f"sleep {delay}", PUSH_ONE)]
    assert calls == [f"docker tag local:built {REPO}:one", PUSH_ONE, *retries, *PUSH_TWO_AND_INSPECT]
    assert outputs == [f"digest={TARGET_DIGEST}", f"image_ref={TARGET_REF}"]
    # Every attempt's own output stays in the log.
    assert proc.stdout.count("layer progress") == failures + 2
    assert proc.stderr.count("unknown blob") == failures
    assert re.findall(r"Push attempt (\d)/4 failed", proc.stderr) == [str(n + 1) for n in range(failures)]


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_image_push_fails_closed_after_four_attempts(tmp_path):
    proc, calls, outputs = _run_image_push(tmp_path, failures=99)
    assert proc.returncode == 1
    assert calls == [f"docker tag local:built {REPO}:one", PUSH_ONE, "sleep 5", PUSH_ONE, "sleep 10", PUSH_ONE,
                     "sleep 20", PUSH_ONE]
    assert outputs == []
    assert f"::error::Push failed for {REPO}:one after 4 attempts." in proc.stderr


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("digest", ["", "sha256:short", "sha512:" + "2" * 64])
def test_image_push_rejects_a_malformed_manifest_digest(tmp_path, digest):
    proc, _, outputs = _run_image_push(tmp_path, failures=0, digest=digest)
    assert proc.returncode != 0
    assert outputs == []


def test_delivery_doc_covers_lkgr_schema_pinned_rollback_and_three_tier_runbook():
    delivery = (ROOT / "DELIVERY.md").read_text(encoding="utf-8")
    for required in (
        "SHIFTEZ_LKGR_STATE",
        "PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER",
        "dev >= stg >= prod",
        "dispatch-deploy",
        "repository_dispatch",
        "PRIVATE_DEPLOY_REPO",
        "PRIVATE_DEPLOY_DISPATCH_TOKEN",
        "PRIVATE_DEPLOY_EVENT_TYPE",
        "git merge-base --is-ancestor",
        "gh attestation verify",
        "3-Tier Hotfix & Emergency Rollback Runbook",
        "Tier 0",
        "rollback_digest",
        "rollback_target",
        "Tier 1",
        "Tier 2",
        "release/vX.Y",
        "vX.Y.(Z+1)",
        "migrations/versions/",
        "COMPATIBLE_RELEASE",
        "COMPATIBLE_SCHEMA",
        "## Schema Compatibility Between Releases",
    ):
        assert required in delivery, f"Expected {required!r} in DELIVERY.md"


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
def test_release_workflow_plan_and_record_lkgr_scripts_execute_end_to_end(tmp_path):
    """Execute the actual plan-release and record-lkgr bash steps in a synthetic repo."""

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
        "GITHUB_REF": "refs/heads/main",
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

    # Keep full commit history but exercise scope and ancestry with no app or docs in the working tree.
    for name in ("record-lkgr", "plan-release"):
        checkout = data["jobs"][name]["steps"][0]["with"]
        assert checkout["sparse-checkout-cone-mode"] is False
        git("sparse-checkout", "set", "--no-cone", *checkout["sparse-checkout"].splitlines())
        assert (repo / "scripts/ci_lkgr_revert.py").exists()
        assert not (repo / "apps/app.py").exists()
        assert not (repo / "README.md").exists()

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

    # Record initial LKGR at sha1 / PRIOR_DIGEST with explicit dispatch metadata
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
            "DISPATCHED": "true",
        },
    )
    lkgr1_text = (repo / "lkgr-state.json").read_text(encoding="utf-8")
    lkgr1 = json.loads(lkgr1_text)
    assert lkgr1["commit_sha"] == sha1
    assert lkgr1["digest"] == PRIOR_DIGEST
    meta1 = json.loads((repo / "lkgr-metadata.json").read_text(encoding="utf-8"))
    assert meta1["dispatched"] is True
    assert lkgr1_kv["dispatched"] == "true"
    assert "Private Deploy Dispatched:** `true`" in lkgr1_sum

    # 2. Docs-only green main commit (sha2) -> mode=skip_build, requests no deploy, snapshots prior_lkgr_json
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
            "DISPATCHED": "false",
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
            "DISPATCHED": "true",
        },
    )
    lkgr3_text = (repo / "lkgr-state.json").read_text(encoding="utf-8")
    lkgr3 = json.loads(lkgr3_text)
    assert lkgr3["commit_sha"] == sha3
    assert lkgr3["digest"] == TARGET_DIGEST
    assert lkgr3["previous_digest"] == PRIOR_DIGEST

    # Duplicate and superseded main events cannot rebuild, dispatch, or replace the LKGR artifact.
    for verified in (sha3, sha1):
        git("checkout", "--quiet", verified)
        _, replay, _ = run_bash(plan_script, {
            "EVENT_NAME": "workflow_call", "GITHUB_SHA": sha3, "EXPECTED_CI_HEAD_SHA": verified,
            "VERIFIED_BRANCH": "main", "PRIOR_LKGR_JSON": lkgr3_text, "ROLLBACK_DIGEST": "",
        })
        assert replay["mode"] == "already_verified"
        assert replay["run_dev"] == replay["run_stg"] == replay["run_prod"] == "false"
    git("checkout", "--quiet", sha3)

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
            "DISPATCHED": "true",
        },
    )
    assert backwards_kv["advanced"] == "false"
    assert backwards_kv["reason"] == "prior_lkgr_not_ancestor"
    assert "No Backwards Movement" in backwards_sum
    # Existing lkgr-state.json must still point at sha3, untouched!
    assert json.loads((repo / "lkgr-state.json").read_text(encoding="utf-8"))["commit_sha"] == sha3

    # A green release/* push always builds and requests nothing, whether main's LKGR is missing, the commit changes only
    # docs, or it changes the app.
    for sha, prior in ((sha3, ""), (sha2, lkgr1_text), (sha3, lkgr2_text)):
        git("checkout", "--quiet", sha)
        hotfix_env = {
            "EVENT_NAME": "workflow_call",
            "GITHUB_SHA": sha,
            "GITHUB_REF": "refs/heads/release/v0.1",
            "EXPECTED_CI_HEAD_SHA": sha,
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": prior,
        }
        _, kv_hotfix, _ = run_bash(plan_script, hotfix_env)
        assert kv_hotfix["mode"] == "build"
        assert kv_hotfix["change_reason"] == "release_branch_hotfix"
        assert kv_hotfix["run_dev"] == kv_hotfix["run_stg"] == kv_hotfix["run_prod"] == "false"
    unverified, _, _ = run_bash(plan_script, {**hotfix_env, "EXPECTED_CI_HEAD_SHA": sha1}, check=False)
    assert unverified.returncode != 0

    # 4. Push tag v0.1.3 (and Tier 2 backport v0.1.4): never requests dev, requests stg -> prod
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

    # 4b. Post-live CalVer tag (vYYYY.MM.DD.N): no-op guard skips build/deploy/release.
    _, kv_calver, sum_calver = run_bash(
        plan_script,
        {
            "EVENT_NAME": "push",
            "GITHUB_SHA": sha3,
            "GITHUB_REF": "refs/tags/v2026.12.30.1",
            "GITHUB_REF_NAME": "v2026.12.30.1",
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr3_text,
        },
    )
    assert kv_calver["mode"] == "calver_tag_noop"
    assert kv_calver["deployable_changed"] == "false"
    assert kv_calver["change_reason"] == "calver_tag_noop"
    assert kv_calver["run_dev"] == "false"
    assert kv_calver["run_stg"] == "false"
    assert kv_calver["run_prod"] == "false"
    assert "CalVer Release Tag (No-Op)" in sum_calver

    # 4c. workflow_dispatch(attested_digest) accepts CalVer vYYYY.MM.DD.N (N >= 1)
    # and rejects invalid CalVer calendar dates, seq 0, and stray release_notes.
    _, kv_calver_disp, sum_calver_disp = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "GITHUB_REF": "refs/heads/main",
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ATTESTED_DIGEST": PRIOR_DIGEST,
            "RELEASE_TAG": "v2026.12.30.1",
            "RELEASE_NOTES": "",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr3_text,
        },
    )
    assert kv_calver_disp["mode"] == "digest_release"
    assert kv_calver_disp["deployable_changed"] == "false"
    assert kv_calver_disp["release_tag"] == "v2026.12.30.1"
    assert kv_calver_disp["target_commit_sha"] == sha1
    assert kv_calver_disp["run_dev"] == "false"
    assert kv_calver_disp["run_stg"] == "false"
    assert kv_calver_disp["run_prod"] == "false"
    assert "v2026.12.30.1" in sum_calver_disp

    for bad_tag in ("v2026.02.31.1", "v2026.12.30.0", "2026.12.30.1"):
        bad_disp, _, _ = run_bash(
            plan_script,
            {
                "EVENT_NAME": "workflow_dispatch",
                "GITHUB_SHA": sha3,
                "GITHUB_REF": "refs/heads/main",
                "EXPECTED_CI_HEAD_SHA": "",
                "SKIP_DEPLOY": "false",
                "PROMOTE_PRODUCTION": "false",
                "ATTESTED_DIGEST": PRIOR_DIGEST,
                "RELEASE_TAG": bad_tag,
                "RELEASE_NOTES": "",
                "ROLLBACK_DIGEST": "",
                "ROLLBACK_TARGET": "stg",
                "PRIOR_LKGR_JSON": lkgr3_text,
            },
            check=False,
        )
        assert bad_disp.returncode != 0, bad_tag

    stray_notes, _, _ = run_bash(
        plan_script,
        {
            "EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": sha3,
            "GITHUB_REF": "refs/heads/main",
            "EXPECTED_CI_HEAD_SHA": "",
            "SKIP_DEPLOY": "false",
            "PROMOTE_PRODUCTION": "false",
            "ATTESTED_DIGEST": "",
            "RELEASE_TAG": "",
            "RELEASE_NOTES": "### New\n- Stray note",
            "ROLLBACK_DIGEST": "",
            "ROLLBACK_TARGET": "stg",
            "PRIOR_LKGR_JSON": lkgr3_text,
        },
        check=False,
    )
    assert stray_notes.returncode != 0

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

    # Before installing candidate dependencies, the checked-out tree must match the plan exactly.
    verify = data["jobs"]["agent_access"]["steps"][1]["run"]
    for candidate in (kv_tag, kv_rc, kv_disp_main, kv_disp_rel):
        assert candidate["checkout_sha"] == sha3
    run_bash(verify, {"CANDIDATE_SHA": sha3})
    for wrong in ("", "main", sha3[:12], sha2):
        rejected, _, _ = run_bash(verify, {"CANDIDATE_SHA": wrong}, check=False)
        assert rejected.returncode != 0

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

    gh_calls = gh_log.read_text(encoding="utf-8")
    assert f"attestation verify oci://{REPO}@{PRIOR_DIGEST} --repo ShiftEZ-ai/shiftez" in gh_calls


@pytest.mark.skipif(not BASH, reason="bash required to execute workflow step scripts")
def test_publish_attested_release_calver_tag_and_notes_execution(tmp_path):
    """Execute publish-attested-release step with stub docker/gh to verify
    read-before-create annotated CalVer tags strictly precede GHCR tagging,
    GHCR tag idempotency and digest-mismatch fail-closed guards,
    idempotent release reuse, and strict/fallback markdown notes."""
    jobs = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert jobs["github-release"]["permissions"] == {"contents": "write"}
    pub_job = jobs["publish-attested-release"]
    step = next(
        s for s in pub_job["steps"]
        if s.get("name") == "Tag the already-attested image and create the release"
    )
    script = step["run"]
    tag_obj_sha = "d" * 40
    other_commit = "e" * 40

    def run_case(
        *,
        ref_mode: str = "missing",
        docker_mode: str = "missing",
        readback: str = "stored",
        source_kind: str = "manifest",
        registry: Path | None = None,
        rel_exists: bool = False,
        release_notes: str = "",
        release_tag: str = "v2026.12.30.1",
    ):
        case = Path(tempfile.mkdtemp(dir=tmp_path))
        registry = registry or case / "registry_digest"
        calls_file = case / "gh_calls"
        events_file = case / "events"
        notes_copy = case / "notes.md"
        _write_executable(
            case / "docker",
            f"""#!/usr/bin/env bash
printf 'docker\\0' >> "{events_file}"
printf '%s\\0' "$@" >> "{events_file}"
printf '\\n\\0' >> "{events_file}"
if [[ "$1" == "buildx" && "$2" == "imagetools" && "$3" == "inspect" ]]; then
  [[ "$4" == "{REPO}:{release_tag}" && "$5" == "--format" && "$6" == '{{{{json .Manifest.Digest}}}}' ]] || exit 2
  mode="{docker_mode}"
  if [[ -f "{registry}" ]]; then mode="{readback}"; fi
  case "$mode" in
    stored)
      cat "{registry}"
      exit 0
      ;;
    empty)
      exit 0
      ;;
    malformed)
      echo '"{TARGET_DIGEST}""'
      exit 0
      ;;
    missing)
      echo "ERROR: {REPO}:{release_tag}: not found" >&2
      exit 1
      ;;
    descriptor_missing)
      echo "ERROR: could not fetch content descriptor {PRIOR_DIGEST}" \\
        "(application/vnd.oci.image.config.v1+json) from remote: not found" >&2
      exit 1
      ;;
    other_tag)
      echo "ERROR: {REPO}:{release_tag}-other: not found" >&2
      exit 1
      ;;
    mixed_success)
      echo "ERROR: unauthorized" >&2
      echo '"{TARGET_DIGEST}"'
      exit 0
      ;;
    mixed_error|mixed_output|wrong_exit)
      echo "ERROR: {REPO}:{release_tag}: not found" >&2
      if [[ "$mode" == mixed_error ]]; then echo "ERROR: unauthorized" >&2; fi
      if [[ "$mode" == mixed_output ]]; then echo '"{PRIOR_DIGEST}"'; fi
      if [[ "$mode" == wrong_exit ]]; then exit 2; fi
      exit 1
      ;;
    manifest_unknown)
      echo "ERROR: manifest unknown" >&2
      exit 1
      ;;
    same_digest)
      printf '"%s"\\n' "{TARGET_DIGEST}"
      exit 0
      ;;
    different_digest)
      printf '"%s"\\n' "{PRIOR_DIGEST}"
      exit 0
      ;;
    inspect_error)
      echo "ERROR: 503 Service Unavailable" >&2
      exit 1
      ;;
    unauthorized)
      echo "ERROR: unauthorized: denied" >&2
      exit 1
      ;;
  esac
fi
if [[ "$1" == "buildx" && "$2" == "imagetools" && "$3" == "create" ]]; then
  # Model Buildx's default conversion of a single manifest to a new index.
  digest="{TARGET_DIGEST}"
  if [[ "$4" == "--prefer-index=false" ]]; then
    shift
  elif [[ "{source_kind}" == "manifest" ]]; then
    digest="{PRIOR_DIGEST}"
  fi
  [[ "$4" == "--tag" && "$5" == "{REPO}:{release_tag}" && "$6" == "{REPO}@{TARGET_DIGEST}" && $# == 6 ]] || exit 2
  printf '"%s"\\n' "$digest" > "{registry}"
  exit 0
fi
echo "Unexpected docker args: $*" >&2
exit 1
""",
        )
        _write_executable(
            case / "git",
            """#!/usr/bin/env bash
case "$1" in
  tag) echo "v0.1.9"; exit 0 ;;
  merge-base) exit 0 ;;
  log) echo "chore: internal maintenance"; exit 0 ;;
esac
exit 0
""",
        )
        _write_executable(
            case / "gh",
            f"""#!/usr/bin/env bash
printf 'gh\\0' >> "{events_file}"
printf '%s\\0' "$@" >> "{events_file}"
printf '\\n\\0' >> "{events_file}"
printf '%s\\0' "$@" >> "{calls_file}"
printf '\\n\\0' >> "{calls_file}"
if [[ "$1" == "api" ]]; then
  if [[ "$2" == "--method" ]]; then
    if [[ "$4" == *"/git/tags" ]]; then
      echo '{{"sha":"{tag_obj_sha}"}}'
      exit 0
    fi
    if [[ "$4" == *"/git/refs" ]]; then
      echo '{{"ref":"refs/tags/{release_tag}"}}'
      exit 0
    fi
  elif [[ "$2" == *"/git/ref/tags/"* ]]; then
    case "{ref_mode}" in
      missing)
        echo "gh: Not Found (HTTP 404)" >&2
        exit 1
        ;;
      same_annotated)
        echo '{{"object":{{"type":"tag","sha":"{tag_obj_sha}"}}}}'
        exit 0
        ;;
      wrong_commit)
        echo '{{"object":{{"type":"tag","sha":"{tag_obj_sha}"}}}}'
        exit 0
        ;;
      lightweight)
        echo '{{"object":{{"type":"commit","sha":"{COMMIT_SHA}"}}}}'
        exit 0
        ;;
      api_error)
        echo "gh: Internal Server Error (HTTP 500)" >&2
        exit 1
        ;;
    esac
  elif [[ "$2" == *"/git/tags/"* ]]; then
    if [[ "{ref_mode}" == "wrong_commit" ]]; then
      echo '{{"object":{{"type":"commit","sha":"{other_commit}"}}}}'
    else
      echo '{{"object":{{"type":"commit","sha":"{COMMIT_SHA}"}}}}'
    fi
    exit 0
  fi
fi
if [[ "$1" == "release" && "$2" == "view" ]]; then
  if [[ "{1 if rel_exists else 0}" == "1" ]]; then
    echo '{{"tagName":"{release_tag}"}}'
    exit 0
  fi
  echo "release not found" >&2
  exit 1
fi
if [[ "$1" == "release" && "$2" == "create" ]]; then
  prev=""
  for arg in "$@"; do
    if [[ "$prev" == "--notes-file" ]]; then cp "$arg" "{notes_copy}"; fi
    prev="$arg"
  done
  exit 0
fi
echo "Unexpected gh args: $*" >&2
exit 1
""",
        )
        env = {
            **os.environ,
            "PATH": f"{case}{os.pathsep}{os.environ['PATH']}",
            "IMAGE_NAME": REPO,
            "DIGEST": TARGET_DIGEST,
            "RELEASE_TAG": release_tag,
            "RELEASE_NOTES": release_notes,
            "GH_REPO": "synthetic/repo",
            "GH_TOKEN": "synthetic",
            "COMMIT_SHA": COMMIT_SHA,
        }
        res = subprocess.run(
            [BASH or "bash", "-c", script],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        raw = calls_file.read_text(encoding="utf-8").split("\n\0")[:-1] if calls_file.exists() else []
        calls = [line.split("\0")[:-1] for line in raw]
        raw_events = events_file.read_text(encoding="utf-8").split("\n\0")[:-1] if events_file.exists() else []
        events = [line.split("\0")[:-1] for line in raw_events]
        notes = notes_copy.read_text(encoding="utf-8") if notes_copy.exists() else ""
        return res, calls, events, notes

    # 1. Missing tag + missing GHCR tag + empty release_notes ->
    # verifies Git tag & GHCR tag first, creates Git tag BEFORE GHCR tag, then creates release.
    res1, calls1, events1, notes1 = run_case(ref_mode="missing", docker_mode="missing", release_notes="")
    assert res1.returncode == 0, res1.stderr
    idx_git_read = next(i for i, e in enumerate(events1) if e[:3] == ["gh", "api", "repos/synthetic/repo/git/ref/tags/v2026.12.30.1"])
    idx_ghcr_read = next(i for i, e in enumerate(events1) if e[:4] == ["docker", "buildx", "imagetools", "inspect"])
    idx_git_tag = next(i for i, e in enumerate(events1) if e[:5] == ["gh", "api", "--method", "POST", "repos/synthetic/repo/git/tags"])
    idx_git_ref = next(i for i, e in enumerate(events1) if e[:5] == ["gh", "api", "--method", "POST", "repos/synthetic/repo/git/refs"])
    idx_ghcr_create = next(i for i, e in enumerate(events1) if e[:4] == ["docker", "buildx", "imagetools", "create"])
    idx_rel_create = next(i for i, e in enumerate(events1) if e[:3] == ["gh", "release", "create"])
    assert idx_git_read < idx_ghcr_read < idx_git_tag < idx_git_ref < idx_ghcr_create < idx_rel_create
    assert events1[idx_ghcr_create + 1] == events1[idx_ghcr_read]
    create1 = next(c for c in calls1 if c[:2] == ["release", "create"])
    assert "--verify-tag" in create1 and "--prerelease" not in create1
    assert f"**Image:** `{REPO}@{TARGET_DIGEST}`" in notes1
    assert f"**Commit:** `{COMMIT_SHA}`" in notes1
    assert "Maintenance and reliability updates." in notes1

    # 2. Missing tag + missing GHCR tag + custom strict release_notes -> preserves notes with provenance.
    res2, _, events2, notes2 = run_case(
        ref_mode="missing",
        docker_mode="missing",
        release_notes="### New\n\n- Faster schedules.",
    )
    assert res2.returncode == 0, res2.stderr
    assert any(e[:4] == ["docker", "buildx", "imagetools", "create"] for e in events2)
    assert f"**Image:** `{REPO}@{TARGET_DIGEST}`" in notes2
    assert "### New\n\n- Faster schedules." in notes2

    # 3. Existing annotated tag at matching commit + missing GHCR tag -> reuses Git tag, creates GHCR tag and release.
    res3, calls3, events3, _ = run_case(ref_mode="same_annotated", docker_mode="missing", rel_exists=False)
    assert res3.returncode == 0, res3.stderr
    assert not any(c[:2] == ["api", "--method"] for c in calls3)
    assert any(e[:4] == ["docker", "buildx", "imagetools", "create"] for e in events3)
    assert any(c[:2] == ["release", "create"] for c in calls3)

    # 4. Existing annotated tag + GHCR tag already at exact digest -> idempotent no-op for GHCR tag.
    res4, calls4, events4, _ = run_case(ref_mode="same_annotated", docker_mode="same_digest", rel_exists=True)
    assert res4.returncode == 0, res4.stderr
    assert not any(c[:2] == ["api", "--method"] for c in calls4)
    assert not any(e[:4] == ["docker", "buildx", "imagetools", "create"] for e in events4)
    assert not any(c[:2] == ["release", "create"] for c in calls4)

    res4b, calls4b, events4b, _ = run_case(ref_mode="same_annotated", docker_mode="same_digest", rel_exists=False)
    assert res4b.returncode == 0, res4b.stderr
    assert not any(e[:4] == ["docker", "buildx", "imagetools", "create"] for e in events4b)
    assert any(c[:2] == ["release", "create"] for c in calls4b)

    # 5. Existing Git tag pointing to different commit, lightweight tag, or API error ->
    # fail closed BEFORE inspecting or mutating GHCR.
    for bad_mode in ("wrong_commit", "lightweight", "api_error"):
        res_bad, calls_bad, events_bad, _ = run_case(ref_mode=bad_mode, docker_mode="missing")
        assert res_bad.returncode != 0, bad_mode
        assert not any(e[0] == "docker" for e in events_bad), f"{bad_mode} must not touch GHCR"
        assert not any(c[:2] == ["release", "create"] for c in calls_bad)

    # 6. Existing GHCR registry tag pointing to a different digest -> fail closed, refuse overwrite or Git tag creation.
    for ref_mode in ("missing", "same_annotated"):
        res_diff, calls_diff, events_diff, _ = run_case(ref_mode=ref_mode, docker_mode="different_digest")
        assert res_diff.returncode != 0, ref_mode
        assert PRIOR_DIGEST in res_diff.stderr and TARGET_DIGEST in res_diff.stderr
        assert not any(e[:4] == ["docker", "buildx", "imagetools", "create"] for e in events_diff)
        assert not any(c[:2] == ["api", "--method"] for c in calls_diff)
        assert not any(c[:2] == ["release", "create"] for c in calls_diff)

    # Formatted inspect can fail fetching config after resolving an existing tag.
    # Only the exact missing target permits writes. All other cases stop after the two reads.
    for bad_docker in (
        "descriptor_missing", "other_tag", "manifest_unknown", "mixed_error", "mixed_output",
        "mixed_success", "wrong_exit", "inspect_error", "unauthorized", "empty", "malformed",
    ):
        res_err, _, events_err, _ = run_case(ref_mode="missing", docker_mode=bad_docker)
        assert res_err.returncode != 0, bad_docker
        assert events_err == [events1[idx_git_read], events1[idx_ghcr_read]], bad_docker

    # A successful write is insufficient until the exact tag can be verified.
    for mode in ("different_digest", "missing", "manifest_unknown", "empty", "malformed", "unauthorized"):
        failed, calls, events, _ = run_case(readback=mode)
        assert failed.returncode != 0, mode
        assert [e[3] for e in events if e[0] == "docker"] == ["inspect", "create", "inspect"]
        assert not any(c[0] == "release" for c in calls)

    # After a transient readback failure, retry against the actual stored digest.
    for kind in ("manifest", "index"):
        registry = tmp_path / kind
        failed, calls, events, _ = run_case(source_kind=kind, registry=registry, readback="inspect_error")
        assert failed.returncode != 0
        assert not any(c[0] == "release" for c in calls)
        assert [e[3] for e in events if e[0] == "docker"] == ["inspect", "create", "inspect"]
        assert json.loads(registry.read_text()) == TARGET_DIGEST
        retry, calls, events, _ = run_case(ref_mode="same_annotated", source_kind=kind, registry=registry)
        assert retry.returncode == 0, retry.stderr
        assert [e[3] for e in events if e[0] == "docker"] == ["inspect"]
        assert not any(c[:2] == ["api", "--method"] for c in calls)
        assert sum(c[:2] == ["release", "create"] for c in calls) == 1
