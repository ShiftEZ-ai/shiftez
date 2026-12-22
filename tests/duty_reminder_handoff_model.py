"""Deterministic model of duty reminder handoff ordering for push, SMTP and Graph (B/C specification, not built).

Test support only: no database, network, clock or transport. Each Store method stands for one committed transaction;
workers are generators that pause at named barriers, so a test commits an off, a deactivation, a session loss, a lease
expiry or a second worker at an exact point.

The oracle (violations()) reads only the irreversible events the fake transports record and the committed consent
history. It never reads a child's state, a handoff mark or any other database marker.

Protocol under test ('fenced'), per pending child (one push subscription or one email recipient):
  1. claim       commit: queued, retry, or lease-expired prepared or handing -> prepared, new lease generation.
                 BARRIER after_claim
  2. prepare     no transaction: payload, encryption, authorisation, message, connect. Reversible.
                 BARRIER after_preparation
  3. handoff     commit: compare-and-set prepared -> handing on the child's own row (same owner, generation, row
                 revision, unexpired lease). Still reversible: an off or a deactivation cancels a handing child.
                 BARRIER before_io
  4. arm + emit  commit: compare-and-set handing -> unconfirmed (same owner, generation, row revision, unexpired lease,
                 consent on at the child's revision, release active). Only on its acknowledgement, the one irreversible
                 transport event. No transaction is open during the event.
                 BARRIER after_io
  5. finish      commit: unconfirmed -> sent on acceptance; -> retry only on a definitive rejection; otherwise stays
                 unconfirmed for good (uncertainty suppressed).
  Off (B, C): one commit that bumps the recipient's consent revision and cancels every queued, retry, prepared or handing
  child of that recipient. It cannot cancel an unconfirmed child; its reply counts those as possibly on the way.
  Deactivation (C -> B): one commit that ends the activation and cancels every pending child.

Protocol 'authority' ('fenced' plus a shared serialization authority, per recipient):
  3a. acquire    after before_io, outside any transaction: take the recipient's authority token (lease LEASE on the
                 store clock). A live holder for another worker -> 'busy' (the child stays handing until its lease ends).
  4.  arm        as above.
                 BARRIER armed: the post-arm, pre-byte gap of every real transport (L1), kept open on purpose.
  4b. emit       the fake transport itself checks the token at the irreversible event, atomically with it; an invalid
                 token (revoked by an off or a deactivation, superseded by another holder, or expired) records no event.
  Off (with an authority): revoke the recipient's token, then commit the off as above. The revoke is not a database
  transaction and no transaction is open over any I/O.
  This proves only what a transport that checks a fencing token at its first irreversible byte would give.
  REAL_FENCING records whether each real channel offers that; a channel without it is BLOCKED (see L6).

NEGATIVE CONTROLS (kept to prove the oracle catches them)
  'handoff_before_io'  the previous design: the handoff commit itself is the irreversible mark, before before_io. An off
                       committed at before_io cannot stop the send.
  'final_read'         a read-only consent check before I/O, no write.
  'claim_only'         the claim commits the sending mark before preparation.
  'split_arm'          'fenced' with a pause between the arm acknowledgement and the event: see L1.
  'authority_unfenced' 'authority' where the worker, not the transport, checks the token, then pauses at 'checked'
                       before the event: what every real transport allows today (L1, L6).

MODEL ASSUMPTIONS (true here by construction; each names the real mechanism that must make it true)
  M1 Each Store method is atomic and serialised at commit. Real: PostgreSQL READ COMMITTED gives this only because the
     off, the deactivation and the arm all write the same child row; the arm re-checks that row after any lock wait.
     The arm's consent and activation reads are additional; they are only safe if those rows are locked FOR SHARE in
     the arm transaction. Not built.
  M2 Creating a child and an off are serialised per recipient; creation re-reads consent after taking that lock.
  M3 A worker emits only after it receives the arm acknowledgement. Session loss during any commit means "unknown":
     the worker stops and does not emit.
  M4 Lease expiry and every timestamp use the database clock.
  M5 The arm acknowledgement and the irreversible event are one step: nothing runs between them ('fenced' only;
     'authority' drops M5 and instead assumes M6).
  M6 'authority' only: the authority is one shared service, serialised per recipient, on the store clock, and never
     reissues a token after a restart; the transport checks the token atomically with its first irreversible byte.

LIMITATIONS (unenforceable; flagged, not claimed)
  L1 M5 is false for every real transport. Between the arm acknowledgement and the first irreversible byte (Web Push
     POST, SMTP end of DATA, Graph sendMail POST) time is unbounded (scheduling, GC, retransmits). An off committed in
     that window cannot stop the message, and no lock may be held across the I/O. 'split_arm' shows the oracle reports
     it. The off reply can only say that a reminder may already be on its way.
  L2 Provider acceptance is not display on a device. Web Push offers no recall; TTL ends at the duty start.
  L3 SMTP may accept and lose the reply; Graph sendMail is asynchronous; relays may duplicate. A child recorded
     unconfirmed may arrive. Not checked against current provider documentation in this change.
  L4 A lost acknowledgement of a successful arm leaves a child unconfirmed and unsent: lost, never duplicated.
  L5 Deactivation as one commit (M1) needs a durable activation row and a deploy step that commits it before the old
     workers stop. Neither exists; A has no integrated store (packages/contracts/duty_reminder_settings.py).
  L6 M6's transport-side token check does not exist for Web Push, SMTP or Microsoft Graph sendMail as far as this
     change knows (not checked against current provider documentation; no network in this change). A check inside our
     own worker reopens the L1 gap ('authority_unfenced'). So every real channel is BLOCKED for an off-wins guarantee:
     C must not claim it on any channel until a real, enforceable fence is shown for that channel.
"""
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from packages.contracts import duty_reminder_settings as contract

