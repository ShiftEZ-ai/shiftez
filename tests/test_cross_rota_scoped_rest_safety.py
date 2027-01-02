"""#4798, #4906: a rest or next-day limit that names duty types holds between two rotas, whichever of the two holds the named duty.

The limit names the duty that needs the rest. A pair of duties counts when either of them is in the rota being checked,
as it does inside one rota. Rota A is 4 to 10 Oct 2026, rota B the week after."""
import copy
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import staffing, swaps
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as bounded_greedy
from packages.domain.rule_map import _reach_workload_observations
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.rota_strategies import ROOM, instant, snapshot, uid
from tests.test_older_problems_stop import switch_older_problems

pytestmark = pytest.mark.invariant(guards=(
    'tests/rota_strategies.py', 'tests/conftest.py', 'requirements/', 'pyproject.toml', 'packages/domain/', 'packages/contracts/',
    'apps/api/services/series_conflicts.py', 'apps/api/services/staffing.py', 'apps/api/services/swaps.py'))

A, B = ('2026-10-04', '2026-10-11'), ('2026-10-11', '2026-10-18')
LATE = ('2026-10-10T14:00:00+02:00', '2026-10-10T22:00:00+02:00')
MORNING = ('2026-10-11T08:00:00+02:00', '2026-10-11T12:00:00+02:00')  # ten hours later
RESTED = ('2026-10-11T09:00:00+02:00', '2026-10-11T13:00:00+02:00')  # eleven hours later
REASON = 'Synthetic check of a limit between two rotas'
LIMITS = ['rest for every duty', 'rest after a late', 'rest before a day duty', 'no day duty after a late',
          'no day duty after a late, named on the late', 'no day duty after a late, named on the day duty']


def limited(h, limit):
    """The duty types and the finding code of one limit, active in the department."""
    late, day, code, _ = limited_with_policy(h, limit)
    return late, day, code


def limited_with_policy(h, limit):
    late, day = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Late', 'Day'))
    scope, rule = scope_and_rule(limit, late, day)
    policy = h.policy(rule, scope)
    code = 'MIN_REST' if limit.startswith('rest') else 'FORBIDDEN_TRANSITION'
    return late, day, code, policy['id']


def rota(h, name, period, times, kind, people, **create):
    w = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': period[0], 'ends_on': period[1], **create})['workspace']
    return h.shift(w, *times, people=people, typ=kind, seed_restricted=True)['workspace']


def breaches(h, w, code):
    return [f for f in h.detail(w)['workspace']['validation']['findings'] if f['code'] == code and f['severity'] == 'error']


@pytest.mark.parametrize('rotas', ['one', 'two', 'two, the later published first', 'replaced from the morning', 'two drafts'])
@pytest.mark.parametrize('limit', LIMITS)
def test_a_limit_holds_between_two_rotas_as_it_does_within_one(h, limit, rotas):
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    rows = [('Rota A', A, LATE, late), ('Rota B', B, MORNING, day)]
    if rotas == 'one':
        w = h.shift(h.workspace('One rota', A[0], B[1]), *LATE, people=[own], typ=late)['workspace']
        w = h.shift(w, *MORNING, people=[own], typ=day, seed_restricted=True)['workspace']
    elif rotas == 'replaced from the morning':
        # The old rota keeps its last evening; the replacement holds only what starts from the morning on.
        old = h.shift(h.workspace('Rota A', A[0], B[1]), *LATE, people=[own], typ=late)['workspace']
        w = rota(h, 'Rota B', B, MORNING, day, [own], replaces_publication_id=h.publish(old)['publication_id'])
    elif rotas == 'two drafts':
        w = rota(h, 'Rota B', B, MORNING, day, [own], context_draft_id=rota(h, *rows[0], [own])['id'])
    else:
        first, second = (rows[0], rows[1]) if rotas == 'two' else (rows[1], rows[0])
        h.publish(rota(h, *first, [own]))
        w = rota(h, *second, [own])
    # Once, and on a duty of the rota being checked, which its planner can open.
    [found] = breaches(h, w, code)
    assert found['person_id'] == own and found['shift_id'] in {row['id'] for row in h.detail(w)['shifts']}
    if code == 'MIN_REST':
        assert (found['detail']['actual_hours'], found['detail']['required_hours']) == (10, 11)
    if rotas == 'two drafts':  # Such a draft waits for the earlier one before it is checked for submission at all.
        assert h.lifecycle(w, 'submit', status=409)['error']['code'] == 'CONTEXT_DRAFT_UNPUBLISHED'
    else:
        assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


@pytest.mark.parametrize('first', ['the evening', 'the morning'])
@pytest.mark.parametrize('limit', ['rest for every duty', 'no day duty after a late'])
def test_the_finding_names_the_duty_of_the_other_rota(h, limit, first):
    from apps.api.services.series_conflicts import neighbour_duties
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    rows = [('Rota A', A, LATE, late), ('Rota B', B, MORNING, day)]
    other, this = rows if first == 'the evening' else rows[::-1]
    h.publish(rota(h, *other, [own]))
    w = rota(h, *this, [own])
    [found] = breaches(h, w, code)
    named = found['detail']['other_duty']
    assert (named['rota'], named['duty'], named['starts_on'], named['ends_on']) == (
        other[0], 'Late' if first == 'the evening' else 'Day', *other[1])
    assert (aware(named['start']), aware(named['end'])) == tuple(map(aware, other[2]))
    with transaction(h.app.state.engine) as db:
        # It is added when the finding is read: the stored check keeps ids only.
        stored = db.get(m.Workspace, w['id']).validation
        assert all('other_duty' not in (f['detail'] or {}) for f in stored['findings'])
        # A planner of another department is told nothing about the rota.
        assert neighbour_duties(db, SimpleNamespace(department_id='other'), [found], set())(found) is None


def tried(h, w, kind, person, times):
    """The planner's answer about a session that is not saved."""
    reply = h.client('coordinator').post('/api/planner/preview', json={'kind': 'shift.create', 'expected_revision': w['revision'], 'payload': {
        'workspace_id': w['id'], 'assignment_type_id': kind, 'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
        'start': times[0], 'end': times[1], 'attributes': {}, 'participants': [{'person_id': person, 'start': times[0], 'end': times[1]}]}})
    assert reply.status_code == 200, reply.text
    return reply.json()


@pytest.mark.parametrize('ours', ['the morning', 'the evening'])
@pytest.mark.parametrize('limit', ['rest after a late', 'rest before a day duty', 'no day duty after a late, named on the late'])
def test_a_trial_names_the_duty_of_our_other_rota(h, limit, ours):
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    rows = [('Rota A', A, LATE, late), ('Rota B', B, MORNING, day)]
    other, this = rows if ours == 'the morning' else rows[::-1]
    h.publish(rota(h, *other, [own]))
    w = h.workspace('Trial rota', *this[1])
    [found] = [f for f in tried(h, w, this[3], own, this[2])['validation']['findings'] if f['code'] == code]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Shift, found['shift_id']) is None  # The finding stands on the session that is not saved.
    assert found['detail']['other_duty']['rota'] == other[0] and found['detail']['other_duty']['workspace_id'] != w['id']


