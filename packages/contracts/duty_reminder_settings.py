"""Duty reminder retained state: a typed, read-only model. It is NOT integrated persistence.

Release A (the reader) never grants delivery, never reads reminder settings from notification preference or policy
version JSON as consent, and writes only the legacy (pre-reminder) shape for ordinary saves and generic Undo: strip().
State that releases B (explicit off) and C (opt-in and sending) keep is modelled here as independent per-setting
records, passed in as read-only input. Only test fixtures build them (tests/duty_reminder_retained_shapes.py). No table,
migration, schema or writer exists for them, and nothing in apps/ reads them. Version JSON edits, unrelated saves,
omitted event maps and generic Undo can never change these records: no reader here takes version JSON as input.
  ponytail: in-memory model only. Upgrade path: a per-setting table keyed (department_id, identity_id, setting,
  revision) with a unique index and a current-revision lookup, added by its own migration behind its own reader-first
  release that Delivery sequences and an independent review approves.
No application path reads minutes as consent, behind the activation constant or not: the discovery and delivery
readers (apps/api/services/duty_reminders.py _opted_in, _leads) fail closed until a separate C, and the effective view
never reports a saved time as active.

Per-setting records (RetainedSetting)
  scope       (department_id, identity_id, setting). Personal settings name an identity; department settings name none.
  setting     CONSENT          personal    'on' | 'off'
              MINUTES          personal    int within LIMITS, the chosen lead. Never consent on its own.
              CHANNEL[push]    personal    'inherit' | 'on' | 'off'   (likewise CHANNEL[email])
              RANGE            department  (minimum, maximum), ints within LIMITS, minimum <= maximum
              DEFAULT[push]    department  'inherit' | 'on' | 'off'   (likewise DEFAULT[email])
  revision    int >= 1, unique per scope, independent of every other scope and of version JSON revisions.
  changed_at  aware datetime. For CONSENT 'on' it is the opt-in cutoff.
  A scope holding any invalid record or a repeated revision is unreadable as a whole: it reads AMBIGUOUS, never on.
  Absent and explicit stay distinct: an absent scope is never read as an explicit record of its default.

Consent (consent()); five states, only 'on' delivers
  CONSENT 'off'                        -> off: explicit, whatever minutes or channels say
  CONSENT 'on' + MINUTES               -> on, with that record's revision and cutoff
  CONSENT 'on', no MINUTES             -> paused (no lead)
  MINUTES alone                        -> paused. No absence, revision zero or legacy shape ever reads as on.
  unreadable CONSENT, or unreadable
  MINUTES without an explicit off      -> ambiguous (distinct from off: nobody chose off; still never on)
  nothing                              -> unset

Range and timing (department_range(), lead_minutes(), due_at())
  RANGE absent -> the schema default range; explicit -> that range; unreadable -> ambiguous, and no lead at all (an
  unreadable range never widens). Consent on outside the range is paused by range: no lead. A reminder is due at
  duty start minus the lead.

Channels (channel()); channels never imply consent
  personal 'on'/'off' -> that; personal 'inherit' or absent -> department default; department 'inherit' or absent ->
  FALLBACK (push on, email off, as apps/api/services/pwa.py resolves an inherited channel). An unreadable personal or
  department channel scope -> ambiguous: never sent on that channel. would_send() needs consent on, a lead and the
  channel on.

Activation (activated_at())
  ActivationRecord (revision, 'active' | 'inactive', changed_at), release-wide. The current record's changed_at, when
  active, is the activation cutoff; inactive, absent, invalid or a repeated revision -> None (not active).

Work (work(); existing outbox rows, read-only)
  RetainedWork per deduplication key, read in one department only:
    absent | reusable (superseded, never delivered) -> may be created
    pending (queued, retry)                         -> exists; never created twice
    settled (delivered, or any other final state)   -> never reopened
    uncertain (UNCONFIRMED)                         -> final: never retried, automatically or by an operator
    ambiguous (two rows for one key, a state outside
              OUTBOX_STATES, or invalid)            -> never created, reopened or retried

Bounds: queries versus fixture construction
  RetainedIndex construction stands in for the table and its index. It is fixture input, built once and not a query,
  so it has no row bound. Every lookup that stands for a query is bounded: one scope per current() read; a batch
  (consents(), readings(), works()) names at most LOOKUP_LIMIT identities or keys and is refused above it, before any
  row is read. works() indexes its fixture rows once (standing for the outbox's event-key index), then reads one entry
  per key: never a scan of every row per key. Inputs are never mutated or shared.

Delivery (deliverable(), C only; A never calls it)
  All of: consent on; the work's consent revision an int >= 1 equal to the current one (missing or zero refuses); a
  fresh activation cutoff, the due time no earlier than both the opt-in and the current activation of the sending
  release; future eligible work, the duty still eligible, not yet started, and the reminder due. There is no late or
  replay grace: work due before the current activation is dropped, never replayed.

Release transitions (transition_allowed())
  Forward A -> B -> C. B -> A only before any live opt-in (B -> A -> B). C -> B -> C. C -> A is never allowed,
  directly or through B, because B -> A is refused once any opt-in, or any ambiguous consent, exists.

Pending work (existing outbox; specification for C)
  event_key = EVENT_ID + ':' + sha256(department, recipient identity, duty lineage, assignment start in UTC).
  PAYLOAD_CONSENT_REVISION in the payload fences work to one consent revision.
  OFF_CANCELLED   pending work an explicit off cancelled before handoff.
  UNCONFIRMED     handed to a transport whose outcome is unknown. Final: never retried, automatically or by an operator.
"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import get_args

from .notification_audiences import DUTY_REMINDER_EVENT_ID as EVENT_ID, TIMED_DUTY_UNCONFIRMED
from .schemas import DUTY_REMINDER_LIMITS as LIMITS, NotificationPolicy, PwaEventChannels
from packages.domain.worker_contract import OUTBOX_STATES

CONSENT, MINUTES, RANGE = 'consent', 'minutes', 'range'
PUSH, EMAIL = 'push', 'email'
CHANNELS = (PUSH, EMAIL)
CHANNEL = {PUSH: 'channel_push', EMAIL: 'channel_email'}  # personal
DEFAULT = {PUSH: 'default_push', EMAIL: 'default_email'}  # department
PERSONAL = (CONSENT, MINUTES, *CHANNEL.values())
DEPARTMENT = (RANGE, *DEFAULT.values())
CHANNEL_STATES = get_args(PwaEventChannels.model_fields['push'].annotation)  # ('inherit', 'on', 'off')
FALLBACK = {PUSH: 'on', EMAIL: 'off'}
DEFAULT_RANGE = (NotificationPolicy().duty_reminder_range.minimum, NotificationPolicy().duty_reminder_range.maximum)
AMBIGUOUS = 'ambiguous'
LOOKUP_LIMIT = 500
PAYLOAD_CONSENT_REVISION = 'consent_revision'
OFF_CANCELLED = 'DUTY_REMINDER_OFF'
UNCONFIRMED = TIMED_DUTY_UNCONFIRMED[EVENT_ID]

# Reminder keys of each versioned definition, and the event map that may hold reminder channels. A writes none of them.
PREFERENCE_MINUTES = 'duty_reminder_minutes'
POLICY_RANGE = 'duty_reminder_range'
PREFERENCE = ((PREFERENCE_MINUTES,), 'event_overrides')
POLICY = ((POLICY_RANGE,), 'event_defaults')

# Release transitions. ('B', 'A') is allowed only before any live opt-in; see transition_allowed().
RELEASES = ('A', 'B', 'C')
ALLOWED = {('A', 'B'), ('B', 'C'), ('C', 'B')}


def strip(shape, definition):
    """The legacy shape: `definition` without any reminder setting or reminder channel. A copy; never mutates input."""
    fields, events = shape
    shown = {key: value for key, value in (definition or {}).items() if key not in fields}
    if isinstance(shown.get(events), dict):
        shown[events] = {key: value for key, value in shown[events].items() if key != EVENT_ID}
    return shown


def hidden(shape, definition):
    """Exactly the reminder settings and channels `definition` holds, absent keys staying absent: empty for every
    version A writes. A copy: the caller's stored definition is never shared with, or changed through, the result."""
    fields, events = shape
    definition = definition or {}
    kept = {key: deepcopy(definition[key]) for key in fields if key in definition}
    channels = definition.get(events)
    if isinstance(channels, dict) and EVENT_ID in channels:
        kept[events] = {EVENT_ID: deepcopy(channels[EVENT_ID])}
    return kept


