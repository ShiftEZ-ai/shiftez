"""Fail only local cleanup around synthetic provider responses."""
import socket
from unittest.mock import MagicMock, Mock

import httpx

from apps.worker import email_delivery as email


def smtp_quit_failure(monkeypatch, result):
    # Exercise smtplib's real __exit__, including the close in its finally block.
    relay = object.__new__(email.RestrictedSMTP)
    relay.starttls = Mock()
    relay.send_message = Mock(side_effect=[result])
    relay.docmd = Mock(return_value=(500, b"private-quit"))
    relay.close = Mock()
    monkeypatch.setattr(email, "RestrictedSMTP", lambda *a, **kw: relay)
    return relay


def http_cleanup_failure(monkeypatch, provider, result, *, fail_stream=True, fail_client=True):
    stream = MagicMock(spec=httpx.SyncByteStream)
    stream.__iter__.return_value = [b"private-response-body"]
    if fail_stream:
        stream.close.side_effect = OSError("private-stream-close")
    if isinstance(result, int):
        result = httpx.Response(result, stream=stream, headers={"Retry-After": "120", "X-Test": "private-header"})
    send = Mock(side_effect=[result])
    inner = httpx.MockTransport(send)
    cleanup_error = OSError if provider == "microsoft" else RuntimeError
    close = Mock(side_effect=cleanup_error("private-client-close") if fail_client else None)
    monkeypatch.setattr(inner, "close", close)
    if provider == "microsoft":
        client = httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kw: client(**{"transport": inner, **kw}))
        monkeypatch.setattr(email.mailboxes, "access_token", lambda *args: "private-token")
    else:
        monkeypatch.setattr(httpx, "HTTPTransport", lambda **kw: inner)
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])
    return send, stream, close