def test_a_trial_beside_a_session_of_the_same_rota_names_no_other_rota(h):
    own = h.seed['people'][0]
    late, day, code = limited(h, 'rest after a late')
    w = h.shift(h.workspace('One rota', A[0], B[1]), *LATE, people=[own], typ=late)['workspace']
    [found] = [f for f in tried(h, w, day, own, MORNING)['validation']['findings'] if f['code'] == code]
    assert 'other_duty' not in found['detail']


@pytest.mark.parametrize('limit', ['rest for every duty', 'no day duty after a late'])
def test_a_trial_says_nothing_about_another_departments_rota(h, limit):
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    draft = published_elsewhere(h, ('Foreign evening rota', A, LATE, late), own)
    reply = tried(h, h.workspace('Trial rota', *B), day, own, MORNING)
    [found] = [f for f in reply['validation']['findings'] if f['code'] == code]
    assert 'other_duty' not in found['detail']
    assert not [word for word in ('Foreign evening rota', 'Synthetic other department', draft['id']) if word in json.dumps(reply)]


@pytest.mark.parametrize('limit', LIMITS[:3])
def test_enough_rest_holds_between_two_rotas_and_is_published(h, limit):
    """Exactly the required eleven hours: submitted, approved and published."""
    late, day, code = limited(h, limit)
    h.publish(rota(h, 'Rota A', A, LATE, late, [h.seed['people'][0]]))
    w = rota(h, 'Rota B', B, RESTED, day, [h.seed['people'][0]])
    assert not breaches(h, w, code)
    assert h.publish(w)['publication_id']


@pytest.mark.parametrize('rotas', ['one', 'replaced from the morning'])
@pytest.mark.parametrize('limit', LIMITS)
def test_a_night_that_runs_into_the_replacement_holds_between_the_rotas(h, limit, rotas):
    """The replaced rota keeps its night until 08:00 on the first morning of the rota that replaces it."""
    own = h.seed['people'][0]
    night, day, code = limited(h, limit)
    running, noon = (LATE[0].replace('T14', 'T20'), MORNING[0]), (MORNING[1], '2026-10-11T16:00:00+02:00')
    w = h.shift(h.workspace('Rota A', A[0], B[1]), *running, people=[own], typ=night)['workspace']
    if rotas == 'one':
        w = h.shift(w, *noon, people=[own], typ=day, seed_restricted=True)['workspace']
    else:
        w = rota(h, 'Rota B', B, noon, day, [own], replaces_publication_id=h.publish(w)['publication_id'])
    [found] = breaches(h, w, code)
    assert code != 'MIN_REST' or found['detail']['actual_hours'] == 4
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    if rotas != 'one':
        data = h.snapshot(w)
        for shift in data['shifts']:
            if shift['id'] in data['focus_ids']:
                shift['participants'] = []
        for scheduler in (cp_sat, bounded_greedy):
            assert not proposed(scheduler(alone(copy.deepcopy(data), own), 5, deterministic=True))


@pytest.mark.parametrize('replaced', [False, True], ids=['next', 'replacement'])
@pytest.mark.parametrize('limit', LIMITS)
def test_both_schedulers_and_the_fill_options_leave_the_breaching_place_open(h, limit, replaced):
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    if replaced:
        old = h.shift(h.workspace('Rota A', A[0], B[1]), *LATE, people=[own], typ=late)['workspace']
        create = {'replaces_publication_id': h.publish(old)['publication_id']}
    else:
        h.publish(rota(h, 'Rota A', A, LATE, late, [own]))
        create = {}
    for times, kept in ((MORNING, 0), (RESTED, int(code == 'MIN_REST'))):
        w = rota(h, f'Rota B {times[0]}', B, times, day, [], **create)
        data = alone(h.snapshot(w), own)
        for scheduler in (cp_sat, bounded_greedy):
            result = scheduler(copy.deepcopy(data), 5, deterministic=True)
            assert len(proposed(result)) == kept, (scheduler.__module__, result['status'])
        answer = h.client('coordinator').post('/api/planner/fill-options', json={'workspace_id': w['id'],
            'expected_revision': w['revision'], 'shift_id': h.detail(w)['shifts'][0]['id']}).json()
        [candidate] = [row for row in answer['candidates'] if row['person_id'] == own]
        assert (code in {f['code'] for f in candidate['findings']}) is (not kept)
        assert (candidate['status'] == 'blocked') is (not kept)
        # The quick answer for the best person alone reads the same limit.
        shift = next(row for row in data['shifts'] if row['id'] in data['focus_ids'])
        assert [row['person_id'] for row in staffing.check_people(data, shift, None, [own], best=True)[0]] == [own] * kept


def alone(data, pid):
    """The same rota with one person to choose from."""
    data = {**data, 'people': {pid: data['people'][pid]}, 'generation_options': {'mode': 'rebalance', 'shortlist_width': 0}}
    data.pop('_person_rows', None)
    for key in ('memberships', 'eligibilities', 'grants', 'availability', 'rotations', 'programme_memberships'):
        data[key] = [row for row in data[key] if row['person_id'] == pid]
    return data


def scope_and_rule(limit, late, day):
    named = late if limit in {'rest after a late', LIMITS[4]} else day if limit in {'rest before a day duty', LIMITS[5]} else None
    return ({'assignment_type_id': named} if named else {},
            {'kind': 'min_rest', 'hours': 11} if limit.startswith('rest')
            else {'kind': 'forbidden_transition', 'from_type_ids': [late], 'to_type_ids': [day]})


def border(neighbour, duty, rule, *, zone='Etc/UTC', first='2027-06-15', who=None, **limit):
    """One person, one duty in this rota and one in a rota beside it, as [day, duty type]; day 0 is this rota's first."""
    return {'zone': zone, 'first': first, 'people': 1, 'duties': [duty], 'neighbours': [[*neighbour, 0]], 'leave': [],
            'cover': {kind: [1, 1] for kind in {duty[1], neighbour[1]}}, 'placed': [[0, 0]], 'rules': [[rule, who]],
            'limits': [{'type': None, 'from': None, 'until': None, **limit}]}


def proposed(result):
    """What a scheduler adds. "Nothing" counts as an answer only from a run that ended properly: CP-SAT also adds nothing
    when the check refuses its own proposal."""
    assert result['status'] not in {'translation_error', 'model_invalid', 'invalid_inputs'}, result.get('message')
    return {row['shift_id'] for row in result.get('additions') or ()}


