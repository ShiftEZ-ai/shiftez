"""Replacing one person of a draft session by another: what the page is told, what the preview says and what the save does.

Each case asks the three places a planner meets in turn: the panel's list (fill-options with the seat to replace), the
command preview and the saved command. They have to agree on what the replacement itself adds, and on nothing else.
"""
from datetime import datetime

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import planning
from apps.worker.main import process_one
from packages.contracts.schemas import ParticipantInput, ShiftInput
from packages.domain.validation import finding_observations
from tests.conftest import ROLES
from tests.test_assignment_override_reason import availability
from tests.test_be18_command_latency import worker_up
from tests.test_fill_options import options

REASON = 'Reviewed with the department; nobody else is free'
SUNDAY, MONDAY, TUESDAY, WEDNESDAY, THURSDAY, FRIDAY, SATURDAY = range(4, 11)
WEEKLY = {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}
# An administrator holds every department power, the coordinator's too; nobody else changes a draft.
OTHERS = sorted(set(ROLES) - {'coordinator', 'admin'})
# Without a worker a save checks the whole rota before it answers; with one, as in a running installation, it checks the
# edit and leaves the rest.
SAVES = pytest.mark.parametrize('later', [False, True], ids=['checked-at-once', 'checked-later'])


def rota(h, *duties):
    """A draft with one session per (day, people[, location[, start, end]]), and its sessions in that order."""
    w, ids = h.workspace(), []
    for day, people, *rest in duties:
        location, start, end = [*rest, *(0, '08:00', '12:00')[len(rest):]]
        added = h.shift(w, f'2026-10-{day:02d}T{start}:00+02:00', f'2026-10-{day:02d}T{end}:00+02:00',
                        people=people, location=location)
        w = added['workspace']
        ids.append(added['shift_id'])
    return w, ids


def session(h, w, shift_id):
    return next(row for row in h.detail(w)['shifts'] if row['id'] == shift_id)


def seat_of(shift, person):
    return next(p for p in shift['participants'] if p['person_id'] == person)


def replacing(w, shift, old, new, reason=None, **seat):
    """The page's command: everyone else as they are, and the new person in the old one's times, with no role chosen."""
    kept = [{key: p[key] for key in ParticipantInput.model_fields} for p in shift['participants'] if p['person_id'] != old]
    leaving = seat_of(shift, old)
    joining = {**{key: leaving[key] for key in ('start', 'end', 'overtime', 'segments')},
               'person_id': new, **seat}
    return {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': {
        **{key: shift[key] for key in ShiftInput.model_fields}, 'workspace_id': w['id'], 'shift_id': shift['id'],
        'participants': [*kept, joining], **({'override_reason': reason} if reason else {})}}


def listed(h, w, shift, old, new):
    """The new person's row in the panel's list, and the stamp a save from that list carries."""
    result = options(h, w, shift['id'], replace_assignment_id=seat_of(shift, old)['id'])
    return next(row for row in result['candidates'] if row['person_id'] == new), result


def preview(h, command, status=200, role='coordinator'):
    reply = h.client(role).post('/api/planner/preview', json=command)
    assert reply.status_code == status, reply.text
    return reply.json()


def save(h, command, status=200, role='coordinator', fingerprint=None):
    return h.command(role, command['kind'], command['payload'], revision=command['expected_revision'], status=status,
                     expected_fingerprint=fingerprint)


def names(findings):
    return {(f['code'], f['severity'], f.get('rule_id'), f.get('person_id')) for f in findings}


def told(row):
    """What a row of the panel's list says; a finding about the listed person names nobody."""
    return names({'person_id': row['person_id'], **f} for f in row['findings'])


def full_check(h, w):
    """Every finding of the whole rota, worked out afresh from what is stored."""
    with transaction(h.app.state.engine) as db:
        return planning.revalidate(db, db.get(m.Workspace, w['id']), store=False)


