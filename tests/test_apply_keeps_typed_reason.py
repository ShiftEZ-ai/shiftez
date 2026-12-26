"""Apply stores the reason of a kept duty whose supervisor Auto-schedule changed (#4934).

The run leaves a kept duty with a typed reason out of a limit. The stored rota meets that limit only while the reason stays.
Each case goes through the real run, Apply, and a new check of what the database holds.
"""
from copy import deepcopy
from dataclasses import replace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.main import create_app
from packages.domain.assignment_override import retained_override_reason
from packages.domain.proposal_reconciliation import overlay
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.test_generation_apply_scale import completed_proposal
from tests.test_series_reconciliation import amend_template, edit, materialise, reconcile, template

REASON = 'Synthetic assignment for independent validation'  # the reason `h.shift` types when a place needs one
BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
OPEN, KEPT, LATER = ('2026-10-05', '06:00', '09:00'), ('2026-10-05', '09:30', '12:30'), ('2026-10-08', '06:00', '09:00')


def supervised(h, minimum=3):
    """A duty type for one trainee beside both supervisors."""
    trainee, first, second = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': h.seed['trainee_category'],
                                                   'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': minimum, 'maximum': 3}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1}}})['record']['id']
    return trainee, first, second, typ


def attach(h, trainee, mentor, typ):
    h.configure('mentorships', {'person_id': trainee, 'mentor_id': mentor, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                                'strength': 'required', 'assignment_type_ids': [typ]}, role='coordinator')


def one_duty_each(h, trainee):
    """At most one duty a week with each supervisor; exceptions are allowed."""
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor'}, {'person_id': trainee},
             exception=True)


def add_session(h, workspace, when, typ, supervisors, trainee=None, named=None):
    day, start, end = when
    start, end = f'{day}T{start}:00+02:00', f'{day}T{end}:00+02:00'
    people = [{'person_id': pid, 'start': start, 'end': end, 'participation': 'supervisor'} for pid in supervisors]
    if trainee:
        people.append({'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee',
                       'supervisor_person_id': named})
    return h.shift(workspace, start=start, end=end, typ=typ, people=people)['workspace']


def store_reason(h, workspace, when, person, reason=REASON):
    """A reason typed when this duty was still over a limit or during leave."""
    with transaction(h.app.state.engine, write=True) as db:
        shift = next(row for row in db.query(m.Shift).filter_by(workspace_id=workspace['id'])
                     if aware(row.start) == aware(f'{when[0]}T{when[1]}:00+02:00'))
        db.query(m.Assignment).filter_by(shift_id=shift.id, person_id=person).one().override_reason = reason
        row = db.get(m.Workspace, workspace['id'])
        row.content_revision += 1
        row.revision += 1
    return h.detail(workspace)['workspace']


def finished(h, workspace, engine):
    """The proposal of a real run in the worker, in the default fill-gaps mode."""
    if h.settings.generation_engine != engine:
        h.app.state.engine.dispose()
        for client in h.clients.values():
            client.close()
        h.clients.clear()
        h.settings = replace(h.settings, generation_engine=engine)
        h.app = create_app(h.settings)
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                    revision=workspace['revision'])['job']
    assert h.process_jobs()
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.status == 'succeeded', (row.status, row.error)
        assert row.result['status'] in {'candidate_feasible', 'candidate_with_gaps'}, row.result
        return job['id'], deepcopy(row.result)


def apply(h, workspace, job_id, **selected):
    return h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job_id,
        'reason': 'Apply synthetic proposal', **selected}, revision=workspace['revision'])


def applied_whole(h, workspace, job_id, result):
    """Apply takes every change of the run, and its reply already checked the rota that is now stored."""
    reply = apply(h, workspace, job_id)
    receipt = reply['reconciliation']
    assert (receipt['status'], receipt['conflicting_placements']) == ('applied', [])
    for kind in ('addition', 'removal'):
        assert receipt[f'{kind}_indexes'] == list(range(len(result[f'{kind}s'])))
    assert stored_errors(h, workspace) == []
    assert reply['workspace']['validation']['error_count'] == 0
    return reply['workspace']


def submitted(h, workspace):
    """Submit accepts the stored rota."""
    assert h.lifecycle(workspace, 'submit')['workspace']['status'] == 'submitted'


def place(h, workspace, when, person):
    """The stored booking of this person on this session, or None."""
    start = aware(f'{when[0]}T{when[1]}:00+02:00')
    shift = next(row for row in h.detail(workspace)['shifts'] if aware(row['start']) == start)
    row = next((p for p in shift['participants'] if p['person_id'] == person), None)
    return None if row is None else {key: value for key, value in row.items() if key != 'wish_effects'}


def stored_errors(h, workspace):
    """A new check of the rota as the database holds it."""
    return sorted(f['code'] for f in finding_observations(evaluate(h.snapshot(workspace))) if f['severity'] == 'error')


def relinked(before, after, supervisor):
    assert before['supervisor_person_id'] != after['supervisor_person_id'] == supervisor
    assert after['id'] != before['id'] and after['source'] == 'auto_schedule' and after['source_run_id']
    assert after['override_reason'] == before['override_reason'] == REASON