def with_control(data, case):
    """A second person, away on the day of the tried duty, and a duty that only stays open if the scheduler gives up.
    Both places are wanted, not required, so that one can stay open without the other."""
    [[on, _]] = case['duties']
    other = snapshot({**case, 'people': 2, 'duties': [*case['duties'], [3, 'late']], 'placed': [], 'neighbours': [],
                      'leave': [[1, on], [1, on + 1]], 'cover': {**case['cover'], 'late': [0, 1]}})
    late, pid = uid('late'), uid('p1')
    data = {**data, 'people': {**data['people'], pid: other['people'][pid]}, 'types': {late: other['types'][late], **data['types']},
            **{key: [*data[key], *(row for row in other[key] if row['person_id'] == pid)] for key in ('memberships', 'eligibilities', 'availability')},
            'shifts': [*data['shifts'], other['shifts'][1]], 'focus_ids': [*data['focus_ids'], uid('d1')],
            'generation_options': {'mode': 'rebalance', 'shortlist_width': 0}}
    for shift in data['shifts']:
        if shift['id'] in data['focus_ids']:
            for definition in (shift['type_snapshot']['definition'], data['types'][shift['assignment_type_id']]['definition']):
                definition['requirements'][0].update(minimum=0, target=1, maximum=1)
    return data


def answers(case, change=lambda data: data):
    """Whether the duty may stand: the check, CP-SAT and the basic scheduler. `change`: what a case has no word for."""
    checked = [f for f in evaluate(change(snapshot(case)))['findings'] if f['code'] in {'MIN_REST', 'FORBIDDEN_TRANSITION'}]
    empty = with_control(change(snapshot({**case, 'placed': []})), case)
    added = [proposed(scheduler(copy.deepcopy(empty), 5, deterministic=True)) for scheduler in (cp_sat, bounded_greedy)]
    assert all(uid('d1') in ids for ids in added)
    return [not checked, *(uid('d0') in ids for ids in added)]


@pytest.mark.parametrize('first,hours', [('2026-10-25', 11), ('2027-03-28', 9), ('2027-06-15', 10)],
                         ids=['clocks go back', 'clocks go forward', 'no change'])
@pytest.mark.parametrize('named', ['late', 'day'])
def test_rest_over_a_clock_change_between_two_rotas_is_elapsed_time(first, hours, named):
    """22:00 to 08:00 on the night between the rotas is 11, 9 or 10 hours."""
    for required, allowed in ((hours, True), (hours + .5, False)):
        case = border([-1, 'late'], [0, 'day'], {'kind': 'min_rest', 'hours': required}, zone='Europe/London', first=first, type=named)
        assert answers(case) == [allowed] * 3, required


NEXT_DAY = {'kind': 'forbidden_transition', 'from_type_ids': ['late'], 'to_type_ids': ['day']}


@pytest.mark.parametrize('rule', [{'kind': 'min_rest', 'hours': 11}, NEXT_DAY], ids=['rest', 'next day'])
@pytest.mark.parametrize('dates,named,allowed', [
    ((-1, 0), 'late', False),  # In force on the evening only: that evening needs its rest, also after the last date.
    ((0, 5), 'day', False),    # In force from the morning on, for the day duty.
    ((0, 5), 'late', True),    # Not yet in force for the evening it names.
    ((-1, 0), 'day', True),    # No longer in force for the morning it names.
    ((-1, 0), None, False), ((0, 5), None, False),
])
def test_a_persons_own_dated_line_holds_for_the_duties_of_its_dates(rule, dates, named, allowed):
    for who in ('p0', None):
        case = border([-1, 'late'], [0, 'day'], rule, who=who, type=named, **{'from': dates[0], 'until': dates[1]})
        assert answers(case) == [allowed] * 3
    # Both duties in one rota: the same answer.
    inside = border([-2, 'day'], [1, 'late'], rule, type=named, **{'from': dates[0] + 2, 'until': dates[1] + 2})
    inside.update(duties=[[1, 'late'], [2, 'day']], neighbours=[], placed=[[0, 0], [1, 0]])
    assert (not evaluate(snapshot(inside))['findings']) is allowed


@pytest.mark.parametrize('own', ['later', 'earlier'], ids=['this rota is the later one', 'this rota is the earlier one'])
@pytest.mark.parametrize('rule', [{'kind': 'min_rest', 'hours': 11}, NEXT_DAY], ids=['rest', 'next day'])
@pytest.mark.parametrize('named,allowed', [('before', False), ('after', False), ('never held', True)])
@pytest.mark.parametrize('fact', ['rank', 'programme', 'rotation', 'cohort', 'skill'])
def test_a_fact_that_changes_on_the_border_is_read_on_each_duty(rule, own, fact, named, allowed):
    """The person's rank, programme, rotation, cohort or skill changes at midnight between the evening and the morning.
    A limit for either one holds, whichever rota is checked."""
    case, border_day = ((border([-1, 'late'], [0, 'day'], rule), '2027-06-15') if own == 'later'
                        else (border([5, 'day'], [4, 'late'], rule), '2027-06-20'))
    catalogue, rows, key, field = {
        'rank': ('categories', 'memberships', 'category_id', 'category_ids'),
        'programme': ('programmes', 'programme_memberships', 'programme_id', 'programme_ids'),
        'rotation': ('rotation_types', 'rotations', 'rotation_type_id', 'rotation_type_ids'),
        'cohort': ('cohorts', 'rotations', 'cohort_id', 'cohort_ids'),
        'skill': ('capabilities', 'grants', 'capability_id', 'capability_ids')}[fact]

    def changed(data):
        since = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
        data[catalogue].update({uid(name): {'id': uid(name), 'name': name, **since} for name in ('before', 'after', 'never held')})
        shared = {'person_id': uid('p0'), 'department_id': data['department']['id']}
        if rows == 'rotations':
            data['cohorts'][uid('group')] = {'id': uid('group'), 'name': 'group', 'programme_id': None, **since}
            data['cohorts'].update({ident: {**row, 'programme_id': None} for ident, row in data['cohorts'].items()})
            shared.update(cohort_id=uid('group'), rotation_type_id=None, service_ids=[])
        if rows == 'grants':
            shared.update(service_id=None, revoked=False)
        data[rows] = [{**shared, 'id': uid('held ' + name), key: uid(name), **since, **dates}
                      for name, dates in (('before', {'ends_on': border_day}), ('after', {'starts_on': border_day}))]
        data['policies'][0]['definition']['scope']['conditions'] = {'match': 'all', 'conditions': [
            {'field': field, 'op': 'any', 'values': [uid(named)]}]}
        return data
    assert answers(case, changed) == [allowed] * 3


