"""A finding the published rota has already does not stop a change to it; whatever the change adds or worsens does."""
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS
from packages.domain.feasibility import unworsened_observations
from packages.domain.finding_identity import already_published
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations, index_person_rows
from .clock_support import freeze_clock
from .governance_support import identity
from .test_handover_overlap import activate, handover
from .test_published_changes import change
from .test_rule_catalogue_api import approve, line, propose
from .unit_seed import fast_publish, fast_shift, fast_workspace


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgres'])
def both(request):
    return request.getfixturevalue(request.param)


def issued(h, beside=()):
    """Two duties: the first person's (`beside`: with these colleagues), then the second's on the next day."""
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    w = fast_workspace(h)
    for people, day in (((0, *beside), 4), ((1,), 5)):
        w = fast_shift(h, w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00',
                       people=[h.seed['people'][person] for person in people])['workspace']
    publication = fast_publish(h, w)['publication_id']
    return publication, h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']


def leave(h, person, day):
    row = h.command('coordinator', 'request.create', {'person_id': h.seed['people'][person], 'kind': 'leave',
        'start': f'2026-10-{day:02}T00:00:00+02:00', 'end': f'2026-10-{day + 1:02}T00:00:00+02:00',
        'private_reason': 'Private synthetic leave note'})['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve synthetic leave'}, row['id'], row['revision'])


def send(h, publication, changed, status=200):
    return h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the cover'}, target=publication,
                     revision=changed['workspace']['revision'], status=status)


def codes(rows):
    return {(f['code'], f['person_id']) for f in rows if f['severity'] == 'error'}


@pytest.mark.parametrize('over', [False, True], ids=['still to come', 'already over'])
def test_a_replacement_is_sent_and_published_beside_another_unresolved_absence(both, monkeypatch, over):
    h = both
    publication, shifts = issued(h)
    away, covered = (0, 1) if over else (1, 0)
    leave(h, away, 4 + away)
    if over:
        freeze_clock(monkeypatch, aware('2026-10-04T18:00:00+02:00'))
        for client in h.clients.values():
            client.close()
        h.clients.clear()  # sign in again at that time
    changed = change(h, publication, shifts[covered])
    absent = ('UNAVAILABLE', h.seed['people'][away])
    assert absent in codes(changed['validation']['findings'])
    assert changed['sending'] == {'blocked': False, 'findings': []}
    assert changed['change']['must_fix'] == []
    pending = h.get('coordinator', f'/api/publications/{publication}/pending-changes')
    assert pending['sending'] == changed['sending']

    sent = send(h, publication, changed)['workspace']
    # The approver still sees it, marked, and does not have to accept it as a gap.
    causes = [c for c in h.get('approver', f"/api/workspaces/{sent['id']}/fix-list")['causes'] if c['level'] == 'must']
    assert absent in {(row['code'], row['person_id']) for c in causes for row in c['evidence']}
    assert causes and all(c['already_published'] and not c['acknowledgement'] for c in causes)
    assert not any((c.get('workflow_effect') or {}).get('blocks_submission') for c in causes)
    approved = h.lifecycle(sent, 'approve', 'approver')['workspace']
    latest = h.lifecycle(approved, 'publish')['publication_id']
    people = [[p['person_id'] for p in sh['participants']]
              for sh in h.get('coordinator', '/api/publications/' + latest)['snapshot']['shifts']]
    assert people[covered] == [h.seed['people'][2]] and people[away] == [h.seed['people'][away]]


