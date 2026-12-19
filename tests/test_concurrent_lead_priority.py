"""Lead priority counts on a duty that needs no lead of its own when a concurrent group needs one.

Two simultaneous duties each carry their own lead line with a minimum of 0. One mandatory concurrent-duties line
requires exactly one named lead across both. The preferred lead attends one duty and the alternate the other, so
either can fill the group's single lead place. Removing the concurrent line is the no-group control.
"""
import copy
from collections import defaultdict

import pytest
from ortools.sat.python import cp_model

from packages.domain import leadership
from packages.domain.allocation_score import SCALE, allocation_score_items
from packages.domain.conditions import active_rules
from packages.domain.cp_sat_score_preferences import add_score_preferences
from packages.domain.score import settings_of
from packages.domain.time import aware
from tests.test_weighted_preferences import ALTERNATE_LEAD, PREFERRED_LEAD, _components, _lead_requirement, _lead_snapshot, _rule

LEAD_WEIGHT = 8 * 3  # lead priority times the default medium strength


def _local_line(key, duty_type):
    """The duty's own lead line: a lead may be named, but this duty alone needs none."""
    result = _rule(key, {'kind': 'team_lead_requirement', 'minimum': 0, 'maximum': 1, 'continuity': 'whole_duty'},
                   scope={'assignment_type_id': duty_type})
    result['definition']['severity'] = 'mandatory'
    return result


def _group_line():
    result = _lead_requirement()
    result['definition']['rule']['count_scope'] = 'concurrent_duties'
    return result


def _preference(person):
    return _rule('lead_preference', {'kind': 'allocation_preference', 'priority': 0, 'lead_priority': 8},
                 scope={'person_id': person})


def _snapshot(*, group=True, preferred=PREFERRED_LEAD, preferred_on='duty'):
    """The preferred lead attends ``preferred_on``; the alternate attends the other duty at the same time."""
    rules = [_local_line('local_t', 't'), _local_line('local_u', 'u'),
             # A constant allocation item keeps the preference component present without a lead preference.
             _rule('avoid', {'kind': 'allocation_preference', 'priority': -1}, scope={'person_id': PREFERRED_LEAD})]
    if group:
        rules.append(_group_line())
    if preferred:
        rules.append(_preference(preferred))
    result = _lead_snapshot(rules)
    # Stored snapshots always carry these rows and schema defaults; concurrent groups read them.
    for key in ('eligibilities', 'grants'):
        result.setdefault(key, [])
    first = result['shifts'][0]
    for requirement in first['type_snapshot']['definition']['requirements']:
        requirement.setdefault('from_minute', 0)
    second = copy.deepcopy(first)
    second.update(id='duty-u', assignment_type_id='u')
    by_person = {p['person_id']: p for p in first['participants']}
    other = 'duty-u' if preferred_on == 'duty' else 'duty'
    duties = {'duty': first, 'duty-u': second}
    duties[preferred_on]['participants'] = [by_person[PREFERRED_LEAD]]
    duties[other]['participants'] = [by_person[ALTERNATE_LEAD]]
    result['shifts'].append(second)
    result['focus_ids'] = [first['id'], second['id']]
    return result


def _duty_of(snapshot, person):
    [sid] = [s['id'] for s in snapshot['shifts'] if any(p['person_id'] == person for p in s['participants'])]
    return sid


def _lead(snapshot, *people):
    for session in snapshot['shifts']:
        for participant in session['participants']:
            participant['team_lead'] = participant['person_id'] in people
    return snapshot


def _resolved(snapshot):
    return {**snapshot, 'policies': active_rules(snapshot)}


def _lead_losses(snapshot):
    items = allocation_score_items(_resolved(snapshot))
    rows = [(item['weight'], item['loss']) for item in items
            if item['person_id'] == PREFERRED_LEAD and item['label'] == 'lead priority']
    assert all(weight == LEAD_WEIGHT for weight, _ in rows), rows
    return [loss for _, loss in rows]


