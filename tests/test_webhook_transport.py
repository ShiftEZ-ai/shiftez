"""Synthetic catalog data and in-memory TLS wire. No resolver, DB or network access."""
from datetime import UTC, datetime
import hmac
import socket
import ssl

import pytest

from apps.api.errors import Problem
from apps.api.services import webhook_transport as transport

URL = "https://events.example.test:8443/hook?key=opaque"
PUBLIC = "93.184.216.34"
IPV6 = "2606:4700:4700::1111"
PAYLOAD = {"type": "rota.changed", "data": {"b": "é", "a": 1}}
KEY = "event-1:subscription-2"
TIMESTAMP = 1_700_000_000


def test_recursive_projection_never_falls_back_to_internal_data():
    private = {"reason": "private"}
    row = {"type": "object", "additionalProperties": True, "properties": {
        "person": {"type": "object", "properties": {"id": {"type": "string"}}},
        "ids": {"type": "array", "items": {"type": "integer"}},
        "untyped": {"type": "array"}, "unknown": {}, "label": {"type": "string"},
        "enabled": {"type": "boolean"}, "score": {"type": "number"}, "end": {"type": "null"},
    }}
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": row}}}
    value = {**private, "rows": [
        "private", [private], {
            **private, "person": {**private, "id": "public"}, "ids": [0, True, [private], private, "private", 2],
            "untyped": [private], "unknown": "private", "label": 1, "enabled": False, "score": 1.5, "end": None,
        },
        {"ids": "private", "label": "public", "enabled": 1, "score": True, "end": "private"},
    ]}
    assert transport.project_public_data(value, schema) == {"rows": [
        {"person": {"id": "public"}, "ids": [0, 2], "enabled": False, "score": 1.5, "end": None},
        {"label": "public"},
    ]}
    assert value["rows"][2]["person"]["reason"] == "private"
    for invalid in (None, True, {}, {"type": "object"}, {"type": "string"}, {"additionalProperties": True}):
        assert transport.project_public_data(value, invalid) == {}


def test_projection_keeps_only_declared_nested_arrays_and_finite_numbers():
    numbers = {"type": "array", "items": {"type": "number"}}
    schema = {"type": "array", "items": numbers}
    value = [[1, 0.5, float("inf"), float("nan")], 2, [], [False, ["private"], 3]]
    assert transport.project_public_data(value, schema) == [[1, 0.5], [], [3]]
    assert transport.project_public_data(value, {"type": "array", "items": {}}) == {}


class Wire:
    elapsed = 0
    addresses = (PUBLIC, IPV6)

    def __init__(self):
        self.dns, self.connections, self.hosts, self.timeouts = [], [], [], []
        self.writes = []
        self.replies = [b"HTTP/1.1 204 No Content\r\n\r\n"]
        self.closed = False
        self.layers = []
        self.fail_close = None
        self.delays = {}

    def resolve(self, host, port, *, type):
        self.dns.append((host, port))
        self.elapsed += self.delays.get("dns", 0)
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, type, 6, "", (ip, port)) for ip in self.addresses]

    def connect(self, peer):
        self.connections.append(peer)
        self.elapsed += self.delays.get("connect", 0)

    def handshake(self, context, raw, server_hostname):
        assert raw is self and context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert context.keylog_filename is None
        self.hosts.append(server_hostname)
        self.elapsed += self.delays.get("tls", 0)
        return self

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def send(self, data):
        self.elapsed += self.delays.get("write", 0)
        self.writes.append(bytes(data))
        return len(data)

    def recv(self, size):
        self.elapsed += self.delays.get("read", 0)
        assert self.replies, "unexpected body read"
        chunk = self.replies.pop(0)
        assert len(chunk) <= size
        return chunk

    def __enter__(self):
        self.layers.append("tls" if self.hosts else "raw")
        return self

    def __exit__(self, *args):
        self.closed = True
        if self.layers.pop() == self.fail_close:
            raise OSError("private close error")


@pytest.fixture
def wire(monkeypatch):
    def tls_context(*, trust_env):
        assert trust_env is False
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    wire = Wire()
    monkeypatch.setattr(transport, "now", lambda: datetime.fromtimestamp(TIMESTAMP, UTC))
    monkeypatch.setattr(transport, "monotonic", lambda: wire.elapsed)
    monkeypatch.setattr(socket, "getaddrinfo", wire.resolve)
    monkeypatch.setattr(socket, "socket", lambda family, kind: wire)
    monkeypatch.setattr(transport.httpx, "create_ssl_context", tls_context)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", lambda self, raw, server_hostname:
                        wire.handshake(self, raw, server_hostname))
    return wire


def send(url=URL, delivery_key=KEY, payload=PAYLOAD, secrets=("current",)):
    return transport.send_delivery(url, delivery_key, payload, secrets)


