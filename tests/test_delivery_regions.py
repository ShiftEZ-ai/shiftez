"""A delivery is checked against its current owner and actual destination on every try."""
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.data_regions import DataRegions, SINGLE_REGION
from apps.api.db import transaction
from apps.api.settings import Settings
from apps.worker import email_delivery as email, main as worker, push_delivery as push
from packages.contracts.schemas import EmailSettings
from packages.domain.time import aware
from .clock_support import freeze_clock
from .test_cover_lead_alerts import enable_channels, issued, record_absence, reopen
from .test_email_delivery import configuration, evidence, mock_graph, queued, source
from .test_pwa_push import claims, event, ready, subscribe  # noqa: F401
from .test_worker_published_rules import END, START, neighbour

SMTP = {"kind": "smtp", "target": "relay.example.test:587"}
MICROSOFT = {"kind": "microsoft", "target": "global/synthetic-tenant"}
PUSH = {"kind": "push", "target": "fcm.googleapis.com"}
BLOCKED = "INCOMPATIBLE_DATA_REGION"


def registry(*providers):
    return DataRegions(storage="north", rows=(
        {"key": "north", "providers": providers},
        {"key": "south", "providers": [{"kind": "smtp", "target": "elsewhere.example.test:587"}]},
        {"key": "retired", "enabled": False, "providers": [{"kind": "microsoft", "target": "china/old"}]},
    ))


def test_only_the_implicit_installation_inherits_providers(monkeypatch):
    monkeypatch.delenv("ROTA_STORAGE_REGION", raising=False)
    monkeypatch.delenv("ROTA_DATA_REGIONS", raising=False)
    for provider in (SMTP, MICROSOFT, PUSH):
        assert Settings.from_env().data_regions.permits_provider(**provider)
    monkeypatch.setenv("ROTA_STORAGE_REGION", "default")
    monkeypatch.setenv("ROTA_DATA_REGIONS", '[{"key":"default"}]')
    for provider in (SMTP, MICROSOFT, PUSH):
        assert not Settings.from_env().data_regions.permits_provider(**provider)
    monkeypatch.setenv("ROTA_DATA_REGIONS", json.dumps([{"key": "default", "providers": [SMTP, MICROSOFT, PUSH]}]))
    declared = Settings.from_env().data_regions
    for provider in (SMTP, MICROSOFT, PUSH):
        assert declared.permits_provider(**provider)


@pytest.mark.parametrize("provider", [
    {"kind": "other", "target": "private.invalid"},
    {"kind": "smtp", "target": "private.invalid:65536"},
    {"kind": "smtp", "target": "private.invalid:0"},
    {"kind": "microsoft", "target": "other/private.invalid"},
    {"kind": "microsoft", "target": "global/common"},
    {"kind": "push", "target": "https://private.invalid/secret"},
    {"kind": "push", "target": "*.private.invalid"},
    {**PUSH, "private.invalid": True},
])
def test_invalid_declarations_have_redacted_startup_errors(monkeypatch, provider):
    monkeypatch.setenv("ROTA_STORAGE_REGION", "north")
    monkeypatch.setenv("ROTA_DATA_REGIONS", json.dumps([{"key": "north", "providers": [provider]}]))
    with pytest.raises(RuntimeError, match="invalid row 1") as caught:
        Settings.from_env()
    assert "private.invalid" not in str(caught.value)


def test_one_destination_cannot_belong_to_two_regions(monkeypatch):
    monkeypatch.setenv("ROTA_STORAGE_REGION", "north")
    monkeypatch.setenv("ROTA_DATA_REGIONS", json.dumps([
        {"key": key, "providers": [SMTP]} for key in ("north", "south")]))
    with pytest.raises(RuntimeError, match="Duplicate provider at row 2") as caught:
        Settings.from_env()
    assert SMTP["target"] not in str(caught.value)


def test_provider_identity_includes_channel_port_cloud_and_tenant():
    regions = registry(SMTP, MICROSOFT, PUSH)
    assert regions.permits_provider("smtp", "Relay.example.test:587")
    assert not regions.permits_provider("smtp", "relay.example.test:25")
    assert not regions.permits_provider("smtp", "elsewhere.example.test:587")
    assert not regions.permits_provider("microsoft", "china/old")
    assert not regions.permits_provider("microsoft", "global/other")
    assert not regions.permits_provider("microsoft", "us_gov/synthetic-tenant")
    assert not regions.permits_provider("push", "relay.example.test")
    assert not regions.permits_provider("push", "sub.fcm.googleapis.com")


