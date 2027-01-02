"""Cover notices through the real dispatcher: isolation, audience, a last check before sending and no repeats."""
from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import pwa_transport as transport
from apps.api.services.test_classification import write_classification
from apps.worker import email_delivery, main as worker, push_delivery
from packages.contracts import schemas as s

from .governance_support import identity
from .test_cover_calls import respond, start
from .test_publish_test_people_guard import enabled
from .test_pwa_push import ready, subscribe  # noqa: F401
from .test_staff_swaps import _w2a_swaps_sqlite_pool, fixed_clock, h, source_pair  # noqa: F401
from .test_worker_outbox import defer_bad_recipient


def call_reaching(h, kind, *people):
    """A cover call at the step of this notice, which these sign-ins take by push and by email."""
    publication, assignment, _, _ = source_pair(h)
    if "reviewer" in people:
        with transaction(h.app.state.engine, write=True) as db:
            person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Synthetic Reviewer")
            db.add(person)
            db.flush()
            person = person.id
        identity(h, "reviewer", ["approver"], person)
    worker.dispatch_pending(h.app.state.engine)  # the notices of the rota itself, before anybody has a channel
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).email_settings = s.EmailSettings(
            smtp_enabled=True, sender_address="rota@example.org", smtp_host="relay.example.org").model_dump(mode="json")
        for who in people:
            person = db.get(m.Identity, h.seed["identities"][who]).person_id
            db.get(m.Person, person).work_email = f"{who}@example.org"
    for who in people:
        subscribe(h, who, endpoint=f"https://fcm.googleapis.com/{who}", hint=f"device-{who}")
        h.command(who, "notification.preferences.update", {"department_id": h.seed["department_id"],
            "event_overrides": {kind: {"email": "on", "push": "on"}}, "reason": "Synthetic channels"}, revision=1)
    call = h.command("coordinator", "cover.start", {"publication_id": publication,
                                                    "assignment_id": assignment})["cover_call"]
    return respond(h, call)["cover_call"] if kind == "cover_review" else call


def parent(db, kind):
    return db.scalar(select(m.Outbox).where(m.Outbox.kind == kind))


def told(db, event_id):
    """Who has the Inbox copy, the push and the email. A list, so that a repeat shows."""
    N, P, E = m.Notification, m.PushDelivery, m.EmailDelivery
    return [sorted(db.scalars(select(column).where(source == event_id))) for column, source in (
        (N.identity_id, N.outbox_id), (P.identity_id, P.source_outbox_id), (E.identity_id, E.source_outbox_id))]


@pytest.fixture
def provider(monkeypatch):
    """Each message that reaches a push or mail provider."""
    sent = []
    # Signing reads the real clock, and these duties are on a frozen one.
    monkeypatch.setattr(transport, "authorization", lambda *_: "vapid t=synthetic, k=synthetic")
    monkeypatch.setattr(transport, "post", lambda *_: (sent.append("push") or 201, None))
    monkeypatch.setattr(email_delivery, "send", lambda *_: sent.append("email"))
    return sent


def send_emails(h):
    while email_delivery.dispatch_one(h.app.state.engine, h.settings, h.seed["department_id"]):
        pass


@pytest.mark.parametrize("fault", ["malformed", "missing", "delivery", "commit"])
def test_a_bad_cover_notice_does_not_hold_back_later_ones(h, monkeypatch, fault):
    engine = h.app.state.engine
    call = start(h)
    with transaction(engine, write=True) as db:
        good = parent(db, "cover_offer")
        payload = {**good.payload, **({"cover_call_id": {"not": "an id"}} if fault == "malformed" else {})}
        if fault == "missing":
            payload.pop("cover_call_id")
        bad = m.Outbox(department_id=good.department_id, kind="cover_offer", event_key="synthetic-bad-cover",
                       payload=payload, created_at=good.created_at - timedelta(seconds=1))
        db.add(bad)
        db.flush()
        bad, good = bad.id, good.id
    original = worker.deliver_notifications

    def deliver(db, event, **kwargs):
        original(db, event, **kwargs)
        if event.id == bad and fault == "delivery":
            raise ValueError("Synthetic failure after the recipients were written")
        if event.id == bad and fault == "commit":
            defer_bad_recipient(db, bad)

    monkeypatch.setattr(worker, "deliver_notifications", deliver)
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        row = db.get(m.Outbox, bad)
        # A notice that names no call reaches nobody. The others are kept for a bounded number of tries.
        assert (row.state, row.attempts) == ("available_in_app" if fault == "missing" else "retry", 1)
        assert told(db, bad) == [[], [], []]
        assert db.get(m.Outbox, good).state == "available_in_app"
        assert told(db, good)[0] == sorted(h.seed["identities"][who] for who in ("staff_two", "staff_three"))
    assert [n["link"] for n in h.get("staff_two", "/api/notifications?kind=cover_offer")["notifications"]] == [
        {"cover_call_id": call["id"]}]


