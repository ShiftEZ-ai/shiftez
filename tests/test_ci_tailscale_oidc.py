"""Tests for scripts/ci_tailscale_oidc.py and the Tailscale steps in release.yml."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request

import pytest
import yaml

from scripts import ci_tailscale_oidc as oidc

ROOT = Path(__file__).resolve().parents[1]
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
BASH = shutil.which("bash")
DEPLOY_JOBS = {"deploy-dev": "dev", "deploy-staging": "stg", "deploy-production": "prod"}
CONNECT = "Connect ephemeral Tailscale node"
DISCONNECT = "Disconnect ephemeral Tailscale node"

REQUEST_TOKEN = "synthetic-request-token"
JWT = "synthetic.jwt.value"
ACCESS_TOKEN = "synthetic-access-token"
# Joined at runtime so secret scanning does not flag this synthetic value.
AUTH_KEY = "-".join(("tskey", "auth", "synthetic", "value"))
SECRETS = (REQUEST_TOKEN, JWT, ACCESS_TOKEN, AUTH_KEY)
REMOTE_OUTPUT = "private-remote-output /srv/synthetic/.env"
GOOD_RESPONSES = ({"value": JWT}, {"access_token": ACCESS_TOKEN}, {"key": AUTH_KEY})

ENV = {
    "DEPLOY_TAILSCALE_CLIENT_ID": "synthetic-client_1.x",
    "DEPLOY_TAILSCALE_AUDIENCE": "api.tailscale.com/synthetic-client",
    "DEPLOY_TAILSCALE_TAG": "tag:ci-deploy",
    "DEPLOY_ENV_NAME": "stg",
    "GITHUB_RUN_ID": "1234567890",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.invalid/token?api-version=2.0",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": REQUEST_TOKEN,
}


class FakeOpener:
    """Replays canned responses (JSON values, raw bytes, or exceptions) and records requests."""

    def __init__(self, *responses: object) -> None:
        self.responses = list(responses)
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request, timeout: float) -> io.BytesIO:
        assert timeout > 0
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(response if isinstance(response, bytes) else json.dumps(response).encode())


@pytest.fixture
def run(monkeypatch, tmp_path):
    def _run(*responses: object, **env_overrides: str | None):
        for name, value in {**ENV, **env_overrides}.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        opener = FakeOpener(*responses)
        monkeypatch.setattr(oidc, "_OPENER", opener)
        output = tmp_path / "auth-key"
        return oidc.main(["--output-file", str(output)]), opener, output

    return _run


# ---------------------------------------------------------------------------
# Helper script
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_url", "expected"),
    [
        ("https://oidc.example.invalid/t?v=2", "https://oidc.example.invalid/t?v=2&audience=https%3A%2F%2Fa.invalid%2Fx%3Fy%26z"),
        ("https://oidc.example.invalid/t", "https://oidc.example.invalid/t?audience=https%3A%2F%2Fa.invalid%2Fx%3Fy%26z"),
    ],
)
def test_oidc_token_url_appends_encoded_audience(request_url, expected):
    assert oidc.oidc_token_url(request_url, "https://a.invalid/x?y&z") == expected


def test_full_exchange_sends_expected_requests_and_writes_private_key_file(run, capsys, tmp_path):
    output = tmp_path / "auth-key"
    output.write_text("stale", encoding="utf-8")
    output.chmod(0o644)

    code, opener, output = run(*GOOD_RESPONSES)

    assert code == 0
    jwt_request, exchange_request, key_request = opener.requests

    assert jwt_request.get_method() == "GET"
    assert jwt_request.full_url == (
        "https://oidc.example.invalid/token?api-version=2.0&audience=api.tailscale.com%2Fsynthetic-client"
    )
    assert jwt_request.get_header("Authorization") == f"bearer {REQUEST_TOKEN}"

    assert exchange_request.get_method() == "POST"
    assert exchange_request.full_url == "https://api.tailscale.com/api/v2/oauth/token-exchange"
    assert exchange_request.get_header("Content-type") == "application/x-www-form-urlencoded"
    assert exchange_request.get_header("Authorization") is None
    assert urllib.parse.parse_qs(exchange_request.data.decode(), strict_parsing=True) == {
        "client_id": [ENV["DEPLOY_TAILSCALE_CLIENT_ID"]],
        "jwt": [JWT],
    }

    assert key_request.get_method() == "POST"
    assert key_request.full_url == "https://api.tailscale.com/api/v2/tailnet/-/keys"
    assert key_request.get_header("Authorization") == f"Bearer {ACCESS_TOKEN}"
    assert key_request.get_header("Content-type") == "application/json"
    assert json.loads(key_request.data) == {
        "capabilities": {
            "devices": {
                "create": {
                    "reusable": False,
                    "ephemeral": True,
                    "preauthorized": True,
                    "tags": ["tag:ci-deploy"],
                }
            }
        },
        "expirySeconds": 300,
        "description": "ephemeral ci deploy stg run 1234567890",
    }

    assert output.read_text(encoding="utf-8") == AUTH_KEY
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert [path.name for path in tmp_path.iterdir()] == ["auth-key"]

    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[:3] == [f"::add-mask::{value}" for value in (JWT, ACCESS_TOKEN, AUTH_KEY)]
    assert not any(secret in line for line in lines[3:] for secret in SECRETS)
    assert captured.err == ""


@pytest.mark.parametrize(
    ("name", "bad_values"),
    [
        ("DEPLOY_TAILSCALE_CLIENT_ID", (None, "", "has space", "id\n", "id?ephemeral=false", "id&x=1")),
        ("DEPLOY_TAILSCALE_AUDIENCE", (None, "", "has space", "aud\n", "aud\nother", "aud\t")),
        ("DEPLOY_TAILSCALE_TAG", (None, "", "ci", "tag:", "tag:-ci", "tag:CI", "tag:ci,tag:prod", "tag:ci\n")),
        ("ACTIONS_ID_TOKEN_REQUEST_URL", (None, "", "http://oidc.example.invalid/t", "https://x.invalid/a b", "https://x.invalid/#f")),
        ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", (None, "", "bad\r\nInjected: 1")),
        ("DEPLOY_ENV_NAME", (None, "", "Prod", "much-too-long-name")),
        ("GITHUB_RUN_ID", (None, "", "12a")),
    ],
)
def test_missing_or_malformed_configuration_fails_before_any_request(run, capsys, name, bad_values):
    for bad in bad_values:
        code, opener, output = run(*GOOD_RESPONSES, **{name: bad})
        assert code == 1, f"{name}={bad!r} was accepted"
        assert opener.requests == []
        assert not output.exists()
        captured = capsys.readouterr()
        assert name in captured.err
        assert REQUEST_TOKEN not in captured.out + captured.err


def _http_error(status: int) -> urllib.error.HTTPError:
    body = io.BytesIO(" ".join(SECRETS).encode())
    return urllib.error.HTTPError(f"https://x.invalid/?t={JWT}", status, " ".join(SECRETS), {}, body)


@pytest.mark.parametrize("failing_step", [0, 1, 2])
@pytest.mark.parametrize(
    "make_failure",
    [
        lambda: _http_error(403),
        lambda: _http_error(302),
        lambda: urllib.error.URLError(" ".join(SECRETS)),
        lambda: TimeoutError(" ".join(SECRETS)),
        lambda: ValueError(" ".join(SECRETS)),
        lambda: " ".join(SECRETS).encode(),
        lambda: {"message": " ".join(SECRETS)},
        lambda: list(SECRETS),
        lambda: {"value": "x\n::notice::y", "access_token": "x\n::notice::y", "key": "x\n::notice::y"},
        lambda: {"value": "", "access_token": "", "key": ""},
    ],
)
def test_failed_requests_never_reveal_secrets_or_write_a_key(run, capsys, failing_step, make_failure):
    code, opener, output = run(*GOOD_RESPONSES[:failing_step], make_failure())

    assert code == 1
    assert len(opener.requests) == failing_step + 1
    assert not output.exists()
    captured = capsys.readouterr()
    assert captured.err.startswith("Tailscale OIDC: ")
    assert not any(secret in captured.err for secret in SECRETS)
    # Only values already accepted from earlier steps may appear, and only as mask commands.
    accepted = (JWT, ACCESS_TOKEN, AUTH_KEY)[:failing_step]
    assert captured.out.splitlines() == [f"::add-mask::{value}" for value in accepted]


def test_errors_do_not_chain_the_original_exception(monkeypatch):
    monkeypatch.setattr(oidc, "_OPENER", FakeOpener(_http_error(500)))
    with pytest.raises(oidc.TailscaleOidcError, match=r"HTTP 500") as caught:
        oidc.fetch_github_oidc_token(oidc.load_config(ENV))
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_config_repr_hides_the_request_token():
    assert REQUEST_TOKEN not in repr(oidc.load_config(ENV))


def test_redirects_are_refused_so_bearer_tokens_stay_on_the_original_host():
    request = urllib.request.Request("https://a.invalid/", headers={"Authorization": "Bearer x"})
    handler = next(h for h in oidc._OPENER.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
    assert handler.redirect_request(request, None, 302, "Found", {}, "https://b.invalid/") is None


def test_unwritable_output_fails_cleanly(run, capsys, tmp_path):
    (tmp_path / "auth-key").mkdir()
    code, _, _ = run(*GOOD_RESPONSES)
    assert code == 1
    assert AUTH_KEY not in capsys.readouterr().err
    assert [path.name for path in tmp_path.iterdir()] == ["auth-key"]


# ---------------------------------------------------------------------------
# release.yml
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def test_release_workflow_image_permissions_and_action_allowlist(workflow):
    assert workflow["env"]["IMAGE_NAME"] == "ghcr.io/shiftez-ai/shiftez-public"
    assert workflow["permissions"] == {"contents": "read"}
    for name in DEPLOY_JOBS:
        assert workflow["jobs"][name]["permissions"] == {"contents": "read", "id-token": "write"}
    # build-and-publish needs the same permission for provenance attestation.
    assert {name for name, job in workflow["jobs"].items() if "id-token" in job.get("permissions", {})} == {
        "build-and-publish",
        *DEPLOY_JOBS,
    }
    for name, job in workflow["jobs"].items():
        assert job["runs-on"] == "ubuntu-24.04"
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"(?:actions|docker)/[A-Za-z0-9_.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
            assert "${{" not in step.get("run", ""), f"Expression inside a run script in {name}"


def test_image_is_labelled_with_the_database_roles_checksum(workflow):
    steps = workflow["jobs"]["build-and-publish"]["steps"]
    meta = next(step for step in steps if step.get("id") == "meta")
    assert "sha256sum infra/database-roles.sql" in meta["run"]
    builds = [step for step in steps if step.get("uses", "").startswith("docker/build-push-action@")]
    assert len(builds) == 1
    assert (
        "ai.shiftez.database-roles-sha256=${{ steps.meta.outputs.database_roles_sha256 }}"
        in builds[0]["with"]["labels"].splitlines()
    )


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("roles_present", [True, False])
def test_metadata_step_hashes_database_roles_or_fails_closed(workflow, tmp_path, roles_present):
    steps = workflow["jobs"]["build-and-publish"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "meta")
    repo, output = tmp_path / "repo", tmp_path / "output"
    (repo / "infra").mkdir(parents=True)
    output.touch()
    roles = b"-- synthetic roles\n"
    if roles_present:
        (repo / "infra" / "database-roles.sql").write_bytes(roles)
    git = ["git", "-c", "user.name=Synthetic", "-c", "user.email=tester@shiftez.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "synthetic"], cwd=repo, check=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    # GitHub runs steps with `bash -e` and no pipefail, so the checksum check must stand alone.
    proc = subprocess.run(
        [BASH, "-e", "-c", script],
        cwd=repo,
        env={
            **os.environ,
            "EVENT_NAME": "push",
            "GITHUB_SHA": commit,
            "GITHUB_REF_TYPE": "branch",
            "GITHUB_OUTPUT": str(output),
            "IMAGE_NAME": "ghcr.io/shiftez-ai/shiftez-public",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    lines = output.read_text(encoding="utf-8").splitlines()
    if roles_present:
        assert proc.returncode == 0, proc.stderr
        assert f"database_roles_sha256={hashlib.sha256(roles).hexdigest()}" in lines
    else:
        assert proc.returncode != 0
        assert "infra/database-roles.sql" in proc.stderr
        assert lines == []


def test_deploy_jobs_connect_before_ssh_and_always_disconnect(workflow):
    # A step's `if:` cannot read secrets, so the scripts themselves skip when Tailscale is not configured.
    gate = "vars.DEPLOY_ENABLED == 'true'"
    scripts = set()
    for job_name, env_name in DEPLOY_JOBS.items():
        job = workflow["jobs"][job_name]
        connect, disconnect = _step(job, CONNECT), _step(job, DISCONNECT)
        # Staging is skipped whenever dev was skipped as out of order, so it does not connect either.
        job_gate = gate + (" && needs.deploy-dev.outputs.superseded != 'true'" if job_name == "deploy-staging" else "")

        ssh_index = next(i for i, step in enumerate(job["steps"]) if "DEPLOY_SSH_KEY" in step.get("env", {}))
        assert job["steps"][0]["if"] == "vars.DEPLOY_ENABLED == 'true'"
        assert 0 < job["steps"].index(connect) < ssh_index
        assert job["steps"][-1] is disconnect

        assert connect["if"] == job_gate
        assert connect["env"] == {
            "DEPLOY_ENV_NAME": env_name,
            "DEPLOY_SSH_HOST": "${{ secrets.DEPLOY_SSH_HOST }}",
            "DEPLOY_TAILSCALE_CLIENT_ID": "${{ secrets.DEPLOY_TAILSCALE_CLIENT_ID }}",
            "DEPLOY_TAILSCALE_AUDIENCE": "${{ secrets.DEPLOY_TAILSCALE_AUDIENCE }}",
            "DEPLOY_TAILSCALE_TAG": "${{ secrets.DEPLOY_TAILSCALE_TAG }}",
        }
        assert disconnect["if"] == f"always() && {job_gate}"
        assert disconnect["continue-on-error"] is True
        assert disconnect["run"].splitlines() == [
            '[[ -f "${RUNNER_TEMP}/tailscale-connected" ]] || exit 0',
            "sudo tailscale logout || true",
            "sudo systemctl stop tailscaled || true",
            "sudo pkill -x tailscaled || true",
        ]
        scripts.add((connect["run"], disconnect["run"]))
    assert len(scripts) == 1, "The Tailscale steps must stay identical across environments"


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("failure", [None, "unconfigured", "host", "daemon", "daemon-fallback", "python3", "up", "ping"])
def test_connect_step_runs_in_order_and_never_leaves_the_key_behind(workflow, tmp_path, monkeypatch, failure):
    script = _step(workflow["jobs"]["deploy-staging"], CONNECT)["run"]
    assert script.count("SECONDS + 30") == 1
    script = script.replace("SECONDS + 30", "SECONDS + 0")
    assert script.count("/run/tailscale/tailscaled.sock") == 2
    script = script.replace("/run/tailscale/tailscaled.sock", str(tmp_path / "ts.sock"))
    if failure == "daemon-fallback":
        monkeypatch.chdir(tmp_path)  # bind by relative name: socket paths have a short length limit
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind("ts.sock")

    log = tmp_path / "calls.log"
    bin_dir, temp_dir, runner_temp = tmp_path / "bin", tmp_path / "tmp", tmp_path / "runner"
    for directory in (bin_dir, temp_dir, runner_temp):
        directory.mkdir()
    stubs = {
        "curl": "printf 'synthetic\\n'",
        "sleep": ":",
        "python3": '[[ "${FAIL}" != python3 ]] || exit 1\n[[ "$2" == --output-file ]]\nprintf key > "$3"',
        "sudo": (
            'if [[ "$1" == tee ]]; then cat >/dev/null; fi\n'
            'if [[ "$1" == systemctl && "${FAIL}" == daemon* ]]; then exit 1; fi\n'
            'if [[ "$1 $2" == "tailscale ping" ]]; then echo "private-peer-details"; fi\n'
            'if [[ "$1 $2" == "tailscale up" ]]; then echo "private-peer-details" >&2; f="${3#--auth-key=file:}"; [[ "$(cat "$f")" == key ]]; fi\n'
            '[[ "$1" != tailscale || "$2" != "${FAIL}" ]]'
        ),
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(
            f'#!{BASH}\nset -euo pipefail\nprintf \'%s\\n\' "{name} $*" >> "{log}"\n{body}\n', encoding="utf-8"
        )
        stub.chmod(0o755)

    proc = subprocess.run(
        [BASH, "-c", script],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "TMPDIR": str(temp_dir),
            "RUNNER_TEMP": str(runner_temp),
            "FAIL": failure or "",
            "DEPLOY_ENV_NAME": "stg",
            "DEPLOY_TAILSCALE_CLIENT_ID": "" if failure == "unconfigured" else ENV["DEPLOY_TAILSCALE_CLIENT_ID"],
            "DEPLOY_SSH_HOST": "--bad" if failure == "host" else "synthetic-host",
            "GITHUB_RUN_ID": "42",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert list(temp_dir.iterdir()) == []
    assert "private-peer-details" not in proc.stdout + proc.stderr
    assert "synthetic-host" not in proc.stdout + proc.stderr
    assert ENV["DEPLOY_TAILSCALE_CLIENT_ID"] not in proc.stdout + proc.stderr
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    # The disconnect step must clean up once the daemon runs, even when joining the tailnet fails.
    assert [path.name for path in runner_temp.iterdir()] == (
        [] if failure in ("unconfigured", "host", "daemon") else ["tailscale-connected"]
    )
    if failure == "unconfigured":
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == "Tailscale OIDC not configured; using direct SSH.\n"
        assert calls == ""
        return
    if failure == "host":
        assert proc.returncode != 0
        assert calls == ""
        return
    if failure == "daemon":
        assert proc.returncode != 0
        assert "tailscaled did not start." in proc.stderr
        assert "python3" not in calls  # no auth key is minted
        return
    if failure and failure != "daemon-fallback":
        assert proc.returncode != 0
        assert ("tailscale up" in calls) is (failure != "python3")
        assert ("tailscale ping" in calls) is (failure == "ping")
        return

    assert proc.returncode == 0, proc.stderr
    expected = [
        "curl -fsSL --proto =https --retry 3 https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg",
        "curl -fsSL --proto =https --retry 3 https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list",
        "sudo apt-get update -o Dir::Etc::sourcelist=sources.list.d/tailscale.list"
        " -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0\n",
        "sudo apt-get install -y --no-install-recommends tailscale",
        "sudo systemctl enable --now tailscaled",
        "python3 scripts/ci_tailscale_oidc.py --output-file ",
        "sudo tailscale up --auth-key=file:",
        "sudo tailscale ping --until-direct=false --timeout=5s --c=1 synthetic-host",
    ]
    positions = [calls.index(line) for line in expected]
    assert positions == sorted(positions)
    assert "--hostname=gh-ci-stg-42 --accept-routes=false --timeout=30s" in calls


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("connected", [True, False])
def test_disconnect_step_does_nothing_unless_tailscale_was_started(workflow, tmp_path, connected):
    script = _step(workflow["jobs"]["deploy-staging"], DISCONNECT)["run"]
    log, sudo = tmp_path / "calls.log", tmp_path / "sudo"
    sudo.write_text(f'#!{BASH}\nprintf \'%s\\n\' "$*" >> "{log}"\n', encoding="utf-8")
    sudo.chmod(0o755)
    if connected:
        (tmp_path / "tailscale-connected").touch()
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)}
    subprocess.run([BASH, "-e", "-c", script], env=env, check=True, timeout=60)
    expected = ["tailscale logout", "systemctl stop tailscaled", "pkill -x tailscaled"] if connected else None
    assert (log.read_text(encoding="utf-8").splitlines() if log.exists() else None) == expected


def _run_deploy_step(workflow, tmp_path, job_name, cwd=ROOT, **env_overrides):
    """Run a deploy step with a stub ssh; returns the process, the remote command (or None) and the summary."""
    step = next(s for s in workflow["jobs"][job_name]["steps"] if "DEPLOY_SSH_KEY" in s.get("env", {}))
    bin_dir, summary, remote = tmp_path / "bin", tmp_path / "summary", tmp_path / "remote"
    temp_dir = tmp_path / "tmp"
    bin_dir.mkdir()
    temp_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        f'#!{BASH}\nprintf \'%s\' "${{@: -1}}" > "{remote}"\n'
        f'stat -c %a "$TMPDIR"/* | sort -u > "{tmp_path / "modes"}"\n'
        f'echo "{REMOTE_OUTPUT}"; echo "{REMOTE_OUTPUT}" >&2\nexit "${{SSH_EXIT:-0}}"\n',
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    digest = f"sha256:{'2' * 64}"
    proc = subprocess.run(
        [BASH, "-c", step["run"]],
        cwd=cwd,
        env={
            **os.environ,
            **dict.fromkeys(step["env"], ""),
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "TMPDIR": str(temp_dir),
            "DEPLOY_ENV_NAME": DEPLOY_JOBS[job_name],
            "DEPLOY_MODE": "build",
            "DEPLOY_ENABLED": "true",
            "DEPLOY_SSH_HOST": "synthetic-host",
            "DEPLOY_SSH_USER": "synthetic-user",
            "DEPLOY_SSH_KEY": "synthetic-key",
            "DEPLOY_SSH_KNOWN_HOSTS": "synthetic-known-hosts",
            "DEPLOY_REMOTE_DIR": "/srv/synthetic",
            "IMAGE_NAME": workflow["env"]["IMAGE_NAME"],
            "IMAGE_REF": f"{workflow['env']['IMAGE_NAME']}@{digest}",
            "DIGEST": digest,
            "COMMIT_SHA": "a" * 40,
            "GITHUB_RUN_ID": "42",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_STEP_SUMMARY": str(summary),
            **env_overrides,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    # Whatever the outcome, the key and the captured SSH output are removed and never reach the public log.
    assert list(temp_dir.iterdir()) == []
    summary_text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    assert REMOTE_OUTPUT not in proc.stdout + proc.stderr + summary_text
    return (
        proc,
        remote.read_text(encoding="utf-8") if remote.exists() else None,
        summary_text,
    )


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("job_name", DEPLOY_JOBS)
@pytest.mark.parametrize("wrapper", [True, False])
@pytest.mark.parametrize(
    "code,message",
    [
        (0, None),
        (1, "Remote deploy failed (exit 1)"),
        (2, "Remote deploy receiver refused request (exit 2)"),
        (3, "Remote deploy slot busy (exit 3)"),
        (255, "Remote deploy failed (exit 255)"),
    ],
)
def test_public_logs_report_only_the_exit_code_of_a_remote_deploy(workflow, tmp_path, job_name, wrapper, code, message):
    private = {"DEPLOY_SSH_HOST": "synthetic-host", "DEPLOY_SSH_PORT": "49222", "DEPLOY_SSH_USER": "synthetic-user"}
    if wrapper:
        private["DEPLOY_COMMAND"] = "/opt/synthetic/deploy"
    proc, remote, summary = _run_deploy_step(workflow, tmp_path, job_name, SSH_EXIT=str(code), **private)
    assert proc.returncode == code
    assert remote is not None
    assert (tmp_path / "modes").read_text(encoding="utf-8") == "600\n"  # the key, known hosts and captured output
    masks = [f"::add-mask::{private[name]}" for name in ("DEPLOY_COMMAND", "DEPLOY_SSH_HOST") if name in private]
    lines = proc.stdout.splitlines()
    assert lines[: len(masks)] == masks
    assert lines[len(masks):] == ([] if code else [f"Remote deploy to {DEPLOY_JOBS[job_name]} succeeded."])
    assert proc.stderr == (f"{message}\n" if code else "")
    assert not any(value in summary for value in private.values())
    assert ("Deployment Summary" in summary or "Promotion Summary" in summary) is (code == 0)
    outputs = tmp_path / "output"
    assert not code or not outputs.exists()  # a failed deploy never reports itself as deployed


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("job_name", DEPLOY_JOBS)
def test_configuration_errors_never_print_private_values(workflow, tmp_path, job_name):
    for index, bad in enumerate(({"DEPLOY_SSH_PORT": "bad-port"}, {"DEPLOY_COMMAND": "bad command"})):
        case = tmp_path / str(index)
        case.mkdir()
        proc, remote, _ = _run_deploy_step(workflow, case, job_name, **bad)
        (name, value), = bad.items()
        assert proc.returncode != 0 and remote is None
        assert name in proc.stderr
        shown = [line for line in proc.stdout.splitlines() if not line.startswith("::add-mask::")]
        assert value not in proc.stderr + "\n".join(shown)


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("job_name", DEPLOY_JOBS)
def test_deploy_jobs_pass_the_configured_soak_to_the_deploy_script(workflow, tmp_path, job_name):
    step = next(s for s in workflow["jobs"][job_name]["steps"] if "DEPLOY_SSH_KEY" in s.get("env", {}))
    assert step["env"]["DEPLOY_SOAK_SECONDS"] == "${{ vars.DEPLOY_SOAK_SECONDS }}"
    assert step["env"]["DEPLOY_SOAK_INTERVAL"] == "${{ vars.DEPLOY_SOAK_INTERVAL }}"

    def run_case(name, **env):
        (tmp_path / name).mkdir()
        return _run_deploy_step(workflow, tmp_path / name, job_name, **env)

    proc, remote, summary = run_case("set", DEPLOY_SOAK_SECONDS="180", DEPLOY_SOAK_INTERVAL="5")
    assert proc.returncode == 0, proc.stderr
    assert "--soak-seconds 180 --soak-interval 5" in remote
    assert summary.endswith("- **DEPLOY_SOAK_SECONDS:** 180\n")

    # Leading zeros are read as decimal, not octal.
    for value in ("0", "0089", "1800"):
        proc, remote, _ = run_case(f"limit-{value}", DEPLOY_SOAK_SECONDS=value)
        assert proc.returncode == 0, proc.stderr
        assert f"--soak-seconds {value}" in remote

    proc, remote, summary = run_case("unset")
    assert proc.returncode == 0, proc.stderr
    assert "soak" not in remote
    assert "SOAK" not in summary

    # The forced-command receivers accept exactly these five tokens, so the soak is never sent to them.
    proc, remote, summary = run_case(
        "wrapper", DEPLOY_COMMAND="/opt/synthetic/deploy", DEPLOY_SOAK_SECONDS="180", RELEASE_TAG="v1.2.3"
    )
    assert proc.returncode == 0, proc.stderr
    image_ref = f"{workflow['env']['IMAGE_NAME']}@sha256:{'2' * 64}"
    assert remote == f"/opt/synthetic/deploy {image_ref} {'a' * 40} 42 v1.2.3"
    assert "- **DEPLOY_SOAK_SECONDS:** 180 (not sent:" in summary

    for index, bad in enumerate(
        ({"DEPLOY_SOAK_SECONDS": "-1"}, {"DEPLOY_SOAK_SECONDS": "30s"}, {"DEPLOY_SOAK_SECONDS": "10000"},
         {"DEPLOY_SOAK_SECONDS": "1801"}, {"DEPLOY_SOAK_SECONDS": "9999"},
         {"DEPLOY_SOAK_INTERVAL": "0"}, {"DEPLOY_SOAK_INTERVAL": "x"})
    ):
        proc, remote, _ = run_case(f"bad-{index}", **bad)
        assert proc.returncode != 0, bad
        assert next(iter(bad)) in proc.stderr
        assert remote is None


@pytest.fixture(scope="module")
def main_history(tmp_path_factory) -> tuple[Path, str, str]:
    """A synthetic main with an older and a newer commit, checked out at the older one."""
    repo = tmp_path_factory.mktemp("main")
    git = ["git", "-c", "user.name=Synthetic", "-c", "user.email=tester@shiftez.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], cwd=repo, check=True)
    commits = []
    for message in ("older", "newer"):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", message], cwd=repo, check=True)
        commits.append(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip())
    subprocess.run(["git", "checkout", "-q", commits[0]], cwd=repo, check=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "deploy_digest.sh").write_text("# synthetic\n", encoding="utf-8")
    return repo, *commits


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("job_name,output", [("deploy-dev", "dev_deployed"), ("deploy-staging", "staging_deployed")])
@pytest.mark.parametrize(
    "commit,prior,live,overrides,deployed",
    [
        ("newer", "older", "older", {}, True),
        ("older", "older", "older", {}, True),  # A re-run of the live commit
        ("older", None, None, {}, True),
        ("older", "newer", None, {}, False),
        ("older", None, "newer", {}, False),  # Another release finished after this one was planned
        ("older", "newer", "newer", {"DEPLOY_MODE": "rollback"}, True),
        ("older", "newer", "newer", {"RELEASE_TRIGGER": "workflow_dispatch"}, True),
        ("older", "newer", "newer", {"RELEASE_TRIGGER": "push"}, True),
    ],
)
def test_releases_from_ci_only_move_an_environment_forward(
    workflow, tmp_path, main_history, job_name, output, commit, prior, live, overrides, deployed
):
    repo, older, newer = main_history
    shas = {"older": older, "newer": newer, None: ""}
    env = {
        "RELEASE_TRIGGER": "workflow_call",
        "COMMIT_SHA": shas[commit],
        "PRIOR_SHA": shas[prior],
        "LIVE_LKGR_JSON": json.dumps({"commit_sha": shas[live]}) if live else "",
        **overrides,
    }
    proc, remote, summary = _run_deploy_step(workflow, tmp_path, job_name, cwd=repo, **env)
    assert proc.returncode == 0, proc.stderr
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text(encoding="utf-8").splitlines())
    assert outputs[output] == str(deployed).lower()
    if deployed:
        assert remote and "superseded" not in outputs
        assert outputs["deploy_seconds"].isdigit()
        assert ("the 60s target" if env.get("DEPLOY_MODE") == "rollback" else "the 120s target") in summary
    else:
        assert remote is None
        assert outputs["superseded"] == "true"
        assert "Skipped out-of-order deploy to preserve monotonicity" in summary
        assert newer in summary and older in summary


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    "prior,live,deployed",
    [
        ("older", "older", True),
        ("newer", "newer", True),  # A docs-only release: the LKGR commit is newer than the commit its image came from
        ("newer", None, True),
        ("older", "newer", False),  # LKGR moved on after this promotion was planned, or an old run was re-run
    ],
)
def test_a_scheduled_promotion_is_ordered_by_its_lkgr_commit(workflow, tmp_path, main_history, prior, live, deployed):
    repo, older, newer = main_history
    shas = {"older": older, "newer": newer}
    proc, remote, summary = _run_deploy_step(
        workflow, tmp_path, "deploy-staging", cwd=repo, DEPLOY_MODE="promote_lkgr", RELEASE_TRIGGER="schedule",
        COMMIT_SHA=older, PRIOR_SHA=shas[prior], LIVE_LKGR_JSON=json.dumps({"commit_sha": shas[live]}) if live else "",
    )
    assert proc.returncode == 0, proc.stderr
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text(encoding="utf-8").splitlines())
    assert outputs["staging_deployed"] == str(deployed).lower()
    if deployed:
        # The host compares this commit with the image's own label.
        assert f"--expected-commit {older}" in remote
        assert "**Mode:** `promote_lkgr`" in summary
    else:
        assert remote is None and outputs["superseded"] == "true"


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize(
    "job_name,env",
    [
        ("deploy-staging", {"PRIOR_SHA": ""}),
        ("deploy-staging", {"PRIOR_SHA": "a" * 40, "COMMIT_SHA": ""}),
        ("deploy-dev", {"PRIOR_SHA": "a" * 40}),
        ("deploy-production", {}),
    ],
)
def test_a_scheduled_promotion_fails_closed_and_only_staging_accepts_it(workflow, tmp_path, job_name, env):
    proc, remote, _ = _run_deploy_step(workflow, tmp_path, job_name, DEPLOY_MODE="promote_lkgr", **env)
    assert proc.returncode != 0
    assert remote is None


@pytest.mark.skipif(not BASH, reason="bash is unavailable")
@pytest.mark.parametrize("job_name", ["deploy-dev", "deploy-staging"])
@pytest.mark.parametrize("prior", ["f" * 40, "not-a-commit"])
def test_a_release_that_cannot_be_ordered_is_not_deployed(workflow, tmp_path, main_history, job_name, prior):
    repo, older, _ = main_history
    proc, remote, _ = _run_deploy_step(
        workflow, tmp_path, job_name, cwd=repo, RELEASE_TRIGGER="workflow_call", COMMIT_SHA=older, PRIOR_SHA=prior
    )
    assert proc.returncode != 0
    assert "prior LKGR commit" in proc.stderr
    assert remote is None


@pytest.mark.parametrize("job_name", ["deploy-dev", "deploy-staging"])
def test_deploy_jobs_fetch_history_and_read_the_live_lkgr_for_the_forward_only_check(workflow, job_name):
    job = workflow["jobs"][job_name]
    checkout = _step(job, "Checkout verified commit for deploy helper")
    from_ci = "needs.plan-release.outputs.mode == 'build' && inputs.ci_run_id != ''"
    if job_name == "deploy-staging":
        from_ci = f"(needs.plan-release.outputs.mode == 'promote_lkgr' || ({from_ci}))"
    assert checkout["with"]["fetch-depth"] == f"${{{{ {from_ci} && '0' || '1' }}}}"
    env = next(step["env"] for step in job["steps"] if step.get("id") == "deploy")
    assert env["RELEASE_TRIGGER"] == "${{ inputs.ci_run_id != '' && 'workflow_call' || github.event_name }}"
    assert env["PRIOR_SHA"] == "${{ needs.plan-release.outputs.lkgr_prior_sha }}"
    assert env["LIVE_LKGR_JSON"] == "${{ vars.SHIFTEZ_LKGR_STATE }}"


def test_delivery_guide_documents_image_and_tailscale_variables():
    delivery = (ROOT / "DELIVERY.md").read_text(encoding="utf-8")
    for required in (
        "ghcr.io/shiftez-ai/shiftez-public",
        "DEPLOY_TAILSCALE_CLIENT_ID",
        "DEPLOY_TAILSCALE_AUDIENCE",
        "DEPLOY_TAILSCALE_TAG",
        "DEPLOY_SOAK_SECONDS",
        "DEPLOY_SOAK_INTERVAL",
    ):
        assert required in delivery
