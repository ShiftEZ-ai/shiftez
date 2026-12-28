"""Manual absence and exception-allowed overrides require an audited reason, fill open places, and retain audited warnings."""
from datetime import date
import json
import time

import pytest
from sqlalchemy import select

from apps.api import live, models as m
from apps.api.db import transaction
from apps.api.services import planning
from packages.contracts import schemas as s
from packages.domain.time import aware
from tests.engine_runs import LEFT_OPEN, finished_run
from tests.test_event_calendar import event_row
from tests.test_rotation_leave_policy import resident
from tests.test_rule_catalogue_api import approve, line, person, propose
from tests.test_scheduler_performance import _budget

START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
REASON = 'Reviewed absence conflict; arrange cover before submission'


AUDITED_REASONS = [(s.ShiftCreate, 'override_reason'), (s.ShiftEdit, 'override_reason'), (s.SelfApprovalInput, 'reason'),
                   (s.RuleAdjustmentInput, 'reason'), (s.TargetOverrideInput, 'reason'), (s.ExceptionInput, 'reason'),
                   (s.ExceptionBatch, 'reason'), (s.Decision, 'reason'), (s.SeriesOccurrenceCancel, 'reason'),
                   (s.GapAcknowledgement, 'reason'), (s.RotaItemDecision, 'reason')]


@pytest.mark.parametrize('model, field', AUDITED_REASONS, ids=lambda x: getattr(x, '__name__', x))
def test_every_audited_reason_is_the_one_stripped_reason_type(model, field):
    """One contract type: outer spaces are trimmed and at least 3 real characters are required."""
    from typing import Annotated
    from pydantic import TypeAdapter, ValidationError
    info = model.model_fields[field]
    reason = TypeAdapter(Annotated[info.annotation, *info.metadata] if info.metadata else info.annotation)
    assert reason.validate_python('  Covered by the on-call lead  ') == 'Covered by the on-call lead'
    for bad in ('   ', ' ab ', '\t\n'):
        with pytest.raises(ValidationError):
            reason.validate_python(bad)


@pytest.mark.parametrize('starts_on, ends_on, blocked', [
    ('2026-10-05', '2026-10-07', True),   # starts at local midnight inside the session (UTC date is still 4 Oct)
    ('2026-10-01', '2026-10-05', True),   # ends_on is exclusive: away through 4 Oct, the session's first local day
    ('2026-10-01', '2026-10-04', False),  # away through 3 Oct only
])
def test_rotation_admission_matches_the_validator_across_local_midnight(starts_on, ends_on, blocked):
    """A session 22:00-02:00 department-local, sent in UTC, is judged on local dates like the validator."""
    from packages.domain.assignment_override import assignment_reason_allowed
    from packages.domain.validation import rotation_blocks
    data = {'organisation': {'timezone': 'Etc/GMT-2'}, 'rotations': [
        {'person_id': 'p1', 'department_available': False, 'starts_on': starts_on, 'ends_on': ends_on}]}
    start, end = '2026-10-04T20:00:00+00:00', '2026-10-05T00:00:00+00:00'
    finding = {'code': 'EXTERNAL_ROTATION', 'person_id': 'p1', 'start': start, 'end': end}
    assert assignment_reason_allowed(data, finding) is rotation_blocks(data, 'p1', aware(start), aware(end)) is blocked


def payload(h, workspace, shift=None, *, start=START, end=END, people=None, **extra):
    return {'workspace_id': workspace['id'], 'assignment_type_id': h.seed['type'],
            'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
            'start': start, 'end': end, 'participants': [
                {'person_id': pid, 'start': start, 'end': end}
                for pid in (h.seed['people'][:1] if people is None else people)],
            **({'shift_id': shift['id']} if shift else {}), **extra}


def absence(h, kind):
    pid = h.seed['people'][0]
    if kind in {'zero_limit', 'zero_quota', 'zero_hours'}:
        entry = {'zero_limit': 'duties_per_week', 'zero_quota': 'duties_per_month', 'zero_hours': 'hours_per_week'}[kind]
        approve(h, propose(h, entry, [line(who=person(pid),
            numbers={'max': {'value': 0, 'level': 'mandatory'}})])['record'])
        return {'zero_limit': 'MAX_DUTIES', 'zero_quota': 'QUOTA_ABOVE_MAXIMUM', 'zero_hours': 'MAX_HOURS'}[kind]
    if kind == 'event':
        event_row(h, settings={'blocks_duties': True}, audience={'person_ids': [pid]})
        return 'RESTRICTION'
    if kind == 'rotation':
        _, value, _ = resident(h, 'allowed', create=False)
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.Rotation(department_id=h.seed['department_id'], **{**value,
                'starts_on': date(2026, 10, 4), 'ends_on': date(2026, 10, 5)}, department_available=False))
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        return 'EXTERNAL_ROTATION'
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(person_id=pid, department_id=h.seed['department_id'],
            start=aware(START), end=aware(END), kind=kind, private_reason='Never disclose this private reason',
            recorded_by=h.seed['identities']['coordinator']))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    return 'UNAVAILABLE'


def availability(h, person_id, kind, start=START, end=END):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Availability(person_id=person_id, department_id=h.seed['department_id'],
            start=aware(start), end=aware(end), kind=kind, private_reason='Never disclose this private reason',
            recorded_by=h.seed['identities']['coordinator'])
        db.add(row)
        db.flush()
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
        return row.id


def changes(h, workspace):
    with transaction(h.app.state.engine) as db:
        return [(row.id, row.reason) for row in db.scalars(select(m.ChangeSet).where(
            m.ChangeSet.workspace_id == workspace['id']).order_by(m.ChangeSet.created_at, m.ChangeSet.id))]


def test_override_reason_is_context_not_an_editable_session_property():
    assert 'override_reason' not in s.BULK_COLLECTIONS['sessions']['actions']['update']['fields']