@pytest.mark.parametrize("secrets", [("current",), ("current", "grace")])
def test_signature_covers_exact_wire_bytes_and_preserves_host_and_delivery(wire, secrets, monkeypatch, caplog):
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid")
    caplog.set_level("DEBUG")
    wire.delays = dict.fromkeys(["dns", "connect", "tls", "write", "read"], 0.5)
    wire.replies = [b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 999999999\r\n\r\n"]
    assert send(secrets=secrets) == (200, "delivered", 2500)
    assert wire.dns == [("events.example.test", 8443)]
    assert wire.connections == [(PUBLIC, 8443)] and wire.hosts == ["events.example.test"]
    assert wire.timeouts == [7.5, 7, 6.5, 6] and wire.closed
    [request] = wire.writes
    head, body = request.split(b"\r\n\r\n")
    assert body == b'{"data":{"a":1,"b":"\\u00e9"},"type":"rota.changed"}'
    line, *fields = head.decode().split("\r\n")
    assert line == "POST /hook?key=opaque HTTP/1.1"
    headers = dict(field.split(": ", 1) for field in fields)
    assert headers["Host"] == "events.example.test:8443"
    assert headers["Content-Type"] == "application/json" and headers["Content-Length"] == str(len(body))
    assert headers["X-ShiftEZ-Timestamp"] == str(TIMESTAMP) and headers["X-ShiftEZ-Delivery"] == KEY
    signed = b"1700000000." + body
    signatures = ["v1=" + hmac.digest(key.encode(), signed, "sha256").hex() for key in secrets]
    assert headers["X-ShiftEZ-Signature"] == ",".join(signatures)
    assert transport.sign_payload(secrets[0], TIMESTAMP, PAYLOAD) == signatures[0]
    assert not any(value in caplog.text for value in ("opaque", KEY, *signatures, *secrets))


def test_explicit_json_matches_default_with_unicode_and_literal_escapes(wire):
    payload = {"x": ["🌐", r"\ud800"]}
    wire.replies *= 2
    assert send(payload=payload) == (204, "delivered", 0)
    assert transport.send_delivery(URL, KEY, payload, ("current",), wire_format="json") == (204, "delivered", 0)
    default, explicit = wire.writes
    assert default == explicit
    assert default.endswith(b'\r\n\r\n{"x":["\\ud83c\\udf10","\\\\ud800"]}')
    assert transport.sign_payload("current", TIMESTAMP, payload, wire_format="json") == transport.sign_payload(
        "current", TIMESTAMP, payload,
    )


def test_ndjson_signs_one_utf8_record_including_the_final_lf(wire):
    payload = {"z": "é🌐\r\nnext", "a": {"y": 1, "b": "line\nbreak"}}
    keys = ("current", "grace")
    wire.delays = dict.fromkeys(["dns", "connect", "tls", "write", "read"], 0.5)
    assert transport.send_delivery(URL, KEY, payload, keys, wire_format="ndjson") == (204, "delivered", 2500)
    assert wire.connections == [(PUBLIC, 8443)] and wire.hosts == ["events.example.test"]
    assert wire.timeouts == [7.5, 7, 6.5, 6] and wire.closed
    [request] = wire.writes
    head, body = request.split(b"\r\n\r\n")
    assert body == '{"a":{"b":"line\\nbreak","y":1},"z":"é🌐\\r\\nnext"}\n'.encode()
    line, *fields = head.decode().split("\r\n")
    assert line == "POST /hook?key=opaque HTTP/1.1"
    headers = dict(field.split(": ", 1) for field in fields)
    assert headers["Content-Type"] == "application/x-ndjson; charset=utf-8"
    assert headers["Content-Length"] == str(len(body))
    assert headers["X-ShiftEZ-Timestamp"] == str(TIMESTAMP) and headers["X-ShiftEZ-Delivery"] == KEY
    signatures = headers["X-ShiftEZ-Signature"].split(",")
    signed = b"1700000000." + body
    for key, signature in zip(keys, signatures, strict=True):
        assert signature == "v1=" + hmac.digest(key.encode(), signed, "sha256").hex()
        assert signature != "v1=" + hmac.digest(key.encode(), signed[:-1], "sha256").hex()
        assert signature == transport.sign_payload(key, TIMESTAMP, payload, wire_format="ndjson")


@pytest.mark.parametrize(("wire_format", "payload"), [
    ("xml", PAYLOAD), ("ndjson\r\nInjected: value", PAYLOAD), (None, PAYLOAD),
    ("ndjson", [PAYLOAD]), ("ndjson", {"x": "\ud800"}), ("json", {"x": "\ud800"}),
    ("json", {"nested": [{"\udfff": "value"}]}), ("ndjson", {"\udfff": "value"}),
    ("ndjson", {"nested": [float("nan")]}), ("ndjson", {"x": float("inf")}),
    ("ndjson", {"x": float("-inf")}),
])
def test_invalid_wire_input_rejected_before_dns_and_signing(wire, wire_format, payload):
    assert transport.send_delivery(URL, KEY, payload, ("current",), wire_format=wire_format) == (None, "rejected", 0)
    with pytest.raises(ValueError):
        transport.sign_payload("current", TIMESTAMP, payload, wire_format=wire_format)
    assert not wire.dns and not wire.connections and not wire.writes


def test_ndjson_limit_counts_utf8_bytes_and_the_final_lf_before_dns(wire):
    value = "é" + "x" * (transport.MAX_BODY - len('{"x":"é"}\n'.encode()))
    overflow = {"x": value + "x"}
    assert transport.send_delivery(URL, KEY, overflow, ("current",), wire_format="ndjson") == (None, "rejected", 0)
    with pytest.raises(ValueError):
        transport.sign_payload("current", TIMESTAMP, overflow, wire_format="ndjson")
    assert not wire.dns and not wire.writes
    assert transport.send_delivery(URL, KEY, {"x": value}, ("current",), wire_format="ndjson") == (204, "delivered", 0)
    [request] = wire.writes
    _, body = request.split(b"\r\n\r\n")
    assert len(body) == transport.MAX_BODY and body.endswith(b"}\n")


@pytest.mark.parametrize("url", [
    "http://example.test", "https://user:pass@example.test", "https://example.test/a#frag",
    "https://localhost/", "https://127.0.0.1/", "https://[::1]/", "https://[::ffff:127.0.0.1]/",
    "https://example.test:0", "https://example.test:65536", "https://example.test/\nheader",
    "https://example.test\\@bad.test",
])
def test_invalid_endpoints_rejected_before_dns(wire, url):
    with pytest.raises(Problem):
        transport.validate_url(url)
    assert send(url) == (None, "rejected", 0)
    assert not wire.dns and not wire.connections


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "10.0.0.1", "224.0.0.1", "fc00::1",
                                 "::ffff:127.0.0.1", "64:ff9b::a00:1", "2002:7f00:1::", None])