@pytest.mark.parametrize('own', ['later', 'earlier'], ids=['this rota is the later one', 'this rota is the earlier one'])
@pytest.mark.parametrize('rule', [{'kind': 'min_rest', 'hours': 11}, NEXT_DAY], ids=['rest', 'next day'])
@pytest.mark.parametrize('scope,allowed', [
    ('place of the evening', False), ('place of the morning', False), ('another place', True),
    ('weekday of the evening', False), ('weekday of the morning', False), ('another weekday', True),
    ('hours of the evening', False), ('hours of the morning', False), ('other hours', True),
])
def test_a_limit_for_a_place_a_weekday_or_a_time_holds_across_the_border(rule, own, scope, allowed):
    case, evening = ((border([-1, 'late'], [0, 'day'], rule), 0) if own == 'later'  # A Monday evening, a Tuesday morning.
                     else (border([5, 'day'], [4, 'late'], rule), 5))  # A Saturday evening, a Sunday morning.

    def placed(data):
        data['locations'].update({uid(name): {**data['locations'][ROOM], 'id': uid(name)} for name in ('evening room', 'another room')})
        for shift in data['shifts']:
            if shift['assignment_type_id'] == uid('late'):
                shift['location_id'] = uid('evening room')
        data['policies'][0]['definition']['scope'].update({
            'place of the evening': {'location_id': uid('evening room')}, 'place of the morning': {'location_id': ROOM},
            'another place': {'location_id': uid('another room')}, 'weekday of the evening': {'weekdays': [evening]},
            'weekday of the morning': {'weekdays': [(evening + 1) % 7]}, 'another weekday': {'weekdays': [(evening + 3) % 7]},
            'hours of the evening': {'start_time': '18:00', 'end_time': '21:00'}, 'other hours': {'start_time': '04:00', 'end_time': '06:00'},
            'hours of the morning': {'start_time': '08:00', 'end_time': '10:00'}}[scope])
        return data
    assert answers(case, placed) == [allowed] * 3


def published_elsewhere(h, theirs, person, owner='this department'):
    """A published rota of another department, with the limit itself in that department when it is the `owner`."""
    draft = rota(h, *theirs, [person])
    issued, validation = h.detail(draft)['shifts'], evaluate(h.snapshot(draft))
    with transaction(h.app.state.engine, write=True) as db:
        department = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic other department')
        db.add(department)
        db.flush()
        workspace = db.get(m.Workspace, draft['id'])
        moved = [workspace, db.get(m.AssignmentType, theirs[3])]
        if owner == 'the other department':
            moved += [row for row in db.scalars(select(m.Policy)) if row.definition['rule'].get('hours') == 11
                      or theirs[3] in [*row.definition['rule'].get('from_type_ids', ()), *row.definition['rule'].get('to_type_ids', ())]]
            assert len(moved) == 3
        for row in moved:
            row.department_id = department.id
        workspace.status = 'published'
        db.add(m.Publication(department_id=department.id, workspace_id=workspace.id, sequence=1, starts_on=workspace.starts_on,
                             ends_on=workspace.ends_on, published_by=h.seed['identities']['coordinator'],
                             snapshot={'shifts': issued}, validation=validation, fingerprint='0' * 64))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    return draft


@pytest.mark.parametrize('first', ['the evening', 'the morning'])
@pytest.mark.parametrize('owner', ['the other department', 'this department'])
@pytest.mark.parametrize('limit', ['rest for every duty', 'no day duty after a late'])
def test_a_limit_between_two_departments_does_not_depend_on_who_publishes_first(h, limit, owner, first):
    """One person works in two departments. The rota published first is the other department's; this one is checked."""
    own = h.seed['people'][0]
    late, day, code = limited(h, limit)
    rows = [('Foreign evening rota', A, LATE, late), ('Foreign morning rota', B, MORNING, day)]
    theirs, ours = rows if first == 'the evening' else rows[::-1]
    published_elsewhere(h, theirs, own, owner)
    w = rota(h, 'This rota', *ours[1:], [own])
    [found] = breaches(h, w, code)
    assert found['shift_id'] == h.detail(w)['shifts'][0]['id']
    # Nothing about the other department's rota is said: neither its name nor its duty.
    assert 'other_duty' not in found['detail'] and theirs[0] not in json.dumps(found)
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    data = h.snapshot(w)
    for shift in data['shifts']:
        if shift['id'] in data['focus_ids']:
            shift['participants'] = []
    for scheduler in (cp_sat, bounded_greedy):
        assert not proposed(scheduler(alone(copy.deepcopy(data), own), 5, deterministic=True))


@pytest.mark.parametrize('own', ['later', 'earlier'], ids=['this rota is the later one', 'this rota is the earlier one'])
@pytest.mark.parametrize('named', ['late', 'day', None])
@pytest.mark.parametrize('overtime', ['in the other rota', 'nowhere'])
def test_a_next_day_limit_for_overtime_reads_the_overtime_of_the_other_rota(own, named, overtime):
    """`overtime_only`: the pair counts when either duty is overtime, also when that duty stands in the other rota."""
    rule = {**NEXT_DAY, 'overtime_only': True}
    case = border([-1, 'late'], [0, 'day'], rule, type=named) if own == 'later' else border([5, 'day'], [4, 'late'], rule, type=named)

    def worked(data):
        for shift in data['shifts']:
            for person in shift['participants']:
                person['overtime'] = overtime == 'in the other rota' and shift['id'] not in data['focus_ids']
        return data
    assert answers(case, worked) == [overtime == 'nowhere'] * 3


@pytest.mark.parametrize('named', ['late', 'day'])
@pytest.mark.parametrize('rule', [{'kind': 'min_rest', 'hours': 11}, NEXT_DAY], ids=['rest', 'next day'])
def test_the_rota_after_counts_as_the_rota_before_and_a_cancelled_duty_does_not(rule, named):
    for case in (border([5, 'day'], [4, 'late'], rule, type=named), border([-1, 'late'], [0, 'day'], rule, type=named)):
        assert answers(case) == [False] * 3
        data = snapshot(case)
        data['shifts'][-1]['cancelled'] = True
        assert evaluate(data)['valid']


@pytest.mark.parametrize('named', ['late', 'day', None])
@pytest.mark.parametrize('rule', [{'kind': 'min_rest', 'hours': 11}, NEXT_DAY], ids=['rest', 'next day'])
def test_a_pair_of_two_duties_outside_this_rota_is_not_its_breach(rule, named):
    """The rota before breaks the limit by itself. This rota's duty, days later, is still allowed."""
    case = border([-3, 'late'], [1, 'late'], rule, type=named)
    case['neighbours'].append([-2, 'day', 0])
    case['cover']['day'] = [1, 1]
    data = snapshot(case)
    assert evaluate(data)['valid'] and answers(case) == [True] * 3
    data['focus_ids'] = [uid('n0'), uid('n1')]
    assert [f['code'] for f in evaluate(data)['findings']] == ['MIN_REST' if rule['kind'] == 'min_rest' else 'FORBIDDEN_TRANSITION']


