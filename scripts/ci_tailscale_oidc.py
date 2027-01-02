#!/usr/bin/env python3
"""Mint a single-use, ephemeral Tailscale auth key from the GitHub Actions OIDC identity.

For operators whose own deploy workflow reaches its host over Tailscale. No long-lived Tailscale
secret exists: the job's OIDC token is exchanged for a short-lived API token, which
mints one tagged auth key that expires after five minutes. The key is written to a
``0600`` file. Tokens and keys never appear in error messages, and response bodies
are never echoed.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

try:
    from scripts import ci_http_retry
except ModuleNotFoundError:  # Direct invocation: `python3 scripts/ci_tailscale_oidc.py`.
    import ci_http_retry  # type: ignore[import-not-found,no-redef]

TOKEN_EXCHANGE_URL = "https://api.tailscale.com/api/v2/oauth/token-exchange"
AUTH_KEYS_URL = "https://api.tailscale.com/api/v2/tailnet/-/keys"
AUTH_KEY_EXPIRY_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 64 * 1024

_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
_AUDIENCE_RE = re.compile(r"[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
_TAG_RE = re.compile(r"tag:[a-z0-9][a-z0-9-]*")
# Bounded so the key description stays within Tailscale's 50-character limit.
_ENV_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,11}")
_RUN_ID_RE = re.compile(r"[0-9]{1,13}")
# Covers JWTs, opaque bearer tokens, and tskey-* values; excludes anything that could
# break out of an HTTP header or a workflow command.
_SECRET_RE = re.compile(r"[A-Za-z0-9._~+/=-]+")


class TailscaleOidcError(RuntimeError):
    """A failure whose message is safe to print in public CI logs."""


class Secret(str):
    """A string that never shows its value through ``repr``."""

    def __repr__(self) -> str:
        return "Secret('***')"


@dataclass(frozen=True, slots=True)
class Config:
    client_id: str
    audience: str
    tag: str
    env_name: str
    run_id: str
    oidc_request_url: str
    oidc_request_token: Secret


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would forward the Authorization header to the new host."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _require(env: Mapping[str, str], name: str, pattern: re.Pattern[str]) -> str:
    value = env.get(name, "")
    if not value:
        raise TailscaleOidcError(f"{name} is required.")
    if not pattern.fullmatch(value):
        raise TailscaleOidcError(f"{name} is malformed.")
    return value


def load_config(env: Mapping[str, str]) -> Config:
    """Validate every input before any network request, failing closed."""
    client_id = _require(env, "DEPLOY_TAILSCALE_CLIENT_ID", _CLIENT_ID_RE)
    audience = _require(env, "DEPLOY_TAILSCALE_AUDIENCE", _AUDIENCE_RE)
    tag = _require(env, "DEPLOY_TAILSCALE_TAG", _TAG_RE)
    env_name = _require(env, "DEPLOY_ENV_NAME", _ENV_NAME_RE)
    run_id = _require(env, "GITHUB_RUN_ID", _RUN_ID_RE)
    request_url = _require(env, "ACTIONS_ID_TOKEN_REQUEST_URL", _AUDIENCE_RE)
    if not request_url.startswith("https://") or "#" in request_url:
        raise TailscaleOidcError("ACTIONS_ID_TOKEN_REQUEST_URL is malformed.")
    request_token = _require(env, "ACTIONS_ID_TOKEN_REQUEST_TOKEN", _SECRET_RE)
    return Config(
        client_id=client_id,
        audience=audience,
        tag=tag,
        env_name=env_name,
        run_id=run_id,
        oidc_request_url=request_url,
        oidc_request_token=Secret(request_token),
    )


def oidc_token_url(request_url: str, audience: str) -> str:
    separator = "&" if "?" in request_url else "?"
    return f"{request_url}{separator}audience={urllib.parse.quote(audience, safe='')}"


def auth_key_payload(config: Config) -> dict[str, object]:
    return {
        "capabilities": {
            "devices": {
                "create": {
                    "reusable": False,
                    "ephemeral": True,
                    "preauthorized": True,
                    "tags": [config.tag],
                }
            }
        },
        "expirySeconds": AUTH_KEY_EXPIRY_SECONDS,
        "description": f"ephemeral ci deploy {config.env_name} run {config.run_id}",
    }


def _request_secret(
    request: urllib.request.Request,
    *,
    step: str,
    field: str,
    max_attempts: int = ci_http_retry.DEFAULT_MAX_ATTEMPTS,
    sleep: Callable[[float], None] | None = None,
) -> Secret:
    """Send ``request``, then mask and return one secret string field of its JSON response."""
    failure = ""
    raw = b""
    attempts = 0

    def _call() -> bytes:
        nonlocal attempts
        attempts += 1
        with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.read(MAX_RESPONSE_BYTES)

    try:
        raw = ci_http_retry.run_with_retry(_call, max_attempts=max_attempts, sleep=sleep)
    except urllib.error.HTTPError as exc:
        suffix = f" after {attempts} attempts" if attempts > 1 else ""
        failure = f"{step} failed (HTTP {exc.code}){suffix}."
        exc.close()
    except (OSError, ValueError, http.client.HTTPException) as exc:
        suffix = f" after {attempts} attempts" if attempts > 1 else ""
        failure = f"{step} failed ({type(exc).__name__}){suffix}."
    # Raised outside the handler so the original exception is not chained into a traceback.
    if failure:
        raise TailscaleOidcError(failure)

    try:
        document = json.loads(raw)
    except ValueError:
        document = None
    value = document.get(field) if isinstance(document, dict) else None
    if not isinstance(value, str) or not _SECRET_RE.fullmatch(value):
        raise TailscaleOidcError(f"{step} returned an unexpected response.")
    print(f"::add-mask::{value}", flush=True)
    return Secret(value)


def fetch_github_oidc_token(config: Config) -> Secret:
    request = urllib.request.Request(
        oidc_token_url(config.oidc_request_url, config.audience),
        headers={
            "Authorization": f"bearer {config.oidc_request_token}",
            "Accept": "application/json",
        },
    )
    return _request_secret(request, step="GitHub OIDC token request", field="value")


def exchange_token(config: Config, jwt: Secret) -> Secret:
    form = urllib.parse.urlencode({"client_id": config.client_id, "jwt": str(jwt)})
    request = urllib.request.Request(
        TOKEN_EXCHANGE_URL,
        data=form.encode("ascii"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    return _request_secret(request, step="Tailscale token exchange", field="access_token")


def create_auth_key(config: Config, access_token: Secret) -> Secret:
    request = urllib.request.Request(
        AUTH_KEYS_URL,
        data=json.dumps(auth_key_payload(config)).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    return _request_secret(request, step="Tailscale auth key creation", field="key")


def write_secret_file(path: Path, secret: Secret) -> None:
    """Atomically replace ``path`` with a ``0600`` file holding ``secret``."""
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secret)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint a single-use ephemeral Tailscale auth key via GitHub Actions OIDC.",
    )
    parser.add_argument("--output-file", required=True, type=Path, help="Path for the 0600 auth key file.")
    args = parser.parse_args(argv)

    try:
        config = load_config(os.environ)
        jwt = fetch_github_oidc_token(config)
        access_token = exchange_token(config, jwt)
        write_secret_file(args.output_file, create_auth_key(config, access_token))
    except TailscaleOidcError as exc:
        print(f"Tailscale OIDC: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Tailscale OIDC: could not write the auth key file ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print("Minted a single-use ephemeral Tailscale auth key.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