def undone(h, workspace):
    return h.command('coordinator', 'workspace.undo', {'reason': 'Undo the synthetic proposal'}, workspace['id'],
                     workspace['revision'])['workspace']


@BOTH
def test_a_run_that_changes_the_supervisor_of_a_reasoned_duty_meets_the_limit_once_stored(h):
    """Monday early is open, Monday late is kept under the second supervisor and Thursday under the first.

    The attachment makes the run move Monday late to the first supervisor, who then has three duties and one that counts."""
    trainee, first, second, typ = supervised(h)
    one_duty_each(h, trainee)
    attach(h, trainee, first, typ)
    w = add_session(h, h.workspace(), OPEN, typ, (first, second))
    w = add_session(h, w, KEPT, typ, (first, second), trainee, second)
    w = add_session(h, w, LATER, typ, (first, second), trainee, first)
    for when in (KEPT, LATER):
        w = store_reason(h, w, when, trainee)
    before = place(h, w, KEPT, trainee)
    job, result = finished(h, w, 'cp_sat')
    assert {row['person_id'] for row in result['removals']} == {trainee}

    applied = applied_whole(h, w, job, result)
    relinked(before, place(h, w, KEPT, trainee), first)
    assert place(h, w, OPEN, trainee)['override_reason'] is None, 'A new place never has a reason'
    submitted(h, applied)


@BOTH
def test_a_duty_kept_during_leave_keeps_its_reason_when_the_supervisor_changes(h):
    trainee, first, second, typ = supervised(h, minimum=2)
    attach(h, trainee, first, typ)  # so the run has to change the supervisor
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(person_id=trainee, department_id=h.seed['department_id'], kind='approved_leave',
                              start=aware(f'{KEPT[0]}T00:00:00+02:00'), end=aware(f'{KEPT[0]}T23:00:00+02:00'),
                              private_reason='Synthetic private note', recorded_by=h.seed['identities']['coordinator']))
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1
    w = add_session(h, h.workspace(), KEPT, typ, (first, second), trainee, second)
    before = place(h, w, KEPT, trainee)
    assert before['override_reason'] == REASON
    job, result = finished(h, w, 'cp_sat')

    applied = applied_whole(h, w, job, result)
    relinked(before, place(h, w, KEPT, trainee), first)
    assert place(h, undone(h, applied), KEPT, trainee) == before


@BOTH
def test_the_basic_scheduler_pairs_a_reasoned_duty_with_its_attached_supervisor(h):
    """It changes a kept duty's supervisor for an attachment, and that supervisor is then one over the limit."""
    trainee, first, second, typ = supervised(h)
    one_duty_each(h, trainee)
    attach(h, trainee, first, typ)
    w = add_session(h, h.workspace(), KEPT, typ, (first, second), trainee, second)
    w = store_reason(h, add_session(h, w, LATER, typ, (first, second), trainee, first), KEPT, trainee)
    before, unreasoned = place(h, w, KEPT, trainee), place(h, w, LATER, trainee)
    assert unreasoned['override_reason'] is None
    job, result = finished(h, w, 'legacy')
    assert result['algorithm_version'].startswith('bounded-greedy')

    applied = applied_whole(h, w, job, result)
    relinked(before, place(h, w, KEPT, trainee), first)
    assert place(h, w, LATER, trainee) == unreasoned
    submitted(h, applied)


