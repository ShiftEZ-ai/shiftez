"""Two organisations on one deployment, outside plain requests: live streams, conditional reads, web push, email,
mailboxes and AI readings. The hard case is one sign-in with roles in both, whose session names one of them at a time.
"""
import base64
from datetime import date, timedelta
import json
import queue
import threading
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import InternalError, OperationalError

from apps.api import data_crypto, models as m
from apps.api.auth import PASSWORDS
from apps.api.db import DatabaseWriteDeferred, DatabaseWriteTimeout, organisation_engine, retry_write, transaction
from apps.api.errors import Problem
from apps.api.services import announcements, mailboxes, score_check_provider as provider
from apps.api.settings import Settings
from apps.worker import cover_alerts, email_delivery as email, main as worker, organisation_faults, push_delivery as push, score_check as reading
from apps.worker.main import dispatch_batch, dispatch_pending
from packages.contracts import schemas as s
from .api_command_cases import DATA_KEY_ATTR
from .background_readers import checked_worker_engine
from .conftest import TEST_PASSWORD
from .test_browser import live_server  # noqa: F401
from .test_organisation_isolation import OTHER, READS, body, digest, second_organisation, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_pwa_push import browser_keys, ready  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=(
    "tests/conftest.py", "requirements/", "pyproject.toml", "apps/api/live.py", "apps/api/models.py",
    "apps/api/services/pwa.py", "apps/api/services/email_messages.py", "apps/api/services/mailboxes.py",
    "apps/api/services/conditional_reads.py", "apps/worker/email_delivery.py", "apps/worker/push_delivery.py",
    "apps/worker/score_check.py", "packages/contracts/tenancy.py", "tests/test_organisation_isolation.py",
))]
EVERY_DATABASE = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)


def also_there(db, h, other, name, *roles):
    """Give one of this organisation's sign-ins roles in the other organisation too, as an operator could."""
    db.add_all([m.RoleBinding(identity_id=h.seed["identities"][name], department_id=other["department_id"], role=role,
                              starts_on=date(2020, 1, 1)) for role in roles])


def sign_in(client, name, department_id):
    reply = client.post("/auth/login", json={"username": name, "password": TEST_PASSWORD, "department_id": department_id})
    assert reply.status_code == 200, reply.text
    client.headers["x-csrf-token"] = client.cookies["rota_csrf"]
    return client


def signed_in(h, name, department_id):
    client = TestClient(h.app, base_url=h.settings.public_origin)
    client.headers["origin"] = h.settings.public_origin
    return sign_in(client, name, department_id)


class Stream:
    """One session with its live stream open: every pulse it is sent, then the event that ended it."""
    def __init__(self, origin, name, department_id):
        self.department_id, self.heard = department_id, queue.Queue()
        self.client = sign_in(httpx.Client(base_url=origin, headers={"origin": origin}, timeout=30), name, department_id)
        threading.Thread(target=self.listen, daemon=True).start()
        assert self.next()["changes"] is None

    def listen(self):
        with self.client.stream("GET", "/api/events", timeout=None) as reply:
            event = ""
            for line in reply.iter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: ") and event != "ping":
                    self.heard.put((event, json.loads(line[6:])))
        self.heard.put(("closed", {}))

    def next(self, event="pulse", timeout=30):
        found, value = self.heard.get(timeout=timeout)
        assert found == event, (found, value)
        return value

    def new_rota(self, name):
        reply = self.client.post("/api/commands", headers={"idempotency-key": str(uuid4())}, json={
            "kind": "workspace.create", "target_id": None, "expected_revision": None,
            "payload": {"name": name, "starts_on": "2026-10-04", "ends_on": "2026-10-11", "base_publication_id": None}})
        assert reply.status_code == 200, reply.text
        return reply.json()["workspace"]["id"]

    def hears(self, rota):
        """The pulses up to the one that names this rota."""
        seen = []
        while not seen or rota not in json.dumps(seen[-1]["changes"]):
            seen.append(self.next())
        return seen


@pytest.fixture(autouse=True)
def no_fault_of_another_test():
    """A fault is kept as long as its engine, which outlives its test until Python frees it. `lasting` asks about every engine."""
    organisation_faults._DATABASE_FAULTS.clear()
    yield
    organisation_faults._DATABASE_FAULTS.clear()


