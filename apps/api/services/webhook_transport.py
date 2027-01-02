"""Public event projection and a single synchronous, signed HTTPS delivery attempt."""
from collections.abc import Sequence
import hmac
import json
import math
import socket
from time import monotonic
from typing import Literal

import h11
import httpx

from apps.api import oidc
from apps.api.errors import Problem, require
from packages.domain.time import now

DELIVERY_TIMEOUT = 8.0
MAX_BODY = 512 * 1024
WireFormat = Literal["json", "ndjson"]


def project_public_data(value, schema):
    """Allow only catalog-declared fields and JSON types, even in open objects."""
    omitted = object()  # A declared JSON null must survive filtering.

    def project(data, field):
        match field:
            case {"type": "object", "properties": dict(properties)} if isinstance(data, dict):
                return {
                    key: result for key, child in properties.items()
                    if isinstance(key, str) and key in data and (result := project(data[key], child)) is not omitted
                }
            case {"type": "array", "items": {"type": str()} as items} if isinstance(data, list):
                return [result for item in data if (result := project(item, items)) is not omitted]
            case {"type": "string"} if isinstance(data, str):
                return data
            case {"type": "boolean"} if isinstance(data, bool):
                return data
            case {"type": "integer" | "number"} if isinstance(data, int) and not isinstance(data, bool):
                return data
            case {"type": "number"} if isinstance(data, float) and math.isfinite(data):
                return data
            case {"type": "null"} if data is None:
                return None
            case _:
                return omitted

    result = project(value, schema)
    return {} if result is omitted else result


def _validate_utf8(value):
    if isinstance(value, str):
        value.encode()
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_utf8(key)
            _validate_utf8(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_utf8(item)


def _encode(payload: dict, wire_format: WireFormat) -> bytes:
    if not isinstance(payload, dict) or wire_format not in ("json", "ndjson"):
        raise ValueError("Expected a JSON or NDJSON object")
    ascii_json = wire_format == "json"
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True, allow_nan=False, ensure_ascii=ascii_json).encode()
    if not ascii_json:
        body += b"\n"
    if len(body) > MAX_BODY:
        raise ValueError("Webhook body too large")
    # Legacy JSON escapes even unpaired surrogates, hiding them from UTF-8 encoding.
    if ascii_json and b"\\ud" in body:
        _validate_utf8(payload)
    return body


def _signature(secret, timestamp, body):
    return "v1=" + hmac.digest(secret.encode(), f"{timestamp}.".encode() + body, "sha256").hex()


def sign_payload(secret: str, timestamp: int, payload: dict, *, wire_format: WireFormat = "json") -> str:
    return _signature(secret, timestamp, _encode(payload, wire_format))


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _target(url):
    parsed = oidc._parse_public_endpoint(url)
    try:
        target = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        raise Problem(422, "WEBHOOK_URL_INVALID", "Invalid webhook URL") from None
    require(target.raw_host == parsed.hostname.encode() and (target.port or 443) == (parsed.port or 443),
            "WEBHOOK_URL_INVALID", "Invalid webhook URL")
    return target, parsed._replace(path="", params="", query="")


def _resolve(peer, deadline):
    # Only DNS can outlive the caller. Never submit a signed request or even the path/query.
    lookup = oidc._PUBLIC_FETCHES.submit(oidc._resolve_public, peer)
    try:
        addresses = lookup.result(timeout=_remaining(deadline))
        _remaining(deadline)
        return addresses[0]
    except TimeoutError:
        lookup.cancel()
        raise


def validate_url(url: str) -> str:
    """Check on save. Delivery always revalidates and pins its own fresh answer."""
    deadline = monotonic() + DELIVERY_TIMEOUT
    try:
        _, peer = _target(url)
        _resolve(peer, deadline)
    except TimeoutError:
        raise Problem(503, "WEBHOOK_DNS_TIMEOUT", "Webhook DNS lookup timed out") from None
    return url


