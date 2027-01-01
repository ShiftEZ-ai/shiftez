"""The harness of the weekly two-process runs: both API processes really serve, on one database."""
import httpx
from fastapi.testclient import TestClient
import pytest

from . import two_api_processes
from .api_security_support import ActorClient
from .test_browser import live_server  # noqa: F401


@pytest.fixture
def two(monkeypatch):
    monkeypatch.setenv("API_PROCESSES", "2")


@pytest.mark.postgres
def test_requests_go_in_turn_to_two_processes_that_share_the_database(pg, two):
    signed_in = pg.client("coordinator").cookies
    with two_api_processes.serving(pg.app, pg.settings) as pair:
        with TestClient(pair, base_url=pg.settings.public_origin, follow_redirects=False) as client:
            assert not pair.processes  # A test may still change its settings.
            coordinator = ActorClient(client, signed_in["rota_session"], signed_in["rota_csrf"])
            assert client.get("/api/me").status_code == 401
            replies = [coordinator.get("/api/me") for _ in range(4)]
            assert [reply.status_code for reply in replies] == [200] * 4 and len({reply.text for reply in replies}) == 1
            missing = coordinator.get("/api/workspaces/none", params={"view": "compact"})
            assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"
            # Sign out through one child, then present the original session to the other.
            headers = {"origin": pg.settings.public_origin, "x-csrf-token": signed_in["rota_csrf"]}
            assert coordinator.post("/auth/logout", headers=headers).status_code == 200
            assert coordinator.get("/api/me").status_code == 401
        assert pair.served == [4, 4] and len({process.pid for process in pair.processes}) == 2
    assert not any(process.is_alive() for process in pair.processes)


@pytest.mark.postgres
@pytest.mark.parametrize("h", ["postgresql"], indirect=True)
def test_the_browser_server_answers_from_both_processes(two, h, live_server):  # noqa: F811
    with httpx.Client(base_url=live_server, timeout=30, trust_env=False) as client:
        for _ in range(40):  # The fixture checks both child PIDs in the request log.
            assert client.get("/api/me").status_code == 401


def test_one_process_stays_the_default(monkeypatch):
    monkeypatch.delenv("API_PROCESSES", raising=False)
    app = object()
    with two_api_processes.serving(app, None) as served:
        assert served is app


def test_a_run_that_reached_one_process_only_fails():
    line = '{"message": "http_request", "route": "/api/me", "test_process_pid": %d}'
    two_api_processes.require_both([line % 1, line % 2], {1, 2})
    readiness = '{"message": "http_request", "route": "/health/ready", "test_process_pid": 2}'
    for incomplete in ([], [line % 1] * 20, [line % 1, line % 3, readiness]):
        with pytest.raises(AssertionError, match="never served"):
            two_api_processes.require_both(incomplete, {1, 2})