@pytest.fixture
def both(h, request):
    """The seeded organisation, a second one, and its coordinator sign-in holding that role in both."""
    owner = h.app.state.engine
    with transaction(owner, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        also_there(db, h, other, "coordinator", "coordinator")
    # A server that is asked for starts only now: its process then sees both organisations from its first read.
    return h, owner, other, request.getfixturevalue("live_server")


@EVERY_DATABASE
def test_streams_of_one_sign_in_hear_only_the_department_of_their_session(both):
    h, _, other, origin = both
    here, there = (Stream(origin, "coordinator", department) for department in (h.seed["department_id"], other["department_id"]))
    rotas = {here: here.new_rota("Rota of this organisation"), there: there.new_rota("Rota of the other organisation")}
    # A second save in each: anything the first one sent to the wrong stream has arrived before it.
    last = {stream: stream.new_rota("A later rota") for stream in rotas}
    for stream, elsewhere in ((here, there), (there, here)):
        pulses = stream.hears(last[stream])
        assert {pulse["department_id"] for pulse in pulses} == {stream.department_id}
        assert rotas[stream] in json.dumps(pulses)
        for foreign in (rotas[elsewhere], last[elsewhere], elsewhere.department_id):
            assert foreign not in json.dumps(pulses)


@EVERY_DATABASE
def test_an_open_stream_follows_its_session_and_ends_with_the_access(both):
    h, owner, other, origin = both
    here, there = h.seed["department_id"], other["department_id"]
    writer = Stream(origin, "coordinator", here)
    moved, dropped, revoked = (Stream(origin, "coordinator", department) for department in (here, there, there))

    def session_of(stream):
        me = stream.client.get("/api/me")
        return me.headers["x-session-id"]

    sessions = {stream: session_of(stream) for stream in (moved, dropped, revoked)}
    with transaction(owner, write=True) as db:
        # The session now names the other department; what its stream heard before belongs to the first.
        db.execute(update(m.Session).where(m.Session.id == sessions[moved]).values(department_id=there))
        db.execute(update(m.Session).where(m.Session.id == sessions[revoked]).values(revoked=True))
    rota = writer.new_rota("Rota of this organisation")
    pulse = moved.next()
    assert pulse["department_id"] == there and pulse["changes"] is None and rota not in json.dumps(pulse)
    assert revoked.next("expired", timeout=60) == {}
    with transaction(owner, write=True) as db:
        db.execute(update(m.RoleBinding).where(m.RoleBinding.identity_id == h.seed["identities"]["coordinator"],
            m.RoleBinding.department_id == there).values(revoked=True))
    # The access ended there only: that stream says so without a word of either department, and the first one goes on.
    assert dropped.next("error", timeout=60) == {"retry": True}
    writer.hears(writer.new_rota("Still heard here"))


def test_a_validator_or_cached_list_of_one_organisation_never_answers_for_the_other(tenants):
    h, owner, other, _ = tenants
    roles = ("coordinator", "admin")
    with transaction(owner, write=True) as db:
        also_there(db, h, other, "coordinator", *roles[1:], roles[0])
        db.add(m.RoleBinding(identity_id=h.seed["identities"]["coordinator"], department_id=h.seed["department_id"],
                             role="admin", starts_on=date(2020, 1, 1)))
        for department_id, organisation_id, marker in ((h.seed["department_id"], h.seed["organisation_id"], "Marker of the first"),
                                                       (other["department_id"], other["organisation_id"], "Marker of the second")):
            person = m.Person(organisation_id=organisation_id, display_name=marker + " person")
            category = m.Category(department_id=department_id, name=marker + " rank", description="Synthetic",
                                  starts_on=date(2020, 1, 1), active=True)
            db.add_all([person, category]); db.flush()
            db.add(m.Membership(department_id=department_id, person_id=person.id, category_id=category.id, starts_on=date(2020, 1, 1)))
            db.add(m.DepartmentContent(department_id=department_id, name=marker + " notice", description="Synthetic",
                                       kind="announcement", starts_on=date(2020, 1, 1), audience={"everyone": True}))
    # The same sign-in, roles, process and moment: only the department differs between the two readers.
    first, second = signed_in(h, "coordinator", h.seed["department_id"]), signed_in(h, "coordinator", other["department_id"])
    paths = [path for path in READS if not path.startswith("/api/events")] + ["/api/rules/catalogue", "/api/fairness",
             "/api/schedule/days?start=2026-10-01&end=2026-11-01", "/api/schedule/sessions?start=2026-10-01&end=2026-11-01"]
    seen = {"tags": 0, "Marker of the first": 0, "Marker of the second": 0}
    for path in paths:
        for client, own, foreign, before in ((first, "Marker of the first", "Marker of the second", None),
                                             (second, "Marker of the second", "Marker of the first", first),
                                             (first, "Marker of the first", "Marker of the second", second)):
            headers = {}
            if before is not None and (tag := before.get(path).headers.get("etag")):
                headers, seen["tags"] = {"if-none-match": tag}, seen["tags"] + 1
            reply = client.get(path, headers=headers)
            assert reply.status_code != 304, path
            assert foreign not in body(reply), path
            seen[own] += own in body(reply)
    assert all(seen.values()), seen


def push_settings(db, department_id, actor_id):
    db.add(m.NotificationPolicyVersion(department_id=department_id, actor_id=actor_id, reason="Synthetic push policy",
        effective_from=m.now() - timedelta(days=1), definition=s.NotificationPolicy(
            push_enabled=True).model_dump(mode="json")))


def availability_event(db, department_id, actor_id):
    row = m.Outbox(department_id=department_id, kind="availability", event_key=m.uid(),
                   payload={"actor_id": actor_id, "delivery_at_enqueue": {"push": True}})
    db.add(row); db.flush()
    return row.id


def test_one_browser_of_a_sign_in_in_both_organisations_gets_each_ones_own_push(ready, monkeypatch):
    h, owner = ready, ready.app.state.engine
    here, me = h.seed["department_id"], h.seed["identities"]["coordinator"]
    with transaction(owner, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        also_there(db, h, other, "coordinator", "coordinator")
        there, colleague = other["department_id"], other["identities"][OTHER + "admin"]
        push_settings(db, there, colleague)
    _, keys = browser_keys()
    subscription = {"endpoint": "https://fcm.googleapis.com/shared-browser", "keys": keys, "installation_hint": "shared-browser",
                    "explicit_consent": True, "key_id": h.settings.vapid_key_id}

    def subscribe(department_id):
        reply = signed_in(h, "coordinator", department_id).post("/api/commands", headers={"idempotency-key": str(uuid4())},
            json={"kind": "push.subscribe", "payload": subscription, "target_id": None, "expected_revision": None})
        assert reply.status_code == 200, reply.text

    def announce(count):
        with transaction(owner, write=True) as db:
            made = {**{availability_event(db, here, h.seed["identities"]["admin"]): here for _ in range(count[here])},
                    **{availability_event(db, there, colleague): there for _ in range(count[there])}}
        for _ in range(4):
            retry_write(owner, dispatch_batch)
        return made

    def deliveries():
        with transaction(owner) as db:
            return [(row.department_id, row.source_outbox_id, row.identity_id) for row in db.scalars(select(m.PushDelivery))]

    # Consent given in one organisation alone: an event of the other reaches the Inbox there, never this browser.
    subscribe(here)
    sources = announce({here: 1, there: 1})
    assert {source for _, source, _ in deliveries()} == {ident for ident, department in sources.items() if department == here}
    subscribe(there)
    sources |= announce({here: 1, there: 2})
    rows = [row for row in deliveries() if row[2] == me]
    assert {department for department, _, _ in rows} == {here, there}
    assert all(sources[source] == department for department, source, _ in rows)

    sent = {}
    encode = push.transport.encode

    def keep(target, payload, *args, **kwargs):
        value = json.loads(payload)
        sent[value["delivery_id"]] = value
        return encode(target, payload, *args, **kwargs)

    monkeypatch.setattr(push.transport, "encode", keep)
    monkeypatch.setattr(push.transport, "post", lambda *args: (201, None))
    with transaction(owner) as db:
        assert set(push.next_batch(db)) == {h.seed["organisation_id"], other["organisation_id"]}
        assert set(push.next_batch(db, [other["organisation_id"]])) == {h.seed["organisation_id"]}
    push.dispatch_pending(owner, h.settings)  # one batch serves both organisations
    with transaction(owner) as db:
        by_department = {here: [], there: []}
        for delivery_id, value in sent.items():
            delivery = db.get(m.PushDelivery, delivery_id)
            note = db.get(m.Notification, value["notification_id"])
            assert db.get(m.Outbox, note.outbox_id).department_id == delivery.department_id
            by_department[delivery.department_id].append(value)
        counts = {}
        for department, values in by_department.items():
            counts[department] = unread = len(list(db.scalars(select(m.Notification.id).join(m.Outbox, m.Outbox.id == m.Notification.outbox_id).where(
                m.Notification.identity_id == me, m.Outbox.department_id == department))))
            assert values and {(value["unread_current"], value["unread"]["count"], value["unread"]["department_id"]) for value in values} == {
                (unread, unread, department)}
    assert counts[here] != counts[there]

    # Access ends in one organisation only: its pending push is dropped and the other's still goes.
    announce({here: 1, there: 1})
    with transaction(owner, write=True) as db:
        db.execute(update(m.RoleBinding).where(m.RoleBinding.identity_id == me, m.RoleBinding.department_id == there).values(revoked=True))
    sent.clear()
    push.dispatch_pending(owner, h.settings)
    with transaction(owner) as db:
        assert {db.get(m.PushDelivery, ident).department_id for ident in sent} == {here}
        dropped = db.scalars(select(m.Outbox.last_error).join(m.PushDelivery, m.PushDelivery.outbox_id == m.Outbox.id).where(
            m.PushDelivery.department_id == there, m.Outbox.state == "superseded"))
        assert set(dropped) == {"PUSH_ACCESS_ENDED"}


def notices(db, h, other, **audience):
    """An announcement to everyone in each organisation, and its delivery event; each organisation has its own relay."""
    made = {}
    for name, department_id, actor in (("first", h.seed["department_id"], h.seed["identities"]["admin"]),
                                       ("second", other["department_id"], other["identities"][OTHER + "admin"])):
        db.get(m.Department, department_id).email_settings = {"smtp_enabled": True, "smtp_host": f"relay.{name}.example.test",
            "sender_address": f"rota@{name}.example.test", "sender_name": f"Rota of the {name}"}
        content = m.DepartmentContent(department_id=department_id, name=f"Notice of the {name}", description="Synthetic",
            kind="announcement", starts_on=date(2020, 1, 1), audience={"everyone": True}, also_email=True)
        db.add(content); db.flush()
        parent = m.Outbox(department_id=department_id, event_key=m.uid(), kind="announcement",
            payload={"content_id": content.id, "revision": content.revision, "actor_id": actor, "delivery_at_enqueue": {"smtp": True}})
        db.add(parent); db.flush()
        made[name] = content.id, parent.id
    return made


@pytest.fixture
def relays(monkeypatch):
    """Every message handed to a mail relay, with the relay it was handed to."""
    sent = []

    class Relay:
        def __init__(self, host, port, **_kwargs):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def starttls(self, **_kwargs):
            pass

        def send_message(self, message, from_addr, to_addrs):
            sent.append((self.host, from_addr, tuple(to_addrs), message.as_string()))

    monkeypatch.setattr(email, "RestrictedSMTP", Relay)
    return sent


def test_a_mixed_email_batch_uses_each_organisations_relay_sender_and_recipients(tenants, relays):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        also_there(db, h, other, "coordinator", "coordinator")
        for organisation_id, name in ((h.seed["organisation_id"], "first"), (other["organisation_id"], "second")):
            for number, person in enumerate(db.scalars(select(m.Person).where(m.Person.organisation_id == organisation_id))):
                person.work_email = f"person-{number}@{name}.example.test"
        db.add(m.Account(identity_id=h.seed["identities"]["coordinator"], email="both@example.test", username="synthetic-both"))
        made = notices(db, h, other)
    with transaction(owner, write=True) as db:
        for _, parent in made.values():
            email.queue(db, db.get(m.Outbox, parent))
    for _ in range(4):
        with transaction(owner, write=True) as db:
            email.dispatch(db, h.settings)
    reached = {}
    for host, sender, to, text in relays:
        name = host.split(".")[1]
        foreign = "second" if name == "first" else "first"
        assert sender == f"rota@{name}.example.test"
        assert f"Notice of the {name}" in text and f"the {foreign}" not in text and f"{foreign}.example.test" not in text
        assert all(address == "both@example.test" or address.endswith(f"@{name}.example.test") for address in to)
        reached.setdefault(name, set()).update(to)
    assert set(reached) == {"first", "second"}
    assert all("both@example.test" in addresses and len(addresses) > 1 for addresses in reached.values())


def test_the_other_organisations_staff_record_never_supplies_a_name_or_address(tenants, relays):
    """The staff sign-in is linked to a person of its own organisation; with a role elsewhere, that record stays home."""
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        also_there(db, h, other, "staff", "staff")
        person = db.get(m.Person, db.get(m.Identity, h.seed["identities"]["staff"]).person_id)
        person.work_email, person.display_name = "work@first.example.test", "Name in the first staff list"
        made = notices(db, h, other)
    with transaction(owner, write=True) as db:
        for _, parent in made.values():
            email.queue(db, db.get(m.Outbox, parent))
    for _ in range(4):
        with transaction(owner, write=True) as db:
            email.dispatch(db, h.settings)
    used = [host for host, _, to, _ in relays if to == ("work@first.example.test",)]
    preview = body(h.client(OTHER + "coordinator").get(f"/api/content/{made['second'][0]}/email-preview"))
    shown = [value for value in ("work@first.example.test", "Name in the first staff list") if value in preview]
    assert (used, shown) == (["relay.first.example.test"], [])


def test_a_mailbox_connected_in_one_organisation_cannot_send_for_the_other(tenants, monkeypatch):
    h, owner, other, _ = tenants
    settings = Settings(environment="test", database_url=h.settings.database_url, public_origin=h.settings.public_origin,
                        **{DATA_KEY_ATTR: base64.urlsafe_b64encode(bytes(range(32))).decode()})
    monkeypatch.setenv("M365_CLIENT_SECRET", "synthetic-client-secret")
    me, here, there = h.seed["identities"]["coordinator"], h.seed["department_id"], other["department_id"]
    used = []

    def token(_config, values):
        used.append(values["refresh_token"])
        return {"access_token": "synthetic-access"}

    monkeypatch.setattr(mailboxes, "_tokens", token)
    with transaction(owner, write=True) as db:
        also_there(db, h, other, "coordinator", "coordinator")
        for department_id in (here, there):  # the very same Microsoft application in both: only the consent differs
            db.get(m.Department, department_id).email_settings = {"m365_enabled": True, "default_sender": "microsoft",
                "m365_tenant_id": "11111111-1111-4111-8111-111111111111", "m365_client_id": "22222222-2222-4222-8222-222222222222"}
        db.flush()
        _, _, signature = mailboxes._configuration(db, here, settings)
        secret = data_crypto.encrypt_secret("synthetic-refresh", mailboxes._context("mailbox", me, here), settings)
        db.add(m.MailboxConnection(identity_id=me, department_id=here, encrypted_refresh_token=secret, configuration_hash=signature))
    with transaction(owner, write=True) as db:
        assert mailboxes.access_token(db, me, here, settings) == "synthetic-access"
        with pytest.raises(Problem) as refused:
            mailboxes.access_token(db, me, there, settings)
        assert refused.value.code == "MAILBOX_UNAVAILABLE"
        # Even a copied row does not open: the stored token is sealed to its department.
        db.add(m.MailboxConnection(identity_id=me, department_id=there, encrypted_refresh_token=secret, configuration_hash=signature))
        db.flush()
        with pytest.raises(Problem):
            mailboxes.access_token(db, me, there, settings)
        # Lost access here takes away this department's connections, and looks at no other's.
        db.execute(update(m.RoleBinding).where(m.RoleBinding.identity_id == me).values(revoked=True))
        with pytest.raises(Problem):
            mailboxes.access_token(db, me, there, settings)
        assert list(db.scalars(select(m.MailboxConnection.department_id))) == [here]

    def left():
        with transaction(owner) as db:
            return list(db.scalars(select(m.MailboxConnection.department_id)))
    # Neither the other organisation's mailbox page nor its changes of access clean up here; this organisation's do.
    assert h.client(OTHER + "coordinator").get("/api/email/microsoft").status_code == 200
    revoke = {"reason": "Synthetic review"}
    for prefix, department_id, expected in ((OTHER, there, [here]), ("", here, [])):
        with transaction(owner) as db:
            role = db.scalar(select(m.RoleBinding).where(m.RoleBinding.department_id == department_id,
                m.RoleBinding.identity_id == h.seed["identities"][prefix + "staff"], m.RoleBinding.role == "staff"))
        h.command(prefix + "admin", "role.revoke", revoke, role.id, role.revision)
        assert left() == expected
    assert used == ["synthetic-refresh"]


READING_CONNECTIONS = pytest.mark.parametrize("tenants,as_worker", [
    pytest.param("sqlite", False, id="sqlite"),
    pytest.param("postgres", False, id="postgres", marks=pytest.mark.postgres),
    pytest.param("postgres", True, id="postgres-worker", marks=pytest.mark.postgres),
], indirect=["tenants"])


@READING_CONNECTIONS
def test_sibling_files_and_reservations_are_unchanged_by_reading_recovery(tenants, as_worker, monkeypatch):
    h, owner, _, sibling = tenants
    engine = checked_worker_engine(h) if as_worker else owner
    here, there, org = h.seed["department_id"], sibling["id"], h.seed["organisation_id"]
    me = h.seed["identities"]["coordinator"]
    monkeypatch.setattr(provider, "test_connection", lambda *_a, **_k: pytest.fail("No connection test was queued"))
    monkeypatch.setattr(provider, "extract", lambda *_a, **_k: pytest.fail("No reading may be replayed"))
    with transaction(owner, write=True) as db:
        department = db.get(m.Department, here)
        department.ai_enabled = department.score_check_enabled = True
        profile = m.AiProviderProfile(department_id=here, name="Synthetic provider", kind="openai_chat",
            base_url="https://provider.example.test/v1", model="synthetic", enabled=True,
            key_ciphertext="synthetic", created_by=me)
        batch = m.ScoreCheckImportBatch(department_id=here, created_by=me, status="reading")
        db.add_all([profile, batch])
        db.flush()
        own, foreign = [m.ImportSource(department_id=dept, batch_id=batch.id, file_name="rota.png",
            file_ref=m.uid(), format="png", sha256="a" * 64, status="reading") for dept in (here, there)]
        db.add_all([own, foreign])
        db.flush()
        current, wrong = [m.ScoreCheckExtractionJob(department_id=here, profile_id=profile.id,
            profile_revision=profile.revision, requested_by=me, kind="extraction", source_id=row.id,
            privacy_acknowledged_at=m.now()) for row in (own, foreign)]
        db.add_all([current, wrong])
        db.flush()
        own.extraction_job_id, foreign.extraction_job_id = current.id, wrong.id
        current.state, current.claim_token = "running", m.uid()
        current.lease_expires_at = m.now() + timedelta(minutes=1)
        claim = {"id": current.id, "token": current.claim_token, "department_id": here, "organisation_id": org}
        event = {"profile_id": profile.id, "kind": profile.kind, "model": profile.model,
                 "attempt": 1, "file_sha256": own.sha256}
        db.add(m.AiCall(department_id=there, actor_id=me, job_id=current.id, result="pending", **event))
        current_id, wrong_id, batch_id, own_id = current.id, wrong.id, batch.id, own.id

    before = digest(owner, org, [there])
    scoped = organisation_engine(engine, org)
    for outcome, code in (("started", "SCORE_PROVIDER_INTERRUPTED"), ("valid", "SCORE_PROVIDER_AUDIT")):
        with pytest.raises(Problem) as refused:
            reading._audit(scoped, claim, {**event, "result": outcome})
        assert refused.value.code == code
    with transaction(owner, write=True) as db:
        db.get(m.ScoreCheckExtractionJob, current_id).lease_expires_at = m.now() - timedelta(seconds=1)
    assert reading.process_one(engine, h.settings)
    assert not reading.process_one(engine, h.settings)
    assert digest(owner, org, [there]) == before
    with transaction(owner) as db:
        for ident, code in ((current_id, "SCORE_PROVIDER_INTERRUPTED"), (wrong_id, "SCORE_SOURCE_CHANGED")):
            job = db.get(m.ScoreCheckExtractionJob, ident)
            assert (job.department_id, job.requested_by, job.state, job.error_code) == (here, me, "failed", code)
            assert job.result == {} and job.completed_at is not None and job.lease_expires_at is None
        source = db.get(m.ImportSource, own_id)
        assert (source.status, source.error_code) == ("failed", "SCORE_PROVIDER_INTERRUPTED")
        assert db.get(m.ScoreCheckImportBatch, batch_id).status == "failed"
        call = db.scalars(select(m.AiCall)).one()
        assert (call.department_id, call.job_id, call.actor_id, call.profile_id) == (there, current_id, me, event["profile_id"])
        assert (call.result, call.error_code, call.completed_at) == ("pending", None, None)


@READING_CONNECTIONS
def test_an_ai_reading_uses_only_its_own_departments_key_and_file(tenants, as_worker, monkeypatch):
    h, owner, other, _ = tenants
    engine = checked_worker_engine(h) if as_worker else owner
    settings = Settings(environment="test", database_url=h.settings.database_url, **{DATA_KEY_ATTR: "17" * 32})
    monkeypatch.setattr(provider, "test_connection", lambda *_a, **_k: pytest.fail("No call may leave for a foreign key"))
    monkeypatch.setattr(provider, "extract", lambda *_a, **_k: pytest.fail("No file may leave for a foreign key"))
    me, here, there = h.seed["identities"]["coordinator"], h.seed["department_id"], other["department_id"]
    with transaction(owner, write=True) as db:
        also_there(db, h, other, "coordinator", "coordinator", "operator")
        profiles = {}
        for department_id in (here, there):
            db.get(m.Department, department_id).ai_enabled = db.get(m.Department, department_id).score_check_enabled = True
            profile = m.AiProviderProfile(id=m.uid(), department_id=department_id, name="Synthetic provider", kind="openai_chat",
                base_url="https://provider.example.test/v1", model="synthetic", enabled=True, created_by=me)
            profile.key_ciphertext = provider.encrypt_key(profile, "synthetic-key-" + department_id, settings)
            db.add(profile); profiles[department_id] = profile
        db.flush()
        assert provider.decrypt_key(profiles[there], settings) == "synthetic-key-" + there
        copied = {"id": profiles[there].id, "department_id": there, "key_ciphertext": profiles[here].key_ciphertext}
        with pytest.raises(provider.ProviderError):
            provider.decrypt_key(copied, settings)
        batch = m.ScoreCheckImportBatch(department_id=here, created_by=me, name="Synthetic import")
        db.add(batch); db.flush()
        content = b"synthetic rota"
        source = m.ImportSource(department_id=here, batch_id=batch.id, file_name="rota.png", content=content, file_ref="F1",
                                format="png", sha256="0" * 64)
        db.add(source); db.flush()
        jobs = [m.ScoreCheckExtractionJob(department_id=there, profile_id=profiles[here].id, profile_revision=1, requested_by=me, kind="test"),
                m.ScoreCheckExtractionJob(department_id=there, profile_id=profiles[there].id, profile_revision=1, requested_by=me,
                                          kind="extraction", source_id=source.id, privacy_acknowledged_at=m.now())]
        db.add_all(jobs); db.flush()
        source.extraction_job_id = jobs[1].id
        ids = [job.id for job in jobs]
    before = digest(owner, h.seed["organisation_id"], [here])
    for _ in ids:
        assert reading.process_one(engine, settings)
    assert not reading.process_one(engine, settings)
    assert digest(owner, h.seed["organisation_id"], [here]) == before
    with transaction(owner) as db:
        test, extraction = (db.get(m.ScoreCheckExtractionJob, ident) for ident in ids)
        for job, code in ((test, "SCORE_PROVIDER_DISABLED"), (extraction, "SCORE_SOURCE_CHANGED")):
            assert (job.department_id, job.requested_by, job.state, job.error_code) == (there, me, "failed", code)
            assert job.completed_at is not None and job.lease_expires_at is None
        assert test.result == {"ok": False, "message": "Connection test failed. Check the provider settings."}
        assert extraction.result == {}
        assert db.scalar(select(m.AiCall.id)) is None


@pytest.mark.parametrize("fault,served", [(RuntimeError("synthetic fault"), [{"second"}, {"second"}, {"first", "second"}]),
                                          (DatabaseWriteDeferred(), [None, None, {"first", "second"}])])
def test_a_push_claim_that_fails_holds_up_no_other_organisation(tenants, monkeypatch, fault, served):
    """The first of the batch fails. It is left out for a minute; a busy database ends the pass and leaves out nobody."""
    h, owner, other, _ = tenants
    failing, faults, tries = h.seed["organisation_id"], [fault], []
    batch = {failing: ["first"], other["organisation_id"]: ["second"]}
    monkeypatch.setattr(push, "next_batch", lambda db, resting: {key: row for key, row in batch.items() if key not in resting})

    def claim(db, settings, event_ids):
        if event_ids == ["first"]:
            tries.append(len(faults))
            if faults:
                raise faults[0]
        return [{"department_id": event_ids[0]}]

    monkeypatch.setattr(push, "claim_batch", claim)
    monkeypatch.setattr(push, "_send", lambda engine, settings, claim: claim["department_id"])
    for expected in served:
        if expected == {"first", "second"}:  # a minute later, and the fault is gone
            faults.clear()
            organisation_faults._RESTING.clear()
        if expected is None:
            with pytest.raises(DatabaseWriteDeferred):
                push.dispatch_pending(owner, h.settings)
        else:
            assert push.dispatch_pending(owner, h.settings) == expected
    assert tries == ([1, 0] if {"second"} in served else [1, 1, 0]), "a failed claim is not tried again within its minute"


def test_a_push_already_claimed_is_sent_when_the_database_then_is_busy(tenants, monkeypatch):
    h, owner, other, _ = tenants
    monkeypatch.setattr(push, "next_batch", lambda db, resting: {
        h.seed["organisation_id"]: ["first"], other["organisation_id"]: ["second"]})

    def claim(db, settings, event_ids):
        if event_ids == ["second"]:
            raise DatabaseWriteDeferred()
        return [{"department_id": "first"}]

    monkeypatch.setattr(push, "claim_batch", claim)
    monkeypatch.setattr(push, "_send", lambda engine, settings, claim: claim["department_id"])
    assert push.dispatch_pending(owner, h.settings) == {"first"}


def test_cover_alerts_that_keep_failing_leave_room_for_the_next_organisations(tenants, monkeypatch):
    h, owner, other, _ = tenants
    monkeypatch.setattr(cover_alerts, "due_checks", lambda db, organisation_id, now, limit: [{"event_key": "synthetic"}] * limit)
    with transaction(owner) as db:
        first, *others = db.scalars(select(m.Organisation.id).order_by(m.Organisation.id))
    assert set(worker.due_cover_checks(owner, m.now(), 1)) == {first}
    organisation_faults.rest(owner, "notices", first)
    assert set(worker.due_cover_checks(owner, m.now(), 1)) == {others[0]}


def test_a_fault_in_the_look_for_cover_alerts_holds_up_no_notice(tenants, monkeypatch, caplog):
    """Not even the other notices of the organisation whose look fails. It is looked at again after its minute."""
    h, owner, other, _ = tenants
    failing, looks = h.seed["organisation_id"], []

    def look(db, organisation_id, now, limit):
        looks.append(organisation_id)
        if organisation_id == failing:
            raise RuntimeError("synthetic fault")
        return []

    monkeypatch.setattr(cover_alerts, "due_checks", look)
    with transaction(owner, write=True) as db:
        availability_event(db, h.seed["department_id"], h.seed["identities"]["admin"])
        availability_event(db, other["department_id"], other["identities"][OTHER + "admin"])
    assert dispatch_pending(owner) == {h.seed["department_id"], other["department_id"]}
    worker._cover_checked.clear()  # the next clock minute, before the wait is over
    dispatch_pending(owner)
    assert (looks.count(failing), looks.count(other["organisation_id"])) == (1, 2)
    [line] = [row for row in caplog.records if row.message == "cover_alert_look_failed"]
    assert (line.organisation_id, line.retry_seconds) == (failing, 60)


def test_a_long_look_for_cover_alerts_makes_way_and_goes_on_in_the_next_pass(tenants, monkeypatch):
    h, owner, other, _ = tenants
    looks = []
    monkeypatch.setattr(cover_alerts, "due_checks", lambda db, organisation_id, now, limit: looks.append(organisation_id) or [])
    touches = []
    monkeypatch.setattr(worker, "_touch_alive_file", lambda: touches.append(len(looks)))
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: next(clock)))  # every look takes 20 seconds
    with transaction(owner) as db:
        first, second = sorted(db.scalars(select(m.Organisation.id)))[:2]
    now = m.now()
    assert worker.due_cover_checks(owner, now, 10) == {} and looks == [first]
    assert owner not in worker._cover_checked, "the minute is not over with before everybody was looked at"
    assert worker.due_cover_checks(owner, now, 10) == {} and looks == [first, second]
    assert touches == [0, 1], "the health check hears of each look"


