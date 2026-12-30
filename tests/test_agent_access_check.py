"""Deterministic guards for the hosted read-only agent access probe."""
from types import SimpleNamespace

import httpx
import pytest

from scripts.check_agent_access import (
    AgentAccessCheckError,
    _read_only_hint,
    assert_disabled,
    canonical_origin,
    config_from_env,
)


@pytest.mark.parametrize("value", [
    "https://agents.example.test/path",
    "https://agents.example.test/?query=1",
    "https://user:password@agents.example.test",
    "ftp://agents.example.test",
])
def test_agent_check_refuses_non_canonical_addresses(value):
    with pytest.raises(AgentAccessCheckError):
        canonical_origin(value)


def test_agent_check_keeps_the_configured_origin_only():
    assert canonical_origin("https://agents.example.test/") == "https://agents.example.test"


def test_agent_check_requires_a_date_range_and_bounds_retries(monkeypatch):
    values = {
        "AGENT_ACCESS_BASE_URL": "https://agents.example.test",
        "AGENT_ACCESS_CLIENT_ID": "https://reader.example.test/client",
        "AGENT_ACCESS_REDIRECT_URI": "http://127.0.0.1:32180/callback",
        "AGENT_ACCESS_USERNAME": "synthetic-reader",
        "AGENT_ACCESS_PASSWORD": "synthetic-password",
        "AGENT_ACCESS_SCHEDULE_START": "2026-12-30",
        "AGENT_ACCESS_SCHEDULE_END": "2026-12-31",
        "AGENT_ACCESS_ATTEMPTS": "3",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    config = config_from_env()
    assert config.origin == "https://agents.example.test"
    assert config.start < config.end and config.attempts == 3
    monkeypatch.setenv("AGENT_ACCESS_ATTEMPTS", "4")
    with pytest.raises(AgentAccessCheckError, match="between 1 and 3"):
        config_from_env()


def test_agent_check_proves_disabled_access_is_a_refusal():
    transport = httpx.MockTransport(lambda request: httpx.Response(404, request=request))
    with httpx.Client(transport=transport) as client:
        assert_disabled(client, "https://agents.example.test")


def test_agent_check_rejects_disabled_access_leaking_metadata():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, request=request))
    with httpx.Client(transport=transport) as client, pytest.raises(AgentAccessCheckError, match="expected 404"):
        assert_disabled(client, "https://agents.example.test")


def test_agent_check_requires_every_listed_tool_to_be_read_only():
    assert _read_only_hint(SimpleNamespace(annotations={"readOnlyHint": True})) is True
    assert _read_only_hint(SimpleNamespace(annotations={"readOnlyHint": False})) is False
    assert _read_only_hint(SimpleNamespace(annotations=None)) is False