EPOCH = datetime(2026, 10, 6, 6, 0, tzinfo=timezone.utc)
LEASE = timedelta(seconds=120)
TRANSPORTS = ('push', 'smtp', 'graph')
# A real fencing mechanism each provider checks at its first irreversible byte, or None (L6). None blocks the channel.
REAL_FENCING = {'push': None, 'smtp': None, 'graph': None}
BLOCKED = tuple(name for name in TRANSPORTS if REAL_FENCING[name] is None)
FENCED_AT_BYTE = 'fenced_at_byte'
ACCEPTED, TIMEOUT, SERVER_ERROR, REJECTED = 'accepted', 'timeout', 'server_error', 'rejected'
PENDING = ('queued', 'retry', 'prepared', 'handing')
AUTHORITY = ('authority', 'authority_unfenced')
PROTOCOLS = ('fenced', 'split_arm', 'handoff_before_io', 'final_read', 'claim_only') + AUTHORITY
UNSET = contract.Consent('unset', None, 0, None)


class SessionLost(Exception):
    """The database session ended during a commit; the caller cannot tell whether it applied."""


@dataclass
class Child:
    key: tuple  # (recipient, duty, transport): the deduplication key of one delivery
    recipient: str
    transport: str
    consent_revision: int
    due_at: datetime
    state: str = 'queued'
    last_error: str | None = None
    owner: str | None = None
    generation: int = 0
    until: datetime | None = None
    revision: int = 0


@dataclass
class Authority:
    """Shared serialization authority (M6): one token holder per recipient. Not a database transaction."""
    holders: dict = field(default_factory=dict)  # recipient -> (worker, token, until)
    serial: int = 0

    def acquire(self, store, recipient, worker):
        assert store.open is None, f'authority taken inside {store.open}'
        held = self.holders.get(recipient)
        if held is not None and held[0] != worker and held[2] > store.now:
            return None
        self.serial += 1  # never reissued, so every earlier token is stale
        token = (recipient, self.serial)
        self.holders[recipient] = (worker, token, store.now + LEASE)
        return token

    def valid(self, store, token):
        held = self.holders.get(token[0]) if token else None
        return held is not None and held[1] == token and held[2] > store.now

    def release(self, token):
        if token and self.holders.get(token[0], (None, None))[1] == token:
            del self.holders[token[0]]

    def revoke(self, store, recipient):
        """An off: whoever holds the recipient's authority loses it. True when a live holder lost it."""
        held = self.holders.pop(recipient, None)
        return held is not None and held[2] > store.now

    def revoke_all(self):
        self.holders.clear()


