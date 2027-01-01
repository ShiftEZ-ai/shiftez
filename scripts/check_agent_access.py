"""Exercise OAuth and an employee schedule read with the official MCP client.

Run with python -m scripts.check_agent_access from a trusted deployment checkout.
Only use a dedicated synthetic employee and client. Granting consent replaces
that employee's previous grant for this client.
"""
import argparse
import asyncio
import base64
import hashlib
import os
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from packages.contracts.agent_access import AGENT_PATH, EMPLOYEE_READ
from packages.contracts.agent_tools import PROTOCOL_VERSION, TOOLS
from packages.contracts.schemas import CalendarDuty
from packages.domain.time import local_midnight, overlaps
from scripts.deploy_smoke import normalize_expected_commit, validate_base_url, validate_health_payload


class AgentAccessCheckError(RuntimeError):
    """A deployment failed the read-only access contract."""


@dataclass(frozen=True)
class CheckConfig:
    origin: str
    client_id: str
    redirect_uri: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    start: str
    end: str


def canonical_origin(value: str) -> str:
    try:
        parsed = urlsplit(validate_base_url(value))
    except ValueError:
        raise AgentAccessCheckError("Invalid agent access origin") from None
    if parsed.path or parsed.scheme != "https" or "\\" in value:
        raise AgentAccessCheckError("The hosted agent check requires an HTTPS origin")
    return f"https://{parsed.netloc.lower()}"


def _required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip():
        raise AgentAccessCheckError(f"Missing required agent access setting {name}")
    return value


def config_from_env(origin: str) -> CheckConfig:
    start = _required_env("AGENT_ACCESS_SCHEDULE_START")
    end = _required_env("AGENT_ACCESS_SCHEDULE_END")
    try:
        if date.fromisoformat(end) <= date.fromisoformat(start):
            raise ValueError
    except ValueError:
        raise AgentAccessCheckError("AGENT_ACCESS_SCHEDULE_END must be after its start date") from None
    return CheckConfig(
        canonical_origin(origin),
        _required_env("AGENT_ACCESS_CLIENT_ID"),
        _required_env("AGENT_ACCESS_REDIRECT_URI"),
        _required_env("AGENT_ACCESS_USERNAME"),
        _required_env("AGENT_ACCESS_PASSWORD"),
        start,
        end,
    )


def _check(response, stage, expected=200):
    if response.status_code != expected:
        raise AgentAccessCheckError(f"{stage} returned HTTP {response.status_code}, expected {expected}")


async def _discover(http, origin):
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource" + AGENT_PATH):
        response = await http.get(path)
        _check(response, "Protected-resource metadata")
        resource = response.json()
        if resource.get("resource") != origin + AGENT_PATH or resource.get("authorization_servers") != [origin]:
            raise AgentAccessCheckError("Protected-resource metadata does not name this MCP endpoint")
    response = await http.get("/.well-known/oauth-authorization-server")
    _check(response, "Authorization-server metadata")
    metadata = response.json()
    expected = {"issuer": origin, "authorization_endpoint": origin + "/oauth/authorize",
                "token_endpoint": origin + "/oauth/token"}
    if any(metadata.get(key) != value for key, value in expected.items()):
        raise AgentAccessCheckError("OAuth metadata does not name this origin")


async def _oauth_token(http, config):
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    client = {"client_id": config.client_id, "redirect_uri": config.redirect_uri, "resource": config.origin + AGENT_PATH}
    authorize = await http.get("/oauth/authorize", params={
        **client, "response_type": "code", "code_challenge": challenge, "code_challenge_method": "S256",
        "state": state, "scope": EMPLOYEE_READ,
    })
    _check(authorize, "OAuth authorization", 303)
    location = authorize.headers.get("location", "")
    if not location.startswith("/#agent-consent/"):
        raise AgentAccessCheckError("OAuth authorization did not return a local consent request")
    consent = "/api/agent-consents/" + str(UUID(location.removeprefix("/#agent-consent/")))
    # The first GET binds the consent to this session. Never approve broader access.
    details = await http.get(consent)
    _check(details, "Consent details")
    if details.json().get("scopes") != [EMPLOYEE_READ]:
        raise AgentAccessCheckError("Unexpected consent scopes")
    decision = await http.post(consent, json={"allow": True})
    _check(decision, "OAuth consent")
    redirect = urlsplit(decision.json()["redirect_to"])
    callback = urlsplit(config.redirect_uri)
    values = parse_qs(redirect.query, keep_blank_values=True)
    if (redirect._replace(query="") != callback._replace(query="")
            or values.get("state") != [state] or values.get("iss") != [config.origin]
            or len(values.get("code", [])) != 1 or not values["code"][0]):
        raise AgentAccessCheckError("Invalid OAuth callback, issuer, state or code")
    token = await http.post("/oauth/token", data={
        **client, "grant_type": "authorization_code", "code": values["code"][0], "code_verifier": verifier,
    })
    _check(token, "OAuth token exchange")
    result = token.json()
    if result.get("scope") != EMPLOYEE_READ or result.get("token_type") != "Bearer" or not result.get("access_token"):
        raise AgentAccessCheckError("Expected a read-only bearer token")
    return result["access_token"]