def test_revalidate_and_reject_mixed_or_empty_dns_at_send(wire, ip):
    assert transport.validate_url(URL) == URL
    wire.addresses = (PUBLIC, ip) if ip else ()
    assert send() == (None, "retryable", 0)
    with pytest.raises(Problem):
        transport.validate_url(URL)
    assert not wire.connections and not wire.writes


def test_dns_errors_do_not_echo_target_or_resolver_details(wire, monkeypatch):
    def unavailable(*args, **kwargs):
        raise socket.gaierror("private resolver details")

    monkeypatch.setattr(socket, "getaddrinfo", unavailable)
    with pytest.raises(Problem) as caught:
        transport.validate_url(URL)
    assert "private" not in str(caught.value) and "opaque" not in str(caught.value)
    assert send() == (None, "retryable", 0)
    assert not wire.connections


def test_public_ipv6_literal_keeps_brackets_only_in_host_header(wire):
    wire.addresses = (IPV6,)
    assert send(f"https://[{IPV6}]:9443/path") == (204, "delivered", 0)
    assert wire.connections == [(IPV6, 9443)] and wire.hosts == [IPV6]
    assert f"Host: [{IPV6}]:9443\r\n".encode() in wire.writes[0]


@pytest.mark.parametrize(("status", "outcome"), [
    (204, "delivered"), (299, "delivered"), (300, "rejected"), (307, "rejected"),
    (400, "rejected"), (499, "rejected"), (500, "retryable"), (503, "retryable"),
])
def test_one_attempt_even_on_redirect_or_server_error(wire, status, outcome):
    wire.addresses = (IPV6, PUBLIC)
    wire.replies = [f"HTTP/1.1 {status} Status\r\nLocation: https://other.test/\r\n\r\n".encode()]
    assert send("https://events.example.test") == (status, outcome, 0)
    assert wire.connections == [(IPV6, 443)] and len(wire.writes) == 1 and wire.closed


@pytest.mark.parametrize("phase", ["dns", "connect", "tls"])
def test_no_signed_write_after_deadline(wire, phase):
    wire.delays[phase] = transport.DELIVERY_TIMEOUT
    assert send() == (None, "retryable", 8000)
    assert not wire.writes
    assert wire.closed if phase != "dns" else not wire.connections


