"""Two organisations share a worker and a sign-in, with separate PostgreSQL owner, API and worker logins."""
import json
from collections import Counter
from email import message_from_string, policy

import pytest
from sqlalchemy import select, text

from apps.api import models as m
from apps.api.db import transaction
from apps.worker import email_delivery, main as worker, push_delivery
from .test_organisation_isolation import OTHER, second_organisation
from .test_organisation_isolation_background import also_there, availability_event, notices, relays, signed_in
from .test_postgres_roles import runtime
from .test_pwa_push import decrypt, ready, subscribe

pytestmark = pytest.mark.postgres


@pytest.fixture(name="h")
def runtime_api(runtime):
    """The shared push setup and every sign-in use the API login. Check the worker's real connection too."""
    with runtime.worker_engine.connect() as db:
        role, login, privileged = db.execute(text(
            "SELECT current_user, session_user, rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb "
            "FROM pg_roles WHERE rolname = current_user"
        )).one()
    assert role == login == runtime.worker_role != runtime.api_role
    assert not privileged
    return runtime


@pytest.fixture
def other(pg, h):
    with transaction(pg.app.state.engine, write=True) as db:
        neighbour = second_organisation(db, db.get(m.Identity, h.seed["identities"]["admin"]).password_hash)
        also_there(db, h, neighbour, "coordinator", "coordinator")
    assert neighbour["organisation_id"] != h.seed["organisation_id"]
    return neighbour


def test_worker_routes_each_announcement_to_its_own_contacts_and_relay(pg, h, other, relays):
    owner, engine = pg.app.state.engine, h.worker_engine
    shared = h.seed["identities"]["coordinator"]
    staff = h.seed["identities"]["staff"]
    with transaction(owner, write=True) as db:
        # The coordinator's account travels with the sign-in. The staff member's work contact must stay home.
        also_there(db, h, other, "staff", "staff")
        db.add(m.Account(identity_id=shared, email="both@example.test", username="synthetic-both"))
        first = db.get(m.Person, h.seed["people"][0])
        first.work_email, first.display_name = "work@first.example.test", "First private staff name"
        db.get(m.Person, other["people"][0]).work_email = "work@second.example.test"
        made = notices(db, h, other)

    departments = {"first": h.seed["department_id"], "second": other["department_id"]}
    recipients = {
        "first": {shared: "both@example.test", staff: "work@first.example.test"},
        "second": {shared: "both@example.test", other["identities"][OTHER + "staff"]: "work@second.example.test"},
    }
    assert worker.dispatch_due(engine) == set(departments.values())
    assert {dept for dept, _ in worker.departments_with_email(engine)} == set(departments.values())

    def check_deliveries(state):
        with transaction(owner) as db:
            rows = db.execute(select(m.EmailDelivery, m.Outbox).join(
                m.Outbox, m.Outbox.id == m.EmailDelivery.outbox_id)).all()
            assert all(delivery.department_id == child.department_id for delivery, child in rows)
            addressed = Counter(
                (delivery.department_id, delivery.source_outbox_id, delivery.identity_id, delivery.address)
                for delivery, child in rows if delivery.address)
            assert addressed == Counter(
                (departments[name], made[name][1], identity, address)
                for name, contacts in recipients.items() for identity, address in contacts.items())
            assert all(delivery.state == child.state == state for delivery, child in rows if delivery.address)
            missing = [delivery for delivery, _ in rows if delivery.department_id == departments["second"]
                       and delivery.identity_id == staff]
            assert len(missing) == 1
            assert (missing[0].person_id, missing[0].address, missing[0].error_code) == (None, "", "EMAIL_ADDRESS_MISSING")

    check_deliveries("queued")
    for name, department in departments.items():
        for _ in recipients[name]:
            assert email_delivery.dispatch_one(engine, h.settings, department) == {department}
    assert not worker.departments_with_email(engine)
    check_deliveries("sent")

    assert Counter((host, sender, to) for host, sender, to, _ in relays) == Counter(
        (f"relay.{name}.example.test", f"rota@{name}.example.test", (address,))
        for name, contacts in recipients.items() for address in contacts.values())
    for host, sender, (address,), raw in relays:
        name = host.split(".")[1]
        foreign = "second" if name == "first" else "first"
        message = message_from_string(raw, policy=policy.default)
        assert message["From"] == f"Rota of the {name} <{sender}>"
        assert message["Bcc"] == address and not message["To"] and not message["Cc"]
        assert message["Subject"] == f"Notice of the {name}"
        assert f"{foreign}.example.test" not in raw
        for kind in ("plain", "html"):
            body = message.get_body(preferencelist=(kind,)).get_content()
            assert f"Notice of the {name}" in body and f"content={made[name][0]}" in body
            assert made[foreign][0] not in body and f"Notice of the {foreign}" not in body
            assert f"{foreign}.example.test" not in body

    preview = h.get(OTHER + "coordinator", f"/api/content/{made['second'][0]}/email-preview")
    assert preview["addresses"] == sorted(recipients["second"].values())
    assert "First private staff name" not in str(preview) and "first.example.test" not in str(preview)


