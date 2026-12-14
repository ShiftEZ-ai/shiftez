"""Unit tests for scripts/deploy_smoke.py using a local ephemeral HTTP server."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
from typing import Any, Callable

import pytest

from apps.api import version as app_version
from scripts import deploy_smoke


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
    thread = threading.Thread(target=server.serve_forever, daemon=True)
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


def _healthy_responder(release: str = "0.1.2+a1b2c3d"):
    def respond(path: str, _call_num: int) -> tuple[int, bytes, dict[str, str] | None]:
        if path == "/health/live":
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": release}), None
        if path in ("/health/ready", "/health/service"):
            return 200, _json_bytes({"status": "ready"}), None
        return 404, _json_bytes({"error": "not found"}), None

    return respond


def test_passing_smoke_with_expected_commit_and_json_out(capsys, tmp_path):
    full_commit = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    json_out = tmp_path / "out" / "smoke.json"
    with run_test_server(_healthy_responder(release="0.1.2+a1b2c3d")) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit",
                full_commit,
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
    assert stdout_payload["observed_commit"] == "a1b2c3d"
    assert stdout_payload["error_rate"] == 0.0
    assert stdout_payload["p95_ms"] >= 0.0
    assert stdout_payload["failures"] == []
    assert len(stdout_payload["probes"]) == 9
    assert all(p["ok"] and p["status_code"] == 200 for p in stdout_payload["probes"])


def test_wrong_expected_commit_requires_rollback(capsys):
    with run_test_server(_healthy_responder(release="0.1.2+a1b2c3d")) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit",
                "deadbeef1234567890abcdef1234567890abcdef",
                "--samples",
                "2",
            ]
        )

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert payload["observed_commit"] == "a1b2c3d"
    assert any("did not match expected_commit" in msg for msg in payload["failures"])


def test_missing_commit_when_expected_commit_supplied_fails(capsys):
    with run_test_server(_healthy_responder(release="0.1.2")) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
                "--expected-commit",
                "a1b2c3d",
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


def test_commit_drift_across_samples_fails(capsys):
    def responder(path: str, call_num: int):
        if path == "/health/live":
            commit = "a1b2c3d" if call_num == 1 else "1112223"
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": f"0.1.2+{commit}"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--samples", "2"])

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is True
    assert any("inconsistent commits" in msg for msg in payload["failures"])


@pytest.mark.parametrize("failing_path", ["/health/ready", "/health/service"])
def test_non_200_error_rate_breach_requires_rollback(capsys, failing_path):
    def responder(path: str, _call_num: int):
        if path == failing_path:
            return 503, _json_bytes({"status": "unavailable"}), None
        if path == "/health/live":
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": "0.1.2+a1b2c3d"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--samples", "2"])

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
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": "0.1.2+a1b2c3d"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(
            [
                "--base-url",
                base_url,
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
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": "0.1.2+a1b2c3d"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--samples", "1"])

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
            return 200, _json_bytes({"status": "alive", "version": "0.1.2", "release": "0.1.2+a1b2c3d"}), None
        return 200, _json_bytes({"status": "ready"}), None

    with run_test_server(responder) as base_url:
        exit_code = deploy_smoke.main(["--base-url", base_url, "--samples", "1"])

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
    exit_code = deploy_smoke.main(bad_args)
    assert exit_code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["rollback_required"] is False
    assert payload["failures"]


def test_live_payload_matches_app_version_build_format(monkeypatch):
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "032b3076e1234567890abcdef1234567890abcde")
    info = app_version.build()
    live_payload = {"status": "alive", "version": app_version.__version__, "release": info["release"]}
    valid, error, observed_commit = deploy_smoke.validate_health_payload("/health/live", live_payload)
    assert valid is True
    assert error is None
    assert observed_commit == "032b307"
    assert deploy_smoke.commit_matches(observed_commit, "032b3076e1234567890abcdef1234567890abcde") is True
