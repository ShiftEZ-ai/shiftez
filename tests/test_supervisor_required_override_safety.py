"""A reason given for one duty never waives the missing supervisor on another (#4719)."""
import copy
from zoneinfo import ZoneInfo

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain.time import aware
from packages.domain.validation import evaluate

REASON = 'Reviewed conflict; cover arranged'
TRAINEE, FIRST, SECOND, RULE = (f'00000000-0000-4000-8000-{n:012}' for n in range(1, 5))


def times(day):
    return f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00'


def rota(*duties, exception=True):
    """One trainee's duties as (October day, named supervisor, reason) under a weekly limit of one per supervisor.

    Weeks start on Sunday: 4-10 October is one window and 11-17 October the next.
    """
    typ = {'id': 'type', 'department_id': 'department', 'revision': 1, 'active': True,
           'definition': TypeDefinition.model_validate({}).model_dump(mode='json')}
    dated = {'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    shifts = []
    for day, supervisor, reason in duties:
        start, end = times(day)
        shifts.append({'id': f'duty-{day}', 'workspace_id': 'workspace', 'assignment_type_id': 'type', 'type_snapshot': typ,
                       'type_revision': 1, 'location_id': 'room', 'service_ids': [], 'attributes': {}, 'start': start,
                       'end': end, 'cancelled': False, 'locked': False, 'participants': [{
                           'id': f'place-{day}', 'person_id': TRAINEE, 'start': start, 'end': end, 'participation': 'staff',
                           'supervisor_person_id': supervisor, 'overtime': False, 'segments': [], 'team_lead': False,
                           'fixed': False, 'override_reason': reason}]})
    rule = {'id': RULE, 'revision': 1, 'name': 'One duty per supervisor a week', 'status': 'active',
            'department_id': 'department', 'kind': 'max_duties', **dated,
            'definition': PolicyDefinition.model_validate({
                'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor'},
                'scope': {'person_id': TRAINEE}, 'severity': 'mandatory', 'exception_allowed': exception,
            }).model_dump(mode='json')}
    return {
        'organisation': {'id': 'organisation', 'timezone': 'Etc/GMT-2', 'week_start': 6}, 'types': {'type': typ},
        'department': {'id': 'department'},
        'workspace': {'id': 'workspace', 'department_id': 'department', 'status': 'draft', 'starts_on': '2026-10-04',
                      'ends_on': '2026-10-18', 'content_revision': 1, 'rule_adjustments': [], 'target_overrides': []},
        'people': {pid: {'id': pid, 'display_name': pid, 'tags': [], **dated} for pid in (TRAINEE, FIRST, SECOND)},
        'locations': {'room': {'id': 'room', 'name': 'Room', 'parent_id': None, 'location_type_id': 'room-type',
                               'capacity': 9, **dated}},
        'location_types': {'room-type': {'id': 'room-type', **dated}},
        'shifts': shifts, 'focus_ids': [shift['id'] for shift in shifts], 'policies': [rule],
        'quota_context': {'complete': True, 'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-18T00:00:00+02:00',
                          'publications': []},
        **{key: {} for key in ('categories', 'capabilities', 'programmes', 'services', 'rotation_types', 'cohorts')},
        **{key: [] for key in ('memberships', 'grants', 'programme_memberships', 'eligibilities', 'exceptions',
                               'availability', 'rotations', 'closures')}}


def rule_findings(*duties, **options):
    """The rule's findings as (code, severity, override applied, window start), leaving the caller's snapshot alone."""
    data = rota(*duties, **options)
    before = copy.deepcopy(data)
    result = evaluate(data)
    assert data == before
    return sorted((f['code'], f['severity'], bool((f['detail'] or {}).get('override_applied')),
                   aware(f['start']).astimezone(ZoneInfo('Etc/GMT-2')).day)
                  for f in result['findings'] if f['rule_id'] == RULE)


MISSING = ('SUPERVISOR_REQUIRED', 'error', False, 4)


@pytest.mark.parametrize('other', [(13, FIRST, REASON), (6, FIRST, REASON)], ids=['outside-window', 'inside-window'])
def test_reason_on_another_duty_keeps_the_missing_supervisor_mandatory(other):
    assert rule_findings((5, None, None), other) == [MISSING]


def test_every_unsupervised_duty_in_the_window_needs_its_own_reason():
    assert rule_findings((5, None, None), (6, None, REASON)) == [MISSING]
    # The next week's unsupervised duty is a breach of its own window.
    assert rule_findings((5, None, None), (13, None, REASON)) == [MISSING, ('SUPERVISOR_REQUIRED', 'warning', True, 11)]


def test_reason_on_the_unsupervised_duty_itself_still_admits_it():
    waived = [('SUPERVISOR_REQUIRED', 'warning', True, 4)]
    assert rule_findings((5, None, REASON), (6, FIRST, None)) == waived
    assert rule_findings((5, None, REASON), (6, None, REASON)) == waived
    # An unsupervised duty in another window does not undo it, and an unwaivable rule ignores the reason.
    assert rule_findings((5, None, REASON), (13, None, None)) == [('SUPERVISOR_REQUIRED', 'error', False, 11), *waived]
    assert rule_findings((5, None, REASON), exception=False) == [MISSING]


def test_reason_on_the_limits_own_breach_still_admits_it():
    breach = ('MAX_DUTIES', 'error', False, 4)
    waived = ('MAX_DUTIES', 'warning', True, 4)
    assert rule_findings((5, FIRST, None), (6, FIRST, None)) == [breach]
    assert rule_findings((5, FIRST, None), (6, FIRST, REASON)) == [waived]
    # A reason on another supervisor's duty, or in another week, leaves this supervisor's breach alone.
    assert rule_findings((5, FIRST, None), (6, FIRST, None), (7, SECOND, REASON)) == [breach]
    assert rule_findings((5, FIRST, None), (6, FIRST, None), (13, FIRST, REASON)) == [breach]
    # Waiving the count does not waive the missing supervisor beside it.
    assert rule_findings((5, FIRST, None), (6, FIRST, REASON), (7, None, None)) == [waived, MISSING]


def test_rota_missing_a_supervisor_is_not_submitted_on_another_dutys_reason(h):
    """The reason is recorded for leave on 13 October; the unsupervised duty of 5 October still stops review."""
    trainee, supervisor = h.seed['people'][:2]
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                        'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2}}})['record']
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor'}, {'person_id': trainee},
             exception=True)
    start, end = times(13)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(person_id=trainee, department_id=h.seed['department_id'], start=aware(start), end=aware(end),
                              kind='approved_leave', private_reason='Synthetic leave',
                              recorded_by=h.seed['identities']['coordinator']))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    workspace = h.workspace(end='2026-10-18')
    for day, named in ((13, supervisor), (5, None)):
        start, end = times(day)
        workspace = h.shift(workspace, start, end, typ=typ['id'], people=[
            {'person_id': supervisor, 'start': start, 'end': end, 'participation': 'supervisor'},
            {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee',
             'supervisor_person_id': named}])['workspace']
    reasons = {row['start'][:10]: [p['override_reason'] for p in row['participants'] if p['person_id'] == trainee]
               for row in h.snapshot(workspace)['shifts']}
    assert reasons['2026-10-05'] == [None] and all(reasons['2026-10-13'])
    error = h.lifecycle(workspace, 'submit', status=422)['error']
    assert error['code'] == 'VALIDATION_FAILED'
    assert [f['code'] for f in error['details']['findings'] if f['severity'] == 'error'] == ['SUPERVISOR_REQUIRED']
