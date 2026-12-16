"""Unit tests for scripts/deploy_smoke.py using a local ephemeral HTTP server."""
from __future__ import annotations

from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from apps.api import version as app_version
from apps.api.main import app
from scripts import deploy_smoke

COMMIT = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
OTHER_COMMIT = COMMIT[:-1] + "9"


@contextmanager
def run_test_server(responder: Callable[[str, int], tuple[int, bytes, dict[str, str] | None]]):
    """Run a local ephemeral ThreadingHTTPServer on 127.0.0.1:0."""
    lock = threading.Lock()
    counts: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with lock:
                counts[self.path] = counts.get(self.path, 0) + 1
                call_num = counts[self.path]
            status, body, extra_headers = responder(self.path, call_num)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj).encode("utf-8")


def _healthy_responder(release: str = f"0.1.2+{COMMIT}"):
    def respond(path: str, _call_num: int) -> tuple[int, bytes, dict[str, str] | None]:
        if path == "/health/live":
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": release}), None
        if path in ("/health/ready", "/health/service"):
            return 200, _json_bytes({"status": "ready"}), None
        return 404, _json_bytes({"error": "not found"}), None

    return respond


def test_passing_smoke_with_expected_commit_and_json_out(capsys, tmp_path):
    json_out = tmp_path / "out" / "smoke.json"
    with run_test_server(_healthy_responder()) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit",
                COMMIT.upper(),
                "--samples",
                "3",
                "--json-out",
                str(json_out),
            ]
        )

    assert exit_code == 0
    stdout_payload = json.loads(capsys.readouterr().out)
    file_payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert stdout_payload == file_payload
    assert stdout_payload["ok"] is True
    assert stdout_payload["rollback_required"] is False
    assert stdout_payload["observed_commit"] == stdout_payload["expected_commit"] == COMMIT
    assert stdout_payload["error_rate"] == 0.0
    assert stdout_payload["p95_ms"] >= 0.0
    assert stdout_payload["failures"] == []
    assert len(stdout_payload["probes"]) == 9
    assert all(p["ok"] and p["status_code"] == 200 for p in stdout_payload["probes"])


def test_smoke_ignores_environment_proxy(monkeypatch):
    requests = []

    def proxy(path, _call_num):
        requests.append(path)
        return 503, b"", None

    with run_test_server(proxy) as proxy_url, run_test_server(_healthy_responder()) as base_url:
        monkeypatch.setenv("http_proxy", proxy_url)
        monkeypatch.setenv("no_proxy", "")
        summary = deploy_smoke.run_smoke(base_url=base_url, expected_commit=COMMIT, samples=1)

    assert requests == []
    assert summary["ok"] is True


def test_wrong_expected_commit_requires_rollback(capsys):
    with run_test_server(_healthy_responder()) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit",
                OTHER_COMMIT,
                "--samples",
                "2",
            ]
        )

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert payload["observed_commit"] == COMMIT
    assert any("did not match expected_commit" in msg for msg in payload["failures"])


def test_missing_commit_when_expected_commit_supplied_fails(capsys):
    with run_test_server(_healthy_responder(release="0.1.2")) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit",
                COMMIT,
                "--samples",
                "1",
            ]
        )

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert payload["observed_commit"] is None
    assert any("no commit observed" in msg for msg in payload["failures"])


def _check_commit_drift(capsys, *, draining):
    def responder(path: str, call_num: int):
        if path == "/health/live":
            commit = COMMIT if call_num == 1 else OTHER_COMMIT
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": f"0.1.2+{commit}"}), None
        if draining and path == "/health/ready" and call_num == 2:
            return 503, _json_bytes({"status": "draining"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT,
                                      "--samples", "2", "--max-error-rate", "1"])

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert payload["observed_commit"] is None
    assert any("inconsistent commits" in msg for msg in payload["failures"])
    assert any("/health/ready" in msg for msg in payload["failures"]) is draining


def test_commit_drift_across_samples_fails(capsys):
    _check_commit_drift(capsys, draining=False)


def test_commit_drift_during_readiness_drain_fails(capsys):
    _check_commit_drift(capsys, draining=True)


@pytest.mark.parametrize("failing_path", ["/health/ready", "/health/service"])
def test_non_200_error_rate_breach_requires_rollback(capsys, failing_path):
    def responder(path: str, _call_num: int):
        if path == failing_path:
            return 503, _json_bytes({"status": "unavailable"}), None
        if path == "/health/live":
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": f"0.1.2+{COMMIT}"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT, "--samples", "2"])

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert payload["error_rate"] > 0.0
    assert any("error_rate" in msg for msg in payload["failures"])
    failed = [p for p in payload["probes"] if p["path"] == failing_path]
    assert all(not p["ok"] and p["status_code"] == 503 for p in failed)