@dataclass(frozen=True)
class RetainedSetting:
    department_id: str
    identity_id: str | None
    setting: str
    revision: int
    value: object
    changed_at: datetime

    @property
    def scope(self):
        return self.department_id, self.identity_id, self.setting


def _minutes(value):
    return type(value) is int and LIMITS['minimum'] <= value <= LIMITS['maximum']


def _valid(entry):
    if entry.setting not in PERSONAL + DEPARTMENT or (entry.identity_id is None) != (entry.setting in DEPARTMENT):
        return False
    if type(entry.department_id) is not str or type(entry.revision) is not int or entry.revision < 1:
        return False
    if not isinstance(entry.changed_at, datetime) or entry.changed_at.tzinfo is None:
        return False
    value = entry.value
    if entry.setting == CONSENT:
        return type(value) is str and value in ('on', 'off')
    if entry.setting == MINUTES:
        return _minutes(value)
    if entry.setting == RANGE:
        return type(value) is tuple and len(value) == 2 and all(map(_minutes, value)) and value[0] <= value[1]
    return type(value) is str and value in CHANNEL_STATES


class RetainedIndex:
    """Current record per scope, built once from read-only fixture input (no row bound: not a query). Lookups never
    change it."""

    def __init__(self, entries):
        grouped = {}
        for entry in entries:
            if not isinstance(entry, RetainedSetting):
                raise TypeError('Retained reminder state must be RetainedSetting records')
            grouped.setdefault(entry.scope, []).append(entry)
        self._current, self._unreadable, self._any_opt_in = {}, set(), False
        for scope, rows in grouped.items():
            revisions = [row.revision for row in rows]
            if not all(_valid(row) for row in rows) or len(set(revisions)) != len(revisions):
                self._unreadable.add(scope)
                continue
            self._current[scope] = max(rows, key=lambda row: row.revision)
            self._any_opt_in |= scope[2] == CONSENT and any(row.value == 'on' for row in rows)

    def current(self, department_id, identity_id, setting):
        """The highest-revision record of one scope, or None when absent or unreadable. One bounded read."""
        return self._current.get((department_id, identity_id, setting))

    def unreadable(self, department_id, identity_id, setting):
        return (department_id, identity_id, setting) in self._unreadable

    def ever_opted_in(self):
        """Any opt-in ever recorded, or any consent this index cannot read (fail closed)."""
        return self._any_opt_in or any(scope[2] == CONSENT for scope in self._unreadable)


