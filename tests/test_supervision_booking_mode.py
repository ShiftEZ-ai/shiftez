"""Weekly and ranked supervision use each person's own service grant and booked mode."""
from copy import deepcopy

import pytest

from packages.domain import cp_sat, score, validation
from packages.domain.conditions import active_rules
from packages.domain.fill_priority import (
    allocation_order_rules, recorded_trainee_pairs, weighted_trainee_place_rows,
)
from packages.domain.weekly_rounds import current_round_proof
from tests.rota_strategies import DEPARTMENT, RANK, policy, snapshot, uid
from tests.scheduler_departments import apply

SUPERVISOR, TRAINEE = uid('p0'), uid('p1')


def rota(modes=('regular', 'regular'), overtime=(False, False), *, fixed=(True, True), extra=False, segmented=False):
    data = snapshot({
        'first': '2026-10-05', 'zone': 'Etc/UTC', 'people': 2, 'duties': [[0, 'day']],
        'cover': {'day': [1 if segmented else 2, 2]}, 'placed': [[0, 0], [0, 1]], 'leave': [], 'rules': [],
    })
    [duty] = data['shifts']
    duty['end'] = '2026-10-05T12:00:00+00:00'
    capability, rank = uid('C'), uid('trainee')
    data['capabilities'][capability] = {**data['categories'][RANK], 'id': capability, 'name': 'C'}
    data['categories'][rank] = {**data['categories'][RANK], 'id': rank, 'name': 'Trainee'}
    data['memberships'][1]['category_id'] = rank
    data['grants'] = [{'id': uid('grant'), 'department_id': DEPARTMENT, 'person_id': SUPERVISOR,
                       'capability_id': capability, 'service_id': None, 'starts_on': '2020-01-01', 'ends_on': None}]
    for definition in (data['types'][uid('day')]['definition'], duty['type_snapshot']['definition']):
        definition.update(extra_cover=extra, supervision={
            'trainee_category_ids': [rank], 'capability_id': capability,
            'trainees_per_supervisor': 1, 'require_pairing': True})
    seats = {p['person_id']: p for p in duty['participants']}
    for i, grant in enumerate(data['eligibilities']):
        grant['duty_mode'] = modes[i]
        seats[grant['person_id']].update(end=duty['end'], overtime=overtime[i], fixed=fixed[i])
    seats[SUPERVISOR]['participation'] = 'supervisor'
    seats[TRAINEE].update(participation='trainee', supervisor_person_id=SUPERVISOR)
    if segmented:
        seats[TRAINEE]['segments'] = [
            {'start': duty['start'], 'end': '2026-10-05T09:00:00+00:00'},
            {'start': '2026-10-05T10:00:00+00:00', 'end': duty['end']}]
    lines = [{'id': uid(name), 'who': {'conditions': [{'field': 'person_ids', 'values': [TRAINEE]}]},
              'numbers': {'session_priority': {'value': 10, 'level': level}},
              'settings': {'allocation_preference': {name: 1}}}
             for name, level in [('strict_weekly_group', 'mandatory'), ('trainee_place', 'medium')]]
    data['policies'] = [
        policy('order', {'kind': 'catalogue', 'id': 'allocation_order', 'catalogue_version': 2, 'lines': lines}),
        policy('offer', {'kind': 'allocation_overtime'}, severity='advisory')]
    data['generation_options'] = {'mode': 'rebalance', 'allocation_order': 'weighted'}
    return data


def peer_of(data, person):
    peer = uid('peer-' + person)
    data['people'][peer] = {**data['people'][person], 'id': peer}
    for table in ('memberships', 'eligibilities', 'grants'):
        for row in list(data[table]):
            if row['person_id'] == person:
                data[table].append({**row, 'id': uid('peer-' + row['id']), 'person_id': peer})
    return peer


def credits(data):
    [duty] = data['shifts']
    rules = allocation_order_rules(active_rules(data))
    [(_, available, filled)] = weighted_trainee_place_rows(data, {duty['id']: duty}, rules, 'weighted')
    return available, filled


