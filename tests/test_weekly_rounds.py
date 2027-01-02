"""Weekly first places use the legal joint roster and the final selection."""
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

import pytest
from ortools.sat.python import cp_model

from packages.domain.cp_sat import generate
from packages.domain.proposal_reconciliation import reconcile
from packages.domain.rule_lines import expand
from packages.domain.validation import evaluate, prepare_draft_type_safety
from tests.golden_checks import feasible, place, shift
from tests.golden_safety import policy
from tests.test_stored_check_after_apply import assert_check_current


@pytest.fixture(scope='module')
def supervision(golden_case):
    return golden_case('A-SPREAD-01', lambda data, ids, spec: (data, ids))


def weekly(supervision, members, holders, *, days=1, pool=None):
    data, ids = deepcopy(supervision)
    order = policy(data, ids['order'])
    data['policies'] = [order]
    [line] = order['definition']['rule']['lines']
    line['numbers']['session_priority']['level'] = 'mandatory'
    line['settings'] = {'allocation_preference': {'strict_weekly_group': 1}}
    expand(order, stored_goal=False)

    def people(key, size):
        original = ids[key]
        result = [original]
        for _ in range(size - 1):
            pid = str(uuid4())
            result.append(pid)
            data['people'][pid] = {**data['people'][original], 'id': pid}
            for table in ('memberships', 'eligibilities', 'grants'):
                data[table].extend([{**r, 'id': str(uuid4()), 'person_id': pid}
                                    for r in data[table] if r['person_id'] == original])
        return result
    supervisors = people('p0', holders)
    trainees = people('p2', pool or members)
    data['people'] = {pid: data['people'][pid] for pid in supervisors + trainees}
    data['shifts'] = [shift(data, ids[key]) for key in ('one', 'two')[:days]]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    for definition in [data['types'][ids['duty_type']]['definition'],
                       *(s['type_snapshot']['definition'] for s in data['shifts'])]:
        definition['requirements'][0].update(minimum=members + holders, maximum=members + holders)
        definition['supervision'].update(trainees_per_supervisor=None, require_pairing=False)
    for duty in data['shifts']:
        place(data, duty['id'], [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                                 for pid in supervisors])
    return data, supervisors, trainees


@pytest.mark.parametrize('members,holders,expected', [
    (5, 4, [1, 1, 1, 2]), (2, 4, [0, 0, 1, 1]), (2, 2, [1, 1]), (7, 3, [2, 2, 3]),
    (7, 7, [1] * 7)])
def test_strict_rounds_include_eligible_zero_peers(supervision, members, holders, expected):
    data, supervisors, _ = weekly(supervision, members, holders)
    original = deepcopy(data)
    result = generate(data, 5, deterministic=True)
    assert data == original
    candidate = feasible(data, result)
    report = result['validation']['weekly_rounds']
    assert report['decision'] == 'proven'
    assert sorted(len(cell['links']) for cell in report['supervisors']) == expected
    assert all(cell['opportunities'] == members for cell in report['supervisors'])
    if holders == 7:
        import json
        from apps.api.serialization import job_result_projection
        from packages.domain.conditions import active_rules

        [active] = active_rules(data)
        assert active['definition']['rule']['strict_weekly_group'] == 1
        persisted = json.loads(json.dumps(job_result_projection('generation', result)))['result']
        assert persisted['validation']['weekly_rounds'] == report
        plan = reconcile(data, data, persisted, list(range(7)), [], subset_search_percent=20)
        assert plan['status'] == 'ready'
        assert {p['supervisor_person_id'] for p in plan['data']['shifts'][0]['participants']
                if p['person_id'] not in supervisors} == set(supervisors)
    if holders in (4, 7) and members >= 5:
        skewed = [0, 0, 1, 1, 2] if members == 5 else [0, 0, 0, 1, 1, 1, 2]
        for trainee, index in zip([p for p in candidate['shifts'][0]['participants']
                                   if p['person_id'] not in supervisors], skewed, strict=True):
            trainee['supervisor_person_id'] = supervisors[index]
        assert evaluate(candidate)['weekly_rounds']['decision'] == 'avoidable'


@pytest.mark.parametrize('before', [
    pytest.param('new', id='new-draft'),
    pytest.param(None, id='older-not-supervised'),
    pytest.param({'trainees_per_supervisor': None}, id='older-no-limit'),
    pytest.param({'trainees_per_supervisor': 4}, id='older-higher-limit'),
])
def test_an_older_draft_is_spread_by_the_supervision_of_today(supervision, before):
    """Every #5315 weekly-rounds row has the same answer from generation and the check."""
    data, _, _ = weekly(supervision, 5, 3)
    [session] = data['shifts']
    duty = data['types'][session['assignment_type_id']]
    for definition in (duty['definition'], session['type_snapshot']['definition']):
        definition['supervision'].update(trainees_per_supervisor=2)
    new = generate(deepcopy(data), 5, deterministic=True)
    if before == 'new':
        old = new
    else:
        stored = session['type_snapshot']['definition']
        stored['supervision'] = before and {**stored['supervision'], **before}
        duty['revision'] = session['type_revision'] + 1
        data['_draft_type_safety'] = prepare_draft_type_safety(data, data['shifts'])
        old = generate(data, 5, deterministic=True)
    spread = [sorted(len(cell['links']) for cell in result['validation']['weekly_rounds']['supervisors']) for result in (old, new)]
    assert old['status'] == new['status'] and spread == [[1, 2, 2]] * 2
    candidate = feasible(data, old)
    checked = evaluate(candidate)
    generated = old['validation']['weekly_rounds']
    assert (generated['decision'], generated['reason']) == (checked['weekly_rounds']['decision'], checked['weekly_rounds']['reason']) == ('proven', 'OPTIMAL')
    assert checked['valid']
    if before == {'trainees_per_supervisor': 4}:
        supervisors = [p['person_id'] for p in candidate['shifts'][0]['participants']
                       if p['participation'] == 'supervisor']
        worse = deepcopy(candidate)
        for duty in worse['shifts']:
            for participant in duty['participants']:
                if participant['participation'] == 'trainee':
                    participant['supervisor_person_id'] = supervisors[0]
        refused = evaluate(worse)
        assert not refused['valid'] and refused['weekly_rounds']['decision'] == 'avoidable'


def test_prior_locked_duty_outside_focus_and_distinct_trainees(supervision):
    data, supervisors, trainees = weekly(supervision, 1, 2, days=2, pool=2)
    prior, later = data['shifts']
    prior['participants'].append({**prior['participants'][0], 'id': str(uuid4()), 'person_id': trainees[0],
                                  'participation': 'trainee', 'supervisor_person_id': supervisors[0]})
    prior['locked'] = True
    data['focus_ids'] = [later['id']]
    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible' and not result['removals']
    [addition] = result['additions']
    link = addition['participant']
    assert (link['person_id'], link['supervisor_person_id']) == (trainees[1], supervisors[1])
    assert evaluate(feasible(data, result))['weekly_rounds']['decision'] == 'proven'


def test_strict_rounds_recheck_reconciled_links_and_cannot_reuse_old_proof(supervision, monkeypatch):
    data, supervisors, _ = weekly(supervision, 2, 2)
    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible'
    assert reconcile(data, data, result, [0, 1], [], subset_search_percent=20)['status'] == 'ready'
    for row in result['additions']:
        row['participant']['supervisor_person_id'] = supervisors[0]
    assert not reconcile(data, data, result, [0, 1], [], subset_search_percent=20)['addition_indexes']
    candidate = deepcopy(data)
    candidate['shifts'][0]['participants'].extend(r['participant'] for r in result['additions'])
    from packages.domain.solver_control import SolverControl
    for status in (cp_model.FEASIBLE, cp_model.UNKNOWN):
        monkeypatch.setattr(SolverControl, 'solve', lambda *_: status)
        report = evaluate(candidate)
        assert not report['valid'] and report['weekly_rounds']['decision'] == 'unverified'


def test_distinct_trainees_across_lines_and_separate_weekly_groups(supervision):
    data, supervisors, _ = weekly(supervision, 1, 2, days=2, pool=2)
    line, = data['policies'][0]['definition']['rule']['lines']
    lines = []
    for index in range(2):
        lines.append({**deepcopy(line), 'id': str(uuid4()),
                      'starts_on': f'2027-01-0{4 + index}', 'ends_on': f'2027-01-0{5 + index}',
                      'numbers': {'session_priority': {'value': 20 - index, 'level': 'mandatory'}}})
    data['policies'][0]['definition']['rule']['lines'] = lines
    result = generate(data, 5, deterministic=True)
    draft = feasible(data, result)
    links = [p for duty in draft['shifts'] for p in duty['participants'] if p['person_id'] not in supervisors]
    assert len({p['person_id'] for p in links}) == 2
    assert Counter(p['supervisor_person_id'] for p in links) == Counter(supervisors)
    for p in links:
        p['supervisor_person_id'] = supervisors[0]
    assert evaluate(draft)['weekly_rounds']['decision'] == 'avoidable'
    draft['policies'][0]['definition']['rule']['lines'][1]['settings']['allocation_preference']['strict_weekly_group'] = 2
    assert evaluate(draft)['weekly_rounds']['decision'] == 'proven'