@dataclass(frozen=True)
class Consent:
    state: str  # 'unset', 'paused', 'ambiguous', 'off' or 'on'
    minutes: int | None
    revision: int
    changed_at: datetime | None

    @property
    def on(self):
        return self.state == 'on'


def consent(index, department_id, identity_id):
    """The one consent reading. Only an explicit, readable 'on' record with readable minutes is on."""
    record = index.current(department_id, identity_id, CONSENT)
    lead = index.current(department_id, identity_id, MINUTES)
    minutes = lead.value if lead else None
    if index.unreadable(department_id, identity_id, CONSENT):
        return Consent(AMBIGUOUS, minutes, 0, None)
    if record is not None and record.value == 'off':
        return Consent('off', minutes, record.revision, record.changed_at)
    revision, changed_at = (record.revision, record.changed_at) if record else (0, None)
    if index.unreadable(department_id, identity_id, MINUTES):
        return Consent(AMBIGUOUS, None, revision, changed_at)
    if record is None:
        return Consent('paused' if minutes is not None else 'unset', minutes, 0, None)
    return Consent('on' if minutes is not None else 'paused', minutes, revision, changed_at)


def _bounded(names):
    names = set(names)
    if len(names) > LOOKUP_LIMIT:
        raise ValueError(f'At most {LOOKUP_LIMIT} per reminder lookup')
    return names


def consents(index, department_id, identity_ids):
    """Bounded batch lookup: at most LOOKUP_LIMIT identities, one indexed read each."""
    return {identity_id: consent(index, department_id, identity_id) for identity_id in _bounded(identity_ids)}


def in_range(minutes, limits):
    return type(minutes) is int and limits['minimum'] <= minutes <= limits['maximum']


def consented_minutes(current, limits):
    """Lead minutes only while consent is on and inside the department range; None otherwise."""
    return current.minutes if current.on and limits is not None and in_range(current.minutes, limits) else None


@dataclass(frozen=True)
class Range:
    state: str  # 'default', 'explicit' or 'ambiguous'
    limits: dict | None  # {'minimum', 'maximum'}; None when ambiguous
    revision: int


def department_range(index, department_id):
    if index.unreadable(department_id, None, RANGE):
        return Range(AMBIGUOUS, None, 0)
    record = index.current(department_id, None, RANGE)
    low, high = record.value if record else DEFAULT_RANGE
    return Range('explicit' if record else 'default', {'minimum': low, 'maximum': high}, record.revision if record else 0)


def lead_minutes(index, department_id, identity_id):
    """The lead a reminder would use: consent on and inside a readable range, else None (paused or ambiguous)."""
    return consented_minutes(consent(index, department_id, identity_id), department_range(index, department_id).limits)


