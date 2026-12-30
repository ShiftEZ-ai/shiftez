#!/usr/bin/env python3
"""Verify read-only MCP access at one configured deployment origin.

The origin and all credentials are supplied by the caller. This probe deliberately
uses the OAuth authorization-code flow before it creates the official MCP client.
It is safe to run from CI because it only lists tools and reads a schedule.
"""
import argparse
import asyncio
import base64
import hashlib
import os
import secrets
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from packages.contracts.agent_access import AGENT_PATH
from packages.contracts.agent_tools import TOOLS


class AgentAccessCheckError(RuntimeError):
    """A deployment failed the read-only access contract."""


@dataclass(frozen=True)
class CheckConfig:
    origin: str
    client_id: str
    redirect_uri: str
    username: str
    password: str
    start: str
    end: str
    attempts: int = 2


def canonical_origin(value: str) -> str:
    """Return an origin, refusing paths and credentials so requests stay on one host."""
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise AgentAccessCheckError("The configured agent access address must be an HTTP(S) origin")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise AgentAccessCheckError("The configured agent access address must not contain a path or query")
    return f"{parsed.scheme}://{parsed.netloc}"


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise AgentAccessCheckError(f"Missing required agent access setting {name}")
    return value


def config_from_env(origin: str | None = None, *, require_credentials: bool = True) -> CheckConfig:
    """Load the deployment-scoped settings without embedding an environment address."""
    required = _required_env if require_credentials else lambda name: os.environ.get(name, "")
    start = required("AGENT_ACCESS_SCHEDULE_START") or "1970-01-01"
    end = required("AGENT_ACCESS_SCHEDULE_END") or "1970-01-02"
    try:
        if date.fromisoformat(end) <= date.fromisoformat(start):
            raise ValueError
    except ValueError as exc:
        raise AgentAccessCheckError("AGENT_ACCESS_SCHEDULE_END must be after its start date") from exc
    attempts = int(os.environ.get("AGENT_ACCESS_ATTEMPTS", "2"))
    if not 1 <= attempts <= 3:
        raise AgentAccessCheckError("AGENT_ACCESS_ATTEMPTS must be between 1 and 3")
    return CheckConfig(
        canonical_origin(origin or _required_env("AGENT_ACCESS_BASE_URL")),
        required("AGENT_ACCESS_CLIENT_ID"),
        required("AGENT_ACCESS_REDIRECT_URI"),
        required("AGENT_ACCESS_USERNAME"),
        required("AGENT_ACCESS_PASSWORD"),
        start,
        end,
        attempts,
    )


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def assert_disabled(client: httpx.Client, origin: str) -> None:
    """Disabled agent access must not disclose protected-resource metadata."""
    response = client.get(origin + "/.well-known/oauth-protected-resource", follow_redirects=False)
    if response.status_code != 404:
        raise AgentAccessCheckError(f"Disabled agent access returned HTTP {response.status_code}, expected 404")


