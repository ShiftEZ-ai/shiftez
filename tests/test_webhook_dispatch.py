"""Progress, isolation and crash recovery for the tenant webhook worker."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.data_crypto import encrypt_secret
from apps.api.db import organisation_engine, transaction
from apps.api.services import webhooks
from apps.worker import webhook_delivery as worker


def test_retrying_both_writes_never_repeats_http(monkeypatch):
    sent, receipts = [], []
    claims = {"one": 2}

    def retry(bound, operation):
        operation("rolled back")
        return operation("committed")

    def finish(db, recorded, results):
        receipts.append((db, recorded, results))
        return {"department"}

    monkeypatch.setattr(worker, "retry_write", retry)
    monkeypatch.setattr(worker, "transaction", lambda _engine: nullcontext("reading"))
    monkeypatch.setattr(worker, "_claim", lambda *_: claims)
    monkeypatch.setattr(worker, "_prepare", lambda *_: {"one": "request"})
    monkeypatch.setattr(worker, "_send", lambda request, _: sent.append(request) or (204, "delivered", 2))
    monkeypatch.setattr(worker, "_finish", finish)
    assert worker._pass(object(), object(), 1) == {"department"}
    assert sent == ["request"]
    assert receipts == [(phase, claims, {"one": (204, "delivered", 2)}) for phase in ("rolled back", "committed")]


@pytest.fixture
def hook(h, monkeypatch):
    actor = SimpleNamespace(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"],
                            identity_id=h.seed["identities"]["admin"])
    settings = replace(h.settings, fmuc_data_key="17" * 32)
    bound = organisation_engine(h.app.state.engine, actor.organisation_id).execution_options(rota_write_settings=settings)
    with transaction(bound, write=True) as db:
        db.add(m.PublicEventCatalog(event_type="sample", version=1, schema_json={
            "type": "object", "properties": {"number": {"type": "integer"}}}))
        endpoint = m.WebhookEndpoint(organisation_id=actor.organisation_id, department_id=actor.department_id,
                                     name="Test", url="https://example.test/hook")
        db.add(endpoint)
        db.flush()
        sub = m.WebhookSubscription(organisation_id=actor.organisation_id, department_id=actor.department_id,
                                    endpoint_id=endpoint.id, event_type="sample", created_at=m.now() - timedelta(hours=1))
        db.add(sub)
        for revision in (1, 2, 3):
            value = encrypt_secret(f"test-{revision}", f"webhook:{endpoint.id}:{revision}", settings)
            db.add(m.WebhookSecretVersion(organisation_id=actor.organisation_id, department_id=actor.department_id,
                endpoint_id=endpoint.id, revision=revision, secret_ciphertext=value, secret_digest="synthetic",
                retired_at=m.now() if revision == 1 else None))
    sent = []

    def post(url, key, data, keys):
        assert url == endpoint.url and keys == ["test-3", "test-2"]
        sent.append((key, data))
        return 204, "delivered", 2

    monkeypatch.setattr(webhooks, "post_delivery", post)
    return bound, actor, sub, sent


def _event(db, department, number, at, kind="sample"):
    db.add(m.Outbox(id=f"event-{number}", event_key=f"sample:{number}", department_id=department,
                    state="sent", created_at=at, kind=kind, payload={"number": number, "private": "omit"}))


def test_progress_past_full_batches_and_activation_boundary(hook):
    bound, actor, sub, sent = hook
    with transaction(bound, write=True) as db:
        sibling = m.Department(organisation_id=actor.organisation_id, name="Sibling")
        db.add(sibling)
        db.flush()
        _event(db, actor.department_id, 0, sub.created_at - timedelta(seconds=1))
        _event(db, actor.department_id, 1, sub.created_at, "unmatched")
        _event(db, sibling.id, 2, sub.created_at)
        for number in (5, 3, 4):
            _event(db, actor.department_id, number, sub.created_at)
    for _ in range(3):
        assert worker.dispatch_pending(bound, limit=1) == {actor.department_id}
    assert worker.dispatch_pending(bound, limit=1) == set()
    assert [(key, data["data"]) for key, data in sent] == [
        (f"event-{i}:{sub.id}", {"number": i}) for i in (3, 4, 5)]


@pytest.mark.parametrize("h", ["sqlite", "postgresql"], indirect=True)
def test_competing_pass_cannot_send_a_live_claim_or_overwrite_its_success(hook, monkeypatch):
    bound, actor, sub, sent = hook
    with transaction(bound, write=True) as db:
        _event(db, actor.department_id, 1, sub.created_at)
    original = webhooks.post_delivery

    def competing(*args):
        monkeypatch.setattr(webhooks, "post_delivery", original)
        assert worker.dispatch_pending(bound, limit=1) == set()
        return original(*args)

    monkeypatch.setattr(webhooks, "post_delivery", competing)
    assert worker.dispatch_pending(bound, limit=1) == {actor.department_id}
    assert len(sent) == 1
    with transaction(bound) as db:
        assert db.execute(select(m.WebhookDelivery.state, m.WebhookDelivery.attempts)).one() == ("delivered", 1)
        assert db.execute(select(m.WebhookAttempt.outcome, m.WebhookAttempt.status)).one() == ("delivered", 204)


@pytest.mark.parametrize("model", [m.WebhookEndpoint, m.WebhookSubscription])
def test_disabled_after_claim_refuses_send_and_replay(hook, model):
    bound, actor, sub, sent = hook
    with transaction(bound, write=True) as db:
        _event(db, actor.department_id, 1, sub.created_at)
        claims = worker._claim(db, 1)
    with transaction(bound, write=True) as db:
        db.get(model, sub.id if model is m.WebhookSubscription else sub.endpoint_id).state = "disabled"
    with transaction(bound, write=True) as db:
        assert not worker._prepare(db, claims)
        worker._finish(db, claims, {})
        row = db.scalars(select(m.WebhookDelivery)).one()
        assert row.state == "dlq" and not worker.replay(db, actor, row.id)
    assert not sent


def test_expired_claim_is_fenced_and_retry_budget_survives_replay(hook, monkeypatch):
    bound, actor, sub, sent = hook
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 2)
    with transaction(bound, write=True) as db:
        _event(db, actor.department_id, 1, sub.created_at)
        stale = worker._claim(db, 1)
        row = db.scalars(select(m.WebhookDelivery)).one()
        row.next_attempt_at = m.now() - timedelta(seconds=1)
    with transaction(bound, write=True) as db:
        fresh = worker._claim(db, 1)
        assert not worker._prepare(db, stale)
        assert not worker._finish(db, stale, {row.id: (204, "delivered", 1)})
        assert worker._finish(db, fresh, {row.id: (503, "retryable", 1)}) == {actor.department_id}
    with transaction(bound, write=True) as db:
        assert not worker.replay(db, SimpleNamespace(**{**vars(actor), "department_id": m.uid()}), row.id)
        assert worker.replay(db, actor, row.id)
        assert not worker.replay(db, actor, row.id)
    worker.dispatch_pending(bound, limit=1)
    assert [key for key, _ in sent] == [row.delivery_key]
    with transaction(bound) as db:
        assert db.execute(select(m.WebhookAttempt.attempt, m.WebhookAttempt.outcome).order_by(
            m.WebhookAttempt.attempt)).all() == [(1, "unconfirmed"), (2, "retryable"), (3, "delivered")]


def test_reactivation_excludes_old_queued_and_disabled_period_events(hook):
    bound, actor, sub, sent = hook
    with transaction(bound, write=True) as db:
        _event(db, actor.department_id, 1, sub.created_at)
        worker._queue(db, 1)
        db.get(m.WebhookSubscription, sub.id).state = "disabled"
        _event(db, actor.department_id, 2, sub.created_at + timedelta(minutes=30))
    with transaction(bound, write=True) as db:
        value = SimpleNamespace(event_type="sample", catalog_version=1)
        webhooks.subscribe(db, actor, sub.endpoint_id, value)
        _event(db, actor.department_id, 3, m.now())
        webhooks.subscribe(db, actor, sub.endpoint_id, value)
    assert worker.dispatch_pending(bound, limit=4) == {actor.department_id}
    assert [data["id"] for _, data in sent] == ["event-3"]
    with transaction(bound) as db:
        assert set(db.scalars(select(m.WebhookDelivery.event_id))) == {"event-1", "event-3"}


def test_bound_pass_cannot_claim_another_organisations_work(hook, h):
    bound, actor, sub, sent = hook
    with transaction(bound, write=True) as db:
        _event(db, actor.department_id, 1, sub.created_at)
        worker._queue(db, 1)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Organisation(name="Synthetic neighbour")
        db.add(other)
    assert not worker.dispatch_pending(organisation_engine(h.app.state.engine, other.id), limit=1)
    assert not sent
    assert worker.dispatch_pending(bound, limit=1) == {actor.department_id}
    assert len(sent) == 1
