"""Committed provider outcomes across worker passes, with synthetic transports only."""
from datetime import timedelta
import smtplib

import httpx
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import pwa_transport
from apps.worker import email_delivery, main as worker, push_delivery
from packages.contracts import schemas as s
from packages.contracts.notification_audiences import TIMED_DUTY_UNCONFIRMED
from packages.domain.time import aware
from .clock_support import freeze_clock
from .delivery_cleanup_support import http_cleanup_failure, smtp_quit_failure
from .test_cover_lead_alerts import enable_channels, issued, record_absence, reopen
from .test_pwa_push import event, ready, subscribe  # noqa: F401


@pytest.fixture(params=["ordinary", "timed"])
def notice(ready, request, monkeypatch):  # noqa: F811
    h = ready
    now = aware("2026-10-03T10:00:00Z")
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, "now", m.now)
    timed = request.param == "timed"
    if timed:
        enable_channels(h)
    else:
        subscribe(h)

    def queue(mode):
        nonlocal now
        config = s.EmailSettings(smtp_enabled=True, sender_address="rota@example.org", smtp_host="relay.example.org",
                                 m365_enabled=True, m365_tenant_id="synthetic-tenant", m365_client_id="synthetic-client",
                                 default_sender=mode)
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed["department_id"]).email_settings = config.model_dump(mode="json")
            if not timed:
                db.get(m.Person, h.seed["people"][0]).work_email = "staff@example.org"
        if timed:
            start, end = "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00"
            issued(h, start, end)
            record_absence(h, start, end)
            now = aware(start) - timedelta(hours=24)
            reopen(h, "coordinator")
            worker.dispatch_pending(h.app.state.engine)
        else:
            h.command("staff", "notification.preferences.update", {
                "department_id": h.seed["department_id"], "event_overrides": {"availability": {"email": "on"}},
                "reason": "Enable synthetic notification email"}, revision=1)
            event(h)

    def dispatch(seconds=0):
        nonlocal now
        now += timedelta(seconds=seconds)
        email_delivery.dispatch_one(h.app.state.engine, h.settings, h.seed["department_id"])
        push_delivery.dispatch_pending(h.app.state.engine, h.settings)

    return h.app.state.engine, timed, queue, dispatch


def deliveries(db, timed):
    mail = db.scalars(select(m.EmailDelivery)).one()
    push = db.scalars(select(m.PushDelivery)).one()
    assert mail.source_outbox_id == push.source_outbox_id
    assert push.event_id == (s.COVER_ALERT_EVENT_ID if timed else "availability")
    email_event, push_event = (db.get(m.Outbox, row.outbox_id) for row in (mail, push))
    assert email_event.payload["event_id"] == push.event_id
    assert email_event.attempts == push_event.attempts == 1
    attempt = db.scalars(select(m.PushAttempt).where(m.PushAttempt.delivery_id == push.id)).one()
    assert attempt.status == push.service_status and attempt.attempt == 1
    return mail, push, email_event, push_event, attempt


@pytest.mark.parametrize("mode", ["smtp", "microsoft"])
def test_accepted_notifications_remain_sent_on_next_pass(notice, monkeypatch, mode):
    engine, timed, queue, dispatch = notice
    queue(mode)
    if mode == "smtp":
        send = smtp_quit_failure(monkeypatch, {}).send_message
    else:
        send, _, _ = http_cleanup_failure(monkeypatch, mode, 202)
    post, _, _ = http_cleanup_failure(monkeypatch, "web_push", 201)
    dispatch()
    dispatch(180)  # Past the first retry delay and lease.
    send.assert_called_once()
    post.assert_called_once()
    with transaction(engine) as db:
        mail, push, email_event, push_event, attempt = deliveries(db, timed)
        assert (mail.sender_mode, mail.state, mail.error_code) == (mode, "sent", None)
        assert mail.sent_at and push.accepted_at
        assert (push.service_status, push.failure_code, attempt.outcome) == (201, None, "accepted")
        for child in (email_event, push_event):
            assert (child.state, child.last_error) == ("sent", None)


def test_retry_after_survives_cleanup_for_both_channels(notice, monkeypatch):
    engine, timed, queue, dispatch = notice
    queue("microsoft")
    send, _, _ = http_cleanup_failure(monkeypatch, "microsoft", 429)
    post, _, _ = http_cleanup_failure(monkeypatch, "web_push", 429)
    due = m.now() + timedelta(seconds=120)
    dispatch()
    dispatch(119)
    send.assert_called_once()
    post.assert_called_once()
    with transaction(engine) as db:
        mail, push, email_event, push_event, attempt = deliveries(db, timed)
        assert (mail.state, mail.error_code, email_event.last_error) == ("queued", "GRAPH_THROTTLED", "GRAPH_THROTTLED")
        assert (push.service_status, attempt.outcome, push_event.last_error) == (429, "retrying", "PUSH_RATE_LIMITED")
        assert aware(db.scalars(select(m.PushProviderState)).one().cooldown_until) == due
        for child in (email_event, push_event):
            assert (child.state, aware(child.next_attempt_at)) == ("retry", due)


def test_rejections_remain_final_after_cleanup(notice, monkeypatch):
    engine, timed, queue, dispatch = notice
    queue("smtp")
    refused = smtplib.SMTPRecipientsRefused({"recipient@example.org": (550, b"private-reason")})
    relay = smtp_quit_failure(monkeypatch, refused)
    post, _, _ = http_cleanup_failure(monkeypatch, "web_push", 410)
    dispatch()
    dispatch(180)
    relay.send_message.assert_called_once()
    post.assert_called_once()
    with transaction(engine) as db:
        mail, push, email_event, push_event, attempt = deliveries(db, timed)
        assert (mail.state, mail.error_code) == ("failed", "SMTP_RECIPIENT_REJECTED")
        assert (email_event.state, email_event.last_error) == ("failed", mail.error_code)
        assert (push_event.state, push_event.last_error) == ("failed", "PUSH_SUBSCRIPTION_EXPIRED")
        assert (push.service_status, attempt.outcome) == (410, "subscription_expired")
        assert db.get(m.PushSubscriptionVersion, push.subscription_id).state == "expired"


def test_missing_response_keeps_timed_fences_and_ordinary_backoff(notice, monkeypatch):
    engine, timed, queue, dispatch = notice
    queue("smtp")
    relay = smtp_quit_failure(monkeypatch, smtplib.SMTPServerDisconnected("private-disconnect"))
    post, _, _ = http_cleanup_failure(monkeypatch, "web_push", httpx.ReadTimeout("private-timeout"))
    dispatch()
    dispatch(180 if timed else 1)
    relay.send_message.assert_called_once()
    post.assert_called_once()
    with transaction(engine) as db:
        mail, push, email_event, push_event, attempt = deliveries(db, timed)
        assert mail.sent_at is None and push.accepted_at is None and push.service_status is None
        if timed:
            assert email_event.state == push_event.state == mail.state == "failed"
            assert email_event.last_error == push_event.last_error == TIMED_DUTY_UNCONFIRMED[push.event_id]
            assert attempt.outcome == "unconfirmed"
        else:
            assert email_event.state == push_event.state == "retry"
            assert (email_event.last_error, push_event.last_error) == ("SMTP_UNAVAILABLE", "PUSH_PROVIDER_UNAVAILABLE")
            assert attempt.outcome == "retrying"
            assert min(aware(child.next_attempt_at) for child in (email_event, push_event)) > m.now()