@pytest.mark.parametrize('kind,allowed', [('approved_leave', True), ('protected_time', True)])
def test_fill_options_marks_fixed_list_blockers_as_override_allowed(h, kind, allowed):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    absence(h, kind)
    response = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': workspace['id'], 'shift_id': shift['id'], 'expected_revision': workspace['revision']})
    assert response.status_code == 200, response.text
    candidate = next(row for row in response.json()['candidates'] if row['person_id'] == h.seed['people'][0])
    assert candidate['override_allowed'] is allowed, candidate


@pytest.mark.parametrize('kind,expected', [
    ('approved_leave', True), ('protected_time', True), ('rotation', True),
    ('zero_limit', True), ('event', False),
])
def test_fill_override_allowed_matches_shift_update_reason_admission(h, kind, expected):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    absence(h, kind)
    response = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': workspace['id'], 'shift_id': shift['id'], 'expected_revision': workspace['revision']})
    assert response.status_code == 200, response.text
    candidate = next(row for row in response.json()['candidates'] if row['person_id'] == h.seed['people'][0])
    result = h.command('coordinator', 'shift.update', {**payload(h, workspace, shift), 'override_reason': REASON},
                       revision=workspace['revision'], status=200 if expected else 422)
    assert candidate['override_allowed'] is expected
    if expected:
        assert result['shift_id'] == shift['id']


def everything(h):
    """Every row: revisions, history, audit, jobs, mail and notices among them. Only the count of requests may go up."""
    with transaction(h.app.state.engine) as db:
        return {(table.name, repr(row)) for table in m.Base.metadata.sorted_tables if table is not m.RateLimit.__table__
                for row in db.execute(select(table))}