def test_what_the_change_adds_still_stops_it_and_is_named(both):
    h = both
    publication, shifts = issued(h)
    leave(h, 1, 5)
    changed = change(h, publication, shifts[0], kind='absence', person_id=None)
    assert changed['sending']['blocked']
    stops = changed['sending']['findings']
    assert {f['shift_id'] for f in stops} == {shifts[0]['id']}, 'only the open place the change leaves, by its published session'
    assert all(f['starts_on'] == '2026-10-04' and f['level'] == 'must' for f in stops)
    assert changed['change']['must_fix']
    assert send(h, publication, changed, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_longer_run_than_the_rule_allows_stops_the_change_that_makes_it(both):
    h = both
    rule = h.policy({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [h.seed['type']], 'maximum': 1},
                    {'person_id': h.seed['people'][2]})
    publication, shifts = issued(h)
    assert not change(h, publication, shifts[0])['sending']['blocked']
    second = change(h, publication, shifts[1])
    assert second['sending']['blocked']
    assert rule['id'] in {f['rule_id'] for f in second['sending']['findings']}
    assert send(h, publication, second, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_a_rule_the_rota_was_published_with_stops_only_the_change_that_breaks_it(both):
    """Somebody comes under a known mandatory rule after the publication. The finding stays a safety finding, is shown, and
    stops nothing elsewhere; putting one more such person on a duty is a new one."""
    h = both
    rank = h.configure('categories', {'name': 'Synthetic protected rank', 'starts_on': '2026-01-01'})['record']
    rule = h.policy({'kind': 'restriction'}, {'category_id': rank['id']})
    publication, shifts = issued(h)
    h.command('coordinator', 'membership.create', {'person_id': h.seed['people'][1], 'category_id': rank['id'],
                                                   'starts_on': '2026-10-01'})
    changed = change(h, publication, shifts[0])
    older, = [f for f in changed['validation']['findings'] if f['code'] == 'RESTRICTION']
    assert older['severity'] == 'error' and older['rule_id'] == rule['id'] and older['person_id'] == h.seed['people'][1]
    assert not changed['sending']['blocked']
    h.command('coordinator', 'publication.change.undo', {'change_id': changed['change']['id'], 'reason': 'Try another way'},
              target=publication, revision=changed['workspace']['revision'])
    moved = change(h, publication, shifts[0], assignment_id=shifts[0]['participants'][0]['id'], kind='swap', person_id=None,
                   target_shift_id=shifts[1]['id'], target_assignment_id=shifts[1]['participants'][0]['id'])
    stops = [f for f in moved['sending']['findings'] if f['code'] == 'RESTRICTION']
    assert moved['sending']['blocked'] and {f['shift_id'] for f in stops} == {shifts[0]['id']}


@pytest.mark.parametrize('kind', ['restriction', 'minimum_cover'])
def test_a_rule_made_after_the_publication_still_stops_the_change(both, kind):
    """What became stricter is not an old finding, even on a session the change leaves alone."""
    h = both
    publication, shifts = issued(h)
    if kind == 'restriction':
        rule = h.policy({'kind': 'restriction'}, {'person_id': h.seed['people'][1]})
    else:
        rule = h.policy({'kind': 'minimum_cover', 'minimum': 2})
    changed = change(h, publication, shifts[0])
    assert changed['sending']['blocked']
    assert rule['id'] in {f['rule_id'] for f in changed['sending']['findings']}
    assert send(h, publication, changed, status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_an_absence_recorded_after_approval_stops_the_publication_only_where_the_change_is(both):
    h = both
    publication, shifts = issued(h)
    sent = send(h, publication, change(h, publication, shifts[0]))['workspace']
    approved = h.lifecycle(sent, 'approve', 'approver')['workspace']
    leave(h, 2, 4)
    refused = h.lifecycle(approved, 'publish', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert ('UNAVAILABLE', h.seed['people'][2]) in codes(refused['details']['findings'])


def protected_later(h, person):
    """A rule the rota was published with, and somebody who comes under it only after that."""
    rank = h.configure('categories', {'name': 'Synthetic protected rank', 'starts_on': '2026-01-01'})['record']
    rule = h.policy({'kind': 'restriction'}, {'category_id': rank['id']})

    def join():
        h.command('coordinator', 'membership.create', {'person_id': h.seed['people'][person], 'category_id': rank['id'],
                                                       'starts_on': '2026-10-01'})
    return rule, join


@pytest.mark.parametrize('case', ['on the changed session', 'gets more work'])
def test_somebody_newly_under_a_rule_stops_the_change_that_touches_their_duties(both, case):
    h = both
    rule, join = protected_later(h, 1)
    publication, shifts = issued(h, beside=(1,) if case == 'on the changed session' else ())
    join()
    day = shifts[0]
    leaving = next(p for p in day['participants'] if p['person_id'] == h.seed['people'][0])
    changed = change(h, publication, day, assignment_id=leaving['id'],
                     person_id=h.seed['people'][2 if case == 'on the changed session' else 1])
    stops = [f for f in changed['sending']['findings'] if f['rule_id'] == rule['id']]
    assert changed['sending']['blocked'] and {f['person_id'] for f in stops} == {h.seed['people'][1]}
    # Their other duty counts as well: it is the person the change gives work to, or works beside.
    assert {f['shift_id'] for f in stops} == {sh['id'] for sh in shifts}
    assert send(h, publication, changed, status=422)['error']['code'] == 'VALIDATION_FAILED'


@pytest.mark.parametrize('step', ['approve', 'publish'])
def test_what_gets_worse_after_the_change_was_sent_stops_that_step(both, step):
    """The older finding is still there; the person the change brought in is now away as well."""
    h = both
    publication, shifts = issued(h)
    leave(h, 1, 5)
    rota = send(h, publication, change(h, publication, shifts[0]))['workspace']
    if step == 'publish':
        rota = h.lifecycle(rota, 'approve', 'approver')['workspace']
    leave(h, 2, 4)
    refused = h.lifecycle(rota, step, 'approver' if step == 'approve' else 'coordinator', status=(409, 422))['error']
    assert refused['code'] == ('STALE_INPUTS' if step == 'approve' else 'VALIDATION_FAILED')
    assert h.detail(rota)['workspace']['status'] == rota['status']
    causes = [c for c in h.get('approver', f"/api/workspaces/{rota['id']}/fix-list")['causes'] if c['level'] == 'must']
    held = [c for c in causes if not c['already_published']]
    assert h.seed['people'][2] in {row['person_id'] for c in held for row in c['evidence']}, 'the approver sees what is new'


def test_approval_and_publication_read_the_same_answer(both):
    """The gate alone, on unchanged inputs: the older finding passes as it was sent, and stops once it is worse."""
    from sqlalchemy import select

    from apps.api import models as m
    from apps.api.db import transaction
    h = both
    publication, shifts = issued(h)
    leave(h, 1, 5)
    sent = send(h, publication, change(h, publication, shifts[0]))['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.Workspace).where(m.Workspace.id == sent['id']))
        stored = row.validation

        def longer(findings):
            return [{**f, 'end': '2026-10-05T10:01:00+00:00'} if f['code'] == 'UNAVAILABLE' else f for f in findings]
        row.validation = {**stored, 'findings': longer(stored['findings']), 'change_findings': longer(stored['change_findings'])}
    assert h.lifecycle(sent, 'approve', 'approver', status=422)['error']['code'] == 'VALIDATION_FAILED'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, sent['id']).validation = stored
    assert h.lifecycle(sent, 'approve', 'approver')['workspace']['status'] == 'approved'


def test_the_comparison_sees_nothing_of_the_changed_rota(both, monkeypatch):
    """The published rota is checked as it is. A booking, an absence or a cache of the change in it would excuse the change."""
    from apps.api.services import planning
    h = both
    publication, shifts = issued(h)
    leave(h, 1, 5)
    evaluate, seen = planning.evaluate, []

    def watched(data, **options):
        own = [sh for sh in data['shifts'] if sh['id'] in data['focus_ids'] and sh['start'].startswith('2026-10-04')]
        seen.append(({p['person_id'] for sh in own for p in sh['participants']},
                     set(data.get('_supervision_commitments') or ()) & set(h.seed['people']),
                     {row['person_id'] for row in data['availability'] if row['kind'] == 'actual_absence'},
                     id(data['_policy_applies_cache'])))
        return evaluate(data, **options)

    monkeypatch.setattr(planning, 'evaluate', watched)
    changed = change(h, publication, shifts[0], absence_reason='sick')
    first, second, third = h.seed['people'][:3]
    assert not changed['sending']['blocked']
    proposed, published = seen[-2:]
    assert proposed[:3] == ({third}, {second, third}, {first})
    assert published[:3] == ({first}, {first, second}, set())
    assert proposed[3] != published[3]


def test_a_check_without_errors_is_not_compared(both, monkeypatch):
    h = both
    publication, shifts = issued(h)
    monkeypatch.setattr('packages.domain.feasibility.unworsened_observations', lambda *args: pytest.fail('nothing to compare'))
    assert not change(h, publication, shifts[0])['sending']['blocked']


def test_without_the_rules_of_the_publication_a_finding_of_a_rule_stops(both, monkeypatch):
    """A rota published before its rules were kept, or whose kept rules cannot all be read."""
    h = both
    rank = h.configure('categories', {'name': 'Synthetic protected rank', 'starts_on': '2026-01-01'})['record']
    h.policy({'kind': 'restriction'}, {'category_id': rank['id']})
    publication, shifts = issued(h)
    h.command('coordinator', 'membership.create', {'person_id': h.seed['people'][1], 'category_id': rank['id'],
                                                   'starts_on': '2026-10-01'})
    monkeypatch.setattr('apps.api.publication_rules._read', lambda *args: ({}, False))
    changed = change(h, publication, shifts[0])
    assert changed['sending']['blocked']
    assert {f['code'] for f in changed['sending']['findings']} >= {'RESTRICTION'}


def finding(code='MAX_HOURS', person='p1', shift='s1', *, rule='r1', start='2026-10-04T08:00:00+02:00', **detail):
    return {'code': code, 'severity': 'error', 'message': code, 'rule_id': rule, 'person_id': person, 'shift_id': shift,
            'start': start, 'end': '2026-10-04T12:00:00+02:00', 'detail': detail or None}


HOURS = finding(maximum=40, actual=44)
REST = finding('MIN_REST', required_hours=11, actual_hours=8)
RUN = finding('MAX_CONSECUTIVE_DUTY_DAYS', maximum=5, actual=6)
COVER = {**finding('COVERAGE_GAP', person=None, rule=None), 'required': 3, 'available': 2}
AWAY = finding('UNAVAILABLE', rule=None)


@pytest.mark.parametrize('before,after', [
    ([HOURS], finding(maximum=40, actual=45)),
    ([REST], finding('MIN_REST', required_hours=11, actual_hours=7)),
    ([RUN], finding('MAX_CONSECUTIVE_DUTY_DAYS', maximum=5, actual=7)),
    ([COVER], {**COVER, 'available': 1}),
    ([AWAY], {**AWAY, 'person_id': 'p2'}),
    ([AWAY], {**AWAY, 'shift_id': 's2'}),
    ([AWAY], {**AWAY, 'code': 'NOT_ELIGIBLE'}),
    ([AWAY], {**AWAY, 'detail': {'a_fact_nobody_knows': True}}),
    ([{**AWAY, 'severity': 'warning'}], AWAY),
    ([], AWAY),
    ([HOURS], finding(maximum=40, actual=None)),
], ids=['more hours', 'less rest', 'longer run', 'one more short', 'another person', 'another session', 'another kind',
        'unknown fact', 'was advice', 'new', 'no measure'])
def test_worse_new_or_unknown_findings_are_never_older_ones(before, after):
    check = {'findings': [after]}
    check['already_published'] = unworsened_observations({'findings': before}, check, lambda row: True)
    assert check['already_published'] == [] and not already_published(check)(after)


@pytest.mark.parametrize('row,now', [(HOURS, HOURS), (HOURS, finding(maximum=40, actual=42)), (REST, REST), (RUN, RUN),
    (COVER, COVER), (AWAY, {**AWAY, 'message': 'Other words'})], ids=['hours', 'fewer hours', 'rest', 'run', 'cover', 'words'])
def test_the_same_or_a_smaller_finding_is_an_older_one(row, now):
    check = {'findings': [now]}
    check['already_published'] = unworsened_observations({'findings': [row]}, check, lambda _: True)
    assert already_published(check)(now)
    assert unworsened_observations({'findings': [row]}, check, lambda _: False) == []


def test_a_group_of_findings_is_older_only_as_a_whole():
    group = {**HOURS, 'detail': {**HOURS['detail'], 'derived_findings': [AWAY]}}
    check = {'findings': [group]}
    check['already_published'] = unworsened_observations({'findings': [HOURS]}, check, lambda _: True)
    assert check['already_published'] and not already_published(check)(group)


def test_two_equal_findings_are_not_covered_by_one():
    check = {'findings': [AWAY, dict(AWAY)]}
    check['already_published'] = unworsened_observations({'findings': [AWAY]}, check, lambda _: True)
    assert not already_published(check)(AWAY)


SUPERVISED = {**finding('SUPERVISOR_SCOPED_CAPACITY', maximum=1, scheduled=3), 'supervision_population': 'trainees a, b, c'}


@pytest.mark.parametrize('now,older', [
    (SUPERVISED, True),
    ({**SUPERVISED, 'supervision_population': 'trainees a, b, d'}, False),
    ({**SUPERVISED, 'detail': {'maximum': 1, 'scheduled': 2}, 'supervision_population': 'trainees a, b'}, True),
    ({**SUPERVISED, 'detail': {'maximum': 1, 'scheduled': 4}, 'supervision_population': 'trainees a, b, c, d'}, False),
], ids=['the same', 'another trainee, same total', 'one fewer', 'one more'])
def test_a_supervisors_overload_is_older_only_with_the_same_or_fewer_trainees(now, older):
    check = {'findings': [now]}
    check['already_published'] = unworsened_observations({'findings': [SUPERVISED]}, check, lambda _: True)
    assert already_published(check)(now) is older


def test_a_limit_that_cites_another_duty_is_new_with_the_same_total():
    before = finding('QUOTA_ABOVE_MAXIMUM', amount=2, actual=3)
    check = {'findings': [{**before, 'shift_id': 's2'}]}
    check['already_published'] = unworsened_observations({'findings': [before]}, check, lambda _: True)
    assert check['already_published'] == []


def own(data):
    return sorted((sh for sh in data['shifts'] if sh['id'] in data['focus_ids']), key=lambda sh: sh['start'])


def moved(shift, *, start=0, end=0):
    """One minute is the smallest step a duty can be moved by."""
    for row in (shift, *shift['participants']):
        for key, minutes in (('start', start), ('end', end)):
            row[key] = (aware(row[key]) + timedelta(minutes=minutes)).isoformat()


def booked(shift, person, **values):
    shift['participants'].append({**shift['participants'][0], 'id': str(uuid4()), 'person_id': person, **values})


def safety_case(h, kind):
    """(a rota that breaks the rule, how the smallest step makes it worse, the finding's code)."""
    first, second, third = h.seed['people'][:3]
    whom = {'person_id': first}
    rota, code = h.workspace(), None

    def duty(rota, day, start='08:00', end='12:00', people=(first,), **values):
        return h.shift(rota, f'2026-10-{day:02}T{start}:00+02:00', f'2026-10-{day:02}T{end}:00+02:00',
                       people=list(people), **values)['workspace']

    if kind == 'restriction':
        h.policy({'kind': kind, 'weekdays': [6], 'start_time': '11:00', 'end_time': '14:00'}, whom)
        rota, code = duty(rota, 4, seed_restricted=True), 'RESTRICTION'  # the app places nobody there
        worse = lambda data: moved(own(data)[0], end=1)
    elif kind == 'min_rest':
        h.policy({'kind': kind, 'hours': 24}, whom)
        rota, code = duty(duty(rota, 4), 5), 'MIN_REST'
        worse = lambda data: moved(own(data)[1], start=-1)
    elif kind in ('forbidden_transition', 'max_consecutive_duty_days'):
        types = [h.seed['type']]
        h.policy({'kind': kind, **({'from_type_ids': types, 'to_type_ids': types} if kind == 'forbidden_transition'
                                   else {'assignment_type_ids': types, 'maximum': 1})}, whom)
        code = 'FORBIDDEN_TRANSITION' if kind == 'forbidden_transition' else 'CONSECUTIVE_DUTY_DAYS'
        rota = duty(duty(duty(rota, 4), 5), 6, people=(second,))
        worse = lambda data: own(data)[2]['participants'][0].update(person_id=first)
    elif kind == 'rest_after_duty_run':
        h.policy({'kind': kind, 'assignment_type_ids': [h.seed['type']], 'run_days': 2, 'hours': 48}, whom)
        rota, code = duty(duty(duty(rota, 4), 5), 7), 'REST_AFTER_DUTY_RUN'
        worse = lambda data: moved(own(data)[2], start=-1)
    elif kind == 'minimum_cover':
        h.policy({'kind': kind, 'minimum': 3})
        rota, code = duty(rota, 4, people=(first, second)), 'SCOPED_COVERAGE_GAP'
        worse = lambda data: own(data)[0]['participants'].pop()
    elif kind == 'maximum_participants':
        h.policy({'kind': kind, 'maximum': 1})
        rota, code = duty(rota, 4, people=(first, second)), 'SCOPED_PARTICIPANT_LIMIT'
        worse = lambda data: booked(own(data)[0], third)
    elif kind == 'team_lead_requirement':
        approve(h, propose(h, 'team_leads', [line(numbers={'min': {'value': 2, 'level': 'mandatory'},
                                                           'max': {'value': 3, 'level': 'mandatory'}})])['record'])
        start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
        rota = h.shift(rota, start, end, people=[{'person_id': pid, 'start': start, 'end': end, 'team_lead': pid == first}
                                                 for pid in (first, second)])['workspace']
        code = 'LEAD_GAP'
        worse = lambda data: [p.update(team_lead=False) for p in own(data)[0]['participants']]
    elif kind == 'supervision_limit':
        typ = h.configure('assignment_types', {'name': 'Synthetic named supervision', 'starts_on': '2020-01-01',
            'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 5, 'require_pairing': True}}})['record']
        h.policy({'kind': kind, 'mode': 'capacity', 'maximum': 0}, {'person_id': second})
        start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
        rota = h.shift(rota, start, end, typ=typ['id'], people=[
            {'person_id': first, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': second},
            {'person_id': second, 'start': start, 'end': end, 'participation': 'supervisor'}])['workspace']
        code = 'SUPERVISOR_SCOPED_CAPACITY'

        def worse(data):
            twin = str(uuid4())
            data['people'][twin] = {**data['people'][first], 'id': twin}
            for key in ('memberships', 'eligibilities', 'grants'):
                data[key] += [{**row, 'id': str(uuid4()), 'person_id': twin} for row in data[key] if row['person_id'] == first]
            data['_person_rows'] = index_person_rows(data)
            session = own(data)[0]
            learner = next(p for p in session['participants'] if p['person_id'] == first)
            session['participants'].append({**learner, 'id': str(uuid4()), 'person_id': twin})
    else:
        assert kind == 'handover_overlap', kind
        row = handover(h, departure='19:00', arrival='23:40')
        activate(h, row)  # at least 15 minutes together; they have 14
        rota = duty(rota, 4, '19:00', '23:54')
        rota = h.shift(rota, '2026-10-04T23:40:00+02:00', '2026-10-05T05:00:00+02:00', people=[second],
                       typ=row['settings'][kind]['to_type_id'])['workspace']
        code = 'HANDOVER_OVERLAP'
        worse = lambda data: moved(own(data)[0], end=-1)
    return h.snapshot(rota), worse, code


@pytest.mark.parametrize('kind', sorted(ALWAYS_MANDATORY_KINDS))
def test_the_smallest_step_worse_stops_for_every_safety_kind(h, kind):
    """Real findings of the validator: the rota breaks the rule before and after, and the change makes it one step worse."""
    data, worse, code = safety_case(h, kind)
    changed = deepcopy(data)
    worse(changed)
    before, after = evaluate(data, explain_findings=False), evaluate(changed)

    def broken(check):
        return [f for f in finding_observations(check) if f['code'] == code and f['severity'] == 'error']

    assert broken(before) and broken(after), 'the rule is broken before and after'
    after['already_published'] = unworsened_observations(before, after, lambda _: True)
    assert [f for f in broken(after) if not already_published(after)(f)], 'the worse finding stops the change'
    # The same rota, unchanged and explained, has nothing new: the case fails for its step and for nothing else.
    again = evaluate(data)
    again['already_published'] = unworsened_observations(before, again, lambda _: True)
    assert all(already_published(again)(f) for f in broken(again))