def reasoned_rota(h):
    """Two plain duties: the first person on Monday with a reason, and an open Thursday."""
    one, other = h.seed['people'][:2]
    typ = h.configure('assignment_types', {'name': 'Synthetic optional duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 1}]}})['record']['id']
    w = add_session(h, h.workspace(), KEPT, typ, ())
    shift = h.detail(w)['shifts'][0]
    w = h.command('coordinator', 'shift.update', {'workspace_id': w['id'], 'shift_id': shift['id'],
        **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
        'participants': [{'person_id': one, 'start': shift['start'], 'end': shift['end']}]}, revision=w['revision'])['workspace']
    w = store_reason(h, add_session(h, w, LATER, typ, ()), KEPT, one)
    monday, thursday = sorted(h.detail(w)['shifts'], key=lambda row: aware(row['start']))
    return w, one, other, monday, thursday


def removal(shift):
    row = shift['participants'][0]
    return {'shift_id': shift['id'], 'assignment_id': row['id'], 'person_id': row['person_id'], 'start': row['start'],
            'end': row['end'], 'reason': 'Synthetic replacement'}


def addition(shift, person, **fields):
    return {'shift_id': shift['id'], 'participant': {'person_id': person, 'start': shift['start'], 'end': shift['end'], **fields}}


@BOTH
@pytest.mark.parametrize('case', ['same place', 'another person', 'another duty'])
def test_apply_keeps_a_reason_only_for_the_same_person_on_the_same_duty(h, case):
    w, one, other, monday, thursday = reasoned_rota(h)
    target, person, when = {'same place': (monday, one, KEPT), 'another person': (monday, other, KEPT),
                            'another duty': (thursday, one, LATER)}[case]
    job = completed_proposal(h, w, [addition(target, person, fixed=True)], [removal(monday)])
    before = place(h, w, KEPT, one)
    reply = apply(h, w, job['id'])
    assert reply['reconciliation']['status'] == 'applied', reply['reconciliation']
    stored = place(h, w, when, person)
    assert stored['source'] == 'auto_schedule' and stored['fixed']
    assert stored['override_reason'] == (REASON if case == 'same place' else None)
    assert [p['override_reason'] for row in h.detail(w)['shifts'] for p in row['participants']] == [stored['override_reason']]
    w = undone(h, reply['workspace'])
    assert place(h, w, KEPT, one) == before and place(h, w, LATER, one) is None


@BOTH
def test_half_of_a_replacement_carries_nothing_over(h):
    w, one, _, monday, thursday = reasoned_rota(h)
    before = place(h, w, KEPT, one)
    job = completed_proposal(h, w, [addition(monday, one, fixed=True), addition(thursday, one)], [removal(monday)])
    refused = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Only the new place', 'addition_indexes': [0], 'removal_indexes': []}, revision=w['revision'], status=422)
    assert refused['error']['code'] == 'INCOMPLETE_REPLACEMENT'
    assert place(h, w, KEPT, one) == before

    reply = apply(h, w, job['id'], addition_indexes=[1], removal_indexes=[0])
    assert reply['reconciliation']['status'] == 'applied', reply['reconciliation']
    assert place(h, w, KEPT, one) is None
    assert place(h, w, LATER, one)['override_reason'] is None
    # A later run that places the same person there again starts without a reason.
    w = reply['workspace']
    again = completed_proposal(h, w, [addition(monday, one)])
    w = apply(h, w, again['id'])['workspace']
    assert place(h, w, KEPT, one)['override_reason'] is None


@BOTH
def test_a_changed_recurring_pattern_keeps_a_reason_only_on_the_duty_it_does_not_move(h):
    """One change of the pattern: Monday starts an hour later, Wednesday stays. Both keep their person."""
    person = h.seed['people'][0]
    monday, moved, wednesday = (('2026-10-05', '08:00'), ('2026-10-05', '09:00'), ('2026-10-07', '08:00'))
    series = template(h, days=(0, 2))
    w = materialise(h, series)
    for when in (monday, wednesday):
        row = next(r for r in h.detail(w)['shifts'] if aware(r['start']) == aware(f'{when[0]}T{when[1]}:00+02:00'))
        w = edit(h, w, row, participants=[{'person_id': person, 'start': row['start'], 'end': row['end']}])
        w = store_reason(h, w, when, person)
    before = {when: place(h, w, when, person) for when in (monday, wednesday)}
    assert [row['override_reason'] for row in before.values()] == [REASON, REASON]

    days = [{**day, **({'start_time': '09:00', 'end_time': '13:00'} if day['weekday'] == 0 else {})}
            for day in series['definition']['days']]
    result = reconcile(h, w, amend_template(h, series, days=days), replace_modified=True)
    assert result['updated_count'] == 2
    after = place(h, w, moved, person)
    assert after['override_reason'] is None, 'The reason was typed for the old times'
    assert {key: after[key] for key in ('source', 'source_actor_id', 'source_at')} == {
        key: before[monday][key] for key in ('source', 'source_actor_id', 'source_at')}
    assert place(h, w, wednesday, person) == before[wednesday]


def test_the_shared_rule_for_an_edit_that_keeps_a_reason(h):
    """One function answers for a session edit, the checked proposal and the stored rows."""
    start, end, later = (f'2026-10-05T{hour}:00:00+02:00' for hour in ('06', '09', '10'))
    row = {'id': 'saved', 'person_id': 'one', 'start': start, 'end': end, 'override_reason': REASON}
    saved = m.Assignment(person_id='one', start=aware(start), end=aware(end), override_reason=REASON)
    for previous in ({'one': row}, {'one': saved}):
        assert retained_override_reason(previous, 'one', start, end) == REASON
        assert retained_override_reason(previous, 'one', aware(start), aware(end)) == REASON
        assert retained_override_reason(previous, 'two', start, end) is None
        assert retained_override_reason(previous, 'one', start, later) is None
        assert retained_override_reason(previous, 'one', end, later) is None
    assert retained_override_reason({}, 'one', start, end) is None

    data = h.snapshot(h.shift(h.workspace())['workspace'])
    shift = data['shifts'][0]
    shift['participants'][0]['override_reason'] = REASON
    person = shift['participants'][0]['person_id']
    result = {'removals': [removal(shift)], 'additions': [addition(shift, person), addition(shift, person)]}
    result['additions'][1]['participant']['end'] = '2026-10-04T11:00:00+02:00'
    reasons = [overlay(data, result, [index], [0])['shifts'][0]['participants'][0]['override_reason'] for index in (0, 1)]
    assert reasons == [REASON, None]