def _oauth_token(config: CheckConfig, http: httpx.Client) -> str:
    resource_metadata = http.get(config.origin + "/.well-known/oauth-protected-resource")
    if resource_metadata.status_code != 200:
        raise AgentAccessCheckError(f"Protected-resource metadata returned HTTP {resource_metadata.status_code}")
    metadata = resource_metadata.json()
    expected_resource = metadata.get("resource")
    if not isinstance(expected_resource, str) or not expected_resource.startswith(config.origin + AGENT_PATH):
        raise AgentAccessCheckError("Protected-resource metadata does not name this MCP origin")
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(24)
    query = {
        "response_type": "code", "client_id": config.client_id, "redirect_uri": config.redirect_uri,
        "resource": expected_resource, "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
    }
    sign_in = http.post("/auth/login", json={"username": config.username, "password": config.password})
    if sign_in.status_code != 200:
        raise AgentAccessCheckError(f"OAuth sign-in returned HTTP {sign_in.status_code}")
    csrf = next((http.cookies.get(name) for name in ("__Host-rota_csrf", "rota_csrf") if name in http.cookies), None)
    if not csrf:
        raise AgentAccessCheckError("OAuth sign-in did not return a CSRF cookie")
    http.headers["X-CSRF-Token"] = csrf
    authorize = http.get(config.origin + "/oauth/authorize", params=query, follow_redirects=False)
    if authorize.status_code != 303:
        raise AgentAccessCheckError(f"OAuth authorization returned HTTP {authorize.status_code}")
    location = urlsplit(authorize.headers.get("location", ""))
    if location.netloc or not location.fragment.startswith("agent-consent/"):
        raise AgentAccessCheckError("OAuth authorization did not return a consent request")
    consent_id = location.fragment.split("/", 1)[1]
    decision = http.post(config.origin + "/api/agent-consents/" + consent_id,
                         headers={"Origin": config.origin}, json={"allow": True})
    if decision.status_code != 200:
        raise AgentAccessCheckError(f"OAuth consent returned HTTP {decision.status_code}")
    redirect = urlsplit(decision.json().get("redirect_to", ""))
    values = parse_qs(redirect.query)
    code = values.get("code", [None])[0]
    if not code or values.get("state", [None])[0] != state:
        raise AgentAccessCheckError("OAuth consent response was missing its code or state")
    token = http.post(config.origin + "/oauth/token", data={
        "grant_type": "authorization_code", "client_id": config.client_id, "resource": expected_resource,
        "redirect_uri": config.redirect_uri, "code": code, "code_verifier": verifier,
    })
    if token.status_code != 200 or not token.json().get("access_token"):
        raise AgentAccessCheckError(f"OAuth token exchange returned HTTP {token.status_code}")
    return token.json()["access_token"]


def _read_only_hint(tool) -> bool:
    annotations = getattr(tool, "annotations", None)
    if annotations is None:
        return False
    if isinstance(annotations, dict):
        return annotations.get("readOnlyHint") is True
    return getattr(annotations, "readOnlyHint", None) is True


async def _mcp_journey(config: CheckConfig, access_token: str) -> None:
    async with (httpx2.AsyncClient(base_url=config.origin, headers={"Authorization": "Bearer " + access_token},
                                   timeout=20) as http,
                streamable_http_client(config.origin + AGENT_PATH, http_client=http) as transport,
                Client(transport) as agent):
                listing = await agent.list_tools()
                names = [tool.name for tool in listing.tools]
                expected = [tool.name for tool in TOOLS]
                if names != expected:
                    raise AgentAccessCheckError(f"MCP tool listing changed: expected {expected}, got {names}")
                if not all(_read_only_hint(tool) for tool in listing.tools):
                    raise AgentAccessCheckError("MCP exposed a tool without readOnlyHint=true")
                schedule = await agent.call_tool("my_schedule", {"start": config.start, "end": config.end})
                if schedule.is_error or schedule.structured_content is None:
                    raise AgentAccessCheckError("MCP schedule read failed")


def run(config: CheckConfig) -> None:
    """Run the full probe, restarting the complete OAuth flow on a bounded failure."""
    last: Exception | None = None
    for attempt in range(config.attempts):
        try:
            with httpx.Client(base_url=config.origin, headers={"Origin": config.origin}, timeout=20,
                              follow_redirects=False, trust_env=False) as http:
                access_token = _oauth_token(config, http)
            asyncio.run(_mcp_journey(config, access_token))
            return
        except (AgentAccessCheckError, httpx.HTTPError, httpx2.HTTPError) as exc:
            last = exc
            if attempt + 1 < config.attempts:
                continue
    raise AgentAccessCheckError(f"Agent access check failed after {config.attempts} attempt(s): {last}") from last


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Configured environment origin, otherwise AGENT_ACCESS_BASE_URL")
    parser.add_argument("--expect-disabled", action="store_true", help="Assert that the endpoint refuses access")
    args = parser.parse_args(argv)
    try:
        config = config_from_env(args.base_url, require_credentials=not args.expect_disabled)
        with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as http:
            if args.expect_disabled:
                assert_disabled(http, config.origin)
                return 0
        run(config)
    except (AgentAccessCheckError, httpx.HTTPError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