def unexpected(*args, **kwargs):
    pytest.fail("A blocked delivery reached a provider")


def test_authenticated_smtp_uses_deployment_relay_before_dns(monkeypatch):
    monkeypatch.setenv("ROTA_SMTP_HOST", "elsewhere.example.test")
    monkeypatch.setenv("ROTA_SMTP_PORT", "587")
    monkeypatch.setenv("ROTA_SMTP_PASSWORD", "synthetic-only")
    monkeypatch.setattr(email, "RestrictedSMTP", unexpected)
    config = EmailSettings(smtp_enabled=True, smtp_host="relay.example.test", smtp_username="synthetic",
                           sender_address="invites@example.test")
    with pytest.raises(email.DeliveryError) as caught:
        email.send_smtp(None, None, None, config, Settings(data_regions=registry(SMTP)))
    assert caught.value.code == BLOCKED and caught.value.retry and not caught.value.asked


def test_microsoft_refusal_precedes_mailbox_refresh(monkeypatch):
    monkeypatch.setattr(email.mailboxes, "access_token", unexpected)
    config = EmailSettings(m365_enabled=True, m365_tenant_id="other", m365_client_id="synthetic")
    with pytest.raises(email.DeliveryError) as caught:
        delivery = SimpleNamespace(sender_identity_id="synthetic", department_id="synthetic")
        email.send_microsoft(None, delivery, None, config, Settings(data_regions=registry(MICROSOFT)))
    assert caught.value.code == BLOCKED and caught.value.retry and not caught.value.asked


def assign(h, key):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = key


def enqueue(h, sender="smtp"):
    configuration(h, smtp_host="relay.example.test", default_sender=sender, m365_enabled=True,
                  m365_tenant_id="synthetic-tenant", m365_client_id="synthetic")
    assert queued(h, source(h)[1]) == 1


def fake_mail(monkeypatch):
    calls = []
    relay = MagicMock()
    relay.__enter__.return_value.send_message.return_value = {}
    monkeypatch.setattr(email, "RestrictedSMTP", lambda *a, **kw: calls.append("smtp") or relay)
    mock_graph(monkeypatch, lambda request: calls.append("microsoft") or httpx.Response(202))
    return calls


@pytest.mark.parametrize("sender", ["smtp", "microsoft"])
@pytest.mark.parametrize("change", ["organisation", "provider"])
def test_email_rechecks_on_dispatch_then_recovers_without_switching(h, monkeypatch, sender, change):
    now = aware("2026-10-06T12:00:00Z")
    freeze_clock(monkeypatch, lambda: now)
    assign(h, "north")
    enqueue(h, sender)
    settings = replace(h.settings, data_regions=registry(SMTP, MICROSOFT))
    if change == "organisation":
        assign(h, "south")
        blocked = settings
    else:
        blocked = replace(settings, data_regions=registry())
    engine, department = h.app.state.engine, h.seed["department_id"]
    with monkeypatch.context() as patch:
        patch.setattr(email, "RestrictedSMTP", unexpected)
        patch.setattr(email.mailboxes, "access_token", unexpected)
        assert email.dispatch_one(engine, blocked, department) == {department}
    assert evidence(h) == [("queued", BLOCKED, "retry", 1)]
    with transaction(engine) as db:
        child = db.scalar(select(m.Outbox).where(m.Outbox.kind == "email"))
        assert child.last_error == BLOCKED and aware(child.next_attempt_at) > now
        now = aware(child.next_attempt_at)
    assign(h, "north")
    calls = fake_mail(monkeypatch)
    assert email.dispatch_one(engine, settings, department) == {department}
    assert calls == [sender]
    assert evidence(h) == [("sent", None, "sent", 2)]


def test_an_unconfigured_worker_refuses_only_the_conflicting_organisation(h, monkeypatch):
    freeze_clock(monkeypatch, aware("2026-10-06T12:00:00Z"))
    second = neighbour(h)
    other = SimpleNamespace(app=h.app, seed={**second, "identities": {
        role: h.seed["identities"]["b_" + role] for role in ("staff", "coordinator")}})
    enqueue(h)
    enqueue(other)
    assign(h, "unknown")
    assign(other, None)
    calls = fake_mail(monkeypatch)
    for tenant in (h, other):
        email.dispatch_one(h.app.state.engine, replace(h.settings, data_regions=SINGLE_REGION),
                           tenant.seed["department_id"])
    assert calls == ["smtp"]
    with transaction(h.app.state.engine) as db:
        assert {row.department_id: (row.state, row.error_code) for row in db.scalars(select(m.EmailDelivery))} == {
            h.seed["department_id"]: ("queued", BLOCKED), other.seed["department_id"]: ("sent", None)}