def test_four_services_share_weekly_rounds_and_prove_the_actual_subset(supervision):
    data, supervisors, trainees = weekly(supervision, 5, 4)
    [first] = data['shifts']
    [service] = first['service_ids']
    [line] = data['policies'][0]['definition']['rule']['lines']
    lines, duties = [], []
    for i, supervisor in enumerate(supervisors):
        sid, clinic, room = (str(uuid4()) for _ in range(3))
        data['services'][clinic] = {**data['services'][service], 'id': clinic}
        data['locations'][room] = {**data['locations'][first['location_id']], 'id': room}
        data['eligibilities'].extend([{**row, 'id': str(uuid4()), 'service_id': clinic}
                                      for row in data['eligibilities'] if row['service_id'] == service])
        duty = {**deepcopy(first), 'id': sid, 'service_ids': [clinic], 'location_id': room}
        duty['type_snapshot']['definition']['requirements'][0].update(minimum=1, maximum=3)
        duties.append(duty)
        lines.append({**deepcopy(line), 'id': str(uuid4()),
                      'where': {'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
                      'numbers': {'session_priority': {'value': 40 - 10 * i, 'level': 'mandatory'}}})
    data['types'][first['assignment_type_id']]['definition']['requirements'][0].update(minimum=1, maximum=3)
    data['shifts'] = duties
    data['focus_ids'] = [s['id'] for s in duties]
    data['policies'][0]['definition']['rule']['lines'] = lines
    for duty, pid in zip(duties, supervisors, strict=True):
        place(data, duty['id'], [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}])
    # Supervisors and unused capacity alone do not request any work.
    empty = generate(data, 5, deterministic=True)
    assert empty['status'] == 'candidate_feasible' and not empty['additions']
    # Five real target places, initially concentrated 2-2-1-0. The destinations
    # remain advisory so the fourth service can receive its first turn.
    for duty, target in zip(duties, (3, 3, 2, None), strict=True):
        duty['type_snapshot']['definition']['requirements'][0]['target'] = target
    result = generate(data, 5, deterministic=True)
    draft = feasible(data, result)
    assert [len(s['participants']) - 1 for s in draft['shifts']] == [2, 1, 1, 1]
    assert {a['participant']['person_id'] for a in result['additions']} == set(trainees)
    # Leaving out the fourth service keeps an avoidable second place in the first.
    omit_last = [i for i, a in enumerate(result['additions']) if a['shift_id'] != duties[-1]['id']]
    bad = reconcile(data, data, result, omit_last, [], subset_search_percent=20)
    assert not bad['addition_indexes']
    drop_second = next(i for i, a in enumerate(result['additions']) if a['shift_id'] == duties[0]['id'])
    good = reconcile(data, data, result, [i for i in range(5) if i != drop_second], [], subset_search_percent=20)
    assert good['status'] == 'ready' and good['validation']['weekly_rounds']['decision'] == 'proven'
    # A 2-2-1-0 roster has the right volume and still fails.
    last = draft['shifts'][-1]
    moved = next(p for p in last['participants'] if p['person_id'] in trainees)
    last['participants'].remove(moved)
    draft['shifts'][1]['participants'].append({**moved, 'supervisor_person_id': supervisors[1]})
    report = evaluate(draft)['weekly_rounds']
    assert report['decision'] == 'avoidable'

    # Once booked, the five places survive even when no target remains.
    for duty in draft['shifts']:
        duty['type_snapshot']['definition']['requirements'][0]['target'] = None
    draft['generation_options'] = {**draft.get('generation_options', {}), 'mode': 'rebalance'}
    repaired = generate(draft, 5, deterministic=True)
    verified = feasible(draft, repaired)
    assert [len(s['participants']) - 1 for s in verified['shifts']] == [2, 1, 1, 1]
    assert all(s['participants'][0]['fixed'] for s in verified['shifts'])
    additions, removals = [list(range(len(repaired[key]))) for key in ('additions', 'removals')]
    assert additions and removals
    plan = reconcile(draft, draft, repaired, additions, removals, subset_search_percent=20)
    assert plan['status'] == 'ready' and plan['validation']['weekly_rounds']['decision'] == 'proven'
    assert [len(s['participants']) - 1 for s in plan['data']['shifts']] == [2, 1, 1, 1]
    rejected = reconcile(draft, draft, repaired, [], removals, subset_search_percent=20)
    assert not rejected['removal_indexes'] and rejected['rejected_rounds']['reason'] == 'trainee_volume_reduced'


@pytest.mark.parametrize('spread', ['spread', 'weekly'])
def test_named_attachment_can_force_repeats_but_cannot_waive_the_gap(supervision, spread):
    data, supervisors, trainees = weekly(supervision, 2, 2)
    data['mentorships'] = [{'id': str(uuid4()), 'person_id': pid, 'mentor_id': supervisors[0],
                            'strength': 'required', 'starts_on': '2027-01-01', 'active': True} for pid in trainees]
    result = generate(data, 5, deterministic=True)
    draft = feasible(data, result)
    assert [a['participant']['supervisor_person_id'] for a in result['additions']] == [supervisors[0]] * 2
    assert {p['reason'] for cell in result['validation']['weekly_rounds']['supervisors']
            for p in cell['links']} == {'required_attachment'}
    original, ids = supervision
    limit = policy(original, ids[spread])
    draft['policies'].append(deepcopy(limit))
    assert not evaluate(draft)['valid']
    data['policies'].append(deepcopy(limit))
    conflict = generate(data, 5, deterministic=True)
    assert conflict['status'] == 'requirements_conflict' and conflict['weighted_status'] == 'INFEASIBLE'


def test_incomplete_generation_has_no_applicable_candidate(supervision):
    data, _, _ = weekly(supervision, 5, 4)
    result = generate(data, 0.000001, deterministic=True)
    assert not result['additions'] and not result['removals'] and not result.get('optimality_proven')


@pytest.mark.parametrize('mode', ['allowed_ranks', 'capacity'])
def test_restricted_and_flexible_trainees_share_only_legal_places(supervision, mode):
    from packages.contracts.schemas import PolicyDefinition

    data, supervisors, trainees = weekly(supervision, 2, 2)
    original, ids = supervision
    source = policy(original, ids['spread'])
    data['policies'].append(deepcopy(source))
    extra = str(uuid4())
    data['categories'][extra] = {**data['categories'][ids['trainee_rank']], 'id': extra}
    restriction = ({'trainee_category_ids': [extra]} if mode == 'allowed_ranks'
                   else {'maximum': 0, 'overflow_maximum': 1, 'overflow_category_ids': [extra]})
    limit = PolicyDefinition.model_validate({'severity': 'mandatory', 'scope': {'person_id': supervisors[1]},
        'rule': {'kind': 'supervision_limit', 'mode': mode, **restriction}})
    data['policies'].append({**source, 'id': str(uuid4()), 'kind': 'supervision_limit',
                             'definition': limit.model_dump(mode='json')})
    only_one = generate(data, 5, deterministic=True)
    feasible(data, only_one)
    [cell] = only_one['validation']['weekly_rounds']['supervisors']
    assert cell['supervisor_person_id'] == supervisors[0] and len(cell['links']) == 2
    [excluded] = only_one['validation']['weekly_rounds']['excluded']
    assert excluded['supervisor_person_id'] == supervisors[1]
    assert excluded['reasons'] == ['rank' if mode == 'allowed_ranks' else 'capacity']
    row = next(m for m in data['memberships'] if m['person_id'] == trainees[1])
    data['memberships'].append({**row, 'id': str(uuid4()), 'category_id': extra})
    both = generate(data, 5, deterministic=True)
    feasible(data, both)
    assert {a['participant']['person_id']: a['participant']['supervisor_person_id']
            for a in both['additions']} == dict(zip(trainees, supervisors, strict=True))
    assert sorted(cell['opportunities'] for cell in both['validation']['weekly_rounds']['supervisors']) == [1, 2]


def test_ranked_week_rejects_an_avoidable_repeat_with_unequal_opportunities(supervision):
    data, supervisors, trainees = weekly(supervision, 1, 2, days=2, pool=2)
    earlier, later = data['shifts']
    earlier['participants'].pop()
    earlier['type_snapshot']['definition']['requirements'][0].update(minimum=2, maximum=2)
    earlier['participants'].append({**earlier['participants'][0], 'id': str(uuid4()), 'person_id': trainees[0],
                                    'participation': 'trainee', 'supervisor_person_id': supervisors[0]})
    earlier['locked'] = True
    data['generation_session_ids'] = [later['id']]
    result = generate(data, 5, deterministic=True)
    draft = feasible(data, result)
    [new] = result['additions']
    assert new['participant']['supervisor_person_id'] == supervisors[1]
    changed = next(p for p in draft['shifts'][1]['participants'] if p['person_id'] in trainees)
    changed['supervisor_person_id'] = supervisors[0]
    assert evaluate(draft)['weekly_rounds']['decision'] == 'avoidable'