def _never(h, workspace, kind):
    """Something no reason can allow for the first person on the usual session: the rota with it."""
    person = h.seed['people'][0]
    if kind == 'not_eligible':
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.scalars(select(m.Eligibility).where(m.Eligibility.person_id == person)):
                db.delete(row)
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        return h.detail(workspace)['workspace']
    if kind == 'min_rest':
        h.policy({'kind': 'min_rest', 'hours': 24})
        workspace = h.detail(workspace)['workspace']
        return h.shift(workspace, people=[person], start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')['workspace']
    return h.shift(workspace, people=[person], start=START, end=END)['workspace']


@pytest.mark.parametrize('kind, code, words', [
    ('clash', 'TIME_OVERLAP', 'Already working another duty at this time. No reason can allow this. Choose someone else.'),
    ('min_rest', 'MIN_REST', 'Minimum rest would be breached. No reason can allow breaking “Synthetic rule '),
    ('not_eligible', 'NOT_ELIGIBLE', 'Not eligible for this duty. No reason can allow this. Choose someone else.')])
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('how', ['update', 'preview', 'create'])
def test_no_reason_is_asked_for_what_no_reason_can_allow(h, monkeypatch, kind, code, words, how):
    """#4765: the first answer of a save without a reason is the answer a reason would get."""
    person, other = h.seed['people'][:2]
    workspace = _never(h, h.shift(h.workspace(), people=[])['workspace'], kind)
    shift = next(row for row in h.detail(workspace)['shifts'] if not row['participants'])
    availability(h, person, 'approved_leave')
    before = h.detail(workspace)['shifts']
    value = payload(h, workspace, None if how == 'create' else shift)
    kept, told = everything(h), []
    monkeypatch.setattr(live, 'signal', lambda *args, **kwargs: told.append(kwargs))
    if how == 'preview':
        reply = h.client('coordinator').post('/api/planner/preview', json={
            'kind': 'shift.update', 'expected_revision': workspace['revision'], 'payload': value})
        assert reply.status_code == 422, reply.text
        error = reply.json()['error']
    else:
        error = h.command('coordinator', 'shift.create' if how == 'create' else 'shift.update', value,
                          revision=workspace['revision'], status=422)['error']
    assert error['code'] == 'EDIT_INVALID' and error['details']['people'] == [person], error
    assert [f['code'] for f in error['details']['findings']] == [code, 'UNAVAILABLE'], error
    assert error['message'].startswith(words), error
    assert 'fill panel' not in error['message'] and 'Enter a reason' not in error['message']
    # The session was written to be checked. Nothing of it stays, and nobody hears of it.
    assert everything(h) ^ kept == set() and not told
    assert h.detail(workspace)['shifts'] == before
    if how != 'create':
        given = h.command('coordinator', 'shift.update', {**value, 'override_reason': REASON},
                          revision=workspace['revision'], status=422)['error']
        assert given['code'] == 'EDIT_INVALID', given
    # Someone else's clash on a new session never decides about the person who needs a reason.
    if how == 'create' and kind == 'clash':
        day = {'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00'}
        workspace = h.shift(workspace, people=[other], **day)['workspace']
        availability(h, person, 'approved_leave', **day)
        kept = everything(h)
        for _ in range(5):  # each try gives the new session another id, before or after the one it clashes with
            error = h.command('coordinator', 'shift.create', payload(h, workspace, people=[person, other], **day),
                              revision=workspace['revision'], status=422)['error']
            assert error['code'] == 'PERSON_UNAVAILABLE' and 'fill panel' in error['message'], error
        assert everything(h) ^ kept == set()


@pytest.mark.parametrize('kind', ['approved_leave', 'recorded_leave', 'protected_time', 'rotation', 'event', 'zero_limit', 'zero_quota', 'zero_hours'])
@pytest.mark.parametrize('update', [False, True])
def test_new_absent_assignment_requires_reason_and_keeps_blocking_findings(h, kind, update):
    workspace = h.workspace()
    shift = None
    if update:
        workspace = h.shift(workspace, people=[])['workspace']
        shift = h.detail(workspace)['shifts'][0]
    code = absence(h, kind)
    before, history = h.detail(workspace), changes(h, workspace)
    command = 'shift.update' if update else 'shift.create'
    value = payload(h, workspace, shift)
    allowed = kind in {'approved_leave', 'recorded_leave', 'protected_time', 'rotation',
                       'zero_limit', 'zero_quota', 'zero_hours'}
    refused = h.command('coordinator', command, value, revision=workspace['revision'], status=422)
    assert refused['error']['code'] == ('EDIT_INVALID' if kind == 'event' else 'PERSON_UNAVAILABLE')
    if kind.startswith('zero_'):
        assert any(f['code'] == code and f['severity'] == 'error' and f['person_id'] == h.seed['people'][0]
                   for f in refused['error']['details']['findings'])
    if update and code == 'UNAVAILABLE':  # the fill panel has the reason field: say what blocks and ask for it there
        assert refused['error']['message'] == ('Recorded leave or unavailability at this time. '
                                               'Enter a reason to assign them anyway; the conflict stays recorded as an audited warning')
    assert h.detail(workspace) == before and changes(h, workspace) == history
    whitespace = h.command('coordinator', command, {**value, 'override_reason': '   '},
                           revision=workspace['revision'], status=422)
    assert whitespace['error']['code'] == 'SCHEMA_INVALID'
    assert [row['field'] for row in whitespace['error']['details']] == ['override_reason'], whitespace
    if not allowed:
        refused = h.command('coordinator', command, {**value, 'override_reason': REASON},
                            revision=workspace['revision'], status=422)
        assert refused['error']['code'] == 'EDIT_INVALID'
        assert any(row['code'] == code for row in refused['error']['details']['findings'])
        assert h.detail(workspace) == before and changes(h, workspace) == history
        return
    saved = h.command('coordinator', command, {**value, 'override_reason': '  ' + REASON + '  '},
                      revision=workspace['revision'])
    assert (set(changes(h, workspace)) - set(history)).pop()[1] == REASON
    participant = h.detail(saved['workspace'])['shifts'][0]['participants'][0]
    assert participant['override_reason'] == REASON
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Assignment, participant['id']).override_reason == REASON
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == command).order_by(
            m.AuditEvent.created_at.desc(), m.AuditEvent.id.desc())).first()
        assert event.reason == REASON
        assert REASON not in json.dumps(event.detail)
    if kind.startswith('zero_'):
        # Zero-limit catalogue rules with exception_allowed=False remain submission-blocking errors even when placed with a reason.
        assert any(f['code'] == code and f['severity'] == 'error' and f['person_id'] == h.seed['people'][0]
                   for f in saved['validation']['findings']), saved['validation']['findings']
        assert h.lifecycle(saved['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    else:
        assert any(f['code'] == code and f['severity'] == 'warning' and f['person_id'] == h.seed['people'][0]
                   and (f.get('detail') or {}).get('override_applied') is True
                   for f in saved['validation']['findings']), saved['validation']['findings']
        shift_coverage = [row for row in saved['validation']['coverage'] if row['shift_id'] == saved['shift_id']]
        assert shift_coverage and all(row['available_eligible'] == 1 and row['places_open'] == 0 and row['status'] == 'covered'
                                      for row in shift_coverage), shift_coverage
        assert not any(f['code'] == 'COVERAGE_GAP' and f.get('shift_id') == saved['shift_id']
                       for f in saved['validation']['findings'])
        assert h.lifecycle(saved['workspace'], 'submit')['workspace']['status'] == 'submitted'


def test_existing_absent_assignment_can_change_details_or_be_removed_without_another_override(h):
    workspace = h.shift(h.workspace())['workspace']
    shift = h.detail(workspace)['shifts'][0]
    absence(h, 'approved_leave')
    value = payload(h, workspace, shift)
    value['participants'][0]['team_lead'] = True
    saved = h.command('coordinator', 'shift.update', value, revision=workspace['revision'])
    assert any(f['code'] == 'UNAVAILABLE' for f in saved['validation']['findings'])
    assert changes(h, workspace)[-1][1] == 'Edit session'
    removed = h.command('coordinator', 'shift.update', payload(h, saved['workspace'], shift, people=[]),
                        revision=saved['workspace']['revision'])
    assert not any(f['code'] == 'UNAVAILABLE' for f in removed['validation']['findings'])


def test_one_reason_covers_one_blocked_person_and_never_saves_several(h):
    first, second = h.seed['people'][:2]
    workspace = h.workspace()
    availability(h, first, 'approved_leave')
    availability(h, second, 'protected_time')
    refused = h.command('coordinator', 'shift.create',
                        payload(h, workspace, people=[first, second], override_reason=REASON),
                        revision=workspace['revision'], status=422)['error']
    assert refused['code'] == 'PERSON_UNAVAILABLE'
    assert set(refused['details']['people']) == {first, second}
    assert h.detail(workspace)['shifts'] == []

    saved = h.command('coordinator', 'shift.create',
                      payload(h, workspace, people=[first], override_reason=REASON),
                      revision=workspace['revision'])
    saved = h.command('coordinator', 'shift.create',
                      payload(h, saved['workspace'], people=[second], override_reason=REASON),
                      revision=saved['workspace']['revision'])
    assert len(h.detail(saved['workspace'])['shifts']) == 2


def test_reason_must_admit_every_blocker_on_create(h):
    person = h.seed['people'][0]
    workspace = h.workspace()
    external_id = availability(h, person, 'external_commitment', '2026-10-04T08:00:00+02:00',
                                '2026-10-04T09:00:00+02:00')
    availability(h, person, 'protected_time', '2026-10-04T11:00:00+02:00',
                 '2026-10-04T12:00:00+02:00')
    refused = h.command('coordinator', 'shift.create',
                        payload(h, workspace, start=START, end=END, override_reason=REASON),
                        revision=workspace['revision'], status=422)['error']
    assert refused['code'] == 'EDIT_INVALID'
    assert any(row['code'] == 'UNAVAILABLE' and row['person_id'] == person
               for row in refused['details']['findings'])
    assert h.detail(workspace)['shifts'] == []

    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.get(m.Availability, external_id))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    workspace = h.workspace()
    saved = h.command('coordinator', 'shift.create',
                      payload(h, workspace, start=START, end=END, override_reason=REASON),
                      revision=workspace['revision'])
    assert saved['shift_id']


@pytest.mark.parametrize('update', [False, True])
def test_overlapping_admissible_record_never_admits_a_blocking_one(h, update):
    """External commitment 08-10 overlapping protected time 09-11: the reason cannot admit the commitment."""
    person = h.seed['people'][0]
    workspace, shift = h.workspace(), None
    if update:
        workspace = h.shift(workspace, people=[])['workspace']
        shift = h.detail(workspace)['shifts'][0]
    availability(h, person, 'external_commitment', '2026-10-04T08:00:00+02:00', '2026-10-04T10:00:00+02:00')
    availability(h, person, 'protected_time', '2026-10-04T09:00:00+02:00', '2026-10-04T11:00:00+02:00')
    before = h.detail(workspace)
    refused = h.command('coordinator', 'shift.update' if update else 'shift.create',
                        payload(h, workspace, shift, override_reason=REASON),
                        revision=workspace['revision'], status=422)['error']
    assert refused['code'] == 'EDIT_INVALID', refused
    assert refused['message'] == ('Recorded leave or unavailability at this time. '
                                  'This edit introduces a conflict that a manual reason cannot override')
    assert h.detail(workspace)['shifts'] == before['shifts']


@pytest.mark.parametrize('rule, code', [
    ({'kind': 'min_rest', 'hours': 24}, 'MIN_REST'),
    ({'kind': 'forbidden_transition', 'from_type_ids': ['{type}'], 'to_type_ids': ['{type}']}, 'FORBIDDEN_TRANSITION'),
])
def test_manual_create_saves_rest_and_next_day_findings_without_a_reason(h, rule, code):
    """Like a double booking (maintenance ruling a, dev behaviour): a manual create saves with the safety finding,
    which then blocks submission; no reason is asked for or able to admit it."""
    person = h.seed['people'][0]
    h.policy({k: [h.seed['type']] if v == ['{type}'] else v for k, v in rule.items()})
    workspace = h.shift(h.workspace(), people=[person])['workspace']
    saved = h.command('coordinator', 'shift.create',
                      payload(h, workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00'),
                      revision=workspace['revision'])
    assert any(f['code'] == code and f['severity'] == 'error' for f in saved['validation']['findings']), saved
    assert h.lifecycle(saved['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_new_reason_does_not_replace_retained_person_reason(h):
    first, second = h.seed['people'][:2]
    availability(h, first, 'approved_leave')
    availability(h, second, 'protected_time')
    original_reason = 'Original reviewed leave admission'
    new_reason = 'New reviewed protected-time admission'
    workspace = h.workspace()
    saved = h.command('coordinator', 'shift.create',
                      payload(h, workspace, people=[first], override_reason=original_reason),
                      revision=workspace['revision'])
    shift = h.detail(saved['workspace'])['shifts'][0]
    updated = h.command('coordinator', 'shift.update',
                        payload(h, saved['workspace'], shift, people=[first, second], override_reason=new_reason),
                        revision=saved['workspace']['revision'])
    reasons = {row['person_id']: row['override_reason']
               for row in h.detail(updated['workspace'])['shifts'][0]['participants']}
    assert reasons == {first: original_reason, second: new_reason}


def test_override_audit_names_blocker_without_private_reason(h):
    person = h.seed['people'][0]
    workspace = h.workspace()
    availability_id = availability(h, person, 'approved_leave')
    h.command('coordinator', 'shift.create',
              payload(h, workspace, override_reason=REASON), revision=workspace['revision'])
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'shift.create').order_by(
            m.AuditEvent.created_at.desc(), m.AuditEvent.id.desc())).first()
        assert event.reason == REASON  # the typed reason is audited; the blocker ids are in detail
        assert REASON not in json.dumps(event.detail)
        assert {'code': 'UNAVAILABLE', 'person_id': person, 'availability_id': availability_id} in \
            event.detail['assignment_override_blockers']


def one_duty_in_a_row(h, person_id):
    h.policy({'kind': 'max_consecutive_days', 'maximum': 1}, {'person_id': person_id}, exception=True)
    return 'CONSECUTIVE_DAYS'


@pytest.mark.parametrize('kinds', [('approved_leave', 'zero_limit'), ('rotation', 'zero_quota'),
                                   ('protected_time', 'exception'), ('exception', 'zero_quota'),
                                   ('approved_leave', 'rotation', 'zero_hours')], ids='+'.join)
def test_override_audit_names_every_rule_the_panel_showed(h, kinds):
    """#4664: leave, an away rotation or an excepted rule no longer hides the other broken rules from the record."""
    person = h.seed['people'][0]
    workspace = h.shift(h.workspace(), '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[person])['workspace']
    workspace = h.shift(workspace, START, END, people=[])['workspace']
    target = next(row for row in h.detail(workspace)['shifts'] if not row['participants'])
    codes = {one_duty_in_a_row(h, person) if kind == 'exception' else absence(h, kind) for kind in kinds}
    options = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': workspace['id'], 'shift_id': target['id'], 'expected_revision': workspace['revision']}).json()
    shown = next(row for row in options['candidates'] if row['person_id'] == person)
    assert shown['override_allowed'] is True
    assert {f['code'] for f in shown['findings'] if f['severity'] == 'error'} == codes
    h.command('coordinator', 'shift.update', payload(h, workspace, target, override_reason=REASON), revision=workspace['revision'])
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'shift.update').order_by(
            m.AuditEvent.created_at.desc(), m.AuditEvent.id.desc())).first()
        recorded = event.detail['assignment_override_blockers']
    assert {row['code'] for row in recorded} == codes
    assert len(recorded) == len({json.dumps(row, sort_keys=True) for row in recorded})
    # Codes and record ids only, as before: never a rule's or a leave's own words, dates or reason.
    for row in recorded:
        assert row['person_id'] == person
        assert row.keys() - {'code', 'person_id'} == {{'UNAVAILABLE': 'availability_id', 'EXTERNAL_ROTATION': 'rotation_id'}
                                                      .get(row['code'], 'rule_id')}


def test_override_audit_leaves_out_a_rule_that_is_not_broken(h):
    person, other = h.seed['people'][:2]
    workspace = h.shift(h.workspace(), people=[])['workspace']
    availability(h, person, 'approved_leave')
    one_duty_in_a_row(h, person)
    h.policy({'kind': 'max_hours', 'hours': 1, 'window': 'week'}, {'person_id': other})
    target = h.detail(workspace)['shifts'][0]
    h.command('coordinator', 'shift.update', payload(h, workspace, target, override_reason=REASON), revision=workspace['revision'])
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'shift.update').order_by(
            m.AuditEvent.created_at.desc(), m.AuditEvent.id.desc())).first()
        assert [row['code'] for row in event.detail['assignment_override_blockers']] == ['UNAVAILABLE']


