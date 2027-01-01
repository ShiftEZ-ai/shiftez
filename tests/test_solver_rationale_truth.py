"""Auto-schedule rationale says only what was established: skip reasons, lead turns per rule, and tier wording."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import GenerationSummary, JobResult, LEAD_FIELDS
from packages.domain import leadership
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as solve_cpsat
from packages.domain.fairness import goal_identity
from packages.domain.fill_priority import SKIP_CANDIDATE_LIMIT, skipped_priority_services
from packages.domain.generation import least_used_lead_goals
from packages.domain.patterns import rotation_decision_rationale
from packages.domain.solver_control import Cancelled
from packages.domain.solver_summary import summarise
from packages.domain.validation import evaluate
from tests.test_hotfix_placement_seniority import (_base_snapshot, _catalogue_policy, _four_tier_cross_location_world,
                                                   _id, _procedure_clinic_world)

FALSE_CLAIM = 'needed for other mandatory cover'


def _skip(rows, shift_id):
    return next(row for row in rows if row['shift_id'] == shift_id)


def _seat(shift, pid, **more):
    return {'id': _id(f"seat-{shift['id']}-{pid}"), 'shift_id': shift['id'], 'person_id': pid, 'start': shift['start'],
            'end': shift['end'], 'participation': 'staff', 'overtime': False, 'revision': 1, **more}


def _crowd(count):
    return _four_tier_cross_location_world(
        order_scope='department', people=[{'id': _id(f'res-{i}'), 'name': f'Resident {i:02}'} for i in range(count)])


@pytest.mark.parametrize('ranks', [(40,), (40, 40), (40, 0), (0,)])
def test_skip_diagnostics_need_two_distinct_positive_priorities(ranks):
    data = _crowd(2)
    order = data['policies'][0]['definition']['rule']
    order['lines'] = order['lines'][:len(ranks)]
    for line, rank in zip(order['lines'], ranks, strict=True):
        line['numbers']['session_priority'] = {'value': rank, 'level': 'mandatory' if rank else 'medium'}
    before = deepcopy(data)
    shifts = iter(data['shifts'])
    assert skipped_priority_services(data, shifts) == []
    assert list(shifts) == data['shifts']
    assert data == before


@pytest.mark.parametrize('tiers', [0, 1, 4])
def test_skip_diagnostics_check_cancellation_for_positive_priorities(tiers):
    data = _crowd(2)
    data['policies'] = active_rules(data['policies'], context=data)[:tiers]

    def cancel():
        raise Cancelled

    data['_check_budget'] = cancel
    if tiers:
        with pytest.raises(Cancelled):
            skipped_priority_services(data)
    else:
        assert skipped_priority_services(data) == []


def test_skip_diagnostics_keep_order_and_evidence_when_only_the_last_rank_differs():
    data = _crowd(2)
    lines = data['policies'][0]['definition']['rule']['lines']
    for line in lines[:-1]:
        line['numbers']['session_priority']['value'] = 40
    lower = data['shifts'][-1]
    lower['participants'] = [_seat(lower, _id('res-1'))]
    before = deepcopy(data)
    rows = skipped_priority_services(data, candidate_limit=0)
    assert [(r['shift_id'], r['priority_tier'], r['line_id']) for r in rows] == [
        (_id(f'shift-{i}'), 40, _id(f'order-line-{i}')) for i in (1, 2, 3)]
    for row in rows:
        assert row['lower_priority_filled_shift_ids'] == [lower['id']]
        assert [c['person_id'] for c in row['candidates']] == sorted(data['people'])
        assert [(r['code'], r['count']) for r in row['reasons']] == [('NOT_CHECKED', 2)]
    assert data == before


def test_people_past_the_check_limit_are_not_checked_rather_than_needed_elsewhere():
    data = _crowd(SKIP_CANDIDATE_LIMIT + 3)
    checked = []
    rows = skipped_priority_services(data, blocking=lambda shift, pid: checked.append((shift['id'], pid)) or [])
    skip = _skip(rows, _id('shift-1'))
    counts = {r['code']: (r['category'], r['count']) for r in skip['reasons']}
    assert counts == {'NO_BLOCKER_FOUND': ('no_blocker_found', SKIP_CANDIDATE_LIMIT), 'NOT_CHECKED': ('not_checked', 3)}
    # The label follows what really happened to each person.
    seen = {pid for sid, pid in checked if sid == _id('shift-1')}
    for person in skip['candidates']:
        assert [r['code'] for r in person['reasons']] == [
            'NO_BLOCKER_FOUND' if person['person_id'] in seen else 'NOT_CHECKED']
    assert FALSE_CLAIM not in str(rows) and 'NEEDED_ELSEWHERE' not in str(rows)
    assert f'only the first {SKIP_CANDIDATE_LIMIT} candidates are checked' in skip['message']


def test_disabled_checks_say_nobody_was_checked():
    data = _crowd(2)

    def refuse(shift, pid):
        raise AssertionError('checks are off')

    [reason] = _skip(skipped_priority_services(data, blocking=refuse, candidate_limit=0), _id('shift-1'))['reasons']
    assert (reason['code'], reason['category'], reason['count']) == ('NOT_CHECKED', 'not_checked', 2)
    # The greedy engine summarises with those checks off; a found blocker is still named when they are on.
    capped = _four_tier_cross_location_world(max_duties=0)
    expanded = {**capped, 'policies': active_rules(capped['policies'], context=capped)}
    summary = summarise(expanded, evaluate(expanded), [], set(capped['focus_ids']), trial_limit=0)
    assert {r['code'] for r in _skip(summary['skipped_priority_services'], _id('shift-1'))['reasons']} == {'NOT_CHECKED'}
    blocked = _skip(skipped_priority_services(_four_tier_cross_location_world(max_duties=0)), _id('shift-1'))
    assert {(r['code'], r['category']) for r in blocked['reasons']} == {('MAX_DUTIES', 'quota_cap')}


def _lead_world(*, goals=(), selection_order=None, people=('a', 'b'), categories=None, availability=None, second=False):
    people_specs = [{'id': _id(f'lead-{p}'), 'name': f'Lead {p.upper()}',
                     **({'category_id': _id(f'cat-{categories[p]}')} if categories else {})} for p in people]
    kind = _id('lead-type')
    settings = {'continuity': 'whole_duty', **({'selection_order': selection_order} if selection_order else {})}
    policies = [_catalogue_policy(_id('lead-rule'), 'Clinic lead', 'team_leads', [{
        'id': _id('lead-line'), 'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [kind]}]},
        'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
        'settings': {'team_lead_requirement': settings}}])]
    policies += [{
        'id': _id(f'goal-{name}'), 'name': name, 'department_id': _id('dept-1'), 'status': 'active', 'active': True,
        'revision': 1, 'kind': 'balance_goal', 'starts_on': None, 'ends_on': None,
        'definition': {'scope': scope, 'severity': 'advisory', 'strength': 'medium', 'rule': {
            'kind': 'balance_goal', 'metric': 'lead_turns', 'aim': 'least_used_lead', 'period': 'month',
            'share_by': 'available_days', 'tolerance_percent': 0, 'tolerance_units': 0}}} for name, scope in goals]
    days = ('2027-01-04', '2027-01-05') if second else ('2027-01-04',)
    return _base_snapshot(
        people_specs=people_specs, locations=[{'id': _id('lead-loc'), 'name': 'Suite'}],
        services=[{'id': _id('lead-svc'), 'name': 'Led service'}],
        types=[{'id': kind, 'name': 'Led clinic', 'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]}}],
        shifts=[{'id': _id(f'led-{day}'), 'assignment_type_id': kind, 'location_id': _id('lead-loc'),
                 'service_ids': [_id('lead-svc')], 'start': f'{day}T08:00:00+00:00', 'end': f'{day}T12:00:00+00:00'} for day in days],
        policies=policies, availability=availability,
        categories={_id(f'cat-{c}'): {'id': _id(f'cat-{c}'), 'name': c} for c in set((categories or {}).values())})


def test_each_lead_goal_reports_its_own_turn_count():
    a, b = _id('lead-a'), _id('lead-b')
    data = _lead_world(goals=[('All clinics', {}), ('Procedure clinics', {'person_ids': [a, b]})], second=True)
    for shift in data['shifts']:
        shift['participants'] = [_seat(shift, a, team_lead=True), _seat(shift, b)]
    # The first goal has both people level; only the second separates them, so its count is the reason.
    history = {'All clinics': {a: 7, b: 7}, 'Procedure clinics': {a: 2, b: 5}}
    data['fairness_history'] = {goal_identity(policy): {'people': {pid: {'value': n, 'available': 20}
                                                                  for pid, n in history[policy['name']].items()}}
                                for policy, _ in least_used_lead_goals(data)}
    first, second = leadership.lead_decision_rationale(data)
    chosen = first['selected'][0]
    assert {row['rule_name']: row['turns'] for row in chosen['turn_counts']} == {'All clinics': 7, 'Procedure clinics': 2}
    assert chosen['reason'] == 'fewest_rotation_turns' and chosen['prior_turns'] == 2
    assert chosen['message'] == 'Fewest prior lead turns under Procedure clinics (2)'
    [reason] = first['skipped'][0]['reasons']
    assert (reason['code'], reason['rule_id']) == ('ROTATION_TURNS', _id('goal-Procedure clinics'))
    assert '(5)' in reason['message'] and '(2)' in reason['message']
    # The first day's turn then adds one to both goals, and to nobody else.
    assert {row['rule_name']: row['turns'] for row in second['selected'][0]['turn_counts']} == {
        'All clinics': 8, 'Procedure clinics': 3}
    assert {row['rule_name']: row['turns'] for row in second['skipped'][0]['turn_counts']} == history_of(history, b)
    # The rotation list reads the same counter.
    rotation = {(r['rule_name'], r['shift_id']): r['selected'][0]['prior_turns'] for r in rotation_decision_rationale(data)}
    assert rotation == {('All clinics', first['shift_id']): 7, ('Procedure clinics', first['shift_id']): 2,
                        ('All clinics', second['shift_id']): 8, ('Procedure clinics', second['shift_id']): 3}
    GenerationSummary.model_validate({'lead_decisions': [first, second], 'rotation_decisions': rotation_decision_rationale(data)})


def history_of(history, pid):
    return {name: people[pid] for name, people in history.items()}


def _tiers(*names):
    return [{'conditions': [{'field': 'category_ids', 'values': [_id(f'cat-{name}')]}]} for name in names]


def test_a_lower_tier_lead_is_never_called_the_highest():
    a, b, c = (_id(f'lead-{p}') for p in 'abc')
    away = [{'id': _id('away'), 'person_id': a, 'kind': 'approved_leave', 'start': '2027-01-04T00:00:00+00:00',
             'end': '2027-01-05T00:00:00+00:00', 'reason': 'SECRET_ABSENCE_REASON'}]
    data = _lead_world(people=('a', 'b', 'c'), categories={'a': 'Consultant', 'b': 'Fellow', 'c': 'Fellow'},
                       selection_order=_tiers('Consultant', 'Fellow'), availability=away)
    [shift] = data['shifts']
    shift['participants'] = [_seat(shift, b, team_lead=True), _seat(shift, c)]
    [decision] = leadership.lead_decision_rationale(data)
    [chosen] = decision['selected']
    assert (chosen['matched_tier'], chosen['reason']) == (2, 'lower_seniority_tier')
    assert 'highest' not in chosen['message'].lower()
    assert chosen['message'] == ('Selected from priority tier 2 (Fellow). Not selected from tier 1 (Consultant): '
                                 'unavailable (leave or absence) (1)')
    assert 'SECRET_ABSENCE_REASON' not in str(decision)
    # With the top tier present the wording names it, and nobody has to be explained away.
    data['availability'] = []
    shift['participants'] = [_seat(shift, a, team_lead=True), _seat(shift, b)]
    [chosen] = leadership.lead_decision_rationale(data)[0]['selected']
    assert (chosen['reason'], chosen['message']) == (
        'highest_eligible_seniority_tier', 'Selected from the top priority tier 1 (Consultant)')


def test_a_tier_label_names_every_kind_of_who_may_lead():
    tables = {'category_ids': 'categories', 'programme_ids': 'programmes', 'eligible_service_ids': 'services',
              'capability_ids': 'capabilities', 'rotation_type_ids': 'rotation_types', 'cohort_ids': 'cohorts',
              'person_ids': 'people', 'tags': 'tags'}
    assert set(tables) == LEAD_FIELDS  # A new field needs its own names here, not a raw id.
    ident = _id('tier-choice')
    for field, table in tables.items():
        data = {table: {ident: {'id': ident, 'name': 'Synthetic choice', 'display_name': 'Synthetic choice'}}}
        label = leadership.selection_tier_label(data, {'conditions': [{'field': field, 'op': 'any', 'values': [ident]}]})
        assert label == 'Synthetic choice', field
    tagged = {'tags': {ident: {'id': ident, 'name': 'Synthetic tag'}}, 'services': {}}
    assert leadership.selection_tier_label(
        tagged, {'conditions': [{'field': 'eligible_service_ids', 'values': [ident]}]}) == 'Synthetic tag'


def test_an_excluding_tier_never_reads_as_the_group_it_excludes():
    resident, fellow = _id('cat-Resident'), _id('cat-Fellow')
    data = {'categories': {resident: {'name': 'Resident'}, fellow: {'name': 'Fellow'}}}

    def label(*conditions):
        return leadership.selection_tier_label(data, {'conditions': [{'field': 'category_ids', **c} for c in conditions]})

    assert label({'op': 'any', 'values': [resident, fellow]}) == 'Resident, Fellow'
    assert label({'op': 'none', 'values': [resident]}) == 'not Resident'
    assert label({'op': 'none', 'values': [resident, fellow]}) == 'not Resident or Fellow'
    assert label({'op': 'is_not', 'value': resident}) == 'not Resident'
    # The words reach the reason a lead was chosen.
    a, b = _id('lead-a'), _id('lead-b')
    world = _lead_world(categories={'a': 'Consultant', 'b': 'Resident'}, selection_order=[
        {'conditions': [{'field': 'category_ids', 'op': 'none', 'values': [resident]}]}])
    [shift] = world['shifts']
    shift['participants'] = [_seat(shift, a, team_lead=True), _seat(shift, b)]
    [chosen] = leadership.lead_decision_rationale(world)[0]['selected']
    assert chosen['message'] == 'Selected from the top priority tier 1 (not Resident)'


def test_a_lead_decision_names_the_rules_behind_it():
    data = _lead_world()
    [shift] = data['shifts']
    shift['participants'] = [_seat(shift, _id('lead-a'), team_lead=True), _seat(shift, _id('lead-b'))]
    [decision] = leadership.lead_decision_rationale(data)
    assert decision['rule_ids'] == [_id('lead-rule')]
    GenerationSummary.model_validate({'lead_decisions': [decision]})


def test_rotation_wording_names_the_tier_that_was_open():
    people = [{'id': _id(f'rot-{p}'), 'name': f'Rota {p}', 'category_id': _id(f'cat-{c}')}
              for p, c in (('a', 'Consultant'), ('b', 'Fellow'), ('c', 'Other'))]
    data = _procedure_clinic_world(
        days=('2027-01-04',), people_specs=people,
        categories={_id(f'cat-{c}'): {'id': _id(f'cat-{c}'), 'name': c} for c in ('Consultant', 'Fellow', 'Other')},
        availability=[{'id': _id('away'), 'person_id': _id('rot-a'), 'kind': 'approved_leave',
                       'start': '2027-01-04T00:00:00+00:00', 'end': '2027-01-05T00:00:00+00:00'}],
        alternation_settings={'alternation_unit': 'day', 'priority_groups': _tiers('Consultant', 'Fellow')})
    for shift in data['shifts']:
        shift['participants'] = [_seat(shift, _id('rot-b'))]
    [chosen] = rotation_decision_rationale(data)[0]['selected']
    assert chosen['reason'] == 'lower_seniority_tier'
    assert chosen['message'] == ('Selected from priority tier 2 (Fellow). Not selected from tier 1 (Consultant): '
                                 'no eligible candidate')


def test_a_run_writes_the_typed_rationale():
    """The contract forbids unknown fields and categories, so an engine that drifts from it fails here."""
    worlds = [_four_tier_cross_location_world(max_duties=1),
              _procedure_clinic_world(alternation_settings={'alternation_unit': 'day'}),
              _lead_world(goals=[('All clinics', {})], people=('a', 'b', 'c'), second=True,
                          categories={'a': 'Consultant', 'b': 'Fellow', 'c': 'Fellow'},
                          selection_order=_tiers('Consultant', 'Fellow'))]
    kinds = set()
    for data in worlds:
        result = solve_cpsat(data, 5, deterministic=True)
        assert result['status'] == 'candidate_feasible', result
        summary = GenerationSummary.model_validate(result['summary'])
        kinds |= {name for name in ('skipped_priority_services', 'lead_decisions', 'rotation_decisions') if getattr(summary, name)}
        assert JobResult.model_validate({'status': result['status'], 'summary': result['summary']}).summary == summary
    assert kinds == {'skipped_priority_services', 'lead_decisions', 'rotation_decisions'}