def test_push_cannot_use_another_organisations_region_or_consume_its_lease(ready, monkeypatch):  # noqa: F811
    h = ready
    freeze_clock(monkeypatch, aware("2026-10-06T12:00:00Z"))
    monkeypatch.setattr(push.transport, "now", m.now)
    other = neighbour(h)
    assign(h, "south")
    assign(SimpleNamespace(app=h.app, seed=other), "north")
    subscribe(h)
    event(h)
    [claim] = claims(h)
    settings = replace(h.settings, data_regions=registry(PUSH))
    monkeypatch.setattr(push.transport, "post", unexpected)
    engine = h.app.state.engine
    push._send(engine, settings, {**claim, "organisation_id": other["organisation_id"]})
    with transaction(engine) as db:
        assert db.get(m.Outbox, claim["outbox_id"]).state == "queued"
        assert db.scalar(select(m.PushAttempt)) is None
    push._send(engine, settings, claim)
    with transaction(engine) as db:
        assert db.get(m.Outbox, claim["outbox_id"]).last_error == BLOCKED


@pytest.mark.parametrize("change", ["organisation", "provider"])
def test_web_push_rechecks_after_claim_and_releases_the_lease(ready, monkeypatch, change):  # noqa: F811
    h = ready
    now = aware("2026-10-06T12:00:00Z")
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(push.transport, "now", m.now)
    assign(h, "north")
    h.settings = replace(h.settings, data_regions=registry(PUSH))
    sub, _, _ = subscribe(h)
    event(h)
    [claim] = claims(h)
    if change == "organisation":
        assign(h, "retired")
        blocked = h.settings
    else:
        blocked = replace(h.settings, data_regions=registry())
    engine = h.app.state.engine
    monkeypatch.setattr(push.transport, "post", unexpected)
    push._send(engine, blocked, claim)
    with transaction(engine) as db:
        child = db.get(m.Outbox, claim["outbox_id"])
        assert (child.state, child.last_error, child.attempts) == ("retry", BLOCKED, 1)
        assert aware(db.get(m.PushTransportLease, child.id).until) <= now < aware(child.next_attempt_at)
        assert db.get(m.PushSubscriptionVersion, sub["subscription_id"]).consecutive_failures == 0
        assert db.get(m.PushProviderState, (claim["origin"], claim["key_id"])).cooldown_until is None
        delivery = db.scalar(select(m.PushDelivery))
        assert (delivery.accepted_at, delivery.service_status, delivery.failure_code) == (None, None, BLOCKED)
        now = aware(child.next_attempt_at)
    assign(h, None)
    [retry] = claims(h)
    assert retry["generation"] == claim["generation"] + 1
    calls = []
    monkeypatch.setattr(push.transport, "post", lambda *args: (calls.append("push") or 201, None))
    push._send(engine, h.settings, claim)
    assert not calls
    push._send(engine, h.settings, retry)
    assert calls == ["push"]
    with transaction(engine) as db:
        assert db.get(m.Outbox, claim["outbox_id"]).state == "sent"


def test_timed_alerts_blocked_before_io_are_retryable_and_never_unconfirmed(ready, monkeypatch):  # noqa: F811
    h, engine = ready, ready.app.state.engine
    now = aware("2026-10-03T10:00:00Z")
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(push.transport, "now", m.now)
    enable_channels(h)
    issued(h, START, END)
    record_absence(h, START, END)
    now = aware(START) - timedelta(hours=24)
    reopen(h, "coordinator")
    worker.dispatch_pending(engine)
    assign(h, "north")
    settings = replace(h.settings, data_regions=registry())
    monkeypatch.setattr(email, "RestrictedSMTP", unexpected)
    monkeypatch.setattr(push.transport, "post", unexpected)
    email.dispatch_one(engine, settings, h.seed["department_id"])
    [claim] = push.claim_pending(engine, settings)
    push._send(engine, settings, claim)
    with transaction(engine) as db:
        children = db.scalars(select(m.Outbox).where(m.Outbox.kind.in_(("email", "push")))).all()
        assert sorted((row.kind, row.state, row.last_error, row.attempts) for row in children) == [
            ("email", "retry", BLOCKED, 1), ("push", "retry", BLOCKED, 1)]