def test_a_change_of_several_sessions_breaks_no_rule_on_a_reason_and_records_none(h):
    """A reason sent with a bulk edit admits nobody: the conflict stays an error, so there is no decision to record."""
    person = h.seed['people'][0]
    workspace = h.shift(h.workspace(), START, END, people=[])['workspace']
    workspace = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    absence(h, 'approved_leave')
    absence(h, 'zero_limit')
    shifts = h.detail(workspace)['shifts']
    saved = h.command('coordinator', 'bulk.apply', {'reason': 'Staff both sessions', 'items': [
        {'item_kind': 'shift.update', 'target_id': workspace['id'], 'expected_revision': workspace['revision'],
         'payload': payload(h, workspace, row, start=row['start'], end=row['end'], people=[person], override_reason=REASON)}
        for row in shifts]})
    assert saved['counts']['changed'] == 2
    detail = h.detail(workspace)
    assert [p['override_reason'] for row in detail['shifts'] for p in row['participants']] == [None, None]
    assert {'UNAVAILABLE', 'MAX_DUTIES'} <= {f['code'] for f in detail['workspace']['validation']['findings'] if f['severity'] == 'error'}
    with transaction(h.app.state.engine) as db:
        assert not any('assignment_override_blockers' in (event.detail or {}) for event in db.scalars(select(m.AuditEvent)))