def test_retry_attempts_recovers_transient_failure(capsys):
    def responder(path: str, call_num: int):
        if path == "/health/service" and call_num == 1:
            return 503, _json_bytes({"status": "unavailable"}), None
        if path == "/health/live":
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": f"0.1.2+{COMMIT}"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit", COMMIT,
                "--samples",
                "1",
                "--retry-attempts",
                "2",
            ]
        )

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["rollback_required"] is False
    service_probe = next(p for p in payload["probes"] if p["path"] == "/health/service")
    assert service_probe["attempts"] == 2
    assert service_probe["ok"] is True


def test_p95_latency_threshold_breach_requires_rollback(capsys, monkeypatch):
    # Deterministic synthetic clock: each probe pair advances by 0.04s (40ms).
    ticks = iter([0.04 * index for index in range(1, 100)])
    monkeypatch.setattr(deploy_smoke.time, "perf_counter", lambda: next(ticks))
    with run_test_server(_healthy_responder()) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit", COMMIT,
                "--samples",
                "2",
                "--max-p95-ms",
                "10.0",
            ]
        )

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert payload["p95_ms"] == pytest.approx(40.0)
    assert any("p95_ms" in msg for msg in payload["failures"])


def test_malformed_json_fails_closed(capsys):
    def responder(path: str, _call_num: int):
        if path == "/health/ready":
            return 200, b"not-valid-json{", None
        if path == "/health/live":
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": f"0.1.2+{COMMIT}"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT, "--samples", "1"])

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    ready_probe = next(p for p in payload["probes"] if p["path"] == "/health/ready")
    assert ready_probe["ok"] is False
    assert "invalid JSON" in (ready_probe["error"] or "")


def test_redirect_fails_closed(capsys):
    def responder(path: str, _call_num: int):
        if path == "/health/ready":
            return 302, b"", {"Location": "http://127.0.0.1/other"}
        if path == "/health/live":
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": f"0.1.2+{COMMIT}"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT, "--samples", "1"])

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True


def test_unreachable_port_fails_closed(capsys):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    exit_code = deploy_smoke.main(
        [
            "--base-url",
            f"http://127.0.0.1:{unused_port}",
            "--samples",
            "1",
            "--expected-commit", COMMIT,
            "--timeout-seconds",
            "1.0",
        ]
    )

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert payload["error_rate"] == 1.0


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--base-url", "file:///etc/passwd"],
        ["--base-url", "ftp://127.0.0.1:8000"],
        ["--base-url", "http://"],
        ["--base-url", "http://localhost:invalid"],
        ["--base-url", "http://localhost:65536"],
        ["--base-url", "http://user@localhost"],
        ["--base-url", "http://127.0.0.1:8000?bad=1"],
        ["--base-url", "http://127.0.0.1:8000", "--samples", "0"],
        ["--base-url", "http://127.0.0.1:8000", "--timeout-seconds", "0"],
        ["--base-url", "http://127.0.0.1:8000", "--max-error-rate", "1.5"],
        ["--base-url", "http://127.0.0.1:8000", "--max-p95-ms", "-5"],
        ["--base-url", "http://127.0.0.1:8000", "--retry-attempts", "0"],
        ["--base-url", "http://127.0.0.1:8000", "--expected-commit", "not-hex"],
    ],
)
def test_invalid_cli_args_exit_2(capsys, bad_args):
    if "--expected-commit" not in bad_args:
        bad_args = [*bad_args, "--expected-commit", COMMIT]
    exit_code = deploy_smoke.main(bad_args)
    assert exit_code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is False
    assert payload["failures"]


def test_live_payload_matches_app_version_build_format(monkeypatch):
    monkeypatch.setenv("ROTA_BUILD_COMMIT", COMMIT)
    assert app_version.build()["commit"] == COMMIT[:7]
    payload = TestClient(app, base_url=app.state.settings.public_origin).get("/health/live").json()
    assert payload == {"status": "alive", "version": app_version.__version__,
                       "release": f"{app_version.__version__}+{COMMIT}"}
    assert deploy_smoke.validate_health_payload("/health/live", payload) == (True, None, COMMIT)


@pytest.mark.parametrize("fields", [
    {}, {"release": "0.1.2"}, {"release": "0.1.2+" + COMMIT[:7]},
    {"release": "0.1.2+" + COMMIT + "a"}, {"release": "0.1.2+" + COMMIT[:7], "commit": COMMIT},
    {"release": "0.1.2+" + OTHER_COMMIT, "commit": COMMIT},
])
def test_one_unverified_live_round_requires_rollback(capsys, fields):
    healthy = _healthy_responder()

    def responder(path, round_number):
        if path == "/health/live" and round_number == 2:
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", **fields}), None
        return healthy(path, round_number)

    with run_test_server(responder) as base_url:
        code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT,
                                  "--samples", "3", "--max-error-rate", "1", "--retry-attempts", "2"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["ok"] is False and payload["rollback_required"] is True
    assert any("/health/live" in reason for reason in payload["failures"])


