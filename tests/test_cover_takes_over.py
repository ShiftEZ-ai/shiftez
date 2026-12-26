"""Covering someone who leads the team or supervises: the stand-in takes that over too, when somebody can."""
import copy

from apps.api.services.issues import best_replacements, issue_key, seat_supervisors

from .test_fill_options import historical_type
from .test_manual_supervision_staffing import checked, world
from .test_resolve_issues import issues, preview, resolve

START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'


def _led(h, lead_people=None):
    """One duty with a team lead, `people[0]`; who may lead at all: `lead_people`, or anyone."""
    lead = {'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': []}
    if lead_people:
        lead['conditions'] = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': lead_people}]}
    typ = historical_type(h, {'name': 'Led duty', 'starts_on': '2020-01-01',
                              'definition': {'requirements': [{'minimum': 1, 'maximum': 1}], 'lead': lead}})['id']
    leads = h.seed['people'][0]
    return h.shift(h.workspace(), typ=typ, start=START, end=END,
                   people=[{'person_id': leads, 'start': START, 'end': END, 'team_lead': True}])['workspace']


def test_only_someone_who_may_lead_takes_a_team_leads_place(h):
    leads, other, stand_in = h.seed['people'][:3]
    data = h.snapshot(_led(h, [leads, stand_in]))
    before, shift = copy.deepcopy(data), data['shifts'][0]
    [row] = best_replacements(data, {(shift['id'], leads): ['k']}, {other, stand_in})
    assert (row['replacement_id'], row['team_lead'], row.get('left')) == (stand_in, True, None)
    assert data == before


def test_when_nobody_may_lead_the_plan_says_what_is_left(h):
    leads, other = h.seed['people'][:2]
    data = h.snapshot(_led(h, [leads]))
    shift = data['shifts'][0]
    data['availability'].append({'id': 'away', 'person_id': leads, 'start': START, 'end': END, 'kind': 'recorded_leave'})
    [row] = best_replacements(data, {(shift['id'], leads): ['k']}, {other})
    assert 'team_lead' not in row
    assert row['replacement_id'] is None or row['left'] == ['team_lead']


def test_the_trainees_of_a_supervisor_go_with_the_place(h):
    _, data, shift, trainee, supervisor, other = world(h)
    proposal = checked(data, shift, trainee)['supervision']['proposal']
    shift['participants'].append({**proposal, 'id': 'trainee', 'shift_id': shift['id'], 'fixed': False})
    mine = [g for g in data['grants'] if g['person_id'] == supervisor]
    data['grants'] = [g for g in data['grants'] if g['person_id'] != other]
    able = copy.deepcopy(data)
    able['grants'] += [{**g, 'id': 'granted-' + g['id'], 'person_id': other} for g in mine]
    target = {(shift['id'], supervisor): ['k']}
    # Without the right to supervise, the other person never gets the trainee.
    assert not best_replacements(data, target, {other})[0].get('trainee_ids')
    [row] = best_replacements(able, target, {other})
    assert (row['replacement_id'], row.get('trainee_ids')) == (other, ['trainee']), row


def test_a_covered_team_lead_leaves_nothing_to_fix(h):
    w = _led(h)
    leads = h.seed['people'][0]
    h.command('coordinator', 'availability.record', {'person_id': leads, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00', 'private_reason': 'Conference'})
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    keys = [issue_key(f) for f in issues(h, w, 'UNAVAILABLE')]
    plan = preview(h, w, keys)
    assert plan['plan'][0]['team_lead'] is True
    resolve(h, w, 'replace', keys, plan['plan_hash'])
    detail = h.detail(w)
    [seat] = detail['shifts'][0]['participants']
    assert seat['person_id'] == plan['plan'][0]['replacement_id'] and seat['team_lead'] is True
    assert not [f for f in detail['workspace']['validation']['findings'] if f['severity'] == 'error']


def test_a_lead_a_limit_refuses_is_never_promised(h):
    """Someone who may lead, but whom a limit on lead turns stops, covers the place without it, and the row says so."""
    w = _led(h)
    leads = h.seed['people'][0]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'lead_turns',
              'comparison': 'maximum', 'amount': 0})
    data = h.snapshot(h.detail(w)['workspace'])
    shift = data['shifts'][0]
    data['availability'].append({'id': 'away', 'person_id': leads, 'start': START, 'end': END, 'kind': 'recorded_leave'})
    others = set(h.seed['people'][1:3])
    [row] = best_replacements(data, {(shift['id'], leads): ['k']}, others)
    assert row['replacement_id'] in others
    assert 'team_lead' not in row and row['left'] == ['team_lead']


def test_supervisor_and_trainee_replaced_together_keep_the_plans_order():
    supervisor = {'assignment_id': 's', 'replacement_id': 'stand-in', 'trainee_ids': ['t', 'u']}
    trainee = {'assignment_id': 't', 'replacement_id': 'new', 'supervisor_person_id': 'named'}
    # The trainee's own row comes last: whoever it named stays, and nobody is given to someone who needs no supervisor.
    assert seat_supervisors([supervisor, trainee]) == {'s': None, 't': 'named', 'u': 'stand-in'}
    assert seat_supervisors([supervisor, {**trainee, 'supervisor_person_id': None}])['t'] is None
    # The supervisor's comes last: the trainees on the place by then go with it.
    assert seat_supervisors([trainee, supervisor])['t'] == 'stand-in'