def due_at(duty_start, minutes):
    return duty_start - timedelta(minutes=minutes)


@dataclass(frozen=True)
class Channel:
    state: str  # 'on', 'off' or 'ambiguous'
    source: str  # 'personal', 'department' or 'fallback'
    inherited: bool  # an explicit 'inherit' record was read on the way (distinct from absent)


def channel(index, department_id, identity_id, name):
    """One channel's effective state for one identity. Never consent: see would_send()."""
    inherited = False
    for identity, setting, source in ((identity_id, CHANNEL[name], 'personal'), (None, DEFAULT[name], 'department')):
        if index.unreadable(department_id, identity, setting):
            return Channel(AMBIGUOUS, source, inherited)
        record = index.current(department_id, identity, setting)
        if record is None:
            continue
        if record.value != 'inherit':
            return Channel(record.value, source, inherited)
        inherited = True
    return Channel(FALLBACK[name], 'fallback', inherited)


def would_send(index, department_id, identity_id, name):
    """C only: consent on, a lead inside a readable range, and this channel on. A never calls it."""
    return (lead_minutes(index, department_id, identity_id) is not None
            and channel(index, department_id, identity_id, name).state == 'on')


@dataclass(frozen=True)
class Reading:
    consent: Consent
    lead: int | None
    channels: dict  # name -> Channel


def readings(index, department_id, identity_ids):
    """Bounded batch of full readings: at most LOOKUP_LIMIT identities."""
    return {identity_id: Reading(consent(index, department_id, identity_id),
                                 lead_minutes(index, department_id, identity_id),
                                 {name: channel(index, department_id, identity_id, name) for name in CHANNELS})
            for identity_id in _bounded(identity_ids)}


@dataclass(frozen=True)
class ActivationRecord:
    revision: int
    state: str  # 'active' or 'inactive'
    changed_at: datetime


def activated_at(records):
    """The current activation cutoff of the sending release, or None while inactive, absent or ambiguous."""
    records = list(records)
    valid = all(isinstance(row, ActivationRecord) and type(row.revision) is int and row.revision >= 1
                and row.state in ('active', 'inactive') and isinstance(row.changed_at, datetime)
                and row.changed_at.tzinfo is not None for row in records)
    if not records or not valid or len({row.revision for row in records}) != len(records):
        return None
    current = max(records, key=lambda row: row.revision)
    return current.changed_at if current.state == 'active' else None


@dataclass(frozen=True)
class RetainedWork:
    department_id: str
    event_key: str
    recipient_id: str
    consent_revision: object  # the payload's PAYLOAD_CONSENT_REVISION; None when absent
    due_at: datetime
    state: str  # the outbox state
    last_error: str | None
    delivered: bool  # reached an Inbox row or a channel


def _work(found):
    if not found:
        return 'absent'
    row = found[0]
    if len(found) > 1 or row.state not in OUTBOX_STATES or type(row.delivered) is not bool:
        return AMBIGUOUS
    if row.last_error == UNCONFIRMED:
        return 'uncertain'
    if row.delivered:
        return 'settled'
    if row.state == 'superseded':
        return 'reusable'
    return 'pending' if row.state in ('queued', 'retry') else 'settled'


def works(rows, department_id, event_keys):
    """Bounded batch: at most LOOKUP_LIMIT keys, refused before any row is read, in one department only. `rows` is
    fixture input, indexed once by key; each key is then one lookup."""
    keys = _bounded(event_keys)
    found = {}
    for row in rows:
        if row.department_id == department_id and row.event_key in keys:
            found.setdefault(row.event_key, []).append(row)
    return {key: _work(found.get(key, ())) for key in keys}


def may_create(reading):
    """Only absent or never-delivered superseded work may be (re)created; pending, settled, uncertain and ambiguous
    work never is, so one key never yields a second delivery."""
    return reading in ('absent', 'reusable')


def deliverable(payload, current, *, due_at, duty_start, now, activated_at, eligible):
    """C's single delivery predicate. Every argument is required; anything missing or stale refuses."""
    revision = payload.get(PAYLOAD_CONSENT_REVISION)
    if not (current.on and type(revision) is int and revision >= 1 and revision == current.revision):
        return False
    if eligible is not True or not isinstance(activated_at, datetime) or activated_at.tzinfo is None:
        return False
    return max(current.changed_at, activated_at) <= due_at <= now < duty_start


def transition_allowed(source, target, *, ever_opted_in):
    """Whether a deploy or rollback from release `source` to `target` keeps every reminder guarantee."""
    if (source, target) in ALLOWED:
        return True
    return (source, target) == ('B', 'A') and ever_opted_in is False