def test_moving_existing_assignment_into_leave_requires_reason(h):
    workspace = h.shift(h.workspace(), start='2026-10-05T08:00:00+02:00',
                        end='2026-10-05T12:00:00+02:00')['workspace']
    shift = h.detail(workspace)['shifts'][0]
    absence(h, 'approved_leave')
    refused = h.command('coordinator', 'shift.update', payload(h, workspace, shift),
                        revision=workspace['revision'], status=422)
    assert refused['error']['code'] == 'PERSON_UNAVAILABLE'


@pytest.mark.parametrize('kind', ['approved_leave', 'protected_time', 'rotation', 'zero_limit', 'zero_quota', 'zero_hours'])
@pytest.mark.parametrize('engine', ['cp_sat', 'greedy'])
def test_automatic_scheduling_never_uses_manual_override(h, kind, engine):
    """No luck: the control proves person 0 is the pick without the absence, so a PASS proves it is read.

    The earlier form (any addition, none of them person 0) also passed on a tree that ignored leave, when the
    solver happened to break a tie towards someone else.
    """
    from packages.domain.cp_sat import generate as cp_generate
    from packages.domain.generation import generate as greedy_generate
    generate = cp_generate if engine == 'cp_sat' else greedy_generate
    pid = h.seed['people'][0]
    workspace = h.shift(h.workspace(), people=[])['workspace']

    def only_person_0(data):
        data['people'] = {pid: data['people'][pid]}
        return data

    control = finished_run(generate, only_person_0(h.snapshot(workspace)), case='without the absence')
    assert [item['participant']['person_id'] for item in control['additions']] == [pid], control
    absence(h, kind)
    if not kind.startswith('zero_'):
        workspace = h.refresh_draft_baseline(workspace)
    finished_run(generate, only_person_0(h.snapshot(workspace)), 0, LEFT_OPEN, 'nobody else to choose')
    result = finished_run(generate, h.snapshot(workspace), case='others to choose')
    assert result['additions'], result
    assert all(item['participant']['person_id'] != pid for item in result['additions'])