@pytest.mark.parametrize('modes,overtime,extra,eligible', [
    (('regular', 'regular'), (False, False), False, True),
    (('any', 'any'), (True, False), False, True),
    (('overtime', 'regular'), (True, False), False, True),
    (('regular', 'overtime'), (False, True), False, True),
    (('overtime', 'overtime'), (True, True), False, True),
    (('regular', 'regular'), (True, False), False, False),
    (('regular', 'regular'), (False, True), False, False),
    (('overtime', 'overtime'), (True, False), False, False),
    (('overtime', 'overtime'), (False, True), False, False),
    (('overtime', 'overtime'), (False, False), True, True),
    (('regular', 'overtime'), (False, False), True, False),
])
@pytest.mark.parametrize('segmented', [False, True])
def test_recorded_credit(modes, overtime, extra, eligible, segmented):
    data = rota(modes, overtime, extra=extra, segmented=segmented)
    original = deepcopy(data)
    result = validation.evaluate(data)
    report = result['weekly_rounds']
    [place] = result['trainee_places']
    assert (report['reason'], place['filled']) == (('OPTIMAL', 1) if eligible else ('missing_link', 0))
    assert ('NOT_ELIGIBLE' in {f['code'] for f in result['findings']}) is not eligible
    assert credits(data) == (int(eligible), int(eligible))
    assert list(recorded_trainee_pairs(data, data['shifts'][0])) == ([(TRAINEE, SUPERVISOR)] if eligible else [])
    assert data == original


@pytest.mark.parametrize('mode,expected', [('regular', 1), ('overtime', 0)])
def test_absent_candidate_has_no_booked_overtime(mode, expected):
    data = rota(('overtime', mode), (True, True))
    [duty] = data['shifts']
    duty['participants'] = [p for p in duty['participants'] if p['person_id'] == SUPERVISOR]
    assert credits(data) == (expected, 0)


@pytest.mark.parametrize('fixed,change_modes,segmented', [
    ((True, True), False, False), ((True, False), False, False), ((False, True), False, False),
    ((False, False), False, False), ((False, False), True, False), ((False, False), False, True),
])
@pytest.mark.parametrize('overtime', [(False, False), (True, False), (False, True), (True, True)])
def test_solver_and_saved_rota_agree_on_actual_modes(fixed, change_modes, segmented, overtime):
    modes = tuple('overtime' if booked else 'regular' for booked in overtime)
    before = tuple(not flag for flag in overtime) if change_modes else overtime
    data = rota(modes, before, fixed=fixed, segmented=segmented)
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'OPTIMAL')
    draft = apply(data, result)
    [duty] = draft['shifts']
    assert {p['person_id']: p['overtime'] for p in duty['participants']} == {
        SUPERVISOR: overtime[0], TRAINEE: overtime[1]}
    checked = validation.evaluate(draft)
    for check in (result['validation'], checked):
        assert check['valid'] and check['weekly_rounds']['decision'] == 'proven'
        assert check['trainee_places'][0]['filled'] == 1
    assert credits(draft) == (1, 1)
    saved = score.schedule_score(draft, checked)
    preference = result['compiled_component_values']['preferences']
    assert preference == result['objective_components']['preferences']['value'] == saved['components']['preferences']['value']
    assert score.progress_score(result['summary']['score_saved']) == score.progress_score(saved)


@pytest.mark.parametrize('mode,offered,booked,expected', [
    ('regular', True, False, True), ('overtime', True, True, True),
    ('overtime', True, False, False), ('overtime', False, True, False), ('regular', True, True, False),
])
def test_reconciliation_retains_only_authorised_modes(mode, offered, booked, expected):
    from packages.domain.proposal_reconciliation import retain_bundles

    data = rota(('regular', mode), (False, booked), fixed=(True, False))
    if not offered:
        data['policies'].pop()
    [duty] = data['shifts']
    seats = {p['person_id']: p for p in duty['participants']}
    duty['participants'] = [seats[SUPERVISOR]]
    proposal = {'additions': [{'shift_id': duty['id'], 'participant': seats[TRAINEE]}], 'removals': []}
    bundle = {'shift_id': duty['id'], 'addition_indexes': [0], 'removal_indexes': []}
    kept, exact, status, _ = retain_bundles(data, proposal, {'pair': bundle}, subset_search_percent=20)
    assert (status, exact) == ('OPTIMAL', offered)
    assert kept == (['pair'] if expected else [])