def _chosen_leads(snapshot):
    """CP-SAT picks lead flags on the fixed attendees under the rule lines, minimising the preference loss."""
    resolved = _resolved(snapshot)
    model = cp_model.CpModel()
    choices, participants, leads, by_person = {}, {}, {}, defaultdict(list)
    for session in snapshot['shifts']:
        assigned = {p['person_id']: p for p in session['participants']}
        for person in snapshot['people']:
            key = session['id'], person
            participant = assigned.get(person, {'person_id': person, 'start': session['start'], 'end': session['end'],
                                                'overtime': False, 'participation': 'staff'})
            participants[key] = participant
            choices[key] = model.new_constant(int(person in assigned))
            by_person[person].append((session, participant, aware(participant['start']), aware(participant['end']),
                                      choices[key]))
            if person in assigned:
                leads[key] = model.new_bool_var(f'lead:{key}')
                if not leadership.fills_lead_place(resolved, session, participant):
                    model.add(leads[key] == 0)
    seen = set()
    for session in snapshot['shifts']:
        flags = [leads[session['id'], p['person_id']] for p in session['participants']]
        for row in leadership.requirements(resolved, session, session['start'], session['end']):
            if row.get('count_scope', 'duty') == 'duty':
                model.add(sum(flags) >= row['minimum'])
                if row['maximum'] is not None:
                    model.add(sum(flags) <= row['maximum'])
        for group in leadership.concurrent_groups(resolved, session):
            marker = group['key'], group['start'], group['end']
            if marker in seen:
                continue
            seen.add(marker)
            people = defaultdict(list)
            for duty, _ in group['duties']:
                for p in duty['participants']:
                    people[p['person_id']].append(leads[duty['id'], p['person_id']])
            distinct = []
            for terms in people.values():
                person_led = model.new_bool_var('person_led')
                model.add_max_equality(person_led, terms)
                distinct.append(person_led)
            requirement = group['requirement']
            model.add(sum(distinct) >= requirement['minimum'])
            if requirement['maximum'] is not None:
                model.add(sum(distinct) <= requirement['maximum'])
    loss, _ = add_score_preferences(model, resolved, choices, participants, {}, {}, by_person,
                                    settings_of(snapshot.get('generation_options'))['strengths'], leads=leads)
    model.minimize(loss)
    assert model.validate() == ''
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = 5
    status = solver.solve(model)
    assert solver.status_name(status) == 'OPTIMAL'
    return sorted(key for key, flag in leads.items() if solver.value(flag))


@pytest.mark.parametrize('preferred_on', ['duty', 'duty-u'], ids=['preferred-on-anchor', 'preferred-on-peer'])
def test_zero_local_minimum_duty_joins_a_group_that_requires_one_lead(preferred_on):
    snapshot = _snapshot(preferred_on=preferred_on)
    resolved = _resolved(snapshot)
    duties = {s['id']: s for s in snapshot['shifts']}
    for session in snapshot['shifts']:
        rows = leadership.requirements(resolved, session, session['start'], session['end'])
        assert [r['minimum'] for r in rows if r.get('count_scope', 'duty') == 'duty'] == [0]
        [group] = leadership.concurrent_groups(resolved, session)
        assert {duty['id'] for duty, _ in group['duties']} == set(duties)
        assert (group['requirement']['minimum'], group['requirement']['maximum']) == (1, 1)
    # Both people may lead, so neither choice is forced by who qualifies.
    for person in (PREFERRED_LEAD, ALTERNATE_LEAD):
        session = duties[_duty_of(snapshot, person)]
        [participant] = session['participants']
        assert leadership.fills_lead_place(resolved, session, participant)


@pytest.mark.parametrize('preferred_on', ['duty', 'duty-u'], ids=['preferred-on-anchor', 'preferred-on-peer'])
@pytest.mark.parametrize('group, leader, expected', [
    (True, PREFERRED_LEAD, [0]),
    (True, ALTERNATE_LEAD, [SCALE]),
    (False, ALTERNATE_LEAD, []),
], ids=['group-preferred-leads', 'group-alternate-leads', 'no-group-alternate-leads'])
def test_group_lead_scores_the_passed_over_preference(preferred_on, group, leader, expected):
    snapshot = _lead(_snapshot(group=group, preferred_on=preferred_on), leader)
    assert _lead_losses(snapshot) == expected
    _components(snapshot)  # asserts the CP-SAT loss equals the review score


@pytest.mark.parametrize('preferred_on', ['duty', 'duty-u'], ids=['preferred-on-anchor', 'preferred-on-peer'])
def test_group_lead_preference_alone_separates_the_two_valid_leads(preferred_on):
    def losses(preferred):
        snapshot = _snapshot(preferred=preferred, preferred_on=preferred_on)
        return [_components(_lead(copy.deepcopy(snapshot), leader))[0] for leader in (PREFERRED_LEAD, ALTERNATE_LEAD)]

    honoured, passed_over = losses(PREFERRED_LEAD)
    assert passed_over - honoured >= 0.25
    reversed_passed_over, reversed_honoured = losses(ALTERNATE_LEAD)
    assert reversed_passed_over - reversed_honoured >= 0.25
    tied_preferred, tied_alternate = losses(None)
    assert tied_preferred == pytest.approx(tied_alternate, abs=0.000001)


@pytest.mark.parametrize('preferred_on', ['duty', 'duty-u'], ids=['preferred-on-anchor', 'preferred-on-peer'])
@pytest.mark.parametrize('preferred', [PREFERRED_LEAD, ALTERNATE_LEAD], ids=['prefers-first', 'prefers-second'])
def test_solver_names_the_preferred_person_as_the_single_group_lead(preferred_on, preferred):
    snapshot = _snapshot(preferred=preferred, preferred_on=preferred_on)
    original = copy.deepcopy(snapshot)
    assert _chosen_leads(snapshot) == [(_duty_of(snapshot, preferred), preferred)]
    assert snapshot == original