@pytest.mark.parametrize("work", ["cover alerts", "notices", "pushes"])
def test_one_organisation_served_ends_a_fault_of_the_whole_database(tenants, monkeypatch, work):
    """Although the pass never reaches its end: the writer is busy for the second organisation."""
    h, owner, other, _ = tenants
    monkeypatch.setattr(organisation_faults, "LASTING_SECONDS", 0)
    served = []

    def once(*args, **kwargs):
        if served:
            raise DatabaseWriteDeferred()
        served.append(True)
        return []

    with transaction(owner, write=True) as db:
        availability_event(db, h.seed["department_id"], h.seed["identities"]["admin"])
        availability_event(db, other["department_id"], other["identities"][OTHER + "admin"])
    if work == "cover alerts":
        monkeypatch.setattr(cover_alerts, "due_checks", once)
    elif work == "notices":
        monkeypatch.setattr(worker, "dispatch_batch", lambda *args, **kwargs: set(once()))
    else:
        monkeypatch.setattr(push, "next_batch", lambda db, resting: {h.seed["organisation_id"]: ["first"], other["organisation_id"]: ["second"]})
        monkeypatch.setattr(push, "claim_batch", lambda *args: once() or [{"department_id": "first"}])
    assert organisation_faults.failed(owner, work, None, refused("53100"), "synthetic") and organisation_faults.lasting()
    if work == "pushes":
        assert len(push.claim_pending(owner, h.settings)) == 1
    else:
        with pytest.raises(DatabaseWriteDeferred):
            worker.dispatch_due(owner)
    assert served and not organisation_faults.lasting()


