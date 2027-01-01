"""Synthetic delivery attempts at the worker's send boundaries. No sockets or database."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from email.message import EmailMessage
import smtplib
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import pytest
from starlette.requests import Request

from apps.api import metrics, models as m
from apps.api.db import DatabaseWriteDeferred
from apps.api.services import pwa_transport as transport
from apps.api.settings import Settings
from apps.worker import email_delivery as email, main as worker, metrics_server, push_delivery as push
from packages.contracts.schemas import EmailSettings

TOKEN = "synthetic-worker-metrics-bearer-value"
SETTINGS = Settings(environment="test", metrics_token=TOKEN)
MAIL = EmailSettings(smtp_host="relay.example.test", sender_address="private@example.test", smtp_starttls=False)
RECIPIENT = SimpleNamespace(address="private-recipient@example.test", sender_identity_id="private-id",
                            department_id="private-department")
PUSH = ("https://push.example.test/private-endpoint", b"private-content", {"Authorization": "private-key"}, 5)


@pytest.fixture
def registry(monkeypatch):
    fresh = metrics.MetricsRegistry()
    for name, (kind, labels, buckets) in metrics.REGISTRY._definitions.items():
        fresh.register(name, kind, labels, buckets=buckets)
    monkeypatch.setattr(metrics, "REGISTRY", fresh)
    with metrics_server.worker_metrics_server(TOKEN, None, None, port=None):
        yield fresh


def assert_counts(output, *, smtp=0, microsoft=0, web_push=0):
    assert "private" not in output and TOKEN not in output
    assert sorted(line for line in output.splitlines() if line.startswith("worker_provider_failures")) == [
        f'worker_provider_failures_total{{provider="microsoft"}} {microsoft}',
        f'worker_provider_failures_total{{provider="smtp"}} {smtp}',
        f'worker_provider_failures_total{{provider="web_push"}} {web_push}',
    ]


def test_smtp_counts_rejections_and_transport_failures_once_per_send(registry, monkeypatch):
    relay = MagicMock()
    client = relay.return_value.__enter__.return_value
    monkeypatch.setattr(email, "RestrictedSMTP", relay)
    refused = {RECIPIENT.address: (450, b"private-reason")}
    client.send_message.side_effect = [
        refused, smtplib.SMTPRecipientsRefused(refused), smtplib.SMTPServerDisconnected("private-disconnect"), {},
    ]
    assert_counts(registry.render())
    for count, code in enumerate(("SMTP_RECIPIENT_REJECTED", "SMTP_RECIPIENT_REJECTED", "SMTP_UNAVAILABLE"), 1):
        with pytest.raises(email.DeliveryError) as error:
            email.send_smtp(None, RECIPIENT, EmailMessage(), MAIL, SETTINGS)
        assert error.value.code == code and error.value.retry
        assert_counts(registry.render(), smtp=count)
    email.send_smtp(None, RECIPIENT, EmailMessage(), MAIL, SETTINGS)
    assert_counts(registry.render(), smtp=3)
    assert client.send_message.call_count == 4


def test_smtp_local_policy_and_network_failure_are_distinct(registry, monkeypatch):
    dns = Mock(side_effect=[[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 587))],
                            socket.gaierror("private-dns")])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket, "socket", lambda *a: pytest.fail("unexpected connect"))
    for count, code in [(0, "SMTP_UNCONFIGURED"), (1, "SMTP_UNAVAILABLE")]:
        with pytest.raises(email.DeliveryError, match=code):
            email.send_smtp(None, RECIPIENT, EmailMessage(), MAIL, SETTINGS)
        assert_counts(registry.render(), smtp=count)


def test_smtp_counts_tls_handshake_but_not_local_setup_or_quit_after_acceptance(registry, monkeypatch):
    relay = MagicMock()
    monkeypatch.setattr(email, "RestrictedSMTP", relay)
    context = Mock(side_effect=[OSError("private-local"), object(), object()])
    monkeypatch.setattr(email.ssl, "create_default_context", context)
    config = MAIL.model_copy(update={"smtp_starttls": True})
    with pytest.raises(email.DeliveryError, match="SMTP_UNAVAILABLE"):
        email.send_smtp(None, RECIPIENT, EmailMessage(), config, SETTINGS)
    assert_counts(registry.render())
    client = relay.return_value.__enter__.return_value
    client.starttls.side_effect = [email.ssl.SSLError("private-handshake"), None]
    with pytest.raises(email.DeliveryError, match="SMTP_TLS_FAILED"):
        email.send_smtp(None, RECIPIENT, EmailMessage(), config, SETTINGS)
    assert_counts(registry.render(), smtp=1)
    client.send_message.return_value = {}
    relay.return_value.__exit__.side_effect = smtplib.SMTPResponseException(500, b"private-quit")
    with pytest.raises(email.DeliveryError, match="SMTP_REJECTED"):
        email.send_smtp(None, RECIPIENT, EmailMessage(), config, SETTINGS)
    assert_counts(registry.render(), smtp=1)


def test_graph_only_counts_failed_sendmail_calls(registry, monkeypatch):
    client = httpx.Client
    responses = Mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "90"}, text="private-body"),
        httpx.ReadTimeout("private-timeout"), httpx.Response(403), httpx.Response(202),
    ])
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(responses), **kw))
    monkeypatch.setattr(email.mailboxes, "access_token", lambda *args: "private-token")
    message = EmailMessage()
    message.set_content("private-content")
    for count, code in enumerate(("GRAPH_THROTTLED", "GRAPH_UNAVAILABLE", "MAILBOX_UNAVAILABLE"), 1):
        with pytest.raises(email.DeliveryError, match=code) as error:
            email.send_microsoft(None, RECIPIENT, message, MAIL, SETTINGS)
        if count == 1:
            assert error.value.retry and error.value.retry_after == 90
        assert_counts(registry.render(), microsoft=count)
    email.send_microsoft(None, RECIPIENT, message, MAIL, SETTINGS)
    assert responses.call_count == 4
    assert all(call.args[0].url.path.endswith("/me/sendMail") for call in responses.call_args_list)
    assert_counts(registry.render(openmetrics=True), microsoft=3)


@pytest.mark.parametrize("result, failures", [(429, 1), (202, 0), (httpx.ReadTimeout("private-timeout"), 1)])
def test_graph_send_result_survives_client_cleanup_error(registry, monkeypatch, result, failures):
    client = httpx.Client
    send = Mock(side_effect=[httpx.Response(result) if isinstance(result, int) else result])
    inner = httpx.MockTransport(send)
    monkeypatch.setattr(inner, "close", Mock(side_effect=OSError("private-cleanup")))
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=inner, **kw))
    monkeypatch.setattr(email.mailboxes, "access_token", lambda *args: "private-token")
    with pytest.raises(OSError, match="private-cleanup"):
        email.send_microsoft(None, RECIPIENT, EmailMessage(), MAIL, SETTINGS)
    send.assert_called_once()
    assert_counts(registry.render(), microsoft=failures)


def test_graph_mailbox_database_and_mime_failures_never_send(registry, monkeypatch):
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **kw: pytest.fail("unexpected send"))
    mailbox = Mock(side_effect=[DatabaseWriteDeferred(), ValueError("private-mailbox"), "private-token"])
    monkeypatch.setattr(email.mailboxes, "access_token", mailbox)
    message = Mock()
    message.as_bytes.side_effect = OSError("private-attachment")
    for error in (email.DeliveryError, email.DeliveryError, OSError):
        with pytest.raises(error):
            email.send_microsoft(None, RECIPIENT, message, MAIL, SETTINGS)
    assert_counts(registry.render())


def test_push_counts_once_even_if_persistence_repeats_or_fails(registry, monkeypatch):
    post = Mock(side_effect=[(503, "30"), httpx.ConnectError("private-url"), (410, None), (204, None)])
    monkeypatch.setattr(transport, "post", post)
    saved = Mock()
    monkeypatch.setattr(push, "finish", saved)

    def retry(engine, write):
        write(None)
        write(None)
        raise DatabaseWriteDeferred()

    monkeypatch.setattr(push, "retry_write", retry)
    for result, count in [((503, "30"), 1), ((None, None), 2), ((410, None), 3), ((204, None), 3)]:
        with pytest.raises(DatabaseWriteDeferred):
            push._post_and_finish(None, {}, PUSH)
        assert saved.call_args.args[2:4] == result
        assert_counts(registry.render(), web_push=count)
    assert post.call_count == 4 and saved.call_count == 8


def test_push_private_peer_refusal_is_not_a_network_outage(registry, monkeypatch):
    dns = Mock(side_effect=[[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
                            socket.gaierror("private-dns")])
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **kw: httpx.MockTransport(
        lambda request: pytest.fail("unexpected connect")))
    monkeypatch.setattr(push, "retry_write", lambda engine, write: write(None))
    saved = Mock()
    monkeypatch.setattr(push, "finish", saved)
    for count in (0, 1):
        push._post_and_finish(None, {}, PUSH)
        assert saved.call_args.args[2:4] == (None, None)
        assert_counts(registry.render(), web_push=count)
    assert dns.call_count == 2


def test_push_local_transport_setup_error_never_sends(registry, monkeypatch):
    setup = Mock(side_effect=FileNotFoundError("private-ca"))
    monkeypatch.setattr(httpx, "HTTPTransport", setup)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("unexpected DNS lookup"))
    monkeypatch.setattr(push, "retry_write", lambda engine, write: write(None))
    saved = Mock()
    monkeypatch.setattr(push, "finish", saved)
    push._post_and_finish(None, {}, PUSH)
    setup.assert_called_once()
    assert saved.call_args.args[2:4] == (None, None)
    assert_counts(registry.render())


@pytest.mark.parametrize("status, failures", [(201, 0), (503, 1), (None, 1)])
def test_push_send_result_survives_cleanup_error(registry, monkeypatch, status, failures):
    stream = Mock(spec=httpx.SyncByteStream)
    # A non-network cleanup error must not hide a rejection or a connection failure.
    stream.close.side_effect = OSError("private-stream-close") if status == 201 else RuntimeError("private-close")
    send = Mock(side_effect=[httpx.Response(status, stream=stream) if status else httpx.ConnectError("private")])
    inner = httpx.MockTransport(send)
    close = Mock(side_effect=RuntimeError("private-client-close") if status is None else None)
    monkeypatch.setattr(inner, "close", close)
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **kw: inner)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])
    monkeypatch.setattr(push, "retry_write", lambda engine, write: write(None))
    saved = Mock()
    monkeypatch.setattr(push, "finish", saved)
    push._post_and_finish(None, {}, PUSH)
    send.assert_called_once()
    assert send.call_args.args[0].url.host == "93.184.216.34"
    assert send.call_args.args[0].extensions["sni_hostname"] == "push.example.test"
    close.assert_called_once()
    assert stream.close.call_count == int(status is not None)
    assert saved.call_args.args[2:4] == (None, None)
    assert_counts(registry.render(), web_push=failures)


def test_push_cooldown_releases_claim_without_a_provider_failure(registry, monkeypatch):
    claim = dict(outbox_id="private-id", generation=1, owner="test", organisation_id="private-org",
                 department_id="private-department", origin="private-origin", key_id="private-key")
    future = m.now() + timedelta(minutes=1)
    event = SimpleNamespace(state="queued", attempts=1, id=claim["outbox_id"])
    rows = {m.PushTransportLease: SimpleNamespace(**claim), m.Outbox: event, m.PushInstallation: None,
            m.PushSubscriptionVersion: SimpleNamespace(installation_id="test"),
            m.PushProviderState: SimpleNamespace(cooldown_until=future)}
    delivery = SimpleNamespace(event_id="test", expires_at=future, subscription_id="test")
    session = SimpleNamespace(get=lambda model, key: rows[model], scalar=lambda query: delivery)
    monkeypatch.setattr(push, "organisation_engine", lambda *args: None)
    monkeypatch.setattr(push, "transaction", lambda engine: nullcontext(session))
    monkeypatch.setattr(push, "retry_write", lambda engine, write: write(session))
    monkeypatch.setattr(push, "_allowed", lambda *args: None)
    monkeypatch.setattr(transport, "post", lambda *args: pytest.fail("unexpected send"))
    asked = []
    push._send_claimed(Mock(), SETTINGS, claim, asked)
    assert asked == [] and event.attempts == 0
    assert_counts(registry.render())


def test_push_scrape_auth_and_first_failure_without_job_heartbeat_or_db(registry, monkeypatch):
    refresh = Mock()
    monkeypatch.setattr(metrics_server, "refresh_worker_gauges", refresh)

    def scrape(worker_id, token):
        route, = metrics_server._metrics_app(TOKEN, None, worker_id).routes
        request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})
        return route.endpoint(request)

    assert scrape(None, "wrong").status_code == 401
    before = scrape(None, TOKEN)
    assert before.status_code == 200
    assert_counts(before.body.decode())
    monkeypatch.setattr(transport, "post", lambda *args: (429, "90"))
    monkeypatch.setattr(push, "retry_write", lambda engine, write: None)
    push._post_and_finish(None, {}, PUSH)
    after = scrape(None, TOKEN).body.decode()
    assert_counts(after, web_push=1)
    assert "\nworker_heartbeat_age_seconds " not in after
    refresh.assert_not_called()
    scrape("job-worker", TOKEN)
    refresh.assert_called_once_with(None, "job-worker")


@pytest.mark.parametrize("argv, push_port, expected", [
    ([], 9102, 9101), (["--push-only"], 9102, 9102), (["--push-only"], 0, None),
    (["--once", "--push-only"], 9102, None), (["--once"], 9102, None),
])
def test_worker_listener_selection(monkeypatch, argv, push_port, expected):
    monkeypatch.setenv("ROTA_WORKER_METRICS_PORT", "9101")
    monkeypatch.setenv("ROTA_PUSH_WORKER_METRICS_PORT", str(push_port))
    monkeypatch.setenv("METRICS_TOKEN", TOKEN)
    monkeypatch.setattr("sys.argv", ["worker", *argv])
    monkeypatch.setattr(worker, "configure_logging", lambda: None)
    monkeypatch.setattr(worker, "WORKER_ID", "job-worker")
    monkeypatch.setattr("apps.api.services.score_check_isolation.protect_parent", lambda: None)
    monkeypatch.setattr(worker, "_solver_worker_count", lambda: 1)
    monkeypatch.setattr(worker, "make_engine", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "run_worker", Mock())
    listener = Mock(return_value=nullcontext())
    monkeypatch.setattr(worker, "worker_metrics_server", listener)
    worker.main()
    listener.assert_called_once_with(TOKEN, None, None if "--push-only" in argv else worker.WORKER_ID, port=expected)


@pytest.mark.parametrize("port, token", [(9101, TOKEN), (65536, TOKEN), (-1, TOKEN), (9102, "")])
def test_push_scrape_requires_protected_distinct_port(port, token):
    settings = replace(SETTINGS, worker_metrics_port=9101 if token else 0, push_worker_metrics_port=port,
                       metrics_token=token)
    with pytest.raises(RuntimeError, match="ROTA_PUSH_WORKER_METRICS_PORT"):
        settings.check(require_authentication=False)