def _exchange(stream, protocol, request, deadline):
    # Socket timeouts are per operation. Recompute even for partial writes and trickled headers.
    pending = memoryview(request)
    while pending:
        stream.settimeout(_remaining(deadline))
        written = stream.send(pending)
        if not written:
            raise ConnectionError
        pending = pending[written:]
    while True:
        event = protocol.next_event()
        if isinstance(event, h11.Response):
            return event.status_code  # Stop at the final headers, before any body events.
        if event is h11.NEED_DATA:
            stream.settimeout(_remaining(deadline))
            protocol.receive_data(stream.recv(4096))
        elif not isinstance(event, h11.InformationalResponse):
            raise ConnectionError


def _post(target, address, body, delivery_key, secrets, deadline, wire_format: WireFormat):
    timestamp = int(now().timestamp())
    signatures = ",".join(_signature(secret, timestamp, body) for secret in secrets)
    content_type = "application/x-ndjson; charset=utf-8" if wire_format == "ndjson" else "application/json"
    headers = [
        ("Host", target.netloc), ("Content-Type", content_type), ("Content-Length", str(len(body))),
        ("User-Agent", "ShiftEZ-Webhooks/1"), ("X-ShiftEZ-Delivery", delivery_key),
        ("X-ShiftEZ-Timestamp", str(timestamp)), ("X-ShiftEZ-Signature", signatures), ("Connection", "close"),
    ]
    # Use HTTP/1.1 framing directly: no environment proxy, redirects, retries or HTTP request logs.
    protocol = h11.Connection(h11.CLIENT)
    request = protocol.send(h11.Request(method="POST", target=target.raw_path, headers=headers))
    request += protocol.send(h11.Data(data=body)) + protocol.send(h11.EndOfMessage())
    context = httpx.create_ssl_context(trust_env=False)
    context.keylog_filename = None  # Python's TLS defaults can honor SSLKEYLOGFILE independently.
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    status = None
    try:
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(_remaining(deadline))
            raw.connect((address, target.port or 443))
            raw.settimeout(_remaining(deadline))
            with context.wrap_socket(raw, server_hostname=target.raw_host.decode("ascii")) as stream:
                status = _exchange(stream, protocol, request, deadline)
    except (OSError, ValueError):
        # Neither socket's close failure can undo a final response and justify a duplicate POST.
        if status is None:
            raise
    return status


def send_delivery(
    url: str, delivery_key: str, payload: dict, secrets: Sequence[str], *, wire_format: WireFormat = "json",
) -> tuple[int | None, str, int]:
    """Send one already-projected envelope with the active and optional grace key, in order."""
    started = monotonic()
    deadline = started + DELIVERY_TIMEOUT
    try:
        target, peer = _target(url)
        if (not isinstance(delivery_key, str) or not delivery_key or not delivery_key.isascii()
                or not delivery_key.isprintable() or delivery_key.strip() != delivery_key):
            raise ValueError
        if not isinstance(secrets, Sequence) or isinstance(secrets, str) or not 1 <= len(secrets) <= 2:
            raise ValueError
        keys = tuple(secrets)
        if not all(isinstance(key, str) and key for key in keys):
            raise ValueError
        body = _encode(payload, wire_format)
    except (Problem, ValueError, TypeError, RecursionError):
        return None, "rejected", round((monotonic() - started) * 1000)

    try:
        address = _resolve(peer, deadline)
        status = _post(target, address, body, delivery_key, keys, deadline, wire_format)
    except (Problem, OSError, h11.ProtocolError, ValueError):
        # DNS, TLS and HTTP exceptions can contain provider-controlled or signed data.
        status = None
    if status is None or status >= 500:
        outcome = "retryable"
    else:
        outcome = "delivered" if 200 <= status < 300 else "rejected"
    return status, outcome, round((monotonic() - started) * 1000)
