"""Synthetic retained reminder state for packages/contracts/duty_reminder_settings.py (read-only typed input).

These records are fixtures only. No release stores them yet: there is no table, migration or writer, and nothing in
apps/ reads them. Every builder returns new values and never changes its arguments. This module imports only the
contract: no app, database or later writer test, so the A suite stays separable from them."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from packages.contracts import duty_reminder_settings as contract

KIND = contract.EVENT_ID
DEPARTMENT, OTHER_DEPARTMENT = 'department-1', 'department-2'
STAFF, OTHER = 'identity-staff', 'identity-other'
CHANGED_AT = datetime(2026, 10, 6, 5, 0, tzinfo=timezone.utc)
DEFAULT_RANGE = {'minimum': contract.DEFAULT_RANGE[0], 'maximum': contract.DEFAULT_RANGE[1]}


def setting(setting, revision, value, *, identity_id=STAFF, department_id=DEPARTMENT, changed_at=CHANGED_AT):
    return contract.RetainedSetting(department_id, None if setting in contract.DEPARTMENT else identity_id, setting,
                                    revision, value, changed_at)


def c_on(minutes=30, revision=1, *, identity_id=STAFF, department_id=DEPARTMENT, changed_at=CHANGED_AT):
    """C: an explicit opt-in and its lead, each in its own scope with its own revision."""
    return [setting(contract.CONSENT, revision, 'on', identity_id=identity_id, department_id=department_id,
                    changed_at=changed_at),
            setting(contract.MINUTES, 1, minutes, identity_id=identity_id, department_id=department_id,
                    changed_at=changed_at)]


def b_off(revision=2, *, identity_id=STAFF, changed_at=datetime(2026, 10, 6, 5, 10, tzinfo=timezone.utc)):
    """B: an explicit off (opt-out). The lead and channels stay in their own scopes; they are never consent."""
    return [setting(contract.CONSENT, revision, 'off', identity_id=identity_id, changed_at=changed_at)]


def c_reopt_in(revision=3, *, identity_id=STAFF, changed_at=datetime(2026, 10, 6, 5, 20, tzinfo=timezone.utc)):
    """C after an off: a fresh opt-in is a new revision with a new cutoff, never the old record revived."""
    return [setting(contract.CONSENT, revision, 'on', identity_id=identity_id, changed_at=changed_at)]


def minutes_only(minutes=30, *, identity_id=STAFF):
    """A lead with no consent record: reads as paused, never on."""
    return [setting(contract.MINUTES, 1, minutes, identity_id=identity_id)]


def channels(push=None, email=None, *, identity_id=STAFF, revision=1):
    """Personal channel records; None leaves that scope absent (absent is not an explicit 'inherit')."""
    return [setting(contract.CHANNEL[name], revision, value, identity_id=identity_id)
            for name, value in ((contract.PUSH, push), (contract.EMAIL, email)) if value is not None]


def defaults(push=None, email=None, *, department_id=DEPARTMENT, revision=1):
    """Department channel defaults; None leaves that scope absent."""
    return [setting(contract.DEFAULT[name], revision, value, department_id=department_id)
            for name, value in ((contract.PUSH, push), (contract.EMAIL, email)) if value is not None]


def department_range(minimum, maximum, *, revision=1, department_id=DEPARTMENT):
    return [setting(contract.RANGE, revision, (minimum, maximum), department_id=department_id)]


def undo_history(*, identity_id=STAFF):
    """A reminder Undo appends a new revision restoring an earlier value: 30 -> 45 -> Undo to 30 (revision 3)."""
    return [setting(contract.MINUTES, revision, minutes, identity_id=identity_id,
                    changed_at=CHANGED_AT + timedelta(minutes=revision))
            for revision, minutes in ((1, 30), (2, 45), (3, 30))]


def cross_tenant():
    """The same identity id opted in under another department, with that department's range and defaults."""
    return (c_on(minutes=15, department_id=OTHER_DEPARTMENT)
            + department_range(10, 20, department_id=OTHER_DEPARTMENT)
            + defaults(push='on', email='on', department_id=OTHER_DEPARTMENT))


# Records no release may read as consent. Each makes its consent scope unreadable, so it reads as ambiguous.
UNREADABLE_CONSENT = (
    ('on', 0), ('on', -1), ('on', True), ('on', 1.0), ('on', '1'), ('maybe', 1), (None, 1), (['on'], 1),
)
UNREADABLE_MINUTES = (0, -5, True, 30.0, '30', None, contract.LIMITS['maximum'] + 1)
UNREADABLE_RANGE = ((0, 10), (20, 10), [10, 20], (10,), (10, '20'), (1, contract.LIMITS['maximum'] + 1), None)
UNREADABLE_CHANNEL = ('yes', True, None, 'ON', ('on',), 'urgent')

# Version JSON that A may save, receive or Undo to. None of it is retained state: no reader takes version JSON.
BASE = {'event_overrides': {'publication': {'push': 'off', 'email': 'inherit', 'urgency': 'normal'}}, 'detail': 'generic'}
VERSION_EDITS = {
    'unrelated edit': {**BASE, 'detail': 'event'},
    'omitted map': {'detail': 'generic'},
    'empty map': {'event_overrides': {}, 'detail': 'generic'},
    'map without the reminder': {'event_overrides': {'publication': {'push': 'on'}}},
    'opt-out JSON': {**BASE, contract.PREFERENCE_MINUTES: None},
}


def legacy_with_reminder(base, minutes=30, channels=None):
    """Older version JSON that carries reminder keys (the earlier gated writer's shape). A never reads it as consent
    and never copies it into a new version."""
    shaped = {**deepcopy(base), contract.PREFERENCE_MINUTES: minutes}
    shaped['event_overrides'] = {**shaped.get('event_overrides', {}),
                                 KIND: dict(channels or {'push': 'on', 'email': 'off', 'urgency': 'normal'})}
    return shaped


def legacy_policy_with_reminder(base, limits=None):
    shaped = deepcopy(base)
    if limits is not None:
        shaped[contract.POLICY_RANGE] = dict(limits)
    shaped['event_defaults'] = {**shaped.get('event_defaults', {}),
                                KIND: {'push': 'off', 'email': 'inherit', 'urgency': 'high'}}
    return shaped


hidden = contract.hidden  # exactly the reminder keys and channels a definition holds: empty for every version A writes


def activation(revision, state, changed_at):
    return contract.ActivationRecord(revision, state, changed_at)


def work(state='queued', *, key='duty_reminder:key-1', department_id=DEPARTMENT, last_error=None, delivered=False,
         revision=1, due_at=CHANGED_AT + timedelta(hours=1)):
    return contract.RetainedWork(department_id, key, STAFF, revision, due_at, state, last_error, delivered)


def c_pending_payload(publication_id, shift_id, duty_start, recipient_id, person_id, *, revision=1, lead=30,
                      switches=None):
    """C: one queued reminder, prepared under consent `revision`."""
    return {'publication_id': publication_id, 'shift_id': shift_id, 'duty_start': duty_start, 'lead_minutes': lead,
            'recipient_id': recipient_id, 'person_id': person_id, 'delivery_at_enqueue': switches or {},
            contract.PAYLOAD_CONSENT_REVISION: revision}