@pytest.mark.parametrize('field,value,rule', [
    ('team_lead', True, {'metric': 'lead_turns'}),
    ('overtime', True, {'metric': 'duties', 'overtime': 'only'}),
    ('participation', 'trainee', {'metric': 'duties', 'participation': ['trainee']}),
])
def test_changing_existing_participation_into_a_zero_maximum_needs_reason(h, field, value, rule):
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
              'comparison': 'maximum', 'amount': 0, **rule}, {'person_id': h.seed['people'][0]})
    session = {}
    if value == 'trainee':
        # A trainee needs configured supervision and a qualified supervisor; only the zero maximum may refuse the edit.
        session = {'people': h.seed['people'][:2], 'assignment_type_id': h.configure('assignment_types', {
            'name': 'Supervised zero maximum', 'starts_on': '2020-01-01', 'definition': {'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 1, 'require_pairing': False}}})['record']['id']}
    workspace = h.workspace()
    workspace = h.command('coordinator', 'shift.create', payload(h, workspace, **session),
                          revision=workspace['revision'])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    changed = payload(h, workspace, shift, **session)
    changed['participants'][0][field] = value
    refused = h.command('coordinator', 'shift.update', changed, revision=workspace['revision'], status=422)
    assert refused['error']['code'] == 'PERSON_UNAVAILABLE'
    saved = h.command('coordinator', 'shift.update', {**changed, 'override_reason': REASON},
                      revision=workspace['revision'])
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in saved['validation']['findings'])


@pytest.mark.parametrize('relaxation', ['advisory', 'approved_exception'])
def test_canonical_zero_maximum_relaxations_do_not_need_a_manual_override(h, relaxation):
    policy = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
        'metric': 'duties', 'comparison': 'maximum', 'amount': 0}, {'person_id': h.seed['people'][0]},
        severity='advisory' if relaxation == 'advisory' else 'mandatory', exception=True)
    if relaxation == 'approved_exception':
        exception = h.command('coordinator', 'exception.create', {'policy_id': policy['id'],
            'person_id': h.seed['people'][0], 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
            'reason': 'Reviewed full-block exception'})['record']
        h.command('approver', 'exception.approve', {'reason': 'Independent full-block approval'},
                  exception['id'], exception['revision'])
    workspace = h.workspace()
    saved = h.command('coordinator', 'shift.create', payload(h, workspace), revision=workspace['revision'])
    assert saved['validation']['valid']
    assert h.detail(saved['workspace'])['shifts'][0]['participants'][0]['override_reason'] is None


def test_bulk_session_create_keeps_visible_leave_conflict_without_interactive_override(h):
    from tests.test_bulk_draft_session_creation import creation
    workspace = h.workspace()
    absence(h, 'approved_leave')
    item = creation(h, workspace)
    item['payload']['participants'] = payload(h, workspace)['participants']
    saved = h.command('coordinator', 'bulk.apply', {'items': [item], 'reason': 'Create reviewed sessions'})
    assert saved['counts']['changed'] == 1
    detail = h.detail(workspace)
    assert detail['shifts'][0]['participants'][0]['override_reason'] is None
    assert any(f['code'] == 'UNAVAILABLE' and f['severity'] == 'error'
               for f in detail['workspace']['validation']['findings'])
    assert h.lifecycle(detail['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.detail['batch_id'].as_string() == saved['batch_id'])))
        assert {event.action: event.reason for event in events} == {
            'shift.create': 'Create reviewed sessions', 'bulk.apply': 'Create reviewed sessions'}


def test_override_reason_survives_unrelated_edits_undo_and_publication_without_staff_disclosure(h):
    workspace = h.workspace()
    absence(h, 'approved_leave')
    saved = h.command('coordinator', 'shift.create', payload(h, workspace, override_reason=REASON),
                      revision=workspace['revision'])
    workspace = saved['workspace']
    shift = h.detail(workspace)['shifts'][0]
    edited = h.command('coordinator', 'shift.update', {**payload(h, workspace, shift),
        'location_id': h.seed['locations'][1], 'override_reason': REASON}, revision=workspace['revision'])
    assert h.detail(edited['workspace'])['shifts'][0]['participants'][0]['override_reason'] == REASON
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Restore original reviewed assignment'},
                       workspace['id'], edited['workspace']['revision'])['workspace']
    assert h.detail(undone)['shifts'][0]['participants'][0]['override_reason'] == REASON
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.Availability).where(m.Availability.person_id == h.seed['people'][0])).retracted = True
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Recheck live leave inputs'},
                        undone['id'], undone['revision'])['workspace']
    submitted = h.lifecycle(checked, 'submit')['workspace']
    approved = h.lifecycle(submitted, 'approve', 'approver')['workspace']
    publication = h.lifecycle(approved, 'publish')
    planner = h.get('coordinator', '/api/publications/' + publication['publication_id'])['snapshot']
    assert planner['shifts'][0]['participants'][0]['override_reason'] == REASON
    staff = h.get('staff', '/api/publications/' + publication['publication_id'])['snapshot']
    assert REASON not in str(staff)
    amendment = h.workspace(base=publication['publication_id'])
    assert h.detail(amendment)['shifts'][0]['participants'][0]['override_reason'] == REASON


def test_staff_projection_hides_own_and_paired_override_reasons():
    from apps.api.services.schedule_view import own_and_paired
    people = [{'person_id': 'trainee', 'supervisor_person_id': 'supervisor', 'override_reason': REASON},
              {'person_id': 'supervisor', 'override_reason': 'Private supervisory context'}]
    for person_id in ('trainee', 'supervisor'):
        projected = own_and_paired(people, person_id)
        assert {p['person_id'] for p in projected} == {'trainee', 'supervisor'}
        assert all('override_reason' not in p for p in projected)
    assert all(p['override_reason'] for p in people)


@pytest.fixture
def normal_assignment(h, monkeypatch):
    workspace = h.workspace()
    calls = []
    real = planning.evaluate

    def checked(data, **kwargs):
        calls.append(data)
        return real(data, **kwargs)

    monkeypatch.setattr(planning, 'evaluate', checked)
    started = time.process_time()
    saved = h.command('coordinator', 'shift.create', payload(h, workspace), revision=workspace['revision'])
    elapsed = time.process_time() - started
    return saved, calls, elapsed


def test_normal_assignment_needs_no_override_or_duplicate_evaluation(normal_assignment):
    saved, calls, _ = normal_assignment
    assert saved['validation']['valid'] and len(calls) == 1


@pytest.mark.cpu_budget
def test_normal_assignment_cpu_budget(normal_assignment):
    _, _, elapsed = normal_assignment
    assert elapsed < _budget(2), elapsed


