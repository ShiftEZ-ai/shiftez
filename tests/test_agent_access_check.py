"""The hosted client against the real application with a synthetic employee."""
import asyncio

import httpx2
import pytest

from scripts.check_agent_access import AgentAccessCheckError, CheckConfig, canonical_origin, config_from_env, main, run

from .conftest import TEST_PASSWORD
from .test_agent_employee_reads import DAY, NEXT_DAY, publish_paired_duty
from .test_agent_oauth import CLIENT_ID, REDIRECT, enable


@pytest.mark.invariant
def test_agent_access_signs_in_and_reads_the_published_schedule(h, tmp_path):
    publish_paired_duty(h)
    enable(h, tmp_path)
    config = CheckConfig(h.settings.public_origin, CLIENT_ID, REDIRECT, "staff", TEST_PASSWORD, DAY, NEXT_DAY)
    events = asyncio.run(run(config, transport=httpx2.ASGITransport(app=h.app)))
    duty, = [event for event in events if event["kind"] == "duty"]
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


def test_agent_check_requires_a_date_range_and_account(monkeypatch):
    origin = "https://agents.example.test"
    values = {
        "AGENT_ACCESS_CLIENT_ID": CLIENT_ID,
        "AGENT_ACCESS_REDIRECT_URI": REDIRECT,
        "AGENT_ACCESS_USERNAME": "synthetic-reader",
        "AGENT_ACCESS_PASSWORD": TEST_PASSWORD,
        "AGENT_ACCESS_SCHEDULE_START": DAY,
        "AGENT_ACCESS_SCHEDULE_END": NEXT_DAY,
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    config = config_from_env(origin)
    assert config.start == DAY and config.end == NEXT_DAY
    assert TEST_PASSWORD not in repr(config)
    monkeypatch.delenv("AGENT_ACCESS_PASSWORD")
    with pytest.raises(AgentAccessCheckError, match="AGENT_ACCESS_PASSWORD"):
        config_from_env(origin)
    monkeypatch.setenv("AGENT_ACCESS_SCHEDULE_END", DAY)
    with pytest.raises(AgentAccessCheckError, match="after"):
        config_from_env(origin)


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