@pytest.mark.parametrize('mode,overtime', [('regular', False), ('overtime', True)])
@pytest.mark.parametrize('locked', [False, True])
def test_ranked_turn_proof_retains_eligible_booked_mode(mode, overtime, locked):
    from tests.test_ranked_turns_solver import ranked_rule

    data = rota(('regular', mode), (False, overtime), fixed=(True, False))
    data['shifts'][0]['locked'] = locked
    peer = peer_of(data, TRAINEE)
    data['policies'][0] = ranked_rule(data, SUPERVISOR, [[TRAINEE, peer]])
    checked = validation.evaluate(data)
    ranked = checked['ranked_turns']
    assert (ranked['decision'], ranked['reason']) == ('proven', 'no_choices' if locked else 'OPTIMAL')
    turns = {row['person_id']: row['turns'] for row in ranked['rows']}
    assert turns == ({TRAINEE: 1} if locked else {TRAINEE: 1, peer: 0})
    assert checked['valid']


@pytest.mark.parametrize('keep,side', [(True, SUPERVISOR), (True, TRAINEE), (False, SUPERVISOR), (False, TRAINEE)])
@pytest.mark.parametrize('strict', [False, True])
def test_new_overtime_pair_survives_generation_scoring_and_apply(keep, side, strict):
    from packages.domain.proposal_reconciliation import reconcile

    overtime = (side == SUPERVISOR, side == TRAINEE)
    data = rota(tuple('overtime' if booked else 'regular' for booked in overtime), overtime)
    if not strict:
        data['policies'][0]['definition']['rule']['lines'].pop(0)
    [duty] = data['shifts']
    duty['participants'] = [p for p in duty['participants'] if keep and p['person_id'] == SUPERVISOR]
    updates = []
    result = cp_sat.generate(data, 5, workers=1, deterministic=True, progress=updates.append)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'OPTIMAL')
    assert len(result['additions']) == (1 if keep else 2) and not result['removals']
    indexes = list(range(len(result['additions'])))
    plan = reconcile(data, data, result, indexes, [], subset_search_percent=20)
    assert plan['status'] == 'ready' and plan['addition_indexes'] == indexes
    draft = apply(data, result)
    [duty] = draft['shifts']
    seats = {p['person_id']: p for p in duty['participants']}
    assert seats[TRAINEE]['supervisor_person_id'] == SUPERVISOR
    assert {pid for pid, seat in seats.items() if seat['overtime']} == {side}
    assert credits(draft) == (1, 1)
    checked = validation.evaluate(draft)
    assert checked['valid']
    if strict:
        assert checked['weekly_rounds']['reason'] == 'OPTIMAL'
    saved = score.progress_score(score.schedule_score(draft, checked))
    assert saved['total'] == 93.5
    assert saved['components']['preferences'] == result['compiled_component_values']['preferences'] == 0.675
    assert score.progress_score(result['summary']['score_saved']) == saved
    live = [u['best_score'] for u in updates if u.get('stage') == 'improving' and u.get('best_score')]
    assert live and live[-1] == saved