@pytest.mark.parametrize('schema', [s.ShiftCreate, s.ShiftEdit])
@pytest.mark.parametrize('reason', ['', 'ab', 'x' * 501])
def test_override_reason_contract_is_bounded(schema, reason):
    from pydantic import ValidationError
    import uuid
    key = str(uuid.uuid4())
    with pytest.raises(ValidationError):
        schema.model_validate({'workspace_id': key, **({'shift_id': key} if schema is s.ShiftEdit else {}),
            'assignment_type_id': key, 'location_id': key, 'service_ids': [],
            'start': START, 'end': END, 'override_reason': reason})


@pytest.mark.parametrize('kind', ['approved_leave', 'protected_time', 'rotation'])
def test_overridden_absence_clears_open_place_and_preserves_undo_redo(h, kind):
    """Assigning an absent person with an audited override fills the open place, clears COVERAGE_GAP,
    keeps an audited warning, and survives Undo/Redo cleanly."""
    workspace = h.shift(h.workspace(), people=[])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    code = absence(h, kind)
    before = h.detail(workspace)
    before_cov = [row for row in before['workspace']['validation']['coverage'] if row['shift_id'] == shift['id']]
    assert before_cov[0]['places_open'] == 1 and before_cov[0]['available_eligible'] == 0
    assert any(f['code'] == 'COVERAGE_GAP' and f.get('shift_id') == shift['id']
               for f in before['workspace']['validation']['findings'])

    saved = h.command('coordinator', 'shift.update', {**payload(h, workspace, shift), 'override_reason': REASON},
                      revision=workspace['revision'])
    after_cov = [row for row in saved['validation']['coverage'] if row['shift_id'] == shift['id']]
    assert after_cov[0]['available_eligible'] == 1
    assert after_cov[0]['places_filled'] == 1
    assert after_cov[0]['places_open'] == 0
    assert after_cov[0]['status'] == 'covered'
    assert not any(f['code'] == 'COVERAGE_GAP' and f.get('shift_id') == shift['id']
                   for f in saved['validation']['findings'])
    assert any(f['code'] == code and f['severity'] == 'warning' and (f.get('detail') or {}).get('override_applied')
               for f in saved['validation']['findings'])

    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Undo audited absence override'},
                       workspace['id'], saved['workspace']['revision'])['workspace']
    undone_cov = [row for row in h.detail(undone)['workspace']['validation']['coverage'] if row['shift_id'] == shift['id']]
    assert undone_cov[0]['places_open'] == 1 and undone_cov[0]['available_eligible'] == 0

    redone = h.command('coordinator', 'workspace.redo', {'reason': 'Redo audited absence override'},
                       workspace['id'], undone['revision'])['workspace']
    redone_detail = h.detail(redone)
    assert redone_detail['shifts'][0]['participants'][0]['override_reason'] == REASON
    redone_cov = [row for row in redone_detail['workspace']['validation']['coverage'] if row['shift_id'] == shift['id']]
    assert redone_cov[0]['places_open'] == 0 and redone_cov[0]['available_eligible'] == 1
    assert any(f['code'] == code and f['severity'] == 'warning'
               for f in redone_detail['workspace']['validation']['findings'])


@pytest.mark.parametrize('rule, code, second_start, second_end', [
    ({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, 'MAX_DUTIES',
     '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'),
    ({'kind': 'max_hours', 'hours': 4, 'window': 'week'}, 'MAX_HOURS',
     '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'),
    ({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
      'metric': 'duties', 'comparison': 'maximum', 'amount': 1}, 'QUOTA_ABOVE_MAXIMUM',
     '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'),
    ({'kind': 'max_consecutive_days', 'maximum': 1}, 'CONSECUTIVE_DAYS',
     '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'),
])
@pytest.mark.parametrize('exception_allowed', [False, True], ids=['exception-disallowed', 'exception-allowed'])
def test_policy_exception_allowed_gates_non_safety_manual_overrides(
    h, rule, code, second_start, second_end, exception_allowed,
):
    """Non-safety mandatory policies honour PolicyDefinition.exception_allowed in fill-options and shift save."""
    pid = h.seed['people'][0]
    policy = h.policy(rule, {'person_id': pid}, severity='mandatory', exception=exception_allowed)
    workspace = h.shift(h.workspace(), START, END, people=[pid])['workspace']
    workspace = h.shift(workspace, second_start, second_end, people=[])['workspace']
    target = next(row for row in h.detail(workspace)['shifts'] if not row['participants'])

    opts = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': workspace['id'], 'shift_id': target['id'], 'expected_revision': workspace['revision']})
    assert opts.status_code == 200, opts.text
    candidate = next(row for row in opts.json()['candidates'] if row['person_id'] == pid)
    assert candidate['status'] == 'blocked'
    assert any(f['code'] == code and f['rule_id'] == policy['id'] for f in candidate['findings'])
    assert candidate['override_allowed'] is exception_allowed

    edit = payload(h, workspace, target, start=second_start, end=second_end, people=[pid])
    if not exception_allowed:
        refused = h.command('coordinator', 'shift.update', {**edit, 'override_reason': REASON},
                            revision=workspace['revision'], status=422)['error']
        assert refused['code'] == 'EDIT_INVALID'
        assert any(f['code'] == code for f in refused['details']['findings'])
        return

    # exception_allowed=True: requires explicit override_reason, audits it, downgrades finding to warning.
    needs_reason = h.command('coordinator', 'shift.update', edit, revision=workspace['revision'], status=422)['error']
    assert needs_reason['code'] == 'PERSON_UNAVAILABLE'
    saved = h.command('coordinator', 'shift.update', {**edit, 'override_reason': REASON},
                      revision=workspace['revision'])
    saved_shift = next(row for row in h.detail(saved['workspace'])['shifts'] if row['id'] == target['id'])
    assert saved_shift['participants'][0]['override_reason'] == REASON
    assert any(f['code'] == code and f['severity'] == 'warning' and (f.get('detail') or {}).get('override_applied')
               for f in saved['validation']['findings']), saved['validation']['findings']
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'shift.update').order_by(
            m.AuditEvent.created_at.desc(), m.AuditEvent.id.desc())).first()
        assert event.reason == REASON
        assert any(b['code'] == code and b['person_id'] == pid and b.get('rule_id') == policy['id']
                   for b in event.detail['assignment_override_blockers'])

    # Adding another shift for the same person without a fresh override_reason still requires a reason.
    third_start, third_end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    workspace = h.shift(saved['workspace'], third_start, third_end, people=[])['workspace']
    third = next(row for row in h.detail(workspace)['shifts'] if not row['participants'])
    third_edit = payload(h, workspace, third, start=third_start, end=third_end, people=[pid])
    refused_third = h.command('coordinator', 'shift.update', third_edit, revision=workspace['revision'], status=422)['error']
    assert refused_third['code'] == 'PERSON_UNAVAILABLE'

    # The audited override from shift 2 does not block submission on its own (shift 3 was not saved).
    assert h.lifecycle(saved['workspace'], 'submit', status=409)['error']['code'] == 'STALE_REVISION'
    # Remove empty third shift and verify submission succeeds with the audited warning.
    workspace = h.command('coordinator', 'shift.action', {
        'workspace_id': workspace['id'], 'shift_ids': [third['id']], 'action': 'cancel',
        'reason': 'Close spare session'}, revision=workspace['revision'])['workspace']
    assert h.lifecycle(workspace, 'submit')['workspace']['status'] == 'submitted'