def test_timeout_can_leave_only_a_hostname_lookup_running(wire, monkeypatch):
    jobs = []

    class LateDNS:
        def result(self, timeout):
            assert timeout == transport.DELIVERY_TIMEOUT
            raise TimeoutError

        def cancel(self):
            jobs.append("cancel")
            return False

    def submit(function, peer):
        jobs.append((function, peer))
        return LateDNS()

    monkeypatch.setattr(transport.oidc._PUBLIC_FETCHES, "submit", submit)
    assert send() == (None, "retryable", 0)
    with pytest.raises(Problem, match="timed out"):
        transport.validate_url(URL)
    assert jobs[1::2] == ["cancel", "cancel"]
    for function, peer in jobs[::2]:
        assert function is transport.oidc._resolve_public
        assert peer.geturl() == "https://events.example.test:8443"
        assert function(peer) == [PUBLIC, IPV6]
    assert not wire.connections and not wire.writes


@pytest.mark.parametrize("boundary", ["raw", "tls", "deadline"])
@pytest.mark.parametrize(("status", "outcome"), [(204, "delivered"), (400, "rejected"), (503, "retryable")])
def test_final_headers_decide_outcome_even_at_cleanup_or_deadline(wire, boundary, status, outcome, caplog):
    wire.fail_close = boundary
    wire.delays["read"] = transport.DELIVERY_TIMEOUT if boundary == "deadline" else 0
    wire.replies = [f"HTTP/1.1 {status} Status\r\n\r\n".encode()]
    assert send() == (status, outcome, 8000 if boundary == "deadline" else 0)
    assert wire.connections == [(PUBLIC, 8443)] and len(wire.writes) == 1
    assert not wire.layers and "private close error" not in caplog.text


def test_slow_incomplete_headers_cannot_reset_the_total_budget(wire):
    wire.delays = {"dns": 2, "read": 3}
    wire.replies = [b"HTTP/1.1 ", b"204 No Content\r\n", b"\r\n"]
    assert send() == (None, "retryable", 8000)
    assert wire.timeouts[-2:] == [6, 3] and wire.closed and wire.replies == [b"\r\n"]


def test_partial_write_cannot_continue_after_deadline(wire, monkeypatch):
    def partial(data):
        wire.elapsed = transport.DELIVERY_TIMEOUT
        wire.writes.append(bytes(data[:5]))
        return 5

    monkeypatch.setattr(wire, "send", partial)
    assert send() == (None, "retryable", 8000)
    assert wire.writes == [b"POST "] and wire.closed


@pytest.mark.parametrize(("phase", "fail_close"), [
    ("connect", None), ("handshake", None), ("send", None), ("recv", None), ("recv", "raw"), ("recv", "tls"),
])
def test_io_failures_are_metadata_only_and_never_fall_back(wire, phase, fail_close, monkeypatch, caplog):
    def fail(*args):
        raise OSError("private diagnostics")

    wire.fail_close = fail_close
    monkeypatch.setattr(wire, phase, fail)
    assert send() == (None, "retryable", 0)
    assert len(wire.dns) == 1 and len(wire.connections) <= 1 and len(wire.writes) <= 1
    assert wire.closed and not wire.layers and "private" not in caplog.text


@pytest.mark.parametrize("reply", [b"", b"not HTTP\r\n\r\n", b"HTTP/1.1 200 OK\r\nBad Header\r\n\r\n"])
def test_invalid_response_cannot_report_success(wire, reply):
    wire.replies = [reply]
    assert send() == (None, "retryable", 0)
    assert wire.closed and len(wire.writes) == 1


def test_oversize_incomplete_headers_fail_without_reading_to_eof(wire):
    wire.replies = [b"HTTP/1.1 200 OK\r\nX-Long: "] + [b"x" * 4096] * 8
    assert send() == (None, "retryable", 0)
    assert wire.replies and wire.closed


@pytest.mark.parametrize("kwargs", [
    {"delivery_key": "one\r\nInjected: two"}, {"delivery_key": ""}, {"payload": {"value": float("nan")}},
    {"secrets": []}, {"secrets": [""]}, {"secrets": ["one", "two", "three"]}, {"secrets": "ab"},
    {"secrets": {"id": "test"}}, {"secrets": [None]}, {"payload": ["raw"]},
])
def test_fail_closed_before_dns_for_invalid_delivery(wire, kwargs):
    assert send(**kwargs) == (None, "rejected", 0)
    assert not wire.dns and not wire.writes


def test_body_limit_applies_to_canonical_wire_bytes(wire):
    value = "x" * (transport.MAX_BODY - len(b'{"x":""}'))
    assert send(payload={"x": value + "x"}) == (None, "rejected", 0)
    assert not wire.dns
    assert send(payload={"x": value}) == (204, "delivered", 0)
    assert len(wire.writes[0].split(b"\r\n\r\n")[1]) == transport.MAX_BODY