@pytest.mark.parametrize('rule', [
    {'kind': 'max_duties', 'window': 'week', 'maximum': 1},
    {'kind': 'min_rest', 'hours': 24},
])
def test_local_opportunities_are_not_witnesses_against_fixed_work(supervision, rule):
    from packages.contracts.schemas import PolicyDefinition

    data, supervisors, trainees = weekly(supervision, 1, 1, days=2, pool=2)
    earlier, later = data['shifts']
    earlier['locked'] = True
    earlier['participants'].append({**earlier['participants'][0], 'id': str(uuid4()), 'person_id': trainees[0],
                                    'participation': 'trainee', 'supervisor_person_id': supervisors[0]})
    data['generation_session_ids'] = [later['id']]
    limit = PolicyDefinition.model_validate({'severity': 'mandatory', 'scope': {'person_id': trainees[0]},
                                             'rule': rule})
    data['policies'].append({**policy(supervision[0], supervision[1]['spread']), 'id': str(uuid4()),
                              'kind': rule['kind'], 'definition': limit.model_dump(mode='json')})
    result = generate(data, 5, deterministic=True)
    draft = feasible(data, result)
    [cell] = result['validation']['weekly_rounds']['supervisors']
    assert (cell['baseline'], cell['opportunities'], cell['feasible'], cell['unverified']) == (1, 3, 2, 1)
    plan = reconcile(data, data, result, [0], [], subset_search_percent=20)
    [checked] = plan['validation']['weekly_rounds']['supervisors']
    assert (checked['opportunities'], checked['feasible'], checked['unverified']) == (3, 2, 0)
    assert [p['person_id'] for p in draft['shifts'][1]['participants'] if p['participation'] == 'trainee'] == trainees[1:]