def refused_alike(h, command, code, status=422, role='coordinator'):
    """The preview and the save refuse with the same code, and the rota stays as it was."""
    w = {'id': command['payload']['workspace_id']}
    before = h.detail(w)
    said, saved = preview(h, command, status, role)['error'], save(h, command, status, role)['error']
    assert said['code'] == saved['code'] == code, (said, saved)
    assert h.detail(w) == before
    return said, saved


@SAVES
def test_a_new_person_who_only_adds_a_warning_is_named_before_and_needs_no_reason(h, later):
    old, new, _ = h.seed['people']
    w, (target, _) = rota(h, (MONDAY, [old]), (TUESDAY, [new]))
    rule = h.policy(WEEKLY, {'person_id': new}, severity='advisory')
    w = h.refresh_draft_baseline(w)  # advice reaches an existing draft only when its inputs are taken over
    if later:
        worker_up(h)
    shift, warning = session(h, w, target), ('MAX_DUTIES', 'warning', rule['id'], new)
    row, result = listed(h, w, shift, old, new)
    assert (row['status'], told(row)) == ('warn', {warning})
    assert row['findings'][0]['message']

    command = replacing(w, shift, old, new)
    trial = preview(h, command)
    assert warning in names(trial['validation']['findings'])
    assert session(h, w, target) == shift, 'a preview saves nothing'

    # The list's stamp and the preview's are one binding: both saw the same rota and the same rules.
    assert result['assignment_stamp'] == trial['source_fingerprint']
    saved = save(h, command, fingerprint=result['assignment_stamp'])['workspace']
    [seat] = session(h, saved, target)['participants']
    assert (seat['person_id'], seat['override_reason']) == (new, None)
    if later:
        assert process_one(h.app.state.engine)
    check = h.detail(saved)['workspace']['validation']
    assert not check.get('scope') and warning in names(check['findings'])