def refused(code, kind=OperationalError, cut=False):
    fault = Exception("synthetic fault")
    fault.sqlstate = code
    return kind("SELECT 1", {}, fault, connection_invalidated=cut)


def test_a_disk_full_for_one_organisation_is_logged_once_a_minute_with_its_name(tenants, monkeypatch, caplog):
    """The others are served in between, which ends the fault each time."""
    h, owner, _, _ = tenants
    clock = [0.0]
    monkeypatch.setattr(organisation_faults, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    for clock[0] in range(0, 120, 2):
        assert organisation_faults.failed(owner, "cover alerts", h.seed["organisation_id"], refused("53100"), "synthetic")
        organisation_faults.passed(owner, "cover alerts")
    assert [(row.message, row.organisation_id) for row in caplog.records if row.name == "rota.worker"] == [
        ("worker_database_refuses_work", h.seed["organisation_id"])] * 2


def test_a_full_disk_never_uses_up_the_tries_of_a_notice(tenants, monkeypatch):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        made = [availability_event(db, h.seed["department_id"], h.seed["identities"]["admin"]) for _ in range(2)]
    deliver, calls = worker.deliver_notifications, []

    def full(db, event, **kwargs):
        calls.append(event.id)
        if len(calls) % 2 == 0:
            raise refused("53100")
        return deliver(db, event, **kwargs)

    with monkeypatch.context() as during:
        during.setattr(worker, "deliver_notifications", full)
        for _ in range(6):  # five tries of its own would have ended it
            assert dispatch_pending(owner) == set()
            organisation_faults._RESTING.clear()  # some seconds later
    assert len(calls) == 12
    with transaction(owner) as db:
        rows = [db.get(m.Outbox, ident) for ident in made]
        assert [(row.state, row.attempts, row.last_error) for row in rows] == [("queued", 0, None)] * 2
        assert not db.scalar(select(m.Notification.id).where(m.Notification.outbox_id.in_(made)).limit(1))
    assert dispatch_pending(owner) == {h.seed["department_id"]}  # at once after the fault, and each once
    with transaction(owner) as db:
        assert [db.get(m.Outbox, ident).attempts for ident in made] == [1, 1]


@pytest.mark.parametrize("work", ["notices", "pushes"])
def test_one_organisation_that_always_fills_the_disk_rests_and_stops_nobody(tenants, monkeypatch, work):
    h, owner, other, _ = tenants
    mine, theirs, clock, tries = h.seed["organisation_id"], other["organisation_id"], [0.0], []
    monkeypatch.setattr(organisation_faults, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    full = {mine}

    def attempt(organisation_id, result):
        tries.append(organisation_id)
        if organisation_id in full:
            raise refused("53100")
        return result

    if work == "notices":
        monkeypatch.setattr(worker, "organisations_to_notify", lambda db: [mine, theirs])
        monkeypatch.setattr(worker, "dispatch_batch", lambda db, *args, **kwargs: attempt(db.info["rota_organisation_id"], set()))
        turn = lambda: worker.dispatch_due(owner)
    else:
        monkeypatch.setattr(push, "next_batch", lambda db, resting: {key: [key] for key in (mine, theirs) if key not in resting})
        monkeypatch.setattr(push, "claim_batch", lambda db, settings, event_ids: attempt(event_ids[0], []))
        turn = lambda: push.claim_pending(owner, h.settings)
    for clock[0] in range(0, 30, 2):
        turn()
    assert (tries.count(mine), tries.count(theirs)) == (2, 15), "tried again after 15 seconds; the other in every pass"

    # The disk is full for the second one too: the pass ends there, and once it is over nobody waits.
    full.add(theirs)
    clock[0], tries[:] = 100, []
    turn()
    full.clear()
    turn()
    assert tries == [mine, theirs, mine, theirs]

    # Two that meet it one after the other, longer apart than such a rest, are each the first: the pass goes on.
    full.add(mine)
    clock[0], tries[:] = 200, []
    turn()
    full.clear()
    full.add(theirs)
    clock[0] = 220
    turn()
    assert tries == [mine, theirs] * 2
    assert organisation_faults.resting(owner, work) == [theirs]


@pytest.mark.parametrize("code", ["25006", "53300"], ids=["read-only", "no connection left"])
def test_only_a_full_disk_can_be_one_organisations_own(tenants, code):
    h, owner, _, _ = tenants
    assert organisation_faults.failed(owner, "pushes", h.seed["organisation_id"], refused(code), "synthetic",
                                      one_may_fill_the_disk=True)
    assert not organisation_faults.resting(owner, "pushes")


def test_a_pass_that_a_second_organisation_ends_serves_nobody_after_it(tenants, monkeypatch):
    h, owner, other, _ = tenants
    mine, theirs, tries = h.seed["organisation_id"], other["organisation_id"], []

    def full(db, settings, event_ids):
        tries.append(event_ids[0])
        raise refused("53100")

    monkeypatch.setattr(push, "next_batch", lambda db, resting: {key: [key] for key in (mine, theirs, "third")})
    monkeypatch.setattr(push, "claim_batch", full)
    assert push.claim_pending(owner, h.settings) == []
    assert tries == [mine, theirs] and not organisation_faults.resting(owner, "pushes")


@pytest.mark.parametrize("work", ["notices", "pushes"])
def test_a_full_disk_met_by_a_single_organisation_shows_once_it_lasts(tenants, monkeypatch, work):
    """Counted from its start, however often it is met. A pass in which that organisation rests does not end it."""
    h, owner, _, _ = tenants
    mine, clock = h.seed["organisation_id"], [0.0]
    monkeypatch.setattr(organisation_faults, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(worker, "organisations_to_notify", lambda db: [mine])
    monkeypatch.setattr(push, "next_batch", lambda db, resting: {} if mine in resting else {mine: [mine]})

    def full(*args, **kwargs):
        raise refused("53100")

    turn = (lambda: worker.dispatch_due(owner)) if work == "notices" else (lambda: push.claim_pending(owner, h.settings))
    with monkeypatch.context() as during:
        during.setattr(worker, "dispatch_batch", full)
        during.setattr(push, "claim_batch", full)
        shown = []
        for clock[0] in range(0, 70, 2):
            turn()
            shown.append(organisation_faults.lasting())
        assert shown == [False] * 30 + [True] * 5
    monkeypatch.setattr(worker, "dispatch_batch", lambda *args, **kwargs: set())
    monkeypatch.setattr(push, "claim_batch", lambda *args: [])
    clock[0] = 80
    turn()
    assert not organisation_faults.lasting()


def test_an_error_without_a_code_is_the_organisations_own(tenants):
    """The driver raises one for a query with too many values."""
    h, owner, _, _ = tenants
    assert not organisation_faults.failed(owner, "notices", h.seed["organisation_id"], refused(None), "synthetic")
    assert organisation_faults.resting(owner, "notices") == [h.seed["organisation_id"]]


@pytest.mark.parametrize("fault", [
    refused("53100"), refused("53300"), refused("25006", InternalError), refused(None, cut=True),
    Problem(503, "MIGRATION_REQUIRED", "synthetic")], ids=["full disk", "no connection left", "read-only", "ended connection", "schema"])
def test_a_fault_of_the_whole_database_makes_nobody_wait(tenants, monkeypatch, caplog, tmp_path, fault):
    h, owner, other, _ = tenants
    departments = {h.seed["department_id"], other["department_id"]}
    with transaction(owner, write=True) as db:
        availability_event(db, h.seed["department_id"], h.seed["identities"]["admin"])
        availability_event(db, other["department_id"], other["identities"][OTHER + "admin"])

    failure = getattr(fault, "code", None) if isinstance(fault, Problem) else fault.orig.sqlstate or "OperationalError"

    def broken(*args, **kwargs):
        raise fault

    with monkeypatch.context() as during:
        during.setattr(cover_alerts, "due_checks", broken)
        during.setattr(announcements, "reconcile", broken)
        during.setattr(push, "next_batch", lambda db, resting: {h.seed["organisation_id"]: ["first"], other["organisation_id"]: ["second"]})
        during.setattr(push, "claim_batch", broken)
        for _ in range(2):
            assert dispatch_pending(owner) == set() == push.dispatch_pending(owner, h.settings)
        # A short fault passes quietly. One that lasts shows in the health check.
        alive = tmp_path / "alive"
        during.setattr(worker, "ALIVE_FILE", str(alive))
        worker._touch_alive_file()
        assert alive.exists()
        alive.unlink()
        during.setattr(organisation_faults, "LASTING_SECONDS", 0)
        worker._touch_alive_file()
        assert not alive.exists()
    [line] = [row for row in caplog.records if row.name == "rota.worker"]
    assert (line.message, line.error_code) == ("worker_database_refuses_work", failure)
    assert line.organisation_id in {h.seed["organisation_id"], other["organisation_id"]}
    assert dispatch_pending(owner) == departments  # at once when the database is back
    push.dispatch_pending(owner, h.settings)
    monkeypatch.setattr(organisation_faults, "LASTING_SECONDS", 0)
    assert not organisation_faults.lasting()


def test_one_pass_delivers_the_notices_of_every_organisation(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        made = {availability_event(db, h.seed["department_id"], h.seed["identities"]["admin"]),
                availability_event(db, other["department_id"], other["identities"][OTHER + "admin"])}
    assert dispatch_pending(owner) == {h.seed["department_id"], other["department_id"]}
    with transaction(owner) as db:
        assert set(db.scalars(select(m.Outbox.state).where(m.Outbox.id.in_(made)))) == {"available_in_app"}


def test_an_organisation_whose_notices_fail_does_not_hold_up_the_others(tenants, monkeypatch, caplog):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        failing = availability_event(db, h.seed["department_id"], h.seed["identities"]["admin"])
    with transaction(owner, write=True) as db:
        good = availability_event(db, other["department_id"], other["identities"][OTHER + "admin"])
    reconcile = announcements.reconcile

    def broken(db, organisation_id):
        if organisation_id == h.seed["organisation_id"]:
            raise RuntimeError("synthetic fault")
        return reconcile(db, organisation_id)

    monkeypatch.setattr(announcements, "reconcile", broken)
    monkeypatch.setattr(worker, "DISPATCH_SECONDS", 0)  # its failure takes the whole of the pass
    assert dispatch_pending(owner) == set()
    assert dispatch_pending(owner) == {other["department_id"]}
    assert "notice_dispatch_failed" in [record.message for record in caplog.records]
    with transaction(owner) as db:
        assert [db.get(m.Outbox, row).state for row in (failing, good)] == ["queued", "available_in_app"]

    def busy(db, organisation_id):
        raise DatabaseWriteDeferred()

    organisation_faults._RESTING.clear()  # a minute later
    monkeypatch.setattr(announcements, "reconcile", busy)
    caplog.clear()
    with pytest.raises(DatabaseWriteDeferred):
        dispatch_pending(owner)
    assert not [record for record in caplog.records if record.name == "rota.worker"], "a busy writer is routine"

    def slow(db, organisation_id):
        raise DatabaseWriteTimeout()

    monkeypatch.setattr(announcements, "reconcile", slow)
    with pytest.raises(DatabaseWriteTimeout):
        dispatch_pending(owner)
    [ended] = [record for record in caplog.records if record.message == "notice_dispatch_failed"]
    assert (ended.organisation_id, ended.retry_seconds) == (h.seed["organisation_id"], 0)


def test_a_long_pass_of_notices_goes_on_in_the_next_one(tenants, monkeypatch):
    h, owner, other, _ = tenants
    departments = [h.seed["department_id"], other["department_id"]]
    for department, actor in zip(departments, (h.seed["identities"]["admin"], other["identities"][OTHER + "admin"])):
        with transaction(owner, write=True) as db:
            availability_event(db, department, actor)
    monkeypatch.setattr(worker, "DISPATCH_SECONDS", 0)
    assert dispatch_pending(owner) == {departments[0]}
    assert dispatch_pending(owner) == {departments[1]}