def test_fixed_link_consumes_capacity_and_removing_every_trainee_is_held(supervision):
    data, supervisors, trainees = weekly(supervision, 2, 2)
    duty = data['shifts'][0]
    for definition in [data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']]:
        definition['supervision']['trainees_per_supervisor'] = 1
        definition['requirements'][0].update(minimum=2, target=4)
    duty['participants'].append({**duty['participants'][0], 'id': str(uuid4()), 'person_id': trainees[0],
                                 'participation': 'trainee', 'supervisor_person_id': supervisors[0]})
    result = generate(data, 5, deterministic=True)
    draft = feasible(data, result)
    checked = reconcile(data, data, result, [0], [], subset_search_percent=20)
    cells = {cell['supervisor_person_id']: cell for cell in checked['validation']['weekly_rounds']['supervisors']}
    first = cells[supervisors[0]]
    assert (first['opportunities'], first['feasible'], first['unverified']) == (2, 1, 0)
    assert cells[supervisors[1]]['feasible'] == 1
    removals = []
    for p in draft['shifts'][0]['participants']:
        if p['person_id'] in trainees:
            p['fixed'] = False
            removals.append({'shift_id': duty['id'], 'assignment_id': p['id'], 'person_id': p['person_id']})
    held = reconcile(draft, draft, {'additions': [], 'removals': removals}, [], [0, 1], subset_search_percent=20)
    assert not held['removal_indexes'] and held['rejected_rounds']['reason'] == 'trainee_volume_reduced'


@pytest.mark.parametrize(('minimum', 'target', 'requested'), [
    (2, None, 0), (3, None, 1), (4, None, 2), (2, 4, 2)])
def test_weekly_capacity_does_not_request_work(supervision, minimum, target, requested):
    data, _, _ = weekly(supervision, 5, 2)
    [duty] = data['shifts']
    for definition in (data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=minimum, target=target, maximum=7)
        # Two overlapping intervals can be covered by the same people.
        definition['requirements'].append({**definition['requirements'][0], 'from_minute': 30})
    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible'
    assert len(result['additions']) == requested and not result['removals']
    if not requested:
        assert result['validation']['weekly_rounds']['decision'] == 'not_applicable'
        return
    draft = feasible(data, result)
    assert evaluate(draft)['weekly_rounds']['decision'] == 'proven'
    for selection in ([0], list(range(requested))):
        plan = reconcile(data, data, result, selection, [], subset_search_percent=20)
        assert plan['status'] == 'ready' and plan['addition_indexes'] == selection
        assert plan['validation']['weekly_rounds']['decision'] == 'proven'


def mandatory(data, supervision, pid, rule):
    from datetime import date
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.time import local_midnight

    limit = PolicyDefinition.model_validate({'severity': 'mandatory', 'scope': {'person_id': pid}, 'rule': rule})
    data['policies'].append({**policy(supervision[0], supervision[1]['spread']), 'id': str(uuid4()),
                              'kind': rule['kind'], 'definition': limit.model_dump(mode='json')})
    if rule['kind'] == 'block_quota' and 'quota_context' not in data:
        zone = data['organisation']['timezone']
        data['quota_context'] = {
            'start': local_midnight(date.fromisoformat(data['workspace']['starts_on']), zone).isoformat(),
            'end': local_midnight(date.fromisoformat(data['workspace']['ends_on']), zone).isoformat(),
            'complete': True,
            'limit_exceeded': False,
            'publications': [],
            'planned_publication_intervals': [],
        }


@pytest.mark.parametrize(('rule', 'code'), [
    ({'kind': 'max_duties', 'window': 'week', 'maximum': 1}, 'MAX_DUTIES'),
    ({'kind': 'min_rest', 'hours': 24}, 'MIN_REST')])
def test_existing_workload_breach_remains_visible_without_a_false_weekly_conflict(supervision, rule, code):
    data, supervisors, _ = weekly(supervision, 2, 2, days=2)
    mandatory(data, supervision, supervisors[0], rule)
    if code == 'MIN_REST':
        data['generation_options'] = {**(data.get('generation_options') or {}), 'mode': 'fill_gaps'}
        for duty in data['shifts']:
            duty['participants'][0]['fixed'] = False
    # The comparison is diagnostic only. A protected safety violation
    # cannot be relaxed by generation or used to authorize the selection.
    safe = deepcopy(data)
    safe['policies'].pop()
    proposal = generate(safe, 5, deterministic=True)
    assert len(proposal['additions']) == 4 and not proposal['removals']
    draft = feasible(safe, proposal)
    draft['policies'] = data['policies']
    check = evaluate(draft)
    assert not check['valid'] and check['weekly_rounds']['decision'] == 'proven'
    assert {f['code'] for f in check['findings'] if f['severity'] == 'error'} == {code}
    plan = reconcile(data, data, proposal, list(range(4)), [], subset_search_percent=20)
    assert plan['status'] == 'unresolved' and not plan['addition_indexes']
    blocked = generate(data, 5, deterministic=True)
    assert not blocked['additions'] and not blocked['removals']


@pytest.mark.parametrize('protection', ['fixed', 'locked', 'context'])
def test_protected_trainee_needs_a_named_link_before_search(supervision, protection):
    data, _, trainees = weekly(supervision, 1, 1, days=2)
    prior, later = data['shifts']
    prior['participants'].append({**prior['participants'][0], 'id': str(uuid4()), 'person_id': trainees[0],
                                  'participation': 'trainee', 'fixed': protection == 'fixed'})
    prior['locked'] = protection == 'locked'
    if protection == 'context':
        data['focus_ids'] = [later['id']]
    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'invalid_inputs' and not result['additions']
    [issue] = result['issues']
    assert (issue['code'], issue['shift_id'], issue['person_id']) == ('SUPERVISION_PAIRING', prior['id'], trainees[0])
    assert 'supervisor' in issue['message']


def test_optional_strict_repeat_cannot_take_a_non_strict_request(supervision):
    data, (first, second), (fixed, flexible) = weekly(supervision, 2, 2, days=2)
    prior, clinic = data['shifts']
    ward = deepcopy(clinic)
    room, service = str(uuid4()), str(uuid4())
    [original] = clinic['service_ids']
    data['services'][service] = {**data['services'][original], 'id': service, 'location_id': room}
    data['locations'][room] = {**data['locations'][clinic['location_id']], 'id': room}
    data['eligibilities'].extend([{**row, 'id': str(uuid4()), 'service_id': service}
                                  for row in data['eligibilities'] if row['service_id'] == original])
    ward.update(id=str(uuid4()), location_id=room, service_ids=[service])
    data['shifts'].append(ward)
    data['focus_ids'].append(ward['id'])
    [line] = data['policies'][0]['definition']['rule']['lines']
    line['where'] = {'conditions': [{'field': 'service_ids', 'values': [original]}]}
    for definition in [data['types'][prior['assignment_type_id']]['definition'],
                       *(s['type_snapshot']['definition'] for s in data['shifts'])]:
        definition['requirements'][0].update(minimum=1, maximum=3)
    ward['type_snapshot']['definition']['requirements'][0].update(maximum=2, target=2)
    senior = {'person_id': first, 'participation': 'supervisor', 'fixed': True}
    place(data, prior['id'], [senior, {'person_id': fixed, 'participation': 'trainee', 'fixed': True,
                                     'supervisor_person_id': first}])
    prior['locked'] = True
    place(data, clinic['id'], [senior])
    place(data, ward['id'], [{**senior, 'person_id': second}])
    data['availability'].append({'id': str(uuid4()), 'kind': 'recorded_leave', 'person_id': fixed,
                                 'start': clinic['start'], 'end': clinic['end']})
    result = generate(data, 5, deterministic=True)
    [added] = result['additions']
    assert (added['shift_id'], added['participant']['person_id']) == (ward['id'], flexible)
    assert evaluate(feasible(data, result))['weekly_rounds']['decision'] == 'proven'
    plan = reconcile(data, data, result, [0], [], subset_search_percent=20)
    assert plan['status'] == 'ready' and plan['validation']['weekly_rounds']['decision'] == 'proven'


def test_weekly_distinct_trainees_cannot_spend_an_extra_duty(supervision):
    from tests.scheduler_departments import apply

    data, _, (regular, reserve) = weekly(supervision, 1, 1, days=2, pool=2)
    quota = {'kind': 'block_quota', 'starts_on': '2027-01-04', 'ends_on': '2027-01-06',
             'metric': 'duties', 'comparison': 'range', 'amount': 0, 'maximum_amount': 1, 'shortage_only': True}
    mandatory(data, supervision, reserve, quota)
    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible', result.get('message')
    assert result['shortage_proof']['minimum'] == 0
    assert [a['participant']['person_id'] for a in result['additions']] == [regular, regular]
    draft = apply(data, result)
    assert evaluate(draft)['weekly_rounds']['decision'] == 'proven'
    plan = reconcile(data, data, result, [0, 1], [], subset_search_percent=20)
    assert plan['status'] == 'ready' and plan['addition_indexes'] == [0, 1]
    assert plan['validation']['weekly_rounds']['decision'] == 'proven'
    # If both people have zero base, splitting the two duties costs the same total extras.
    mandatory(draft, supervision, regular, {**quota, 'maximum_amount': 2})
    assert evaluate(draft)['weekly_rounds']['decision'] == 'avoidable'


@pytest.mark.parametrize('requested', range(6))
def test_individual_minima_only_request_the_bound_trainees(supervision, requested):
    data, _, trainees = weekly(supervision, 5, 2)
    [duty] = data['shifts']
    for definition in (data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=2, maximum=7)
    for trainee in trainees[:requested]:
        mandatory(data, supervision, trainee, {'kind': 'block_quota', 'starts_on': '2027-01-04',
            'ends_on': '2027-01-05', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1})
    result = generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible' and not result['removals']
    assert {a['participant']['person_id'] for a in result['additions']} == set(trainees[:requested])
    if requested:
        check = evaluate(feasible(data, result))
        assert check['valid'] and check['weekly_rounds']['decision'] == 'proven'
        plan = reconcile(data, data, result, list(range(requested)), [], subset_search_percent=20)
        assert plan['status'] == 'ready' and plan['validation']['weekly_rounds']['decision'] == 'proven'


def test_coverage_gap_is_independent_of_weekly_rounds(supervision):
    data, _, _ = weekly(supervision, 2, 2)
    [duty] = data['shifts']
    for definition in (data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=5, maximum=5)
    result = generate(data, 5, deterministic=True, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps'
    assert result['validation']['weekly_rounds']['decision'] == 'proven'
    assert len(result['additions']) == 2
    for selection in ([0, 1], [0]):
        plan = reconcile(data, data, result, selection, [], subset_search_percent=20)
        assert plan['status'] == 'ready' and plan['addition_indexes'] == selection
        for check in (plan['validation'], evaluate(plan['data'])):
            assert check['weekly_rounds']['decision'] == 'proven'
            assert not check['valid']
            assert {f['code'] for f in check['findings'] if f['severity'] == 'error'} == {'COVERAGE_GAP'}


@pytest.mark.parametrize('second_group', [False, True])
def test_golden_first_turn_precedes_desired_cover_but_cannot_worsen_a_minimum(supervision, second_group):
    data, (first, second), trainees = weekly(supervision, 2, 2, days=2, pool=3 if second_group else 2)
    fixed, flexible = trainees[:2]
    a, b = data['shifts']
    room = str(uuid4())
    data['locations'][room] = {**data['locations'][a['location_id']], 'id': room}
    b.update(start=a['start'], end=a['end'], location_id=room)
    for definition in (data['types'][a['assignment_type_id']]['definition'], a['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=1, maximum=3, target=None)
    b['type_snapshot']['definition']['requirements'][0].update(minimum=2, maximum=3, target=3)
    if second_group:
        # Only the second service has candidates in two pools. The requested
        # resident can still move to the first without moving a fellow.
        rule = data['policies'][0]['definition']['rule']
        [line] = rule['lines']
        line['who'] = {'conditions': [{'field': 'person_ids', 'values': [fixed, flexible]}]}
        other = {**deepcopy(line), 'id': str(uuid4()),
                 'who': {'conditions': [{'field': 'person_ids', 'values': [trainees[2]]}]},
                 'where': {'conditions': [{'field': 'location_ids', 'values': [room]}]},
                 'settings': {'allocation_preference': {'strict_weekly_group': 2}}}
        rule['lines'].append(other)
        mandatory(data, supervision, flexible, {'kind': 'block_quota', 'starts_on': '2027-01-04',
                  'ends_on': '2027-01-05', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1})
    place(data, a['id'], [{'person_id': first, 'participation': 'supervisor', 'fixed': True}])
    place(data, b['id'], [{'person_id': second, 'participation': 'supervisor', 'fixed': True},
                          {'person_id': fixed, 'participation': 'trainee', 'fixed': True, 'supervisor_person_id': second}])
    result = generate(data, 5, deterministic=True)
    [addition] = result['additions']
    assert (addition['shift_id'], addition['participant']['person_id'],
            addition['participant']['supervisor_person_id']) == (a['id'], flexible, first)
    assert result['validation']['weekly_rounds']['decision'] == 'proven'
    plan = reconcile(data, data, result, [0], [], subset_search_percent=20)
    assert plan['status'] == 'ready' and evaluate(plan['data'])['weekly_rounds']['decision'] == 'proven'
    b['participants'].append({**addition['participant'], 'id': str(uuid4()), 'supervisor_person_id': second})
    assert evaluate(data)['weekly_rounds']['decision'] == 'avoidable'
    b['type_snapshot']['definition']['requirements'][0].update(minimum=3, target=None)
    assert evaluate(data)['weekly_rounds']['decision'] == 'proven'


def test_review_cannot_trade_a_gap_for_one_on_a_different_duty(supervision):
    data, [holder], [trainee] = weekly(supervision, 1, 1, days=2)
    first, second = data['shifts']
    place(data, first['id'], [{'person_id': holder, 'participation': 'supervisor', 'fixed': True},
          {'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': holder, 'fixed': False}])
    booked = first['participants'][-1]
    proposal = {'removals': [{'assignment_id': booked['id'], 'shift_id': first['id'], 'person_id': trainee}],
                'additions': [{'shift_id': second['id'], 'participant': {
                    **booked, 'id': str(uuid4()), 'shift_id': second['id'],
                    'start': second['start'], 'end': second['end']}}]}
    plan = reconcile(data, data, proposal, [0], [0], subset_search_percent=20)
    assert not plan['removal_indexes'] and plan['status'] != 'ready'
    assert any(p['id'] == booked['id'] for p in plan['data']['shifts'][0]['participants'])


@pytest.mark.parametrize('quota', [False, True])
def test_rounds_preserve_each_gap_from_the_required_tier(supervision, monkeypatch, quota):
    from packages.domain.solver_control import SolverControl

    data, (first, second), (fixed, flexible) = weekly(supervision, 2, 2, days=2)
    a, b = data['shifts']
    for definition in (data['types'][a['assignment_type_id']]['definition'], a['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=2, maximum=2)
    senior = {'person_id': first, 'participation': 'supervisor', 'fixed': True}
    if quota:
        # Two identical minimums compete for one later place. Repeating a
        # trainee cannot be avoided at the cost of moving the quota breach.
        place(data, a['id'], [senior, {'person_id': fixed, 'participation': 'trainee', 'fixed': True,
                                      'supervisor_person_id': first}])
        a['locked'] = True
        b['type_snapshot']['definition']['requirements'][0].update(minimum=2, maximum=2)
        place(data, b['id'], [{**senior, 'person_id': second}])
        mandatory(data, supervision, first, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
        for pid in (fixed, flexible):
            mandatory(data, supervision, pid, {'kind': 'block_quota', 'starts_on': '2027-01-05',
                'ends_on': '2027-01-06', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1})
        options = [(b, fixed), (b, flexible)]
    else:
        room = str(uuid4())
        data['locations'][room] = {**data['locations'][a['location_id']], 'id': room}
        b.update(start=a['start'], end=a['end'], location_id=room)
        b['type_snapshot']['definition']['requirements'][0].update(minimum=3, maximum=3)
        place(data, a['id'], [senior])
        place(data, b['id'], [{**senior, 'person_id': second},
              {'person_id': fixed, 'participation': 'trainee', 'fixed': True, 'supervisor_person_id': second}])
        # Two equal-length duties each need the same flexible trainee.
        options = [(a, flexible), (b, flexible)]
    solve = SolverControl.solve
    before_rounds = {}

    def observe(control, solver, model, tier):
        status = solve(control, solver, model, tier)
        if (isinstance(tier, int) and status == cp_model.OPTIMAL and
                control.context['objective_names'][tier] in {'coverage', 'diagnostic_minima', 'diagnostic_minimum_depth'}):
            result = {var.name: value for var, value in zip(model.proto.variables, solver.response_proto.solution)}
            for duty, pid in options:
                key = duty['id'], pid
                before_rounds[key] = result[':'.join(key)]
        return status

    monkeypatch.setattr(SolverControl, 'solve', observe)
    result = generate(data, 5, diagnostic_proposal=True, deterministic=True)
    assert result['status'] == 'candidate_with_gaps'
    [added] = result['additions']
    assert sum(before_rounds.values()) == 1
    assert before_rounds[added['shift_id'], added['participant']['person_id']]
    plan = reconcile(data, data, result, [0], [], subset_search_percent=20)
    assert plan['status'] == 'ready'
    assert evaluate(plan['data'])['weekly_rounds']['decision'] == 'proven'


def test_hard_feasibility_and_trials_do_not_optimise_rounds(supervision, monkeypatch):
    from packages.domain import weekly_rounds
    from packages.domain.solver_control import SolverControl
    from packages.domain.validation_scope import assignment_scope, evaluate_assignments

    data, _, _ = weekly(supervision, 2, 2)
    [duty] = data['shifts']
    solve = SolverControl.solve

    def hard_witness(*args, **kwargs):
        status = solve(*args, **kwargs)
        return cp_model.FEASIBLE if status == cp_model.OPTIMAL else status

    def unexpected(*args, **kwargs):
        pytest.fail('A feasibility or trial check attempted weekly optimisation')

    monkeypatch.setattr(weekly_rounds, 'round_scores', unexpected)
    monkeypatch.setattr(SolverControl, 'solve', hard_witness)
    result = generate(data, 5, deterministic=True, feasibility_only=True)
    assert result['status'] == 'candidate_feasible' and not result['optimality_proven']
    assert 'weekly_rounds' not in result['validation']
    assert all(a['participant']['supervisor_person_id'] for a in result['additions'])
    duty['participants'].extend(a['participant'] for a in result['additions'])
    evaluate_assignments(data, assignment_scope(data, [], [duty]))
    from packages.domain.rule_migration_proof import strict_proof
    comparison = strict_proof(data, deepcopy(data), model=False)
    assert comparison['findings']['equal'] and not comparison['identical']
    for kwargs in ({'session_cache': {}}, {'trial_cache': {}}, {'quota_only': True}, {'session_parts': True}):
        assert 'weekly_rounds' not in evaluate(data, **kwargs)


def test_round_budget_cancellation_and_expiry_hold_the_selection(supervision, monkeypatch):
    from packages.domain.solver_control import Cancelled, SolverControl, TimeLimit

    data, _, _ = weekly(supervision, 2, 2)
    result = generate(data, 5, deterministic=True)
    pending = None

    def check():
        if pending:
            raise pending()

    def interrupt(control, *args, **kwargs):
        nonlocal pending
        pending = Cancelled
        control.check()
        pytest.fail('The native solve lost its caller cancellation')

    monkeypatch.setattr(SolverControl, 'solve', interrupt)
    with pytest.raises(Cancelled):
        reconcile(data, data, result, [0, 1], [], subset_search_percent=20, check_budget=check)

    def expired(*args, **kwargs):
        raise TimeLimit()

    monkeypatch.setattr(SolverControl, 'solve', expired)
    held = reconcile(data, data, result, [0, 1], [], subset_search_percent=20)
    assert not held['addition_indexes']
    assert (held['rejected_rounds']['decision'], held['rejected_rounds']['reason']) == ('unverified', 'UNKNOWN')
    assert {row['code'] for row in held['conflicting_placements']} == {'RECONCILIATION_UNRESOLVED'}
    assert all(not row['findings'] for row in held['conflicting_placements'])


def test_missing_round_evidence_cannot_authorize_a_selection(supervision):
    data, _, _ = weekly(supervision, 2, 2)
    result = generate(data, 5, deterministic=True)

    def missing(value):
        return evaluate(value, _skip_rounds=True)

    held = reconcile(data, data, result, [0, 1], [], subset_search_percent=20, evaluator=missing)
    assert held['status'] == 'unresolved' and not held['addition_indexes']


@pytest.fixture(scope='module')
def department_check(supervision):
    """Twenty days, 25 concurrent services, each with two supervisors and four trainees."""
    from datetime import datetime, timedelta
    from time import monotonic, process_time
    from packages.domain.validation_scope import assignment_scope, evaluate_assignments

    data, supervisors, trainees = weekly(supervision, 1, 50, pool=100)
    data['workspace']['ends_on'] = '2027-01-31'
    data['organisation']['week_start'] = 0
    [prototype] = data['shifts']
    [service] = prototype['service_ids']
    data['shifts'] = []
    original = data['eligibilities']
    data['eligibilities'] = []
    for definition in (data['types'][prototype['assignment_type_id']]['definition'],
                       prototype['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=3, maximum=6)
    for i in range(25):
        clinic, room = str(uuid4()), str(uuid4())
        data['locations'][room] = {**data['locations'][prototype['location_id']], 'id': room}
        data['services'][clinic] = {**data['services'][service], 'id': clinic, 'location_id': room}
        staff = supervisors[2*i:2*i+2]
        cohort = trainees[4*i:4*i+4]
        data['eligibilities'].extend({**row, 'service_id': clinic, 'id': str(uuid4())}
                                     for row in original if row['person_id'] in staff + cohort
                                     and row['service_id'] == service)
        for day in range(20):
            duty = {**prototype, 'id': str(uuid4()), 'location_id': room, 'service_ids': [clinic],
                    **{key: (datetime.fromisoformat(prototype[key]) + timedelta(days=day)).isoformat()
                       for key in ('start', 'end')}}
            data['shifts'].append(duty)
            place(data, duty['id'], [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                                     for pid in staff] + [{'person_id': cohort[day % 4], 'participation': 'trainee',
                                                           'supervisor_person_id': staff[(day % 2) ^ ((day // 4) % 2)]}])
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    from packages.domain import cp_sat
    from packages.domain.solver_control import SolverControl
    from packages.contracts.schemas import GenerationOptions
    data['generation_options'] = GenerationOptions().model_dump(mode='json')
    timings = Counter()

    def timed(label, call):
        def measure(*args, **kwargs):
            started = monotonic()
            try:
                return call(*args, **kwargs)
            finally:
                timings[label] += monotonic() - started
        return measure

    changed = data['shifts'][:1]
    assert len(data['people']) == 150 and len(data['shifts']) == 500
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(cp_sat, '_prepare', timed('preparation', cp_sat._prepare))
        monkeypatch.setattr(SolverControl, 'solve', timed('solve', SolverControl.solve))
        start = monotonic()
        edit = evaluate_assignments(data, assignment_scope(data, [], changed))
        elapsed = monotonic() - start
        assert edit['scope'] == 'command_changes' and 'weekly_rounds' not in edit
        assert not timings
        start, cpu = monotonic(), process_time()
        validation = evaluate(data)
        duration, used = monotonic() - start, process_time() - cpu
    report = validation['weekly_rounds']
    print(f"Edit {elapsed:.3f}s, preparation {timings['preparation']:.3f}s, solve {timings['solve']:.3f}s, "
          f"whole check {duration:.3f}s, CPU {used:.3f}s, weekly {report['decision']} ({report['reason']})")
    assert report['decision'] == 'proven' and report['reason'] == 'OPTIMAL'
    assert validation['valid'] and sum(len(row['links']) for row in report['supervisors']) == 500
    return dict(edit=elapsed, whole_check=duration, cpu=used, **timings)


@pytest.mark.cpu_budget
def test_weekly_department_cpu_budget(department_check):
    from tests.test_scheduler_performance import _budget

    assert department_check['cpu'] < _budget(60)


@pytest.mark.wall_benchmark
def test_weekly_department_scale(department_check, record_property):
    assert department_check['edit'] < 5
    for key, value in department_check.items():
        record_property(key + '_seconds', value)
    record_property('weekly_decision', 'proven')


@pytest.fixture
def strict_job(tmp_path_factory, database_template, monkeypatch, request):
    from contextlib import nullcontext
    from functools import partial
    from scripts.golden_scenarios import compile_scenario
    from packages.contracts import schemas
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', True)
    from dataclasses import replace
    from apps.api.main import create_app
    from scripts.golden_scenarios import load_pack
    from tests.golden_cache import compiled_golden_harness

    spec = next(item for item in load_pack() if item['id'] == 'A-SPREAD-01')
    spec['id'] += '-STRICT'
    # Review a strict rule, then refresh this draft to use it.
    # No session or weekly gap rule can independently reject the skewed selection.
    commands = [c for c in spec['commands'] if c['kind'] not in ('policy.create', 'policy.activate')
                or c['key'] == 'order_active']
    spec['commands'] = commands
    duty = next(c['payload']['value'] for c in commands if c['key'] == 'duty_type')
    duty['definition']['requirements'][0].update(minimum=2, target=5, capabilities=[{'capability_id': '$skill', 'minimum': 2}])
    [line] = next(c['payload']['lines'] for c in spec['commands'] if c['key'] == 'order')
    line['numbers']['session_priority']['level'] = 'mandatory'
    line['settings'] = {'allocation_preference': {'strict_weekly_group': 1}}
    if getattr(request, 'param', None) == 'pg':
        pg = request.getfixturevalue('pg')
        pg.settings = replace(pg.settings, generation_engine='cp_sat')
        pg.app = create_app(pg.settings, engine=pg.app.state.engine)
        compiled = compile_scenario(partial(pg.command, hydrate_validation=False), spec, read=pg.get,
                                    committed=pg.committed, work=lambda: pg.process_jobs(solver_workers=1))
        scenario = nullcontext((pg, compiled))
    else:
        scenario = compiled_golden_harness(tmp_path_factory, database_template, spec)
    with scenario as (h, compiled):
        h.settings = replace(h.settings, generation_engine='legacy')
        h.app = create_app(h.settings, engine=h.app.state.engine)
        workspace = h.refresh_draft_baseline(h.detail(compiled['workspace'])['workspace'])
        job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': workspace['id']},
                        workspace['id'], workspace['revision'])['job']
        path = '/api/planner/selection-preview?revision=' + str(workspace['revision'])
        payload = {'job_id': job['id'], 'workspace_id': workspace['id'], 'reason': 'Check selected links'}
        assert h.client('coordinator').post(path, json=payload).status_code == 409
        assert h.process_jobs(solver_workers=1)
        detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
        saved = detail['result']
        pairs = {(a['shift_id'], a['participant']['person_id'], a['participant']['supervisor_person_id'])
                 for a in saved['additions'] if a['participant']['participation'] == 'trainee'}
        assert len(pairs) == 6
        yield h, compiled, workspace, job, path, payload, detail, saved, pairs


@contextmanager
def detached_selection(monkeypatch, *, preview=False):
    from apps.api.services import generation_reconciliation
    original_read = generation_reconciliation.read_selection
    original_solve = generation_reconciliation.solve_selection
    readers = []

    def capture(db, *args, **kwargs):
        readers.append(db)
        return original_read(db, *args, **kwargs)

    def detached(**inputs):
        assert readers and not readers[-1].in_transaction()
        plan = original_solve(**inputs)
        if preview:
            assert not {'validation', 'summary_cache', 'overlap_flags'}.intersection(plan)
        else:
            assert plan['validation']['fix_list_state'] and plan['summary_cache']
            assert len(plan['overlap_flags']) == 2
        return plan

    with monkeypatch.context() as guard:
        guard.setattr(generation_reconciliation, 'read_selection', capture)
        guard.setattr(generation_reconciliation, 'solve_selection', detached)
        yield readers


def test_weekly_proof_requires_the_report_and_its_literal_solver_reason(supervision):
    from packages.domain.validation import ENGINE_VERSION
    from packages.domain.weekly_rounds import current_round_proof

    launch, _, _ = weekly(supervision, 1, 1)
    launch['fingerprint'] = 'frozen'
    data = feasible(launch, generate(launch, 5, deterministic=True))
    validation = {'fingerprint': 'frozen', 'engine_version': ENGINE_VERSION, 'findings': []}
    report = evaluate(data)['weekly_rounds']
    exemption = evaluate(launch)['weekly_rounds']
    assert exemption['decision'] == 'not_applicable'
    assert current_round_proof(launch, {**validation, 'weekly_rounds': exemption})
    assert not current_round_proof(data, {**validation, 'weekly_rounds': exemption})

    def accepted(value):
        return current_round_proof(data, {**validation, 'weekly_rounds': value})

    assert accepted(report)
    assert not accepted({**report, 'decision': 'not_applicable', 'reason': 'no_matching_trainees'})
    rule = report['rules'][0]
    for key in rule:
        value = str(uuid4()) if key.endswith('_id') else (rule[key] or 0) + 1
        assert not accepted({**report, 'rules': [{**rule, key: value}, *report['rules'][1:]]})
    for key in report:
        assert not accepted({field: value for field, value in report.items() if field != key})
    for reason in ('FEASIBLE', 'INFEASIBLE', 'UNKNOWN', 'no_matching_trainees'):
        assert not accepted({**report, 'reason': reason})
    assert not accepted({**report, 'rules': []})
    assert not accepted({**report, 'decision': 'not_applicable'})
    # An empty fingerprint identifies no roster, even when the check holds the same empty value.
    assert not current_round_proof({**data, 'fingerprint': ''}, {**validation, 'fingerprint': '', 'weekly_rounds': report})


@pytest.mark.parametrize('strict_job', ['sqlite', pytest.param('pg', marks=pytest.mark.postgres)], indirect=True)
def test_strict_selection_refuses_damaged_proof_before_any_write(strict_job):
    from sqlalchemy import func, select, update
    from apps.api import models as m
    from apps.api.db import transaction

    h, _, workspace, job, path, payload, _, _, _ = strict_job
    engine = h.app.state.engine
    table = m.Job.__table__
    with transaction(engine) as db:
        original = db.get(m.Job, job['id']).result
        audits = db.scalar(select(func.count()).select_from(m.AuditEvent))
    validation = original['validation']
    assert validation['weekly_rounds']['decision'] == 'proven'
    before = h.detail(workspace)
    report = validation['weekly_rounds']
    rule, *others = report['rules']
    wrong_link = deepcopy(report)
    next(link for cell in wrong_link['supervisors'] for link in cell['links'])['person_id'] = str(uuid4())
    for change in ({'weekly_rounds': {**report, 'supervisors': []}}, {'weekly_rounds': wrong_link},
                   {'weekly_rounds': {**report, 'excluded': [{'week': report['supervisors'][0]['week'],
                        'group': 1, 'supervisor_person_id': str(uuid4()), 'reasons': ['rank']}]}},
                   {'weekly_rounds': {**report, 'rules': [{**rule, 'rule_id': str(uuid4())}, *others]}},
                   {'weekly_rounds': {**report, 'rules': [{**rule, 'revision': (rule['revision'] or 0) + 1}, *others]}},
                   {'weekly_rounds': {**report, 'decision': 'not_applicable', 'reason': 'no_matching_trainees'}},
                   {'findings': [{}]}, {'findings': [{'severity': 'error'}]},
                   {'findings': [{'severity': 'unknown', 'code': 'LEAD_GAP'}]}, {'weekly_rounds': [1]},
                   {'weekly_rounds': {'decision': 'proven'}},
                   {'weekly_rounds': {**validation['weekly_rounds'], 'reason': 'UNKNOWN'}},
                   {'weekly_rounds': {**validation['weekly_rounds'], 'decision': 'not_applicable'}},
                   {'weekly_rounds': {**validation['weekly_rounds'], 'rules': []}},
                   {'weekly_rounds': {**validation['weekly_rounds'], 'supervisors': [None]}},
                   {'weekly_rounds': {}}, {'_rounds_pending': 0}, {'scope': []}, None):
        evidence = ({**validation, **change} if change is not None
                    else {key: value for key, value in validation.items() if key != 'findings'})
        damaged = {**original, 'validation': evidence}
        with transaction(engine, write=True) as db:
            db.execute(update(table).where(table.c.id == job['id']).values(result=damaged))
            stored = db.execute(select(table).where(table.c.id == job['id'])).one()
        preview = h.client('coordinator').post(path, json=payload)
        assert preview.status_code == 409 and preview.json()['error']['code'] == 'NO_CANDIDATE'
        continuation = h.client('coordinator').post('/api/planner/continuation-preview', json={
            'proposal': payload, 'earlier_revision': workspace['revision'],
            'later_workspace_id': workspace['id'], 'later_revision': workspace['revision']})
        assert continuation.status_code == 409 and continuation.json()['error']['code'] == 'NO_CANDIDATE'
        refused = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'], status=409)
        assert refused['error']['code'] == 'NO_CANDIDATE'
        assert h.detail(workspace) == before
        with transaction(engine) as db:
            assert db.execute(select(table).where(table.c.id == job['id'])).one() == stored
            assert db.scalar(select(func.count()).select_from(m.AuditEvent)) == audits
    with transaction(engine, write=True) as db:
        db.execute(update(table).where(table.c.id == job['id']).values(result=original))
    assert h.client('coordinator').post(path, json=payload).json()['status'] == 'ready'
    assert h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])['job']['status'] == 'applied'


def test_strict_apply_rejects_stale_build_then_reloads_every_named_link(strict_job, monkeypatch):
    from packages.domain import solver_rules

    h, _, workspace, job, _, payload, _, _, pairs = strict_job
    before = h.detail(workspace)
    from packages.contracts import schemas
    with monkeypatch.context() as reader:
        reader.setattr(schemas, 'SUPERVISION_WRITES', False)
        refused = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'], status=409)
        assert refused['error']['code'] == 'SUPERVISION_READ_ONLY'
        assert h.detail(workspace) == before
        retained = h.get('coordinator', '/api/jobs/' + job['id'] + '?full=true')['job']
        assert retained['result']['validation']['weekly_rounds']['decision'] == 'proven'
    with monkeypatch.context() as stale:
        stale.setattr(solver_rules, 'COMPILER_VERSION', 'changed')
        refused = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'], status=409)
        assert refused['error']['code'] == 'STALE_SCHEDULER'
    assert h.detail(workspace) == before
    assert h.get('coordinator', '/api/jobs/' + job['id'])['job']['status'] == 'succeeded'
    with detached_selection(monkeypatch) as readers:
        applied = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])
        assert readers
    assert applied['reconciliation']['status'] == 'applied'
    assert_check_current(h, applied['workspace'], selection_proof='weekly_rounds')
    reloaded = h.detail(applied['workspace'])
    assert {(s['id'], p['person_id'], p['supervisor_person_id']) for s in reloaded['shifts']
            for p in s['participants'] if p['participation'] == 'trainee'} == pairs
    after = h.snapshot(applied['workspace'])
    assert evaluate(after)['weekly_rounds']['decision'] == 'proven'
    receipt = h.get('coordinator', '/api/jobs/' + job['id'])['job']['reconciliation']
    assert receipt['weekly_rounds']['decision'] == 'proven'
    assert {(link['shift_id'], link['person_id'], row['supervisor_person_id'])
            for row in receipt['weekly_rounds']['supervisors'] for link in row['links']} == pairs


def test_verified_job_persists_links_and_previews_selection_without_writing(strict_job, monkeypatch):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services.job_reads import result_stale
    from apps.api.services.jobs import application_recheckable, application_toolchain_error
    from apps.worker.main import stale_generation_compiler
    from packages.domain.solver_rules import COMPILER_VERSION
    from apps.api.auth import authenticate
    from apps.api.serialization import retain_job_reconciliation
    from apps.api.services.generation_reconciliation import prepare
    from packages.contracts.schemas import Command, ProposalReconciliation

    h, compiled, workspace, job, path, payload, detail, saved, pairs = strict_job
    assert detail['generation_engine'] == 'cp_sat' and saved['algorithm_version'] == COMPILER_VERSION
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        projection = row.read_metadata
        frozen = projection['input_snapshot']
        assert frozen['generation_engine'] == 'cp_sat' and frozen['compiler_version'] == COMPILER_VERSION
        assert frozen['strict_weekly_rounds'] and not stale_generation_compiler(row.input_snapshot)
        assert stale_generation_compiler({**row.input_snapshot, 'generation_engine': 'legacy'})
        assert application_toolchain_error(row) is None
        assert application_recheckable(frozen, projection['result'])
        assert result_stale(row, projection, row.input_fingerprint, None, input_fingerprint=row.input_fingerprint) is False
        for version in ('bounded-greedy-46', 'bounded-greedy-47', 'cp-sat-56', 'cp-sat-57', 'cp-sat-58', 'cp-sat-59', None):
            stale = {**projection['result'], 'algorithm_version': version}
            assert application_toolchain_error(row, result=stale)
            assert not application_recheckable(frozen, stale)
            assert result_stale(row, {**projection, 'result': stale}, row.input_fingerprint, None,
                                input_fingerprint=row.input_fingerprint) is True
    assert saved['validation']['weekly_rounds']['decision'] == 'proven'
    before = h.snapshot(workspace)
    assert h.client('staff').post(path, json=payload).status_code == 403
    with detached_selection(monkeypatch, preview=True) as readers:
        preview = h.client('coordinator').post(path, json=payload)
        assert readers
    assert preview.status_code == 200, preview.text
    receipt = preview.json()
    assert receipt['status'] == 'ready'
    report = receipt['weekly_rounds']
    assert report['rules'][0]['sessions'] == 2 and report['rules'][0]['revision']
    assert {(link['shift_id'], link['person_id'], cell['supervisor_person_id'])
            for cell in report['supervisors'] for link in cell['links']} == pairs
    assert h.snapshot(workspace)['shifts'] == before['shifts']
    assert h.client('coordinator').post(path, json={**payload, 'addition_indexes': [999]}).status_code == 422

    assert h.client('coordinator').post(path.replace('revision='+str(workspace['revision']),
        'revision='+str(workspace['revision'] + 1)), json=payload).status_code == 409
    seniors = [i for i, a in enumerate(saved['additions']) if not a['participant'].get('supervisor_person_id')]
    same = [i for i, a in enumerate(saved['additions']) if a['participant'].get('supervisor_person_id')
            == compiled['ids']['p0']]
    assert len(seniors) == 4 and len(same) == 3
    chosen = {**payload, 'addition_indexes': seniors + same[:1], 'removal_indexes': []}
    partial = h.client('coordinator').post(path, json=chosen).json()
    assert partial['status'] == 'ready'
    assert sorted(len(c['links']) for c in partial['weekly_rounds']['supervisors']) == [0, 1]
    chosen['addition_indexes'] = seniors + same
    rejected = h.client('coordinator').post(path, json=chosen).json()
    assert rejected['status'] == 'unresolved' and rejected['rejected_rounds']['decision'] == 'avoidable'
    assert 'weekly_rounds' not in rejected
    # Persist only the unresolved review receipt, never a rota change.
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, h.client('coordinator').cookies['rota_session'])
        command = Command(kind='generation.apply', expected_revision=workspace['revision'], payload=chosen)
        receipt = prepare(db, actor, command, full_check=True)['receipt']
        ProposalReconciliation.model_validate(receipt)
        row = db.get(m.Job, job['id'])
        retain_job_reconciliation(row, receipt, result=row.result)
        row.revision += 1
    job_path = '/api/jobs/' + job['id']
    for suffix in ('', '?full=true'):
        read = h.get('coordinator', job_path + suffix)['job']
        assert read['reconciliation']['rejected_rounds'] == rejected['rejected_rounds']
    assert h.client('staff').get(job_path).status_code == 403
    history = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
    summary = next(row for row in history if row['id'] == job['id'])['result']['reconciliation']
    assert summary['status'] == 'unresolved' and 'rejected_rounds' not in summary
    assert 'weekly_rounds' not in summary['validation']
    assert 'reconciliation' not in h.get('coordinator', job_path + '/status')['job']['result']
    # An older worker could put the rejected evidence inside validation and
    # persist that entire dictionary in its compact read projection.
    from apps.api.serialization import job_result_metadata
    import json
    legacy = {**receipt, 'id': 'older-review', 'current_fingerprint': 'old',
              'validation': {**receipt['validation'], 'weekly_rounds': receipt['rejected_rounds']}}
    del legacy['rejected_rounds']
    compact = job_result_metadata({'reconciliation': legacy})['reconciliation']
    assert compact['validation'] == receipt['validation']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        retain_job_reconciliation(row, legacy, result=row.result)
        metadata = row.read_metadata
        row.read_metadata = {**metadata, 'result': {**metadata['result'], 'reconciliation': {
            **compact, 'validation': legacy['validation']}}}
        row.revision += 1
    for role in ('coordinator', 'operator'):
        history = h.get(role, '/api/jobs?workspace_id=' + workspace['id'])['jobs']
        row = next(item for item in history if item['id'] == job['id'])
        if role == 'coordinator':
            summary = row['result']['reconciliation']
            assert summary == compact
            assert 'weekly_rounds' not in json.dumps(summary)
        else:
            assert 'result' not in row and 'weekly_rounds' not in json.dumps(row)
    detailed = h.get('coordinator', job_path + '?full=true')['job']['reconciliation']
    assert detailed['validation']['weekly_rounds'] == rejected['rejected_rounds']
    assert h.snapshot(workspace)['shifts'] == before['shifts']


def test_optional_supervisor_request_never_creates_a_trainee_place(supervision):
    data, (first, second), _ = weekly(supervision, 1, 2)
    [duty] = data['shifts']
    place(data, duty['id'], [{'person_id': first, 'participation': 'supervisor', 'fixed': True}])
    for definition in (data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=1, maximum=3)
    mandatory(data, supervision, second, {'kind': 'block_quota', 'starts_on': '2027-01-04',
              'ends_on': '2027-01-05', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1})
    data['policies'][-1]['definition']['severity'] = 'advisory'
    data.get('generation_options', {}).pop('scoring', None)
    result = generate(data, 5, deterministic=True)
    assert [row['participant']['person_id'] for row in result['additions']] == [second]
    assert evaluate(feasible(data, result))['weekly_rounds']['decision'] == 'not_applicable'
    plan = reconcile(data, data, result, [0], [], subset_search_percent=20)
    assert plan['status'] == 'ready' and plan['validation']['valid']


@pytest.mark.parametrize('code', ['MAX_DUTIES', 'MIN_REST', 'SUPERVISOR_CAPACITY', 'spread', 'weekly'])
def test_breached_roster_is_only_a_diagnostic_comparator(supervision, code):
    from packages.domain.weekly_rounds import verified_rounds

    workload = code in ('MAX_DUTIES', 'MIN_REST')
    data, supervisors, trainees = weekly(supervision, 1 if workload else 2, 1 if workload or code == 'SUPERVISOR_CAPACITY' else 2,
                                         days=2 if workload else 1)
    for duty in data['shifts']:
        for trainee in trainees:
            duty['participants'].append({**duty['participants'][0], 'id': str(uuid4()), 'person_id': trainee,
                'fixed': False, 'participation': 'trainee', 'supervisor_person_id': supervisors[0]})
    if workload:
        mandatory(data, supervision, trainees[0], {'kind': 'min_rest', 'hours': 24} if code == 'MIN_REST'
                  else {'kind': 'max_duties', 'window': 'week', 'maximum': 1})
    elif code == 'SUPERVISOR_CAPACITY':
        for definition in (data['types'][duty['assignment_type_id']]['definition'], duty['type_snapshot']['definition']):
            definition['supervision']['trainees_per_supervisor'] = 1
    else:
        data['policies'].append(deepcopy(policy(supervision[0], supervision[1][code])))
        data['mentorships'] = [{'id': str(uuid4()), 'person_id': pid, 'mentor_id': supervisors[0],
                                'strength': 'required', 'starts_on': '2027-01-01', 'active': True} for pid in trainees]
        code = 'SUPERVISION_LEVEL'
    check = evaluate(data)
    assert code in {f['code'] for f in check['findings'] if f['severity'] == 'error'}
    assert check['weekly_rounds']['decision'] == 'proven', check['weekly_rounds']['reason']
    assert not check['valid'] and not verified_rounds(data, check)
    assert all(not row['feasible'] for row in check['weekly_rounds']['supervisors'])
    blocked = generate(data, 5, deterministic=True)
    assert not blocked['additions'] and not blocked.get('optimality_proven')


@pytest.mark.parametrize('extend', [True, False])
def test_weekly_requests_wait_for_add_time(supervision, monkeypatch, extend):
    from packages.domain.solver_control import SolverControl
    data, _, _ = weekly(supervision, 2, 2)
    for definition in (data['types'][supervision[1]['duty_type']]['definition'], data['shifts'][0]['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=2, target=4)
    original, visits, closes, extension = SolverControl.solve, [], [], {}

    def exhaust(control, solver, model, tier):
        if isinstance(tier, int) and control.context['objective_names'][tier] == 'requested_cover_at_source':
            visits.append(tier)
            if len(visits) == 1:
                control.search_spent = control.search_budget
                control.mark_stop('time_limit')
                return cp_model.UNKNOWN
        return original(control, solver, model, tier)

    def close(after, spent):
        closes.append(after)
        if extend:
            extension['minutes'] = 2

    monkeypatch.setattr(SolverControl, 'solve', exhaust)
    result = generate(data, 60, search_control=lambda: extension, close_search=close)
    assert closes and visits
    if extend:
        assert len(visits) == 2 and result['validation']['weekly_rounds']['decision'] == 'proven'
    else:
        assert not result['additions'] and not result.get('optimality_proven')


def test_reader_fences_current_validation_and_approval_proofs(supervision):
    from types import SimpleNamespace
    from apps.api.errors import Problem
    from apps.api.services.planning import require_verified_rounds
    from apps.api.services.rule_effects import receipt_current
    from packages.domain.solver_rules import COMPILER_VERSION
    from packages.domain.validation import ENGINE_VERSION

    data, _, _ = weekly(supervision, 1, 1)
    data['fingerprint'] = 'current'
    candidate = feasible(data, generate(data, 5, deterministic=True))
    current = evaluate(candidate)
    assert current['engine_version'] == ENGINE_VERSION
    require_verified_rounds(candidate, current)
    with pytest.raises(Problem, match='weekly trainee rounds'):
        require_verified_rounds(data, current)
    for changed in [*({'engine_version': f'manual-core-{n}'} for n in range(65, 69)),
                    {'_rounds_pending': True}, {'weekly_rounds': None}, {'scope': 'partial'}, {'fingerprint': 'other'}]:
        with pytest.raises(Problem, match='weekly trainee rounds'):
            require_verified_rounds(candidate, {**current, **changed})
    job = SimpleNamespace(input_fingerprint='current')
    proof = {'bindings': [{'policy_id': 'rule', 'source_hash': 'source', 'checked_hash': 'checked'}]}
    for compiler in ('cp-sat-55', 'cp-sat-56', 'cp-sat-59', COMPILER_VERSION):
        assert receipt_current(job, {**proof, 'compiler_version': compiler}, 'current', {'rule': 'source'},
                               {'rule': 'checked'}) is (compiler == COMPILER_VERSION)


def test_strict_checkpoint_requires_a_new_proof_and_current_continuation(strict_job, monkeypatch):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker import main as worker
    from packages.domain import solver_rules
    from .test_autoschedule_budget_api import exhausted

    h, _, workspace, job, *_ = strict_job
    exhausted(h, job, {'model': 'synthetic resume'})
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.input_snapshot['strict_weekly_rounds']
        assert not worker.stale_generation_compiler(row.input_snapshot)
        assert worker.recover_saved_checkpoint(row, {'status': 'translation_error'}) is None
        with monkeypatch.context() as stale:
            stale.setattr(solver_rules, 'COMPILER_VERSION', 'new-build')
            assert worker.stale_generation_compiler(row.input_snapshot)
            assert worker.recover_saved_checkpoint(row, {'status': 'translation_error'}) is None
    request = {'minutes': 1, 'reason': 'Continue the unfinished proof'}
    from packages.contracts import schemas
    with monkeypatch.context() as reader:
        reader.setattr(schemas, 'SUPERVISION_WRITES', False)
        result = h.command('coordinator', 'job.continue', request, job['id'], status=409)
        assert result['error']['code'] == 'SUPERVISION_READ_ONLY'
    with monkeypatch.context() as stale:
        stale.setattr(solver_rules, 'COMPILER_VERSION', 'new-build')
        result = h.command('coordinator', 'job.continue', request, job['id'], status=409)
        assert result['error']['code'] == 'STALE_SCHEDULER'
    current = h.command('coordinator', 'job.continue', request, job['id'])['job']
    assert current['status'] == 'queued' and current['generation_engine'] == 'cp_sat'


def test_legacy_strict_diagnostic_admission_and_catalogue_toolchain(strict_job, monkeypatch):
    from apps.api.auth import authenticate
    from apps.api.db import transaction
    from apps.api.services import jobs, rule_catalogue_v2
    from apps.api.snapshots import snapshot_hash
    from packages.contracts import schemas

    h, _, workspace, *_ = strict_job
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, h.client('coordinator').cookies['rota_session'])
        proof = {'toolchain': jobs.catalogue_proof_identity(), 'manifest': rule_catalogue_v2._inputs(db, actor),
                 'candidate': {}, 'candidate_hash': snapshot_hash({})}
        assert not jobs.catalogue_proof_stale(db, actor, proof)
        for key, version in [('compiler', 'cp-sat-59'), ('validator', 'manual-core-68'), ('greedy', 'bounded-greedy-47')]:
            old = {**proof, 'toolchain': {**proof['toolchain'], key: version}}
            assert jobs.catalogue_proof_stale(db, actor, old)

    payload = {'kind': 'generation', 'workspace_id': workspace['id'], 'diagnostic_proposal': True}
    with monkeypatch.context() as reader:
        reader.setattr(schemas, 'SUPERVISION_WRITES', False)
        reply = h.command('coordinator', 'job.create', payload, workspace['id'], workspace['revision'], status=409)
        assert reply['error']['code'] == 'SUPERVISION_READ_ONLY'
    job = h.command('coordinator', 'job.create', payload, workspace['id'], workspace['revision'])['job']
    assert job['status'] == 'queued' and job['generation_engine'] == 'cp_sat'