def test_worker_checks_push_consent_and_access_per_organisation_on_a_shared_browser(pg, ready, other, monkeypatch):
    h, owner, engine = ready, pg.app.state.engine, ready.worker_engine
    here, there = h.seed["department_id"], other["department_id"]
    me = h.seed["identities"]["coordinator"]
    h.command(OTHER + "admin", "notification.policy.update", {
        "department_id": there, "push_enabled": True, "reason": "Enable alerts in the second department"
    }, revision=1)
    for department in (here, there):
        h.clients[department] = signed_in(h, "coordinator", department)
    device, private, subscription = subscribe(h, role=here)

    def announce(*departments):
        actors = {here: h.seed["identities"]["admin"], there: other["identities"][OTHER + "admin"]}
        with transaction(owner, write=True) as db:
            sources = {department: availability_event(db, department, actors[department]) for department in departments}
        assert worker.dispatch_due(engine) == set(departments)
        return sources

    # An inbox entry before consent in the second organisation makes its badge different from the first.
    earlier = announce(there)
    with transaction(owner) as db:
        assert db.scalar(select(m.Notification.id).where(
            m.Notification.identity_id == me, m.Notification.outbox_id == earlier[there]))
        assert db.scalar(select(m.PushDelivery.id)) is None
    second = h.command(there, "push.subscribe", subscription)
    assert second["installation_id"] == device["installation_id"]
    assert second["subscription_id"] == device["subscription_id"]

    posts = []

    def post(endpoint, body, headers, timeout):
        posts.append((endpoint, body))
        return 201, None

    monkeypatch.setattr(push_delivery.transport, "post", post)
    sources = announce(here, there)
    assert push_delivery.dispatch_pending(engine, h.settings) == {here, there}

    def check_posts(expected, counts):
        assert len(posts) == len(expected)
        with transaction(owner) as db:
            reached = {}
            for endpoint, body in posts:
                assert endpoint == subscription["endpoint"]
                payload = json.loads(decrypt(body, private, subscription["keys"]))
                department = payload["unread"]["department_id"]
                assert payload["unread_current"] == payload["unread"]["count"] == counts[department]
                delivery = db.get(m.PushDelivery, payload["delivery_id"])
                note = db.get(m.Notification, payload["notification_id"])
                assert delivery.notification_id == note.id and payload["url"] == f"/n/{note.id}"
                assert delivery.identity_id == note.identity_id == me
                assert delivery.subscription_id == device["subscription_id"]
                assert delivery.department_id == department
                assert delivery.source_outbox_id == note.outbox_id
                child = db.get(m.Outbox, delivery.outbox_id)
                assert child.department_id == department and child.state == "sent"
                reached[department] = note.outbox_id
            assert reached == expected
        posts.clear()

    check_posts(sources, {here: 1, there: 2})
    pending = announce(here, there)
    with transaction(owner) as db:
        binding = db.execute(select(m.RoleBinding.id, m.RoleBinding.revision).where(
            m.RoleBinding.identity_id == me, m.RoleBinding.department_id == there)).one()
        assert set(db.scalars(select(m.PushDelivery.source_outbox_id).join(
            m.Outbox, m.Outbox.id == m.PushDelivery.outbox_id).where(m.Outbox.state == "queued"))) == set(pending.values())
    h.command(OTHER + "admin", "role.revoke", {"reason": "End second department access"}, binding.id, binding.revision)
    assert push_delivery.dispatch_pending(engine, h.settings) == {here}
    check_posts({here: pending[here]}, {here: 2})
    with transaction(owner) as db:
        dropped = db.execute(select(m.Outbox.state, m.Outbox.last_error).join(
            m.PushDelivery, m.PushDelivery.outbox_id == m.Outbox.id).where(
            m.PushDelivery.source_outbox_id == pending[there])).one()
        assert tuple(dropped) == ("superseded", "PUSH_ACCESS_ENDED")
