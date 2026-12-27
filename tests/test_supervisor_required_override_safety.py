"""A reason given for one duty never waives the missing supervisor on another (#4719)."""
import copy

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain import validation
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.engine_runs import BUDGET, COMPLETE, LEFT_OPEN, cp_sat_generate, finished_run, greedy_generate
from tests.scheduler_departments import apply

REASON = 'Reviewed conflict; cover arranged'
TRAINEE, FIRST, SECOND, RULE = (f'00000000-0000-4000-8000-{n:012}' for n in range(1, 5))


def times(day):
    return f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00'


def rota(*duties, exception=True, **limit):
    """One trainee's duties as (October day, named supervisor, reason) under a weekly limit of one per supervisor,
    or the limit given.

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
                'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor', **limit},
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
    """The rule's findings as (code, day of the duty named, severity, override applied); the caller's snapshot stays."""
    data = rota(*duties, **options)
    before = copy.deepcopy(data)
    result = evaluate(data)
    assert data == before
    return sorted((f['code'], int(f['shift_id'].removeprefix('duty-')), f['severity'],
                   bool((f['detail'] or {}).get('override_applied')))
                  for f in result['findings'] if f['rule_id'] == RULE)


def refused(day, code='SUPERVISOR_REQUIRED'):
    return code, day, 'error', False


def waived(day, code='SUPERVISOR_REQUIRED'):
    return code, day, 'warning', True


@pytest.mark.parametrize('other', [(13, FIRST, REASON), (6, FIRST, REASON)], ids=['outside-window', 'inside-window'])
def test_reason_on_another_duty_keeps_the_missing_supervisor_mandatory(other):
    assert rule_findings((5, None, None), other) == [refused(5)]


def test_every_unsupervised_duty_is_named_and_needs_its_own_reason():
    # One window: the finding that blocks names the duty without a reason, whichever comes first.
    assert rule_findings((5, None, REASON), (6, None, None)) == [waived(5), refused(6)]
    assert rule_findings((5, None, None), (6, None, REASON)) == [refused(5), waived(6)]
    assert rule_findings((5, None, None), (6, None, None)) == [refused(5), refused(6)]
    assert rule_findings((5, None, REASON), (6, None, REASON)) == [waived(5), waived(6)]
    # A supervised duty before it is not the one named.
    assert rule_findings((5, FIRST, None), (6, None, None)) == [refused(6)]
    # Two windows.
    assert rule_findings((5, None, None), (13, None, REASON)) == [refused(5), waived(13)]


def test_reason_on_the_unsupervised_duty_itself_still_admits_it():
    assert rule_findings((5, None, REASON), (6, FIRST, None)) == [waived(5)]
    assert rule_findings((5, None, REASON), exception=False) == [refused(5)]


@pytest.mark.parametrize('group_by, others', [('all', SECOND), ('weekday', FIRST), ('supervisor', FIRST)])
def test_reasons_on_the_limits_own_breach_work_as_before(group_by, others):
    """The limit's own finding for each grouping: 5 and 12 October are the same weekday, in one 14-day window."""
    limit = {'group_by': group_by, 'window': 'rolling', 'window_days': 14}
    def found(*duties, **options):
        return {row for row in rule_findings(*duties, **limit, **options)}
    breach, admitted = refused(5, 'MAX_DUTIES'), waived(5, 'MAX_DUTIES')
    assert found((5, FIRST, None), (12, others, None)) == {breach}
    assert found((5, FIRST, None), (12, others, REASON)) == {admitted}
    assert found((5, FIRST, REASON), (12, others, None)) == {admitted}
    assert found((5, FIRST, None), (12, others, REASON), exception=False) == {breach}


def test_a_reason_elsewhere_leaves_the_limits_own_breach_alone():
    assert rule_findings((5, FIRST, None), (6, FIRST, None), (7, SECOND, REASON)) == [refused(5, 'MAX_DUTIES')]
    assert rule_findings((5, FIRST, None), (6, FIRST, None), (13, FIRST, REASON)) == [refused(5, 'MAX_DUTIES')]
    # Waiving the count does not waive the missing supervisor beside it.
    assert rule_findings((5, FIRST, None), (6, FIRST, REASON), (7, None, None)) == [
        waived(5, 'MAX_DUTIES'), refused(7)]


def supervised(h):
    """A trainee, two supervisors and a supervised duty type under the overridable limit of one duty per supervisor."""
    trainee, first, second = h.seed['people'][:3]
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                        'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2}}})['record']['id']
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor'}, {'person_id': trainee},
             exception=True)
    return trainee, first, second, typ