@dataclass
class Store:
    now: datetime = EPOCH
    activated_at: datetime | None = None  # the current activation of the sending release; None while A or B runs
    consent: dict = field(default_factory=dict)  # recipient -> contract.Consent
    children: dict = field(default_factory=dict)  # key -> Child
    sequence: int = 0
    consent_log: list = field(default_factory=list)  # (sequence, recipient, Consent), every committed consent change
    open: str | None = None  # the transaction in progress; never set while a transport runs
    authority: Authority | None = None  # 'authority' protocols only

    def tick(self):
        self.sequence += 1
        return self.sequence

    def _txn(self, name, lose_ack=None):
        assert self.open is None, f'{name} started inside {self.open}'
        if lose_ack == 'before':
            raise SessionLost()
        return _Txn(self, name)

    def activate(self):
        with self._txn('activate'):
            self.activated_at = self.now
            self.tick()

    def deactivate(self):
        """C -> B (or any reader): one commit ends the activation and cancels every pending child."""
        if self.authority is not None:
            self.authority.revoke_all()
        with self._txn('deactivate'):
            self.activated_at = None
            for child in self.children.values():
                if child.state in PENDING:
                    child.state, child.last_error, child.owner = 'superseded', 'INACTIVE', None
                    child.revision += 1
            self.tick()

    # Settings (B writes off, C writes on). Each is one commit and bumps the per-setting revision.
    def set_consent(self, recipient, state, minutes=30):
        if state == 'off' and self.authority is not None:
            self.authority.revoke(self, recipient)  # before the commit: no event can follow the off
        with self._txn('consent'):
            revision = self.consent.get(recipient, UNSET).revision + 1
            current = contract.Consent(state, minutes, revision, self.now)
            self.consent[recipient] = current
            in_flight = 0
            if state == 'off':
                for child in self.children.values():
                    if child.recipient != recipient:
                        continue
                    if child.state in PENDING:
                        child.state, child.last_error, child.owner = 'superseded', contract.OFF_CANCELLED, None
                        child.revision += 1
                    elif child.state == 'unconfirmed':
                        in_flight += 1
            self.consent_log.append((self.tick(), recipient, current))
            return {'revision': revision, 'possibly_on_the_way': in_flight}

    # Discovery and child creation (C only). Lock-then-reread per recipient (M2); deduplicated by key.
    def create(self, recipient, duty, transport, due_at, duty_start=None):
        with self._txn('create'):
            current = self.consent.get(recipient, UNSET)
            payload = {contract.PAYLOAD_CONSENT_REVISION: current.revision}
            if not contract.deliverable(payload, current, due_at=due_at, duty_start=duty_start or due_at + LEASE * 30,
                                        now=self.now, activated_at=self.activated_at, eligible=True):
                return None
            key = (recipient, duty, transport)
            existing = self.children.get(key)
            if existing is not None and existing.state != 'superseded':
                return None  # queued, in progress, sent or uncertain work is never recreated
            # Only never-armed superseded work is reused. Generation and revision keep counting, so a stale holder of
            # the old lease can never match the new one.
            self.children[key] = Child(key, recipient, transport, current.revision, due_at,
                                       generation=existing.generation if existing else 0,
                                       revision=existing.revision + 1 if existing else 0)
            self.tick()
            return key

    def claim(self, worker, *, mark=False, transport=None):
        with self._txn('claim'):
            for child in self.children.values():
                if transport is not None and child.transport != transport:
                    continue
                expired = child.state in ('prepared', 'handing') and child.until <= self.now
                if child.state in ('queued', 'retry') or expired:
                    child.owner, child.generation, child.until = worker, child.generation + 1, self.now + LEASE
                    child.revision += 1
                    if mark:  # 'claim_only': the claim itself is the sending mark
                        child.state, child.last_error = 'unconfirmed', contract.UNCONFIRMED
                    else:
                        child.state = 'prepared'
                    self.tick()
                    return child.key, child.generation, child.revision
            return None

    def _cas(self, name, key, worker, generation, revision, source, target, lose_ack=None, *, check_consent=False):
        """Compare-and-set on the child's own row. lose_ack: 'before' (not applied) or 'after' (applied, reply lost)."""
        with self._txn(name, lose_ack):
            child = self.children[key]
            current = self.consent.get(child.recipient, UNSET)
            ok = (child.state == source and child.owner == worker and child.generation == generation
                  and child.revision == revision and child.until > self.now
                  and (not check_consent or (self.activated_at is not None and current.on
                                             and current.revision == child.consent_revision)))
            if ok:
                child.state = target
                if target == 'unconfirmed':
                    child.last_error = contract.UNCONFIRMED
                child.revision += 1
                self.tick()
        if lose_ack == 'after':
            raise SessionLost()
        return (child.revision if ok else None)

    def handoff(self, key, worker, generation, revision, *, lose_ack=None, target='handing'):
        return self._cas('handoff', key, worker, generation, revision, 'prepared', target, lose_ack)

    def arm(self, key, worker, generation, revision, *, lose_ack=None):
        return self._cas('arm', key, worker, generation, revision, 'handing', 'unconfirmed', lose_ack,
                         check_consent=True)

    def consent_still_on(self, key):
        """'final_read': a read-only check with no write, as a last look before I/O."""
        with self._txn('read'):
            child = self.children[key]
            current = self.consent.get(child.recipient, UNSET)
            return current.on and current.revision == child.consent_revision and child.state == 'prepared'

    def finish(self, key, outcome):
        with self._txn('finish'):
            child = self.children[key]
            if child.state != 'unconfirmed':
                return
            if outcome == ACCEPTED:
                child.state, child.last_error = 'sent', None
            elif outcome == REJECTED:
                child.state, child.last_error, child.owner = 'retry', None, None
            child.revision += 1  # timeout and server error stay unconfirmed: final, uncertainty suppressed
            self.tick()

    def operator_retry(self, key):
        """Mirrors the outbox.retry refusal for an uncertain outcome."""
        child = self.children[key]
        if child.last_error == contract.UNCONFIRMED:
            return False
        with self._txn('retry'):
            child.state, child.last_error = 'retry', None
            return True