async def _read_schedule(config, token, transport):
    # Use a distinct client so that browser cookies never reach MCP.
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, transport=transport,
                                  timeout=20, trust_env=False) as http:
        async with Client(streamable_http_client(config.origin + AGENT_PATH, http_client=http)) as agent:
            listing = await agent.list_tools()
            if agent.protocol_version != PROTOCOL_VERSION or [t.name for t in listing.tools] != [t.name for t in TOOLS]:
                raise AgentAccessCheckError("Unexpected MCP protocol or tool list")
            if not all(t.annotations and t.annotations.read_only_hint is True for t in listing.tools):
                raise AgentAccessCheckError("MCP exposed a tool without readOnlyHint=true")
            schedule = await agent.call_tool("my_schedule", {"start": config.start, "end": config.end})
            if schedule.is_error or not isinstance((schedule.structured_content or {}).get("events"), list):
                raise AgentAccessCheckError("MCP schedule read failed")
            return schedule.structured_content


def _has_published_duty(config, schedule):
    # my_schedule binds the calendar to the signed-in employee. Use its local dates, not the host's zone.
    try:
        person, = schedule["people"]
        person_id = person["id"]
        start, end = date.fromisoformat(config.start), date.fromisoformat(config.end)
        if schedule["starts_on"] != start.isoformat() or schedule["ends_on"] != end.isoformat():
            return False
        lo, hi = local_midnight(start, schedule["timezone"]), local_midnight(end, schedule["timezone"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    if not isinstance(person_id, str) or not person_id.strip() or lo >= hi:
        return False
    for event in schedule["events"]:
        if not isinstance(event, dict) or event.get("kind") != "duty":
            continue
        try:
            duty = CalendarDuty.model_validate(event, strict=True)
            if duty.state != "published" or duty.person_id != person_id or not duty.shift_id.strip():
                continue
            a, b = datetime.fromisoformat(duty.start), datetime.fromisoformat(duty.end)
            if a.tzinfo and b.tzinfo and a < b and overlaps(lo, hi, a, b):
                return True
        except (ValueError, OverflowError):
            # Invalid events provide no evidence. Never include validation details in deployment logs.
            continue
    return False


async def _check_commit(http, expected):
    live = await http.get("/health/live")
    _check(live, "Build identity")
    valid, _, actual = validate_health_payload("/health/live", live.json())
    if not valid or actual != expected:
        raise AgentAccessCheckError("The agent endpoint is not on the expected commit")


async def run(config: CheckConfig, *, transport=None, expected_commit=None, require_published_duty=False):
    async with httpx2.AsyncClient(base_url=config.origin, headers={"Origin": config.origin}, transport=transport,
                                  timeout=20, trust_env=False) as http:
        if expected_commit:
            await _check_commit(http, expected_commit)
        await _discover(http, config.origin)
        login = await http.post("/auth/login", json={"username": config.username, "password": config.password})
        _check(login, "Sign-in")
        csrf = http.cookies.get("__Host-rota_csrf") or http.cookies.get("rota_csrf")
        if not csrf:
            raise AgentAccessCheckError("Missing CSRF cookie")
        http.headers["X-CSRF-Token"] = csrf
        try:
            token = await _oauth_token(http, config)
            schedule = await _read_schedule(config, token, transport)
            if expected_commit:
                await _check_commit(http, expected_commit)
            if require_published_duty and not _has_published_duty(config, schedule):
                raise AgentAccessCheckError("No qualifying published duty in the requested schedule")
            return schedule["events"]
        finally:
            _check(await http.post("/auth/logout"), "Sign-out")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Origin verified by the deployment smoke check")
    parser.add_argument("--expected-commit", required=True, help="Candidate build commit")
    parser.add_argument("--check-config", action="store_true", help="Validate settings before beginning deployment")
    args = parser.parse_args(argv)
    try:
        origin = canonical_origin(_required_env("AGENT_ACCESS_BASE_URL"))
        if args.base_url and canonical_origin(args.base_url) != origin:
            raise AgentAccessCheckError("The agent origin differs from the verified smoke origin")
        config = config_from_env(origin)
        expected = normalize_expected_commit(args.expected_commit)
        if not args.check_config:
            asyncio.run(run(config, expected_commit=expected, require_published_duty=True))
    except AgentAccessCheckError as exc:
        parser.error(str(exc))
    except Exception as exc:
        # Transport and SDK exception messages can include sensitive URLs and response bodies.
        parser.error(f"Agent access check failed ({type(exc).__name__})")


if __name__ == "__main__":
    main()