@pytest.mark.parametrize('offer', ['none', 'volunteer_required', 'open'])
@pytest.mark.parametrize('generate', [False, True])
def test_ranked_peer_needs_an_authorised_mode(offer, generate):
    from tests.test_ranked_turns_solver import ranked_rule

    data = rota(fixed=(True, False))
    peer = peer_of(data, TRAINEE)
    data['eligibilities'][-1]['duty_mode'] = 'overtime'
    data['policies'][0] = ranked_rule(data, SUPERVISOR, [[TRAINEE, peer]])
    if offer == 'none':
        data['policies'].pop()
    elif offer == 'volunteer_required':
        data['policies'][1]['definition']['rule']['volunteer_required'] = True
    if generate:
        result = cp_sat.generate(data, 5, workers=1, deterministic=True)
        assert (result['status'], result['solver_status']) == ('candidate_feasible', 'OPTIMAL')
        checked = result['validation']
    else:
        checked = validation.evaluate(data)
    ranked = checked['ranked_turns']
    assert checked['valid'] and (ranked['decision'], ranked['reason']) == ('proven', 'OPTIMAL')
    turns = {row['person_id']: row['turns'] for row in ranked['rows']}
    assert turns == ({TRAINEE: 1, peer: 0} if offer == 'open' else {TRAINEE: 1})


@pytest.mark.parametrize('fixed', [False, True])
def test_kept_overtime_trainee_does_not_need_a_new_offer(fixed):
    from tests.test_ranked_turns_solver import ranked_rule

    data = rota(('regular', 'overtime'), (False, True), fixed=(True, fixed))
    if not fixed:
        seat = next(p for p in data['shifts'][0]['participants'] if p['person_id'] == TRAINEE)
        seat['override_reason'] = 'Existing manual booking'
    peer = peer_of(data, TRAINEE)
    data['policies'] = [ranked_rule(data, SUPERVISOR, [[TRAINEE, peer]])]
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'OPTIMAL')
    assert not result['additions'] and not result['removals']
    for checked in (validation.evaluate(data), result['validation']):
        ranked = checked['ranked_turns']
        assert checked['valid'] and (ranked['decision'], ranked['reason']) == ('proven', 'OPTIMAL')
        assert [(row['person_id'], row['turns']) for row in ranked['rows']] == [(TRAINEE, 1)]


def test_missing_booked_turn_cannot_be_proven_as_no_choices():
    from tests.test_ranked_turns_solver import ranked_rule

    data = rota(('regular', 'overtime'), (False, True), fixed=(True, False))
    data['policies'].pop()
    checked = validation.evaluate(data)
    weekly = checked['weekly_rounds']
    assert (weekly['decision'], weekly['reason']) == ('unverified', 'INFEASIBLE')
    assert not current_round_proof(data, checked)
    data['policies'] = [ranked_rule(data, SUPERVISOR, [[TRAINEE]])]
    checked = validation.evaluate(data)
    ranked = checked['ranked_turns']
    assert not checked['valid']
    assert (ranked['decision'], ranked['reason']) == ('unverified', 'changed_links')


@pytest.mark.parametrize('booking,empty_pool', [
    ('missing_offer', False), ('absent', False), ('offered', False), ('fixed', False), ('override', False),
    ('locked', False), ('missing_offer', True), ('absent', True),
])
def test_ranked_baseline_includes_supervisor_without_a_counted_link(booking, empty_pool):
    from tests.test_ranked_turns_solver import ranked_rule

    data = rota(fixed=(True, False))
    [duty] = data['shifts']
    for definition in (data['types'][uid('day')]['definition'], duty['type_snapshot']['definition']):
        definition['requirements'][0]['maximum'] = 3
    peer = peer_of(data, SUPERVISOR)
    data['eligibilities'][-1]['duty_mode'] = 'overtime'
    original = next(p for p in duty['participants'] if p['person_id'] == SUPERVISOR)
    if booking != 'absent':
        seat = {**original, 'id': uid('peer-seat'), 'person_id': peer, 'overtime': True, 'fixed': booking == 'fixed'}
        if booking == 'override':
            seat['override_reason'] = 'Existing manual booking'
        duty['participants'].append(seat)
    duty['locked'] = booking == 'locked'
    if booking != 'offered':
        data['policies'].pop()
    # Weekly comparisons hold every supervisor in place, even without a new offer.
    weekly = validation.evaluate(data)['weekly_rounds']
    assert (weekly['decision'], weekly['reason']) == ('proven', 'OPTIMAL')
    data['policies'][0] = ranked_rule(data, peer if empty_pool else SUPERVISOR, [[TRAINEE]])
    checked = validation.evaluate(data)
    ranked = checked['ranked_turns']
    turns = [(row['person_id'], row['pool']['supervisor_person_id'], row['turns']) for row in ranked['rows']]
    assert turns == ([] if empty_pool else [(TRAINEE, SUPERVISOR, 1)])
    if booking == 'missing_offer':
        assert (ranked['decision'], ranked['reason']) == ('unverified', 'changed_links')
    elif empty_pool:
        assert (ranked['decision'], ranked['reason']) == ('not_applicable', 'no_counted_places')
    else:
        assert (ranked['decision'], ranked['reason']) == ('proven', 'no_choices' if duty['locked'] else 'OPTIMAL')
    assert checked['valid'] == current_round_proof(data, checked) == (booking != 'missing_offer')


