"""The hosted client against the real application with a synthetic employee."""
import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest

from scripts import check_agent_access as check
from scripts.check_agent_access import AgentAccessCheckError, CheckConfig, canonical_origin, config_from_env, main, run

from .conftest import TEST_PASSWORD
from .test_agent_employee_reads import DAY, NEXT_DAY, publish_paired_duty
from .test_agent_oauth import CLIENT_ID, REDIRECT, enable


@pytest.mark.invariant
def test_agent_access_signs_in_and_reads_the_published_schedule(h, tmp_path):
    publish_paired_duty(h)
    enable(h, tmp_path)
    config = CheckConfig(h.settings.public_origin, CLIENT_ID, REDIRECT, "staff", TEST_PASSWORD, DAY, NEXT_DAY)
    events = asyncio.run(run(config, transport=httpx2.ASGITransport(app=h.app), require_published_duty=True))
    duty, = [event for event in events if event["kind"] == "duty"]
    assert duty["state"] == "published" and duty["person_id"] == h.seed["people"][0]
    assert duty["shift_id"] and duty["start"].startswith(DAY)


@pytest.mark.parametrize("value", [
    "https://agents.example.test/path",
    "https://agents.example.test/?query=1",
    "https://user:password@agents.example.test",
    "ftp://agents.example.test",
    "http://agents.example.test",
    "https://agents.example.test:bad",
    "https://agents.example.test/#fragment",
])
def test_agent_check_refuses_non_canonical_addresses(value):
    with pytest.raises(AgentAccessCheckError):
        canonical_origin(value)


def test_agent_check_keeps_the_configured_origin_only():
    assert canonical_origin("https://agents.example.test/") == "https://agents.example.test"