def staffed(h, workspace, day, typ, supervisors, trainee, named):
    start, end = times(day)
    return h.shift(workspace, start, end, typ=typ, people=[
        *({'person_id': pid, 'start': start, 'end': end, 'participation': 'supervisor'} for pid in supervisors),
        {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': named}])['workspace']


def missing(findings):
    return [(f['shift_id'], f['severity']) for f in findings if f['code'] == 'SUPERVISOR_REQUIRED']


def errors(findings):
    return [(f['code'], f['shift_id']) for f in findings if f['severity'] == 'error']


def on(shifts, day):
    return next(row for row in shifts if row['start'].startswith(f'2026-10-{day:02}'))


def test_rota_missing_a_supervisor_is_not_submitted_on_another_dutys_reason(h):
    """The reason is recorded for leave on 13 October; the unsupervised duty of 5 October still stops review."""
    trainee, supervisor, _, typ = supervised(h)
    start, end = times(13)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(person_id=trainee, department_id=h.seed['department_id'], start=aware(start), end=aware(end),
                              kind='approved_leave', private_reason='Synthetic leave',
                              recorded_by=h.seed['identities']['coordinator']))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    workspace = h.workspace(end='2026-10-18')
    for day, named in ((13, supervisor), (5, None)):
        workspace = staffed(h, workspace, day, typ, [supervisor], trainee, named)
    shifts = h.snapshot(workspace)['shifts']
    reasons = {day: [p['override_reason'] for p in on(shifts, day)['participants'] if p['person_id'] == trainee]
               for day in (5, 13)}
    assert reasons[5] == [None] and all(reasons[13])
    error = h.lifecycle(workspace, 'submit', status=422)['error']
    assert error['code'] == 'VALIDATION_FAILED'
    assert errors(error['details']['findings']) == [('SUPERVISOR_REQUIRED', on(shifts, 5)['id'])]


def reviewed_by_an_earlier_version(h, monkeypatch, workspace, *actions):
    """Take the rota through review under an older engine that still waived every missing supervisor."""
    def lenient(data, **options):
        result = evaluate(data, **options)
        findings = [{**f, 'severity': 'warning', 'detail': {**f['detail'], 'override_applied': True}}
                    if f['code'] == 'SUPERVISOR_REQUIRED' else f for f in result['findings']]
        left = sum(f['severity'] == 'error' for f in findings)
        return {**result, 'findings': findings, 'valid': not left, 'error_count': left,
                'warning_count': sum(f['severity'] == 'warning' for f in findings)}

    with monkeypatch.context() as earlier:
        earlier.setattr(validation, 'ENGINE_VERSION', 'manual-core-earlier')
        earlier.setattr(planning, 'evaluate', lenient)
        for action in actions:
            reply = h.lifecycle(workspace, action, 'approver' if action == 'approve' else 'coordinator')
            workspace = reply['workspace']
    return reply


def test_published_rota_keeps_its_evidence_while_a_change_to_the_trainees_week_needs_the_supervisor(h, monkeypatch):
    trainee, first, second, typ = supervised(h)
    workspace = h.workspace()
    workspace = staffed(h, workspace, 5, typ, [first, second], trainee, None)
    workspace = staffed(h, workspace, 6, typ, [first], trainee, first)
    reply = reviewed_by_an_earlier_version(h, monkeypatch, workspace, 'submit', 'approve', 'publish')
    workspace, publication = reply['workspace'], reply['publication_id']

    def stored():
        with transaction(h.app.state.engine) as db:
            row, issued = db.get(m.Workspace, workspace['id']), db.get(m.Publication, publication)
            return copy.deepcopy((row.status, row.revision, row.validation, issued.validation, issued.snapshot))
    before = stored()
    unsupervised = on(before[4]['shifts'], 5)['id']
    assert before[0] == 'published' and missing(before[3]['findings']) == [(unsupervised, 'warning')]

    # Today's checks name the duty; the issued assessment beside them and the stored rows stay as they were.
    assert missing(evaluate(h.snapshot(workspace))['findings']) == [(unsupervised, 'error')]
    now = h.get('coordinator', f'/api/publications/{publication}/coverage')
    assert missing(now['evaluation']['findings']) == [(unsupervised, 'error')]
    assert now['issued']['valid'] and missing(now['issued']['findings']) == [(unsupervised, 'warning')]
    h.get('coordinator', f'/api/publications/{publication}')
    h.detail(workspace)
    assert stored() == before

    from .test_older_problems_stop import switch_older_problems
    switch_older_problems(h, True)  # the change below leaves the older problem as it is (#4952)
    draft = h.workspace('Follow-up', base=publication)

    def edit(draft, day, change, **extra):
        row = on(h.detail(draft)['shifts'], day)
        people = [{key: p.get(key) for key in ('person_id', 'start', 'end', 'participation', 'supervisor_person_id')}
                  for p in row['participants']]
        return h.command('coordinator', 'shift.update', {
            'workspace_id': draft['id'], 'shift_id': row['id'], 'participants': change(people),
            **{key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end')}, **extra},
            revision=draft['revision'])['workspace']

    def trainee_with(**values):
        return lambda people: [{**p, **values} if p['person_id'] == trainee else p for p in people]

    draft = edit(draft, 6, trainee_with(overtime=True))
    own = on(h.detail(draft)['shifts'], 5)['id']
    refusal = h.lifecycle(draft, 'submit', status=422)['error']
    assert refusal['code'] == 'VALIDATION_FAILED'
    assert errors(refusal['details']['findings']) == [('SUPERVISOR_REQUIRED', own)]

    # A reason on that duty admits it: the trainee is placed there again, with the reason.
    seat = next(p for p in on(h.detail(draft)['shifts'], 5)['participants'] if p['person_id'] == trainee)
    seat = {key: seat.get(key) for key in ('person_id', 'start', 'end', 'participation', 'supervisor_person_id')}
    draft = edit(draft, 5, lambda people: [p for p in people if p['person_id'] != trainee])
    draft = edit(draft, 5, lambda people: [*people, seat], override_reason=REASON)
    check = h.detail(draft)['workspace']['validation']
    assert not errors(check['findings']) and missing(check['findings']) == [(own, 'warning')]

    # So does a named supervisor, and then nothing is left to waive.
    draft = edit(draft, 5, trainee_with(supervisor_person_id=second))
    assert not missing(h.detail(draft)['workspace']['validation']['findings'])
    assert h.lifecycle(draft, 'submit')['workspace']['status'] == 'submitted'


@pytest.mark.parametrize('unsupervised', [False, True], ids=['sound', 'missing-supervisor'])
def test_approval_of_an_earlier_engine_version_does_not_publish(h, monkeypatch, unsupervised):
    trainee, first, _, typ = supervised(h)
    workspace = staffed(h, h.workspace(), 5, typ, [first], trainee, None if unsupervised else first)
    submitted = reviewed_by_an_earlier_version(h, monkeypatch, workspace, 'submit')['workspace']
    # The step before publishing does not take the earlier check over either.
    assert h.lifecycle(submitted, 'approve', 'approver', status=409)['error']['code'] == 'STALE_INPUTS'
    approved = reviewed_by_an_earlier_version(h, monkeypatch, submitted, 'approve')['workspace']
    error = h.lifecycle(approved, 'publish', status=422 if unsupervised else 409)['error']
    if unsupervised:
        assert error['code'] == 'VALIDATION_FAILED' and error['details']['stale_approval']
        assert [code for code, _ in errors(error['details']['findings'])] == ['SUPERVISOR_REQUIRED']
    else:
        assert error['code'] == 'STALE_INPUTS'
    assert not h.get('coordinator', '/api/publications')['publications']


def test_neither_scheduler_offers_a_missing_supervisor_as_a_finished_rota(h):
    trainee, first, second, typ = supervised(h)
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties',
              'comparison': 'target', 'amount': 2}, {'person_id': trainee}, 'advisory')
    workspace = h.workspace()
    for day, named in ((5, None), (6, second)):
        workspace = staffed(h, workspace, day, typ, [first, second], trainee, named)
    kept = h.snapshot(workspace)
    seat = next(p for p in on(kept['shifts'], 6)['participants'] if p['person_id'] == trainee)
    seat.update(override_reason=REASON)
    unsupervised = on(kept['shifts'], 5)['id']
    empty = copy.deepcopy(kept)
    for row in empty['shifts']:
        row['participants'] = [p for p in row['participants'] if p['person_id'] != trainee]

    for generate in (greedy_generate, cp_sat_generate):
        # Placing the trainee: both duties, each with a different named supervisor.
        placed = apply(empty, finished_run(generate, empty, 2))
        check = evaluate(placed)
        assert check['valid'] and not missing(check['findings'])
        assert {p['supervisor_person_id'] for row in placed['shifts'] for p in row['participants']
                if p['person_id'] == trainee} == {first, second}
    # Kept as it stands, the reason on the other duty excuses nothing: greedy says what is left, CP-SAT repairs it.
    result = finished_run(greedy_generate, kept, 0, ends=LEFT_OPEN)
    assert missing(result['issues']) == [(unsupervised, 'error')]
    result = cp_sat_generate(copy.deepcopy(kept), BUDGET['cp_sat'], deterministic=True)
    assert result['status'] == COMPLETE['cp_sat']
    check = evaluate(apply(kept, result))
    assert check['valid'] and not missing(check['findings'])