def parallel_duties():
    data = rota()
    other, flexible = peer_of(data, SUPERVISOR), peer_of(data, TRAINEE)
    data['eligibilities'][-1]['duty_mode'] = 'overtime'
    lines = data['policies'][0]['definition']['rule']['lines']
    lines.pop()
    lines[0]['who']['conditions'][0]['values'].append(flexible)
    [busy] = data['shifts']
    for definition in (data['types'][uid('day')]['definition'], busy['type_snapshot']['definition']):
        definition['supervision']['trainees_per_supervisor'] = 2
        definition['requirements'][0].update(minimum=1, maximum=3)
    room = uid('room')
    data['locations'][room] = {**data['locations'][busy['location_id']], 'id': room}
    seats = {p['person_id']: p for p in busy['participants']}
    free = {**deepcopy(busy), 'id': uid('free'), 'location_id': room,
            'participants': [{**seats[SUPERVISOR], 'id': uid('other'), 'person_id': other}]}
    data['shifts'].append(free)
    data['focus_ids'].append(free['id'])
    busy['type_snapshot']['definition']['requirements'][0].update(minimum=2, target=3)
    seat = {**seats[TRAINEE], 'id': uid('flexible'), 'person_id': flexible, 'overtime': True, 'fixed': False}
    return data, seat


@pytest.mark.parametrize('fixed,minimum,decision', [(False, 2, 'avoidable'), (True, 2, 'proven'), (False, 3, 'proven')])
def test_weekly_overtime_can_move_without_worsening_minima(fixed, minimum, decision):
    data, seat = parallel_duties()
    busy, _ = data['shifts']
    busy['type_snapshot']['definition']['requirements'][0].update(minimum=minimum)
    busy['participants'].append({**seat, 'fixed': fixed})
    checked = validation.evaluate(data)
    report = checked['weekly_rounds']
    assert (report['decision'], report['reason']) == (decision, 'OPTIMAL')
    assert checked['valid'] == (decision == 'proven')


def test_weekly_selection_refuses_avoidable_overtime_split():
    from packages.domain.proposal_reconciliation import reconcile

    data, seat = parallel_duties()
    busy, free = data['shifts']
    proposal = {'additions': [{'shift_id': busy['id'], 'participant': seat}], 'removals': []}
    plan = reconcile(data, data, proposal, [0], [], subset_search_percent=20)
    assert (plan['status'], plan['addition_indexes']) == ('unresolved', [])
    assert plan['rejected_rounds']['decision'] == 'avoidable'
    seat['supervisor_person_id'] = free['participants'][0]['person_id']
    proposal['additions'][0]['shift_id'] = free['id']
    plan = reconcile(data, data, proposal, [0], [], subset_search_percent=20)
    assert (plan['status'], plan['addition_indexes']) == ('ready', [0])
    assert plan['validation']['weekly_rounds']['decision'] == 'proven'