@pytest.fixture
def configured_origin(monkeypatch):
    origin = "https://agents.example.test"
    values = {
        "AGENT_ACCESS_BASE_URL": origin,
        "AGENT_ACCESS_CLIENT_ID": CLIENT_ID,
        "AGENT_ACCESS_REDIRECT_URI": REDIRECT,
        "AGENT_ACCESS_USERNAME": "synthetic-reader",
        "AGENT_ACCESS_PASSWORD": TEST_PASSWORD,
        "AGENT_ACCESS_SCHEDULE_START": DAY,
        "AGENT_ACCESS_SCHEDULE_END": NEXT_DAY,
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return origin


def test_agent_check_requires_a_date_range_and_account(monkeypatch, configured_origin):
    config = config_from_env(configured_origin)
    assert config.start == DAY and config.end == NEXT_DAY
    assert TEST_PASSWORD not in repr(config)
    monkeypatch.delenv("AGENT_ACCESS_PASSWORD")
    with pytest.raises(AgentAccessCheckError, match="AGENT_ACCESS_PASSWORD"):
        config_from_env(configured_origin)
    monkeypatch.setenv("AGENT_ACCESS_SCHEDULE_END", DAY)
    with pytest.raises(AgentAccessCheckError, match="after"):
        config_from_env(configured_origin)


COMMIT = "a" * 40
CLI = ["--expected-commit", COMMIT]
DUTY = {
    "kind": "duty", "state": "published", "shift_id": "synthetic-shift", "person_id": "reader",
    "start": DAY + "T08:00:00+11:00", "end": DAY + "T12:00:00+11:00",
    "id": "assignment", "source_id": "rota", "label": "private-duty-label", "colour": "",
    "location_id": "site", "location_name": "Site", "service_ids": [], "services": [],
    "participation": "staff", "rank": "", "supervisor_person_id": None, "trainee_ids": [],
    "supervisor_not_on_session": False, "pair_ranks": {}, "overtime": False, "team_lead": False,
}


@pytest.fixture
def hosted(monkeypatch, configured_origin):
    schedule = {
        "starts_on": DAY, "ends_on": NEXT_DAY, "timezone": "Australia/Sydney",
        "people": [{"id": "reader", "display_name": "Synthetic employee"}], "events": [],
    }
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/health/live":
            return httpx2.Response(200, json={"status": "alive", "version": "1.0", "release": "1.0+" + COMMIT})
        if request.url.path == "/auth/login":
            return httpx2.Response(200, headers={"set-cookie": "rota_csrf=synthetic; Path=/"})
        assert request.url.path == "/auth/logout"
        return httpx2.Response(200)

    async def read(name, arguments):
        assert name == "my_schedule" and arguments == {"start": DAY, "end": NEXT_DAY}
        calls.append(name)
        return SimpleNamespace(is_error=False, structured_content=schedule)

    tools = [SimpleNamespace(name=t.name, annotations=SimpleNamespace(read_only_hint=True)) for t in check.TOOLS]
    agent = AsyncMock(protocol_version=check.PROTOCOL_VERSION, call_tool=read)
    agent.list_tools.return_value = SimpleNamespace(tools=tools)
    agent.__aenter__.return_value = agent
    monkeypatch.setattr(check, "Client", lambda transport: agent)
    monkeypatch.setattr(check, "_discover", AsyncMock())
    monkeypatch.setattr(check, "_oauth_token", AsyncMock(return_value="synthetic"))
    monkeypatch.setattr(check, "run", partial(run, transport=httpx2.MockTransport(respond)))
    return schedule, calls


@pytest.mark.parametrize("calendar", [
    pytest.param({"events": []}, id="empty"),
    pytest.param({"events": [DUTY | {"kind": "rotation"}, DUTY | {"kind": "availability"},
                             DUTY | {"state": "draft"}]}, id="no-published-duty"),
    pytest.param({"events": [DUTY | {"person_id": "someone-else"}]}, id="other-person"),
    pytest.param({"events": [DUTY], "people": []}, id="missing-person"),
    pytest.param({"events": [DUTY], "timezone": "Invalid/Zone"}, id="unknown-zone"),
    pytest.param({"events": [DUTY], "starts_on": NEXT_DAY}, id="wrong-window"),
    pytest.param({"events": [DUTY | {"shift_id": "  "}, DUTY | {"shift_id": 1}]}, id="invalid-shift"),
    pytest.param({"events": [None, DUTY | {"services": None}, DUTY | {"start": "private-invalid-date"}]},
                 id="malformed"),
    pytest.param({"events": [DUTY | {"start": DAY + "T08:00:00"}]}, id="naive"),
    pytest.param({"events": [DUTY | {"end": DUTY["start"]}, DUTY | {"end": DAY + "T07:00:00+11:00"}]},
                 id="nonpositive"),
    # Sydney jumps from +10 to +11 on this date. Neither touching endpoint overlaps.
    pytest.param({"events": [DUTY | {"start": "2026-10-03T12:00:00Z", "end": "2026-10-03T14:00:00Z"}]},
                 id="ends-at-start"),
    pytest.param({"events": [DUTY | {"start": DAY + "T13:00:00Z", "end": DAY + "T14:00:00Z"}]},
                 id="starts-at-end"),
])
def test_hosted_check_requires_published_duty(hosted, calendar, capsys):
    schedule, calls = hosted
    schedule.update(calendar)
    with pytest.raises(SystemExit) as exc:
        main(CLI)
    assert exc.value.code == 2
    assert calls == ["/health/live", "/auth/login", "my_schedule", "/health/live", "/auth/logout"]
    output = capsys.readouterr()
    assert not output.out and "published duty" in output.err
    assert all(value not in output.err for value in (TEST_PASSWORD, DUTY["label"], DUTY["shift_id"],
                                                      "private-invalid-date", "Synthetic employee"))


@pytest.mark.parametrize("events", [
    [DUTY],
    [DUTY | {"state": "draft"}, DUTY | {"start": "invalid"},
     DUTY | {"start": "2026-10-03T23:00:00+10:00", "end": "2026-10-03T14:01:00Z"}],
    [DUTY, DUTY | {"shift_id": "another-shift"}],
])
def test_hosted_check_accepts_overlapping_duties(hosted, events, capsys):
    schedule, calls = hosted
    schedule["events"] = events
    main(CLI)
    assert calls == ["/health/live", "/auth/login", "my_schedule", "/health/live", "/auth/logout"]
    assert capsys.readouterr() == ("", "")


def test_preflight_and_ordinary_empty_read_do_not_require_a_duty(hosted, configured_origin):
    _, calls = hosted
    main([*CLI, "--check-config"])
    assert calls == []
    assert asyncio.run(check.run(config_from_env(configured_origin))) == []


def test_agent_check_rejects_a_different_smoke_origin(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ACCESS_BASE_URL", "https://agents.example.test")
    with pytest.raises(SystemExit) as exc:
        main(["--base-url", "https://other.example.test", "--expected-commit", "a" * 40])
    assert exc.value.code == 2
    assert "differs from the verified smoke origin" in capsys.readouterr().err


@pytest.mark.parametrize("resource", ["https://agents.example.test/mcp-other", "https://other.example.test/mcp"])
def test_agent_check_refuses_wrong_resource_before_login(resource):
    origin = "https://agents.example.test"
    config = CheckConfig(origin, CLIENT_ID, REDIRECT, "staff", TEST_PASSWORD, DAY, NEXT_DAY)

    def discovery(request):
        assert request.method == "GET"
        return httpx2.Response(200, json={"resource": resource, "authorization_servers": [origin]})

    with pytest.raises(AgentAccessCheckError, match="MCP endpoint"):
        asyncio.run(run(config, transport=httpx2.MockTransport(discovery)))


def test_agent_check_refuses_an_old_deployment_before_login():
    config = CheckConfig("https://agents.example.test", CLIENT_ID, REDIRECT, "staff", TEST_PASSWORD, DAY, NEXT_DAY)

    def old_build(request):
        assert request.method == "GET" and request.url.path == "/health/live"
        return httpx2.Response(200, json={"status": "alive", "version": "1.0", "release": "1.0+" + "b" * 40})

    with pytest.raises(AgentAccessCheckError, match="expected commit"):
        asyncio.run(run(config, transport=httpx2.MockTransport(old_build), expected_commit="a" * 40))