@pytest.mark.parametrize('side', ['before', 'after'])
@pytest.mark.parametrize('zone,first', [('Etc/UTC', '2027-06-15'), ('Europe/London', '2026-10-25'),
                                        ('Australia/Lord_Howe', '2027-04-04'), ('Antarctica/Troll', '2026-10-25')])
def test_the_next_day_is_a_local_day_however_many_hours_the_clocks_make_it(zone, first, side):
    """Five past midnight and five to midnight a day later: 47 hours 50 minutes, and up to two more when clocks go back."""
    early, late = (instant(date.fromisoformat(first) + timedelta(days=n), clock, zone) for n, clock in ((0, '00:00'), (1, '23:55')))
    here, there = (late, early) if side == 'before' else (early, late)
    rule = {'kind': 'forbidden_transition', 'from_type_ids': ['day' if side == 'before' else 'late'],
            'to_type_ids': ['late' if side == 'before' else 'day']}
    # This rota's own duty is a late, the neighbour's a day duty: only the neighbour's is named.
    case = border([-1, 'day'], [0, 'late'], rule, zone=zone, first=(date.fromisoformat(first) + timedelta(days=side == 'before')).isoformat(), type='day')

    def moved(data):
        for shift in data['shifts']:
            start = here if shift['id'] in data['focus_ids'] else there
            shift.update(start=start.isoformat(), end=(start + timedelta(minutes=5)).isoformat())
            for person in shift['participants']:
                person.update(start=shift['start'], end=shift['end'])
        return data
    assert answers(case, moved) == [False] * 3


def test_a_day_duty_and_the_next_night_are_consecutive_days():
    """28 hours lie between them: the solver has to look for a neighbour further away than one day."""
    rule = {'kind': 'forbidden_transition', 'from_type_ids': ['day'], 'to_type_ids': ['night']}
    assert answers(border([-1, 'day'], [0, 'night'], rule, type='day')) == [False] * 3
    assert answers(border([-1, 'day'], [1, 'night'], rule, type='day')) == [True] * 3


@pytest.mark.parametrize('rule', [{'kind': 'min_rest', 'hours': 11}, NEXT_DAY], ids=['rest', 'next day'])
@pytest.mark.parametrize('named', ['late', 'day', None])
def test_a_breach_right_before_this_rota_does_not_stop_its_schedule(rule, named):
    """Two duties of the rota before break the limit one day before ours, which keeps it."""
    case = border([-2, 'late'], [0, 'late'], rule, type=named)
    case['neighbours'].append([-1, 'day', 0])
    case['cover']['day'] = [1, 1]
    assert answers(case) == [True] * 3


@pytest.mark.parametrize('named,allowed', [('night', True), ('day', False)])
def test_external_work_is_never_the_duty_a_limit_names(named, allowed):
    """External work until 23:00, our day duty at 08:00. A limit that names a third duty type says nothing about the two."""
    def elsewhere(data):
        data['availability'].append({'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment',
                                     'start': '2027-06-14T22:00:00+00:00', 'end': '2027-06-14T23:00:00+00:00'})
        return data
    assert answers(border([-3, 'late'], [0, 'day'], {'kind': 'min_rest', 'hours': 11}, type=named), elsewhere) == [allowed] * 3


@pytest.mark.parametrize('named', ['late', None])
def test_external_work_after_a_duty_of_the_rota_before_does_not_stop_this_schedule(named):
    """The kind of the external work is unknown. That matters for our own duties only, not for the neighbour's evening."""
    def elsewhere(data):
        data['availability'].append({'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment',
                                     'start': '2027-06-15T08:00:00+00:00', 'end': '2027-06-15T09:00:00+00:00'})
        return data
    assert answers(border([-1, 'late'], [0, 'late'], NEXT_DAY, type=named), elsewhere) == [True] * 3