@pytest.mark.parametrize('rule, code', [
    ({'kind': 'min_rest', 'hours': 24}, 'MIN_REST'),
    ({'kind': 'forbidden_transition', 'from_type_ids': ['{type}'], 'to_type_ids': ['{type}']}, 'FORBIDDEN_TRANSITION'),
    ({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': ['{type}'], 'maximum': 1}, 'CONSECUTIVE_DUTY_DAYS'),
    ({'kind': 'rest_after_duty_run', 'assignment_type_ids': ['{type}'], 'run_days': 1, 'hours': 48}, 'REST_AFTER_DUTY_RUN'),
    ({'kind': 'restriction', 'weekdays': [0]}, 'RESTRICTION'),
])
def test_hard_safety_rules_are_never_overrideable_even_with_forged_exception_flag(h, rule, code):
    """Hard safety kinds in ALWAYS_MANDATORY_KINDS remain strictly non-overrideable even if exception_allowed is forged."""
    from packages.domain.assignment_override import assignment_override_allowed, assignment_reason_allowed

    pid = h.seed['people'][0]
    resolved_rule = {k: [h.seed['type']] if v == ['{type}'] else v for k, v in rule.items()}
    policy = h.policy(resolved_rule, {'person_id': pid})
    # Forge exception_allowed=True directly in storage to prove defence-in-depth rejects it at every layer.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy['id'])
        row.definition = {**row.definition, 'exception_allowed': True}
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    second_day = '2026-10-06' if code == 'REST_AFTER_DUTY_RUN' else '2026-10-05'
    second_start, second_end = f'{second_day}T08:00:00+02:00', f'{second_day}T12:00:00+02:00'
    workspace = h.shift(h.workspace(), START, END, people=[pid])['workspace']
    workspace = h.shift(workspace, second_start, second_end, people=[])['workspace']
    target = next(row for row in h.detail(workspace)['shifts'] if not row['participants'])

    # Domain helper strictly refuses even with forged flag.
    snap = h.snapshot(workspace)
    probe = {'code': code, 'severity': 'error', 'person_id': pid,
             'start': second_start, 'end': second_end, 'rule_id': policy['id']}
    assert assignment_reason_allowed(snap, probe) is False
    assert assignment_override_allowed(snap, probe) is False

    # Fill-options marks override_allowed=False and shift.update with override_reason is refused with EDIT_INVALID.
    opts = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': workspace['id'], 'shift_id': target['id'], 'expected_revision': workspace['revision']})
    assert opts.status_code == 200, opts.text
    candidate = next(row for row in opts.json()['candidates'] if row['person_id'] == pid)
    assert candidate['status'] == 'blocked' and candidate['override_allowed'] is False
    refused = h.command('coordinator', 'shift.update',
                        {**payload(h, workspace, target, start=second_start, end=second_end, people=[pid]),
                         'override_reason': REASON},
                        revision=workspace['revision'], status=422)['error']
    assert refused['code'] == 'EDIT_INVALID'
    assert any(f['code'] == code for f in refused['details']['findings'])


def test_availability_override_respects_person_rows_source_lengths():
    """Appending availability rows after _person_rows indexing falls back to scanning data['availability']."""
    from packages.domain.assignment_override import assignment_reason_allowed, availability_rows_overrideable
    from packages.domain.validation import index_person_rows

    pid = 'person-1'
    data = {
        'availability': [],
        'memberships': [], 'grants': [], 'eligibilities': [],
        'rotations': [], 'programme_memberships': [], 'mentorships': [],
    }
    data['_person_rows'] = index_person_rows(data)
    data['availability'].append({
        'id': 'appended-leave', 'person_id': pid, 'kind': 'recorded_leave',
        'start': START, 'end': END,
    })
    finding = {'code': 'UNAVAILABLE', 'severity': 'error', 'person_id': pid,
               'start': START, 'end': END, 'availability_id': 'appended-leave'}
    assert availability_rows_overrideable(data, pid, START, END, require_match=True, availability_id='appended-leave')
    assert assignment_reason_allowed(data, finding) is True

    # Appending a non-overrideable external commitment must also be seen and refuse override.
    data['availability'].append({
        'id': 'appended-ext', 'person_id': pid, 'kind': 'external_commitment',
        'start': START, 'end': END,
    })
    assert availability_rows_overrideable(data, pid, START, END, require_match=True) is False
    assert assignment_reason_allowed(data, finding) is False