def test_restricted_colleagues_get_no_cover_offer_on_any_channel(ready):  # noqa: F811
    h = ready
    call_reaching(h, "cover_offer", "staff_two", "staff_three")
    ids = h.seed["identities"]
    previous = h.settings.publish_test_people_only
    try:
        with transaction(h.app.state.engine, write=True) as db:
            for who, test in (("coordinator", True), ("staff_two", True), ("staff_three", False)):
                write_classification(db, db.get(m.Identity, ids[who]), test)
        enabled(h, True)
        worker.dispatch_pending(h.app.state.engine)
        with transaction(h.app.state.engine) as db:
            assert told(db, parent(db, "cover_offer").id) == [[ids["staff_two"]]] * 3
    finally:
        enabled(h, previous)


def _role_ends(h, call, who):
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.RoleBinding).where(m.RoleBinding.identity_id == h.seed["identities"][who]))


def _restricted(h, call, who):
    with transaction(h.app.state.engine, write=True) as db:
        write_classification(db, db.get(m.Identity, h.seed["identities"]["coordinator"]), True)
        write_classification(db, db.get(m.Identity, h.seed["identities"][who]), False)
    enabled(h, True)


CHANGES = {
    "unchanged": None,
    "role_ends": _role_ends,
    "restricted": _restricted,
    "stopped": lambda h, call, who: respond(h, call, "stop", "coordinator", payload={"reason": "Synthetic stop"}),
    "declined": lambda h, call, who: respond(h, call, "decline", who),
    "taken": lambda h, call, who: respond(h, call, who="staff_three"),
    "approved": lambda h, call, who: respond(h, call, "approve", "approver"),
}


@pytest.mark.parametrize("kind,change", [
    *(("cover_offer", change) for change in ("unchanged", "role_ends", "restricted", "stopped", "declined", "taken")),
    *(("cover_review", change) for change in ("unchanged", "role_ends", "restricted", "stopped", "approved"))])
def test_cover_notice_is_authorised_again_immediately_before_sending(ready, provider, kind, change):  # noqa: F811
    h = ready
    who = "reviewer" if kind == "cover_review" else "staff_two"
    call = call_reaching(h, kind, who)
    engine, previous = h.app.state.engine, h.settings.publish_test_people_only
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        event_id = parent(db, kind).id
        before = told(db, event_id)
        assert before[1:] == [[h.seed["identities"][who]]] * 2
    claim, = push_delivery.claim_pending(engine, h.settings)
    try:
        if CHANGES[change]:
            CHANGES[change](h, call, who)
        push_delivery._send(engine, h.settings, claim)
        send_emails(h)
    finally:
        enabled(h, previous)
    assert sorted(provider) == (["email", "push"] if change == "unchanged" else [])
    with transaction(engine) as db:
        children = list(db.scalars(select(m.Outbox.state).where(m.Outbox.kind.in_(("push", "email")))))
        assert len(children) == 2 and not {"queued", "retry"} & set(children)


@pytest.mark.parametrize("kind", ["cover_offer", "cover_review"])
def test_cover_retries_neither_repeat_recipients_nor_send_twice(ready, provider, monkeypatch, kind):  # noqa: F811
    h = ready
    who = "reviewer" if kind == "cover_review" else "staff_two"
    call_reaching(h, kind, who)
    engine, queue = h.app.state.engine, email_delivery.queue

    def due(event_id):
        with transaction(engine, write=True) as db:
            row = db.get(m.Outbox, event_id)
            row.state, row.next_attempt_at = "retry", m.now()

    def fail_last_step(db, event, **kwargs):
        queue(db, event, **kwargs)
        if event.kind == kind:
            raise ValueError("Synthetic failure after both channels were queued")

    with monkeypatch.context() as patch:
        patch.setattr(email_delivery, "queue", fail_last_step)
        worker.dispatch_pending(engine)
    with transaction(engine) as db:
        event = parent(db, kind)
        event_id = event.id
        assert (event.state, event.attempts) == ("retry", 1)
        assert told(db, event_id) == [[], [], []]
    due(event_id)
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        first = told(db, event_id)
        assert first[1:] == [[h.seed["identities"][who]]] * 2
    # A completed notice that is handed over once more finds all its recipients served.
    due(event_id)
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        assert parent(db, kind).state == "available_in_app"
        assert told(db, event_id) == first
    for _ in range(2):
        push_delivery.dispatch_pending(engine, h.settings)
        send_emails(h)
    assert sorted(provider) == ["email", "push"]
    with transaction(engine) as db:
        assert db.scalar(select(func.count()).select_from(m.PushAttempt)) == 1