@SAVES
@pytest.mark.parametrize('kind', ['leave', 'rule with exceptions'])
def test_a_new_violation_a_reason_may_admit_is_refused_until_somebody_gives_one(h, kind, later):
    old, new, colleague = h.seed['people']
    w, (target, _) = rota(h, (MONDAY, [old, colleague]), (TUESDAY, [new]))
    if kind == 'leave':
        availability(h, new, 'approved_leave', '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
        code = 'UNAVAILABLE'
    else:
        h.policy(WEEKLY, {'person_id': new}, exception=True)
        code = 'MAX_DUTIES'
    if later:
        worker_up(h)
    shift = session(h, w, target)
    # The page knows before anything is pressed: this person needs a reason, and one can be given.
    row, result = listed(h, w, shift, old, new)
    assert (row['status'], row['override_allowed']) == ('blocked', True)
    assert {(said, who) for said, _, _, who in told(row)} == {(code, new)}

    for refusal in refused_alike(h, replacing(w, shift, old, new), 'PERSON_UNAVAILABLE'):
        assert refusal['details']['people'] == [new]
        assert {f['code'] for f in refusal['details']['findings']} == {code}
    # A reason counts only from somebody who may change the draft.
    refused_alike(h, replacing(w, shift, old, new), 'PERSON_UNAVAILABLE', role='admin')
    command = replacing(w, shift, old, new, REASON)
    for role in OTHERS:
        refused_alike(h, command, 'FORBIDDEN', 403, role)
    preview(h, command, role='admin')

    trial = preview(h, command)
    assert (code, new) in {(f['code'], f['person_id']) for f in trial['validation']['findings']}
    saved = save(h, command, fingerprint=result['assignment_stamp'])['workspace']
    after = session(h, saved, target)
    assert {p['person_id']: p['override_reason'] for p in after['participants']} == {colleague: None, new: REASON}
    assert seat_of(after, colleague) == seat_of(shift, colleague)

    # One step back brings the old person back as they were, and the reason goes with the person it was given for.
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Take the replacement back'}, w['id'], saved['revision'])
    assert session(h, undone['workspace'], target)['participants'] == shift['participants']


@pytest.mark.parametrize('whose', ['somebody else', 'a colleague on the session', 'the new person elsewhere', 'the old person'])
def test_a_violation_that_was_there_before_neither_stops_nor_is_blamed_on_the_new_person(h, whose):
    old, new, third = h.seed['people']
    if whose in ('somebody else', 'the new person elsewhere'):
        # Ten hours between two duties, days away from the session; the rule comes after the bookings.
        person = third if whose == 'somebody else' else new
        w, (target, *_) = rota(h, (MONDAY, [old]), (THURSDAY, [person], 0, '18:00', '22:00'), (FRIDAY, [person]))
        rule = h.policy({'kind': 'min_rest', 'hours': 12}, {'person_id': person})
        known = ('MIN_REST', 'error', rule['id'], person)
    else:
        person = third if whose == 'a colleague on the session' else old
        w, (target,) = rota(h, (MONDAY, [old] if person == old else [old, third]))
        availability(h, person, 'approved_leave', '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
        known = ('UNAVAILABLE', 'error', None, person)
    worker_up(h)
    before = names(full_check(h, w)['findings'])
    assert known in before

    shift = session(h, w, target)
    row, result = listed(h, w, shift, old, new)
    assert (row['status'], row['findings']) == ('ok', [])
    command = replacing(w, shift, old, new)
    trial = names(preview(h, command)['validation']['findings'])
    assert not {f for f in trial if f[1] == 'error'} - before
    saved = save(h, command, fingerprint=result['assignment_stamp'])['workspace']
    after = session(h, saved, target)
    assert seat_of(after, new)['override_reason'] is None and old not in {p['person_id'] for p in after['participants']}
    # Nothing new, and what was wrong is still said, unless it left with the old person.
    assert names(full_check(h, saved)['findings']) == before - ({known} if whose == 'the old person' else set())


HARD = {
    'rest': ({'kind': 'min_rest', 'hours': 24}, MONDAY, 'MIN_REST'),
    'next day': ({'kind': 'forbidden_transition', 'from_type_ids': ['{type}'], 'to_type_ids': ['{type}']}, MONDAY,
                 'FORBIDDEN_TRANSITION'),
    'days in a row': ({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': ['{type}'], 'maximum': 1}, MONDAY,
                      'CONSECUTIVE_DUTY_DAYS'),
    'rest after a run': ({'kind': 'rest_after_duty_run', 'assignment_type_ids': ['{type}'], 'run_days': 1, 'hours': 48},
                         TUESDAY, 'REST_AFTER_DUTY_RUN'),
    'restriction': ({'kind': 'restriction', 'weekdays': [0]}, MONDAY, 'RESTRICTION'),
    'two places at once': (None, SUNDAY, 'TIME_OVERLAP'),
}


@pytest.mark.parametrize('kind, later', [*(pytest.param(kind, True, id=kind) for kind in HARD),
                                         pytest.param('rest', False, id='rest-checked-at-once')])
def test_a_violation_no_reason_admits_is_refused_with_and_without_one_for_every_role(h, kind, later):
    rule, day, code = HARD[kind]
    old, new, _ = h.seed['people']
    w, (_, target) = rota(h, (SUNDAY, [new], 1), (day, [old]))
    if rule:
        rule = h.policy({key: [h.seed['type']] if value == ['{type}'] else value for key, value in rule.items()},
                        {'person_id': new})
        with transaction(h.app.state.engine, write=True) as db:  # as if somebody had stored the permission all the same
            stored = db.get(m.Policy, rule['id'])
            stored.definition = {**stored.definition, 'exception_allowed': True}
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    if later:
        worker_up(h)
    shift = session(h, w, target)
    row, result = listed(h, w, shift, old, new)
    assert (row['status'], row['override_allowed'], row['findings'][0]['code']) == ('blocked', False, code)
    for reason in (None, REASON):
        command = replacing(w, shift, old, new, reason)
        for role in ('coordinator', 'admin'):
            for refusal in refused_alike(h, command, 'EDIT_INVALID', role=role):
                assert code in {f['code'] for f in refusal['details']['findings']}
        assert save(h, command, 422, fingerprint=result['assignment_stamp'])['error']['code'] == 'EDIT_INVALID'
        for role in OTHERS if kind == 'rest' else ():  # turned away before any rule is looked at
            refused_alike(h, command, 'FORBIDDEN', 403, role)
    assert session(h, w, target) == shift


@pytest.mark.parametrize('change, code', [('a rule', 'STALE_PREVIEW'), ('leave', 'STALE_PREVIEW'), ('the rota', 'STALE_PREVIEW')])
def test_a_change_between_the_preview_and_the_save_refuses_the_whole_replacement(h, change, code):
    old, new, third = h.seed['people']
    w, (target, other) = rota(h, (MONDAY, [old]), (WEDNESDAY, [third]))
    worker_up(h)
    shift = session(h, w, target)
    _, result = listed(h, w, shift, old, new)
    command = replacing(w, shift, old, new)
    seen = preview(h, command)
    assert seen['source_revision'] == w['revision'] == result['workspace_revision']
    assert seen['source_fingerprint'] == result['assignment_stamp']
    [impact] = seen['impact']['changes']
    assert (impact['before_id'], impact['fields']) == (target, ['participants'])

    # Each of these would change what the preview said about somebody.
    if change == 'a rule':
        h.policy({'kind': 'restriction', 'weekdays': [0]}, {'person_id': new})
    elif change == 'leave':
        availability(h, new, 'approved_leave', '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    else:
        save(h, replacing(w, session(h, w, other), third, new))
    before = h.detail(w)
    refused = save(h, command, 409, fingerprint=seen['source_fingerprint'])['error']
    assert refused['code'] == code
    if change == 'the rota':
        assert save(h, command, 409)['error']['code'] == 'STALE_REVISION'
    assert h.detail(w) == before and session(h, w, target) == shift


@SAVES
def test_taking_one_person_off_and_putting_the_other_on_is_one_step_there_and_back(h, monkeypatch, later):
    old, new, colleague = h.seed['people']
    w, (target,) = rota(h, (MONDAY, [old, colleague]))
    if later:
        worker_up(h)
    before = h.detail(w)
    shift = session(h, w, target)
    command, seen = replacing(w, shift, old, new), []

    def fails(db, *args, **kwargs):
        # The new person is already written in place of the old one here; the save ends before it is recorded.
        rows = db.query(m.Assignment.person_id).filter(m.Assignment.shift_id == target)
        seen.append({person for person, in rows})
        raise Problem(409, 'SYNTHETIC_STOP', 'The save stops here')

    with monkeypatch.context() as patch:
        patch.setattr(planning, 'changed', fails)
        assert save(h, command, 409)['error']['code'] == 'SYNTHETIC_STOP'
    assert seen and all(people == {new, colleague} for people in seen)
    assert h.detail(w) == before

    saved = save(h, command)['workspace']
    assert saved['revision'] == w['revision'] + 1
    assert {p['person_id'] for p in session(h, saved, target)['participants']} == {new, colleague}
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Take the replacement back'}, w['id'], saved['revision'])
    assert session(h, undone['workspace'], target)['participants'] == shift['participants']


@SAVES
@pytest.mark.parametrize('severity', ['advisory', 'mandatory'])
def test_what_gets_better_for_the_old_person_never_pays_for_what_gets_worse_for_the_new_one(h, severity, later):
    """Both are over the same weekly limit already: the replacement takes one duty from the one and gives it to the other."""
    old, new, _ = h.seed['people']
    w, (target, *_) = rota(h, (MONDAY, [old]), (TUESDAY, [old]), (WEDNESDAY, [old]), (THURSDAY, [new]), (FRIDAY, [new]))
    rule = h.policy(WEEKLY, severity=severity, exception=severity == 'mandatory')
    w = h.refresh_draft_baseline(w)
    if later:
        worker_up(h)

    def duties(w):
        return {f['person_id']: max(o['detail']['actual'] for o in finding_observations(full_check(h, w))
                                    if o['code'] == 'MAX_DUTIES' and o['person_id'] == f['person_id'])
                for f in full_check(h, w)['findings'] if f['code'] == 'MAX_DUTIES'}

    assert duties(w) == {old: 3, new: 2}
    shift = session(h, w, target)
    row, _ = listed(h, w, shift, old, new)
    assert told(row) == {('MAX_DUTIES', 'error' if severity == 'mandatory' else 'warning', rule['id'], new)}
    assert (row['status'], row['override_allowed']) == (('blocked', True) if severity == 'mandatory' else ('warn', True))
    reason = None
    if severity == 'mandatory':
        for refusal in refused_alike(h, replacing(w, shift, old, new), 'PERSON_UNAVAILABLE'):
            assert {f['person_id'] for f in refusal['details']['findings']} == {new}
        reason = REASON
    command = replacing(w, shift, old, new, reason)
    preview(h, command)
    saved = save(h, command)['workspace']
    assert seat_of(session(h, saved, target), new)['override_reason'] == reason
    assert duties(saved) == {old: 2, new: 3}


def test_somebody_already_on_the_session_cannot_take_a_second_place_on_it(h):
    old, new, _ = h.seed['people']
    w, (target,) = rota(h, (MONDAY, [old, new]))
    shift = session(h, w, target)
    result = options(h, w, target, replace_assignment_id=seat_of(shift, old)['id'])
    assert new not in {row['person_id'] for row in result['candidates'] if row['status'] != 'blocked' or row['override_allowed']}
    for reason in (None, REASON):
        refused_alike(h, replacing(w, shift, old, new, reason), 'SCHEMA_INVALID')


def test_a_part_time_place_is_taken_over_with_its_own_hours(h):
    """The old person is away from the session for an hour, and so is whoever takes the place. The hour is no free hour.
    The overtime was the old person's own, on a duty that is no extra cover: it does not come along."""
    old, new, colleague = h.seed['people']
    day = '2026-10-05T{}:00+02:00'.format
    parts = [{'start': day('08:00'), 'end': day('09:30')}, {'start': day('10:30'), 'end': day('12:00')}]
    place = {'person_id': old, 'start': day('08:00'), 'end': day('12:00'), 'segments': parts, 'overtime': True}
    w, (target,) = rota(h, (MONDAY, [place, colleague]))
    worker_up(h)
    shift = session(h, w, target)
    row, result = listed(h, w, shift, old, new)

    def instants(rows):
        return [tuple(datetime.fromisoformat(part[key]) for key in ('start', 'end')) for part in rows]
    assert (row['status'], row['findings']) == ('ok', [])
    assert instants(result['slot']['segments']) == instants(parts) and result['slot']['overtime'] is False

    command = replacing(w, shift, old, new, **result['slot'])
    preview(h, command)
    saved = save(h, command, fingerprint=result['assignment_stamp'])['workspace']
    after = session(h, saved, target)
    assert instants(seat_of(after, new)['segments']) == instants(parts) and seat_of(after, new)['overtime'] is False
    assert seat_of(after, colleague) == seat_of(shift, colleague)

    # Back again, and now the new person works elsewhere in exactly that hour: still two duties at once.
    w = h.command('coordinator', 'workspace.undo', {'reason': 'Take the replacement back'}, w['id'], saved['revision'])['workspace']
    w = h.shift(w, day('09:30'), day('10:30'), people=[new], location=1)['workspace']
    shift = session(h, w, target)
    row, _ = listed(h, w, shift, old, new)
    assert (row['status'], row['override_allowed'], row['findings'][0]['code']) == ('blocked', False, 'TIME_OVERLAP')
    refused_alike(h, replacing(w, shift, old, new), 'EDIT_INVALID')