def with_work_between(data, kind, *, day):
    """The person also works from midnight to one o'clock on the border, between the evening and the morning."""
    start, end = (f'{day}T0{hour}:00:00+00:00' for hour in (0, 1))
    if kind == 'external work':
        data['availability'].append({'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'start': start, 'end': end})
        return data
    hour = copy.deepcopy(next(row for row in data['shifts'] if row['id'] == uid('n0')))
    hour.update(id=uid('between'), start=start, end=end, assignment_type_id=uid('hour'))
    hour['participants'][0].update(id=uid('between-p0'), start=start, end=end)
    data['types'][uid('hour')] = {**next(iter(data['types'].values())), 'id': uid('hour'), 'name': 'hour',
                                  **({'department_id': uid('elsewhere')} if kind == 'another department' else {})}
    data['shifts'].append(hour)
    return data


BETWEEN = ['external work', 'another department', 'another duty of that rota']


@pytest.mark.parametrize('own', ['later', 'earlier'], ids=['this rota is the later one', 'this rota is the earlier one'])
@pytest.mark.parametrize('kind', BETWEEN)
@pytest.mark.parametrize('named', ['late', 'day', 'hour', None])
def test_work_between_two_duties_does_not_hide_the_one_the_limit_names(own, kind, named):
    """#4906: a limit that names the evening holds for the morning ten hours later, whatever the person does at midnight."""
    case, day = ((border([-1, 'late'], [0, 'day'], {'kind': 'min_rest', 'hours': 11}, type=named), '2027-06-15') if own == 'later'
                 else (border([5, 'day'], [4, 'late'], {'kind': 'min_rest', 'hours': 11}, type=named), '2027-06-20'))
    # The hour itself is named only as a duty of this department.
    allowed = named == 'hour' and kind != 'another duty of that rota'
    assert answers(case, lambda data: with_work_between(data, kind, day=day)) == [allowed] * 3
    found = [f['detail'] for f in evaluate(with_work_between(snapshot(case), kind, day=day))['findings'] if f['code'] == 'MIN_REST']
    other = 'late' if own == 'later' else 'day'
    pair = [row for row in found if {row['previous_shift_id'], row['next_shift_id']} == {uid('n0'), uid('d0')}]
    # The pair is said, once and with its own gap, unless work that the limit names (or a limit for all) speaks for it.
    assert [row['actual_hours'] for row in pair] == ([10] if named in {'late', 'day'} else [])
    assert len(found) == (0 if allowed else 2 if named not in {other, 'hour', None} else 1)


@pytest.mark.parametrize('start,end', [('13:00', '23:00'), ('22:30', '23:00'), ('14:00', '22:00')], ids=['around it', 'after it', 'at its times'])
@pytest.mark.parametrize('named,allowed', [('late', False), ('day', False), ('night', True)])
def test_external_work_beside_the_named_duty_does_not_hide_it(start, end, named, allowed):
    """The evening of the rota before ends at 22:00, ours begins at 08:00. The external work ends at 22:00 or 23:00."""
    def elsewhere(data):
        data['availability'].append({'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment',
                                     'start': f'2027-06-14T{start}:00+00:00', 'end': f'2027-06-14T{end}:00+00:00'})
        return data
    assert answers(border([-1, 'late'], [0, 'day'], {'kind': 'min_rest', 'hours': 11}, type=named), elsewhere) == [allowed] * 3


@pytest.mark.parametrize('own', ['later', 'earlier'], ids=['this rota is the later one', 'this rota is the earlier one'])
@pytest.mark.parametrize('hours,allowed', [(11, False), (10, True)])
def test_two_works_between_do_not_hide_the_named_duty_either(own, hours, allowed):
    """Evening until 22:00, other work from 00:00 to 01:00 and from 02:00 to 03:00, morning at 08:00."""
    rule = {'kind': 'min_rest', 'hours': hours}
    case, day = ((border([-1, 'late'], [0, 'day'], rule, type='late'), '2027-06-15') if own == 'later'
                 else (border([5, 'day'], [4, 'late'], rule, type='day'), '2027-06-20'))

    def two_works(data):
        data['availability'] += [{'id': uid(f'elsewhere-{hour}'), 'person_id': uid('p0'), 'kind': 'external_commitment',
                                  'start': f'{day}T0{hour}:00:00+00:00', 'end': f'{day}T0{hour + 1}:00:00+00:00'} for hour in (0, 2)]
        return data
    assert answers(case, two_works) == [allowed] * 3


@pytest.mark.parametrize('kind', BETWEEN)
@pytest.mark.parametrize('hours,allowed', [(10, True), (10.5, False)])
def test_enough_rest_behind_other_work_is_enough(kind, hours, allowed):
    case = border([-1, 'late'], [0, 'day'], {'kind': 'min_rest', 'hours': hours}, type='late')
    assert answers(case, lambda data: with_work_between(data, kind, day='2027-06-15')) == [allowed] * 3


def test_a_hidden_pair_outside_this_rota_is_not_its_breach():
    case = border([-3, 'late'], [1, 'late'], {'kind': 'min_rest', 'hours': 11}, type='late')
    case['neighbours'].append([-2, 'day', 0])
    case['cover']['day'] = [1, 1]
    assert answers(case, lambda data: with_work_between(data, 'external work', day='2027-06-13')) == [True] * 3


def rest_pairs(findings):
    return sorted(tuple(f['detail'][key] for key in ('previous_shift_id', 'next_shift_id')) for f in findings if f['code'] == 'MIN_REST')


@pytest.mark.parametrize('named', ['late', 'day'])
def test_which_rota_is_checked_never_changes_the_pairs_only_which_are_shown(named):
    """An evening, an hour at midnight and a morning. The limit names one end; the hour hides nothing, whose rota it is in."""
    data = with_work_between(snapshot(border([-1, 'late'], [0, 'day'], {'kind': 'min_rest', 'hours': 11}, type=named)),
                             'another duty of that rota', day='2027-06-15')
    late, hour, day = uid('n0'), uid('between'), uid('d0')
    everything = {(late, hour), (late, day)} if named == 'late' else {(late, day), (hour, day)}
    # Each on its own (the duty being tried), this rota's two, an amendment with the person's other duties, all.
    for focus in ([late], [hour], [day], [hour, day], [late, day], [late, hour, day]):
        shown = rest_pairs(evaluate({**data, 'focus_ids': focus})['findings'])
        assert shown == sorted(pair for pair in everything if set(pair) & set(focus)), focus


@pytest.mark.parametrize('hour_is', ['fixed', 'open'])
@pytest.mark.parametrize('evening_in', ['the other rota', 'this rota'])
def test_the_fill_options_name_the_same_pair_as_the_check(h, hour_is, evening_in):
    """The evening is named; an unnamed hour of this rota stands between it and the morning that is tried."""
    own = h.seed['people'][0]
    late, day, code = limited(h, 'rest after a late')
    hour = h.configure('assignment_types', {'name': 'Hour', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    if evening_in == 'the other rota':
        h.publish(rota(h, 'Rota A', A, LATE, late, [own]))
        w = h.workspace('Rota B', *B)
    else:
        w = h.shift(h.workspace('One rota', A[0], B[1]), *LATE, people=[own], typ=late)['workspace']
    w = h.shift(w, '2026-10-11T00:00:00+02:00', '2026-10-11T01:00:00+02:00', people=[own] if hour_is == 'fixed' else [],
                typ=hour, seed_restricted=True)['workspace']
    data = h.snapshot(h.shift(w, *MORNING, people=[], typ=day)['workspace'])
    ids = {row['assignment_type_id']: row['id'] for row in data['shifts']}
    tried = next(row for row in data['shifts'] if row['id'] == ids[day])
    [option] = staffing.check_people(data, tried, None, [own])[0]
    assert option['status'] == 'blocked' and rest_pairs(option['findings']) == [(ids[late], ids[day])]
    placed = copy.deepcopy(data)
    seat = next(p for row in data['shifts'] for p in row['participants'] if row['id'] == ids[late])
    next(row for row in placed['shifts'] if row['id'] == ids[day])['participants'] = [
        {**seat, 'id': uid('placed'), 'shift_id': ids[day], 'start': tried['start'], 'end': tried['end']}]
    assert rest_pairs(evaluate(placed)['findings']) == sorted(
        [(ids[late], ids[day])] + [(ids[late], ids[hour])] * (hour_is == 'fixed'))
    for scheduler in (cp_sat, bounded_greedy):
        result = scheduler(alone(copy.deepcopy(data), own), 5, deterministic=True)
        assert ids[day] not in proposed(result)


def test_the_short_reply_after_an_edit_keeps_both_gaps_of_one_duty(h):
    """The evening is too close to two duties of the next rota. Both findings stand on it, from the same moment."""
    own = h.seed['people'][0]
    late, day, code = limited(h, 'rest after a late')
    hour = h.configure('assignment_types', {'name': 'Hour', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    after = h.shift(h.workspace('Rota B', *B), '2026-10-11T00:00:00+02:00', '2026-10-11T01:00:00+02:00', people=[own], typ=hour)['workspace']
    h.publish(h.shift(after, *MORNING, people=[own], typ=day)['workspace'])
    w = rota(h, 'Rota A', A, LATE, late, [own])
    both = breaches(h, w, code)
    assert sorted(f['detail']['actual_hours'] for f in both) == [2, 10] and len({f['finding_key'] for f in both}) == 1
    # Another duty of the same person, days before: the reply replaces what the page holds about that person.
    reply = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[own], typ=day)
    said = [f for f in reply['delta']['findings']['items'] if f['code'] == code]
    assert own in reply['delta']['findings']['person_ids']
    assert sorted(f['detail']['actual_hours'] for f in said) == [2, 10]


@pytest.mark.parametrize('first', ['the evening', 'the morning'])
def test_external_work_between_two_rotas_does_not_let_the_second_be_published(h, first):
    own = h.seed['people'][0]
    late, day, code = limited(h, 'rest after a late' if first == 'the evening' else 'rest before a day duty')
    rows = [('Rota A', A, LATE, late), ('Rota B', B, MORNING, day)]
    other, this = rows if first == 'the evening' else rows[::-1]
    h.publish(rota(h, *other, [own]))
    h.command('coordinator', 'availability.record', {'person_id': own, 'kind': 'external_commitment', 'private_reason': 'Synthetic work elsewhere',
              'start': '2026-10-11T00:00:00+02:00', 'end': '2026-10-11T01:00:00+02:00'})
    w = rota(h, *this, [own])
    assert [f['detail']['actual_hours'] for f in breaches(h, w, code)] == [10]
    assert h.lifecycle(w, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    data = h.snapshot(w)
    shift = next(row for row in data['shifts'] if row['id'] in data['focus_ids'])
    shift['participants'] = []
    [row] = staffing.check_people(data, shift, None, [own])[0]
    assert row['status'] == 'blocked' and code in {f['code'] for f in row['findings']}
    assert staffing.check_people(data, shift, None, [own], best=True)[0] == []


@pytest.mark.parametrize('named', ['late', 'day', None])
def test_what_a_rule_reaches_shows_the_gap_to_the_other_rota(named):
    data = snapshot(border([-1, 'late'], [0, 'day'], {'kind': 'min_rest', 'hours': 11}, type=named))
    entries = sorted(((s, p, aware(p['start']), aware(p['end'])) for s in data['shifts'] for p in s['participants']), key=lambda row: row[2])
    [row] = _reach_workload_observations(data, data['policies'][0], uid('p0'), entries,
                                         aware('2027-06-15T00:00:00+00:00'), aware('2027-06-16T00:00:00+00:00'))
    assert (row['actual'], row['limit'], row['previous_shift_id'], row['next_shift_id']) == (10, 11, uid('n0'), uid('d0'))


@pytest.mark.parametrize('limit', LIMITS)
def test_a_swap_that_breaks_the_limit_between_two_rotas_is_refused(h, limit):
    tired, giver, rested = h.seed['people']
    late, day, code = limited(h, limit)
    h.publish(rota(h, 'Rota A', A, LATE, late, [tired]))
    issued = h.publish(rota(h, 'Rota B', B, MORNING, day, [giver]))['publication_id']
    [shift] = h.get('coordinator', '/api/publications/' + issued)['snapshot']['shifts']
    with transaction(h.app.state.engine) as db:
        check = swaps.Eligibility(db, db.get(m.Publication, issued))
        refused, allowed = (check.pair(shift['participants'][0]['id'], None, recipient_id=pid) for pid in (tired, rested))
    assert [f['code'] for f in refused['findings']] == [code] and not refused['eligible']
    assert allowed['eligible'], allowed


@pytest.mark.parametrize('limit', LIMITS)
def test_a_change_to_a_published_rota_is_refused_as_with_a_limit_for_every_duty(h, limit):
    """Every change gets the answer a limit for every duty gives, which always held between rotas: refused when it makes
    the pair, allowed when it concerns another person's duty."""
    own, other, spare = h.seed['people']
    late, day = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Late', 'Day'))
    h.publish(rota(h, 'Rota A', A, LATE, late, [own]))
    w = rota(h, 'Rota B', B, MORNING, day, [other])
    w = h.shift(w, '2026-10-14T08:00:00+02:00', '2026-10-14T12:00:00+02:00', people=[other], typ=day)['workspace']
    issued = h.publish(w)['publication_id']
    scope, rule = scope_and_rule(limit, late, day)
    h.policy(rule, scope)
    stored = h.get('coordinator', '/api/publications/' + issued)
    shifts = sorted(stored['snapshot']['shifts'], key=lambda row: row['start'])

    def attempt(shift, person):
        pending = h.get('coordinator', f'/api/publications/{issued}/pending-changes')['workspace']
        reply = h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': shift['id'],
            'assignment_id': shift['participants'][0]['id'], 'person_id': person, 'reason': REASON},
            target=issued, revision=pending['revision'] if pending else None)
        sent = h.command('coordinator', 'publication.changes.submit', {'reason': REASON}, target=issued,
                         revision=reply['workspace']['revision'], status=(200, 422))
        code = (sent.get('error') or {}).get('code')
        if code:
            pending = h.get('coordinator', f'/api/publications/{issued}/pending-changes')['workspace']
            h.command('coordinator', 'publication.change.undo', {'reason': REASON, 'change_id': reply['change']['id']}, target=issued, revision=pending['revision'])
        return code

    # Its own changed duty is part of the pair: refused. A change to another day by somebody else is not.
    assert attempt(shifts[0], own) == 'VALIDATION_FAILED'
    assert attempt(shifts[1], spare) is None
    assert h.get('coordinator', '/api/publications/' + issued)['snapshot'] == stored['snapshot']


def replan(h, w, shift, person):
    return h.command('coordinator', 'shift.update', {'workspace_id': w['id'], 'shift_id': shift['id'], 'attributes': {},
        **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end')},
        'participants': [{'person_id': person, 'start': shift['start'], 'end': shift['end']}]},
        revision=h.detail(w)['workspace']['revision'], status=(200, 422))


@pytest.mark.parametrize('way_out', ['somebody else takes the duty', 'the duty is removed'])
@pytest.mark.parametrize('ours', ['the morning', 'the evening'])
@pytest.mark.parametrize('limit', [LIMITS[0], LIMITS[1], LIMITS[2], LIMITS[4]])
def test_a_pair_that_was_published_already_holds_up_only_its_own_person_and_can_be_solved(h, limit, ours, way_out):
    """Both rotas were published before the limit found their pair. An amendment for somebody else goes through. One that
    changes another duty of the same person is refused, and is published once the pair is solved in it. A limit for every duty has always answered like this."""
    switch_older_problems(h, True)  # where older problems stop a change; the next tests have the setting off
    own, other, spare = h.seed['people']
    late, day = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Late', 'Day'))
    rows = [('Rota A', A, LATE, late), ('Rota B', B, MORNING, day)]
    theirs, mine = rows if ours == 'the morning' else rows[::-1]
    days = ('14', '16') if ours == 'the morning' else ('05', '07')
    elsewhere, same_person = ((f'2026-10-{on}T08:00:00+02:00', f'2026-10-{on}T12:00:00+02:00') for on in days)
    h.publish(rota(h, *theirs, [own]))
    w = h.shift(rota(h, *mine, [own]), *elsewhere, people=[other], typ=day)['workspace']
    issued = h.publish(h.shift(w, *same_person, people=[own], typ=day)['workspace'])['publication_id']
    scope, rule = scope_and_rule(limit, late, day)
    h.policy(rule, scope)
    code = 'MIN_REST' if limit.startswith('rest') else 'FORBIDDEN_TRANSITION'

    def on(w, times):
        return next(row for row in h.detail(w)['shifts'] if aware(row['start']) == aware(times[0]))
    w = h.workspace('Amendment for somebody else', *mine[1], base=issued)
    issued = h.publish(replan(h, w, on(w, elsewhere), spare)['workspace'])['publication_id']

    w = h.workspace('Amendment for the same person', *mine[1], base=issued)
    replan(h, w, on(w, same_person), spare)
    w = h.detail(w)['workspace']
    refused = h.lifecycle(w, 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert len(breaches(h, w, code)) == 1
    if way_out == 'the duty is removed':
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [on(w, mine[2])['id']], 'action': 'remove',
                                                      'reason': REASON}, revision=w['revision'])['workspace']
    else:
        w = replan(h, w, on(w, mine[2]), spare)['workspace']
    assert not breaches(h, w, code)
    assert h.publish(w)['publication_id']


class PublishedPair:
    """The same two rotas, each with one duty of a pair that a later limit found; one of them is ours, with another duty of the person."""

    def __init__(self, h, limit, ours):
        self.h, (self.own, _, self.spare) = h, h.seed['people']
        self.late, self.day = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Late', 'Day'))
        rows = [('Rota A', A, LATE, self.late), ('Rota B', B, MORNING, self.day)]
        theirs, self.mine = rows if ours == 'the morning' else rows[::-1]
        self.days = ('13', '14', '16') if ours == 'the morning' else ('05', '06', '07')
        self.another = tuple(f'2026-10-{self.days[2]}T{hour}:00:00+02:00' for hour in ('08', '12'))
        h.publish(rota(h, *theirs, [self.own]))
        w = h.shift(rota(h, *self.mine, [self.own]), *self.another, people=[self.own], typ=self.day)['workspace']
        issued = h.publish(w)['publication_id']
        scope, rule = scope_and_rule(limit, self.late, self.day)
        h.policy(rule, scope)
        self.code = 'MIN_REST' if limit.startswith('rest') else 'FORBIDDEN_TRANSITION'
        self.amendment = h.workspace('Amendment for the same person', *self.mine[1], base=issued)
        self.replanned(self.another, self.spare)

    def replanned(self, times, person, **moved):
        """That duty of ours to this person, or at other times."""
        w = self.h.detail(self.amendment)
        row = next(row for row in w['shifts'] if aware(row['start']) == aware(times[0]))
        return replan(self.h, w['workspace'], {**row, **moved}, person)

    def sent(self, status=200):
        return self.h.lifecycle(self.h.detail(self.amendment)['workspace'], 'submit', status=status)

    def older(self, role):
        """What this reader finds under "Already in the published rota"."""
        causes = self.h.get(role, f"/api/workspaces/{self.amendment['id']}/fix-list")['causes']
        return [(cause['level'], {row['code'] for row in cause['evidence']}, cause['person_ids']) for cause in causes if cause.get('already_published')]


@pytest.mark.parametrize('way_out', ['somebody else takes the duty', 'the duty is removed'])
@pytest.mark.parametrize('ours', ['the morning', 'the evening'])
@pytest.mark.parametrize('limit', [LIMITS[0], LIMITS[1], LIMITS[2], LIMITS[4]])
def test_beside_a_pair_that_was_published_already_another_duty_of_the_person_changes_hands(h, limit, ours, way_out):
    """Where older problems do not stop a change (#4952). The pair stays as it was, is named as older, and can still be solved."""
    pair = PublishedPair(h, limit, ours)
    sent = pair.sent()['workspace']
    [found] = breaches(h, sent, pair.code)
    assert found['person_id'] == pair.own and found['already_published'] is True
    assert {f['code'] for f in sent['validation']['findings'] if f['severity'] == 'error'} == {pair.code}, 'nothing else is wrong, or lost'
    for role in ('coordinator', 'approver'):
        assert pair.older(role) == [('could', {pair.code}, [pair.own])], role
    w = h.lifecycle(sent, 'reopen', 'approver')['workspace']
    if way_out == 'the duty is removed':
        [ours_of_it] = [row['id'] for row in h.detail(w)['shifts'] if aware(row['start']) == aware(pair.mine[2][0])]
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [ours_of_it], 'action': 'remove', 'reason': REASON},
                      revision=w['revision'])['workspace']
    else:
        w = pair.replanned(pair.mine[2], pair.spare)['workspace']
    assert not breaches(h, w, pair.code) and pair.older('coordinator') == []
    assert h.publish(w)['publication_id']


@pytest.mark.parametrize('older_stops', [False, True], ids=['older problems pass', 'older problems stop'])
@pytest.mark.parametrize('worse', ['the pair gets closer', 'they get a new pair'])
@pytest.mark.parametrize('ours', ['the morning', 'the evening'])
@pytest.mark.parametrize('limit', [LIMITS[0], LIMITS[4]])
def test_a_published_pair_that_gets_closer_or_a_second_one_stops_the_change(h, limit, ours, worse, older_stops):
    """The same amendment does one thing more to the same person: refused with either setting, for what is new."""
    pair = PublishedPair(h, limit, ours)
    switch_older_problems(h, older_stops)
    if worse == 'the pair gets closer':
        start, end = (aware(time) for time in pair.mine[2])
        hour = timedelta(hours=1)
        reply = pair.replanned(pair.mine[2], pair.own, **({'start': (start - hour).isoformat(), 'end': (end - hour).isoformat()} if ours == 'the morning'
                                                          else {'end': (end + hour).isoformat()}))
    else:
        w = h.detail(pair.amendment)['workspace']
        first, second, _ = pair.days
        w = h.shift(w, f'2026-10-{first}T14:00:00+02:00', f'2026-10-{first}T22:00:00+02:00', people=[pair.own], typ=pair.late, seed_restricted=True)['workspace']
        reply = h.shift(w, f'2026-10-{second}T08:00:00+02:00', f'2026-10-{second}T12:00:00+02:00', people=[pair.own], typ=pair.day, seed_restricted=True)
    if 'error' in reply:  # the edit itself is refused: it makes a rest shorter that no reason excuses
        assert reply['error']['code'] == 'EDIT_INVALID'
        return
    refused = pair.sent(status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert [f['person_id'] for f in breaches(h, pair.amendment, pair.code) if not f.get('already_published')] == [pair.own]
