import hashlib
import hmac
import json

import pytest

from apps.api.services import webhooks
from apps.api.errors import Problem


def test_webhook_signature_uses_timestamp_dot_canonical_payload():
    payload = {"type": "rota.changed", "data": {"b": 2, "a": 1}}
    timestamp = 1_700_000_000
    expected = hmac.new(b"secret", f"{timestamp}.".encode() + json.dumps(
        payload, separators=(",", ":"), sort_keys=True).encode(), hashlib.sha256).hexdigest()
    assert webhooks.sign_payload("secret", timestamp, payload) == f"v1={expected}"


def test_webhook_url_rejects_non_https_and_private_dns(monkeypatch):
    with pytest.raises(Problem):
        webhooks.validate_url("http://example.test/hook")
    monkeypatch.setattr(webhooks.oidc.socket, "getaddrinfo", lambda *args, **kwargs: [
        (2, 1, 6, "", ("127.0.0.1", 443)),
    ])
    with pytest.raises(Problem):
        webhooks.validate_url("https://example.test/hook")


def test_webhook_url_rejects_dns_rebinding_answer_set(monkeypatch):
    monkeypatch.setattr(webhooks.oidc.socket, "getaddrinfo", lambda *args, **kwargs: [
        (2, 1, 6, "", ("93.184.216.34", 443)),
        (2, 1, 6, "", ("169.254.169.254", 443)),
    ])
    with pytest.raises(Problem):
        webhooks.validate_url("https://example.test/hook")
