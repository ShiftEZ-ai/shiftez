"""Tests for scripts/ci_tailscale_oidc.py, and that the public release.yml holds no deploy access itself."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request

import pytest
import yaml

from scripts import ci_http_retry, ci_tailscale_oidc as oidc

ROOT = Path(__file__).resolve().parents[1]
RELEASE_WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
BASH = shutil.which("bash")

REQUEST_TOKEN = "synthetic-request-token"
JWT = "synthetic.jwt.value"
ACCESS_TOKEN = "synthetic-access-token"
# Joined at runtime so secret scanning does not flag this synthetic value.
AUTH_KEY = "-".join(("tskey", "auth", "synthetic", "value"))
SECRETS = (REQUEST_TOKEN, JWT, ACCESS_TOKEN, AUTH_KEY)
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
        monkeypatch.setattr(ci_http_retry, "SLEEP", lambda _: None)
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
    ("make_failure", "expected_attempts"),
    [
        (lambda: _http_error(400), 1),
        (lambda: _http_error(403), 1),
        (lambda: _http_error(404), 1),
        (lambda: _http_error(302), 1),
        (lambda: _http_error(503), ci_http_retry.DEFAULT_MAX_ATTEMPTS),
        (lambda: _http_error(429), ci_http_retry.DEFAULT_MAX_ATTEMPTS),
        (lambda: urllib.error.URLError(" ".join(SECRETS)), ci_http_retry.DEFAULT_MAX_ATTEMPTS),
        (lambda: TimeoutError(" ".join(SECRETS)), ci_http_retry.DEFAULT_MAX_ATTEMPTS),
        (lambda: http.client.RemoteDisconnected(" ".join(SECRETS)), ci_http_retry.DEFAULT_MAX_ATTEMPTS),
        (lambda: ValueError(" ".join(SECRETS)), 1),
        (lambda: " ".join(SECRETS).encode(), 1),
        (lambda: {"message": " ".join(SECRETS)}, 1),
        (lambda: list(SECRETS), 1),
        (lambda: {"value": "x\n::notice::y", "access_token": "x\n::notice::y", "key": "x\n::notice::y"}, 1),
        (lambda: {"value": "", "access_token": "", "key": ""}, 1),
    ],
)
def test_failed_requests_never_reveal_secrets_or_write_a_key(run, capsys, failing_step, make_failure, expected_attempts):
    failures = [make_failure() for _ in range(expected_attempts)]
    code, opener, output = run(*GOOD_RESPONSES[:failing_step], *failures)

    assert code == 1
    assert len(opener.requests) == failing_step + expected_attempts
    assert not output.exists()
    captured = capsys.readouterr()
    assert captured.err.startswith("Tailscale OIDC: ")
    if expected_attempts > 1:
        assert f"after {expected_attempts} attempts" in captured.err
    assert not any(secret in captured.err for secret in SECRETS)
    # Only values already accepted from earlier steps may appear, and only as mask commands.
    accepted = (JWT, ACCESS_TOKEN, AUTH_KEY)[:failing_step]
    assert captured.out.splitlines() == [f"::add-mask::{value}" for value in accepted]


@pytest.mark.parametrize("failing_step", [0, 1, 2])
@pytest.mark.parametrize(
    "make_transient",
    [
        lambda: _http_error(503),
        lambda: _http_error(429),
        lambda: http.client.RemoteDisconnected(" ".join(SECRETS)),
        lambda: TimeoutError(" ".join(SECRETS)),
    ],
)
def test_transient_errors_recover_on_retry_for_every_oidc_step(monkeypatch, tmp_path, capsys, failing_step, make_transient):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    delays: list[float] = []
    responses = [
        *GOOD_RESPONSES[:failing_step],
        make_transient(),
        make_transient(),
        *GOOD_RESPONSES[failing_step:],
    ]
    opener = FakeOpener(*responses)
    monkeypatch.setattr(oidc, "_OPENER", opener)
    monkeypatch.setattr(ci_http_retry, "SLEEP", delays.append)
    output = tmp_path / "auth-key"

    code = oidc.main(["--output-file", str(output)])

    assert code == 0
    assert len(opener.requests) == 5
    assert delays == [1.0, 2.0]
    assert output.read_text(encoding="utf-8") == AUTH_KEY
    captured = capsys.readouterr()
    assert captured.err == ""


def test_errors_do_not_chain_the_original_exception(monkeypatch):
    monkeypatch.setattr(
        oidc, "_OPENER", FakeOpener(_http_error(500), _http_error(500), _http_error(500))
    )
    monkeypatch.setattr(ci_http_retry, "SLEEP", lambda _: None)
    with pytest.raises(oidc.TailscaleOidcError, match=r"HTTP 500.*after 3 attempts") as caught:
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


def test_release_workflow_image_permissions_and_action_allowlist(workflow):
    assert workflow["env"]["IMAGE_NAME"] == "ghcr.io/shiftez-ai/shiftez-public"
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["dispatch-deploy"]["permissions"] == {"contents": "read"}
    # Only provenance attestation may use the OIDC identity; a deploy login could use it too.
    assert {name for name, job in workflow["jobs"].items() if "id-token" in job["permissions"]} == {"build-and-publish"}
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


def test_public_release_never_reaches_a_host_or_holds_deploy_settings(workflow):
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    for word in ("ssh", "scp", "rsync", "tailscale", "tailscaled", "ci_tailscale_oidc", "deploy_digest", "environment:"):
        assert not re.search(rf"(?<![A-Za-z]){re.escape(word)}(?![A-Za-z])", text, re.IGNORECASE), word
    for name, job in workflow["jobs"].items():
        assert "environment" not in job, name
    # Any other secret or variable would be a deploy setting that belongs in the private repository.
    assert "secrets[" not in text and "vars[" not in text and "toJSON(" not in text
    assert set(re.findall(r"\bsecrets\.(\w+)", text)) == {
        "PRIVATE_DEPLOY_REPO", "PRIVATE_DEPLOY_DISPATCH_TOKEN", "SHIFTEZ_LKGR_VAR_TOKEN"}
    assert set(re.findall(r"\bvars\.(\w+)", text)) == {"PRIVATE_DEPLOY_EVENT_TYPE", "SHIFTEZ_LKGR_STATE"}


def test_delivery_guide_documents_image_and_tailscale_variables():
    delivery = (ROOT / "DELIVERY.md").read_text(encoding="utf-8")
    for required in (
        "ghcr.io/shiftez-ai/shiftez-public",
        "DEPLOY_TAILSCALE_CLIENT_ID",
        "DEPLOY_TAILSCALE_AUDIENCE",
        "DEPLOY_TAILSCALE_TAG",
        "DEPLOY_SOAK_SECONDS",
        "DEPLOY_SOAK_INTERVAL",
        "PRIVATE_DEPLOY_REPO",
        "PRIVATE_DEPLOY_DISPATCH_TOKEN",
    ):
        assert required in delivery