def test_draining_readiness_fails_even_within_error_budget(capsys):
    healthy = _healthy_responder()

    def responder(path, round_number):
        if path == "/health/ready" and round_number == 2:
            return 503, _json_bytes({"status": "draining"}), None
        return healthy(path, round_number)

    with run_test_server(responder) as base_url:
        code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT,
                                  "--samples", "4", "--max-error-rate", "0.1", "--retry-attempts", "2"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["ok"] is False and payload["rollback_required"] is True
    assert 0 < payload["error_rate"] < payload["max_error_rate"]
    assert any("/health/ready" in reason for reason in payload["failures"])


@pytest.mark.parametrize("error", [TimeoutError("timed out"), http.client.IncompleteRead(b'{"status":')])
def test_timeout_or_partial_response_emits_rollback(capsys, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(deploy_smoke.urllib_request.OpenerDirector, "open", fail)
    code = deploy_smoke.main(["--base-url", "http://localhost", "--expected-commit", COMMIT,
                              "--samples", "1", "--max-error-rate", "1"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["ok"] is False and payload["rollback_required"] is True
    assert len(payload["probes"]) == 3 and all(p["error"] for p in payload["probes"])


@pytest.mark.parametrize("args", [
    [], ["--help"], ["--expected-commit", COMMIT[:7]],
    ["--expected-commit", COMMIT, "--samples", "x"],
])
def test_invalid_arguments_clear_stale_success(tmp_path, args):
    target = tmp_path / "smoke.json"
    target.write_text('{"ok": true}', encoding="utf-8")
    assert deploy_smoke.main(["--base-url", "http://localhost", *args, f"--json-out={target}"]) == 2
    assert not target.exists()


def test_probe_exception_cannot_leave_stale_success(tmp_path, monkeypatch):
    target = tmp_path / "smoke.json"
    target.write_text('{"ok": true}', encoding="utf-8")

    def fail(**options):
        raise RuntimeError("probe interrupted")

    monkeypatch.setattr(deploy_smoke, "run_smoke", fail)
    with pytest.raises(RuntimeError, match="probe interrupted"):
        deploy_smoke.main(["--base-url", "http://localhost", "--expected-commit", COMMIT,
                           "--json-out", str(target)])
    assert not target.exists()


def test_summary_publication_failure_never_reports_success(capsys, monkeypatch, tmp_path):
    def fail_replace(self, target):
        raise OSError("cannot publish summary")

    monkeypatch.setattr(deploy_smoke.Path, "replace", fail_replace)
    with run_test_server(_healthy_responder()) as base_url:
        code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT,
                                  "--samples", "1", "--json-out", str(tmp_path / "smoke.json")])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["ok"] is False and payload["rollback_required"] is True
    assert "cannot publish summary" in payload["failures"][0]
    assert not list(tmp_path.iterdir())


def test_partial_stdout_never_returns_success(capsys, monkeypatch, tmp_path):
    target = tmp_path / "smoke.json"
    with run_test_server(_healthy_responder()) as base_url:
        with monkeypatch.context() as patch:
            patch.setattr(deploy_smoke.sys.stdout, "write", lambda text: len(text) - 1)
            code = deploy_smoke.main(["--base-url", base_url, "--expected-commit", COMMIT, "--samples", "1",
                                      "--json-out", str(target)])
    payload = json.loads(capsys.readouterr().err)
    assert code == 1 and payload["rollback_required"] is True and payload["ok"] is False
    assert not target.exists()


@pytest.mark.parametrize("args", [
    [], ["--help"], ["--expected-commit", COMMIT[:7]], ["--expected-commit", COMMIT + "0"],
    ["--expected-commit", COMMIT, "--samples", "x"],
    ["--expected-commit", COMMIT, "--max-error-rate", "nan"],
    ["--expected-commit", COMMIT, "--timeout-seconds", "inf"],
    ["--expected-commit", COMMIT, "--json-out", ""],
])
def test_invalid_inputs_never_probe(capsys, monkeypatch, args):
    monkeypatch.setattr(deploy_smoke, "_build_opener", lambda: pytest.fail("probe started"))
    assert deploy_smoke.main(["--base-url", "http://localhost", *args]) == 2
    payload = json.loads(capsys.readouterr().out, parse_constant=pytest.fail)
    assert payload["ok"] is False and payload["rollback_required"] is False
    assert payload["probes"] == []