class _Txn:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def __enter__(self):
        self.store.open = self.name

    def __exit__(self, *exc):
        self.store.open = None


@dataclass
class FakeTransport:
    """Push, SMTP or Graph. `events` is the irreversible record: (sequence, key, consent revision carried).

    With `authority` set, the transport checks the token atomically with the event (M6): the fence no real provider
    offers today (L6). Without it, it emits whatever it is handed, as real providers do."""
    name: str
    outcomes: list = field(default_factory=list)
    events: list = field(default_factory=list)
    authority: Authority | None = None
    refused: list = field(default_factory=list)

    @property
    def sent(self):
        return [key for _, key, _ in self.events]

    def send(self, store, key, consent_revision, token=None):
        assert store.open is None, f'{self.name} I/O inside transaction {store.open}'  # no transaction over I/O
        if self.authority is not None and not self.authority.valid(store, token):
            self.refused.append(key)
            return FENCED_AT_BYTE
        self.events.append((store.tick(), key, consent_revision))
        return self.outcomes.pop(0) if self.outcomes else ACCEPTED


def deliver(store, worker, transports, *, protocol='fenced', crash=None, lose_ack=None, transport=None):
    """One worker pass over one child. Yields barrier names; returns what happened.

    lose_ack: (step, when) with step 'handoff' or 'arm' and when 'before' or 'after'."""
    assert protocol in PROTOCOLS
    lost_at, lost_when = lose_ack or (None, None)
    claimed = store.claim(worker, mark=protocol == 'claim_only', transport=transport)
    if claimed is None:
        return 'idle'
    key, generation, revision = claimed
    carried = store.children[key].consent_revision  # in the prepared payload
    yield 'after_claim'
    if crash == 'after_claim':
        return 'crashed'
    yield 'after_preparation'  # payload and message built outside any transaction
    if crash == 'after_preparation':
        return 'crashed'
    token = None
    try:
        if protocol in ('fenced', 'split_arm', 'handoff_before_io') + AUTHORITY:
            target = 'unconfirmed' if protocol == 'handoff_before_io' else 'handing'
            revision = store.handoff(key, worker, generation, revision, target=target,
                                     lose_ack=lost_when if lost_at == 'handoff' else None)
            if revision is None:
                return 'fenced'
        elif protocol == 'final_read' and not store.consent_still_on(key):
            return 'denied'
        yield 'before_io'
        if crash == 'before_io':
            return 'crashed'
        if protocol in AUTHORITY:
            token = store.authority.acquire(store, store.children[key].recipient, worker)
            if token is None:
                return 'busy'
        if protocol in ('fenced', 'split_arm') + AUTHORITY:
            if store.arm(key, worker, generation, revision, lose_ack=lost_when if lost_at == 'arm' else None) is None:
                if token is not None:
                    store.authority.release(token)
                return 'fenced'
            if protocol == 'split_arm' or protocol in AUTHORITY:
                yield 'armed'  # L1: the real gap between the arm acknowledgement and the first irreversible byte
                if crash == 'armed':
                    return 'crashed'
            if protocol == 'authority_unfenced':
                if not store.authority.valid(store, token):
                    return 'fenced'
                yield 'checked'  # L1 again: a check in our own process cannot reach the provider's byte
    except SessionLost:
        return 'unknown'  # M3: never emit without the acknowledgement; an authority token simply expires
    outcome = transports[store.children[key].transport].send(store, key, carried, token)
    if outcome == FENCED_AT_BYTE:
        return 'fenced'  # armed, so recorded unconfirmed: lost, never duplicated (L4)
    yield 'after_io'
    if crash == 'after_io':
        return 'crashed'
    store.finish(key, outcome)
    if token is not None:
        store.authority.release(token)
    return outcome


def run(steps, at=None, action=None):
    """Drive a worker generator, calling action() once when it pauses at barrier `at`."""
    try:
        while True:
            barrier = next(steps)
            if barrier == at and action is not None:
                action()
    except StopIteration as done:
        return done.value


def violations(store, transports):
    """From transport events and committed consent only: every irreversible event needs the recipient's latest
    committed consent, at that instant, to be on at the revision the event carried; no key is emitted twice."""
    found = []
    events = sorted(event for transport in transports.values() for event in transport.events)
    for sequence, key, carried in events:
        before = [current for at, who, current in store.consent_log if who == key[0] and at < sequence]
        current = before[-1] if before else UNSET
        if not current.on:
            found.append(('sent after a committed off', key))
        elif current.revision != carried:
            found.append(('sent under a stale consent revision', key))
    found += [('sent twice', key) for key, count in Counter(key for _, key, _ in events).items() if count > 1]
    return found
