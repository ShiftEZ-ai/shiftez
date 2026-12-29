import pytest

from apps.api import oidc
from apps.api.errors import Problem
from apps.api.services import webhooks


def test_webhook_signature_timestamp_payload_and_rotation_grace():
    signature = webhooks.sign_payload("current", 100, b'{"ok":true}')
    assert webhooks.verify_signature("current", 100, b'{"ok":true}', signature, now=100)
    old = webhooks.sign_payload("previous", 100, b'{"ok":true}')
    assert webhooks.verify_signature("current", 100, b'{"ok":true}', old, "previous", now=100)
    assert not webhooks.verify_signature("current", 100, b'{"ok":true}', signature, now=401)


@pytest.mark.parametrize("url", ["http://example.com", "https://127.0.0.1", "https://localhost", "https://[::1]"])
def test_webhook_url_rejects_non_https_or_private_hosts(url):
    with pytest.raises(Problem):
        webhooks.validate_url(url)


def test_public_resolver_rejects_private_dns(monkeypatch):
    class FakeSocket:
        SOCK_STREAM = 1
        @staticmethod
        def getaddrinfo(*args, **kwargs):
            return [(None, None, None, None, ("10.0.0.4", 443))]
    monkeypatch.setattr(oidc, "socket", FakeSocket)
    with pytest.raises(Problem):
        webhooks.validate_url("https://example.test")