def _golden_concurrent(data, ids, spec):
    """A-LEAD-PREF-01 split into two simultaneous duties with the same shape as its concurrent witness.

    Each duty keeps its own whole-duty lead line with minimum 0; the scenario's mandatory lead line becomes the
    single concurrent group that requires exactly one lead across both duties.
    """
    from tests.golden_checks import place, shift
    from tests.scheduler_departments import _id

    data = copy.deepcopy(data)
    expected = spec['expect']['preferred_lead']
    preferred, alternate = ids[expected['preferred']], ids[expected['alternate']]
    first = shift(data, ids['duty'])
    first_type = first['assignment_type_id']
    for definition in (first['type_snapshot']['definition'], data['types'][first_type]['definition']):
        definition['requirements'][0].update(minimum=1, maximum=1)
    second_type = _id('concurrent-lead-priority', 'concurrent-type')
    data['types'][second_type] = {**data['types'][first_type], 'id': second_type}
    second = {**copy.deepcopy(first), 'id': _id('concurrent-lead-priority', 'concurrent-duty'),
              'assignment_type_id': second_type}
    data['shifts'].append(second)
    data['focus_ids'] = [*data['focus_ids'], second['id']]
    place(data, first['id'], [alternate])
    place(data, second['id'], [preferred])
    lead = next(p for p in data['policies'] if p['id'] == ids['lead'])
    group = lead['definition']['rule']['lines'][0]
    group['settings']['team_lead_requirement'].pop('selection_order')
    group['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    group['where']['conditions'][0]['values'] = [first_type, second_type]
    for type_id in (first_type, second_type):
        local = copy.deepcopy(group)
        local.update(id=_id('concurrent-lead-priority', 'local-line', type_id),
                     numbers={'min': {'value': 0, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                     settings={'team_lead_requirement': {'continuity': 'whole_duty'}})
        local['where']['conditions'][0]['values'] = [type_id]
        lead['definition']['rule']['lines'].append(local)
    preference = next(p for p in data['policies'] if p['id'] == ids['pref'])
    preference['definition']['rule']['lines'][0]['where']['conditions'][0]['values'] = [first_type, second_type]
    return data, ids, spec


def _prefer(data, ids, person):
    data = copy.deepcopy(data)
    preference = next(p for p in data['policies'] if p['id'] == ids['pref'])
    preference['definition']['rule']['lines'][0]['who']['conditions'][0]['values'] = [person]
    return data


@pytest.mark.parametrize('preferred_key', ['p1', 'p0'], ids=['prefers-peer-attendee', 'prefers-anchor-attendee'])
def test_generation_names_the_preferred_person_as_the_single_group_lead(golden_case, preferred_key):
    from packages.domain.score import schedule_score
    from packages.domain.validation import evaluate
    from tests.golden_checks import feasible, solve

    base, ids, spec = golden_case('A-LEAD-PREF-01', _golden_concurrent)
    preferred = ids[preferred_key]
    other = ids['p0' if preferred_key == 'p1' else 'p1']
    snapshot = _prefer(base, ids, preferred)
    original = copy.deepcopy(snapshot)

    # The shape under test: no duty needs a lead of its own, the group needs exactly one, and both may lead.
    resolved = {**snapshot, 'policies': active_rules(snapshot['policies'], context=snapshot)}
    attendees = {}
    for session in snapshot['shifts']:
        rows = leadership.requirements(resolved, session, session['start'], session['end'])
        assert [r['minimum'] for r in rows if r.get('count_scope', 'duty') == 'duty'] == [0]
        [group] = leadership.concurrent_groups(resolved, session)
        assert len(group['duties']) == 2
        assert (group['requirement']['minimum'], group['requirement']['maximum']) == (1, 1)
        [participant] = session['participants']
        assert leadership.fills_lead_place(resolved, session, participant)
        attendees[participant['person_id']] = session['id']
    assert set(attendees) == {preferred, other}

    result = solve(snapshot, spec['expect']['seed_robustness']['seeds'][0])
    candidate = feasible(snapshot, result)
    assert snapshot == original
    assert {p['person_id']: s['id'] for s in candidate['shifts'] for p in s['participants']} == attendees
    assert [(s['id'], p['person_id']) for s in candidate['shifts'] for p in s['participants']
            if p.get('team_lead')] == [(attendees[preferred], preferred)]

    def preferences(draft):
        before = copy.deepcopy(draft)
        validation = evaluate(draft)
        assert validation['valid'], validation['findings']
        value = schedule_score(draft, validation)['components']['preferences']['value']
        assert draft == before
        return value

    chosen = preferences(candidate)
    assert result['compiled_component_values']['preferences'] == pytest.approx(chosen, abs=0.000051)
    swapped = copy.deepcopy(candidate)
    for session in swapped['shifts']:
        for participant in session['participants']:
            participant['team_lead'] = participant['person_id'] == other
    assert chosen - preferences(swapped) >= spec['expect']['score_margin']
