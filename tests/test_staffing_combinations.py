import uuid
from copy import deepcopy
from datetime import datetime

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import CatalogueRule, PolicyDefinition, StaffingCombinations
from packages.domain import generation
from packages.domain.rule_lines import expand
from packages.domain.staffing_combinations import CODE, membership_classes, rank_and_shortfall
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply, department


def person_group(pid):
    return {'conditions': [{'field': 'person_ids', 'values': [pid]}]}


@pytest.mark.parametrize('counts,rank', [({3: [1]}, 1), ({3: [1], 1: [1]}, 0), ({}, 2)])
def test_overlapping_groups_use_distinct_people(counts, rank):
    assert rank_and_shortfall([[1, 1], [1, 0]], counts)[0] == rank


@pytest.mark.parametrize('change', [
    {'groups': 5}, {'combinations': [[1, 0]] * 11}, {'combinations': [[21, 0]]},
    {'combinations': [[True, 1]]}, {'combinations': [[0, 0]]},
    {'combinations': [[1]]}, {'combinations': [[1, 0], [1, 0]]},
])
def test_combination_contract_rejects_invalid_settings(h, change):
    group = person_group(h.seed['people'][0])
    settings = {'kind': 'staffing_combinations', 'groups': [group, group], 'combinations': [[1, 0]], **change}
    if 'groups' in change:
        settings['groups'] = [group] * change['groups']
    with pytest.raises(ValidationError):
        StaffingCombinations.model_validate(settings)


def test_staffing_slots_do_not_share_selection_or_conditional_credit(h):
    a, b = map(person_group, h.seed['people'][:2])
    line = {'id': h.seed['people'][0], 'numbers': {'min': {'value': 1, 'level': 'mandatory'},
            'max': {'value': 2, 'level': 'mandatory'}, 'apply': {'level': 'medium'}},
            'settings': {'minimum_cover': {'selection_order': [b], 'credit_conditions': a, 'credit_minimum_others': 1},
                         'staffing_combinations': {'groups': [a, b], 'combinations': [[1, 1], [1, 0]]}}}
    raw = {'kind': 'catalogue', 'id': 'people_per_session', 'catalogue_version': 2, 'lines': [line]}
    rule = CatalogueRule.model_validate(raw)
    copies = {p['kind']: p['definition'] for p in expand({
        'id': h.seed['people'][0], 'definition': {'rule': rule.model_dump(mode='json')}})}
    assert copies['minimum_cover']['rule']['selection_order']
    assert copies['minimum_cover']['rule']['credit_minimum_others'] == 1
    assert copies['maximum_participants']['severity'] == 'mandatory'
    preference = copies['staffing_combinations']
    assert preference['severity'] == 'advisory'
    assert set(preference['rule']) == {'kind', 'groups', 'combinations'}
    for change in ({'apply': {'level': 'mandatory'}}, {'max': {'value': 1, 'level': 'mandatory'}}):
        invalid = deepcopy(raw)
        invalid['lines'][0]['numbers'].update(change)
        with pytest.raises(ValidationError):
            CatalogueRule.model_validate(invalid)


def test_staffing_group_membership_holds_throughout_its_interval(h):
    w = h.shift(h.workspace(), start='2026-10-05T22:00:00+03:00',
                end='2026-10-06T02:00:00+03:00', people=[])['workspace']
    data = h.snapshot(w)
    [shift] = [s for s in data['shifts'] if s['id'] in data['focus_ids']]
    pid = h.seed['people'][0]
    [membership, *_] = [r for r in data['memberships'] if r['person_id'] == pid and r['category_id'] == h.seed['category']]
    membership['ends_on'] = '2026-10-06'
    group = {'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]}
    start, midnight, end = map(datetime.fromisoformat, (
        shift['start'], '2026-10-06T00:00:00+03:00', shift['end']))
    assert membership_classes(data, [group], shift, start, midnight, {pid: 1}) == {1: [1]}
    assert not membership_classes(data, [group], shift, midnight, end, {pid: 1})
    assert not membership_classes(data, [group], shift, start, end, {pid: 1})


def combination_definition(h, *, severity='advisory', exceptions=False, context=None):
    rule = {'kind': 'staffing_combinations', 'groups': [person_group(h.seed['people'][0])], 'combinations': [[1]]}
    return PolicyDefinition.model_validate({'rule': rule, 'scope': {}, 'severity': severity,
                                            'exception_allowed': exceptions}, context=context)


@pytest.mark.parametrize('severity,exceptions,context', [
    ('mandatory', False, {'resolved_catalogue_line': True}),
    ('advisory', True, {'resolved_catalogue_line': True}),
    ('advisory', False, None),
    ('advisory', False, {'resolved_catalogue_line': False}),
], ids=['mandatory', 'person-exceptions', 'outside-a-line', 'unresolved-line'])
def test_policy_contract_keeps_staffing_combinations_an_advisory_line_slot(h, severity, exceptions, context):
    with pytest.raises(ValidationError, match='Set staffing combinations as an advisory slot on a staffing line'):
        combination_definition(h, severity=severity, exceptions=exceptions, context=context)
    for allowed in ({'resolved_catalogue_line': True}, {'historical': True}):
        assert combination_definition(h, context=allowed).severity == 'advisory'


def staffing_line(h, numbers=None, settings=None):
    a, b = map(person_group, h.seed['people'][:2])
    return {'id': h.seed['people'][0], 'numbers': numbers or {
                'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 2, 'level': 'mandatory'},
                'apply': {'level': 'medium'}},
            'settings': settings or {'staffing_combinations': {'groups': [a, b], 'combinations': [[1, 1], [1, 0]]}}}


@pytest.mark.parametrize('change,message', [
    (lambda raw, combination: raw.update(settings={'staffing_combinations': combination}),
     'Set staffing combinations on the line they apply to'),
    (lambda raw, combination: raw['lines'][0]['numbers'].pop('apply'),
     'Line 1: turn on staffing combinations to set their groups and counts'),
], ids=['rule-settings', 'line-without-apply'])
def test_catalogue_contract_keeps_staffing_combinations_on_a_switched_on_line(h, change, message):
    raw = {'kind': 'catalogue', 'id': 'people_per_session', 'catalogue_version': 2, 'lines': [staffing_line(h)]}
    CatalogueRule.model_validate(raw)
    change(raw, deepcopy(raw['lines'][0]['settings']['staffing_combinations']))
    with pytest.raises(ValidationError, match=message):
        CatalogueRule.model_validate(raw)


@pytest.mark.parametrize('combinations,met', [([[1, 1], [0, 2], [0, 1]], False), ([[0, 1], [0, 2]], True)],
                         ids=['first-combination-rare', 'first-combination-met-at-once'])
def test_greedy_tries_each_combination_profile_once_at_department_scale(h, monkeypatch, combinations, met):
    """A department-wide preference adds a few trials per session, not one per candidate (150 people)."""
    data, _ = department(h, 2153, people=150, days=2, clinics=3)
    sessions = len(data['shifts'])
    # Group A is one person who can take at most one duty a day; group B is the whole regular rank.
    rare = {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [h.seed['people'][2]]}]}
    rank = {'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [h.seed['category']]}]}
    definition = PolicyDefinition.model_validate({
        'rule': {'kind': 'staffing_combinations', 'groups': [rare, rank], 'combinations': combinations},
        'scope': {}, 'severity': 'advisory'}, context={'resolved_catalogue_line': True}).model_dump(mode='json')
    preference = {'id': str(uuid.UUID(int=2153)), 'revision': 1, 'name': 'Synthetic staffing combinations',
                  'kind': 'staffing_combinations', 'status': 'active', 'active': True,
                  'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
                  'definition': definition}
    trials = []
    trial = generation.Recheck.trial
    monkeypatch.setattr(generation.Recheck, 'trial', lambda self, *args: trials.append(1) or trial(self, *args))

    def run(snapshot):
        trials.clear()
        original = deepcopy(snapshot)
        result = generation.generate(snapshot, 600, deterministic=True)
        assert snapshot == original
        assert result['status'] == 'candidate_feasible'
        return result, len(trials)

    plain, plain_trials = run(data)
    preferred = {**data, 'policies': [*data['policies'], preference]}
    result, preferred_trials = run(preferred)
    # Before the per-profile scan, each seat tried every candidate: about three times the plain trials here.
    assert preferred_trials <= plain_trials + 4 * sessions, (plain_trials, preferred_trials, sessions)

    def ranks(validation):
        return sum(f['detail']['combination_rank'] for f in validation['findings'] if f['code'] == CODE)

    assert all(f['severity'] == 'warning' for f in result['validation']['findings'] if f['code'] == CODE)
    # An advisory preference never costs mandatory cover or quotas.
    mandatory = slice(0, 2)
    assert all(new <= old for new, old in zip(generation.deficit_score(result['validation'])[mandatory],
                                              generation.deficit_score(plain['validation'])[mandatory]))
    assert result['validation']['valid'] or not plain['validation']['valid']
    # Ordering by the preference never leaves the sessions further from it than a rota that ignores it.
    assert ranks(result['validation']) <= ranks(evaluate(apply(preferred, plain)))
    assert (ranks(result['validation']) == 0) is met


def advisory_combination(department_id, people, combinations, name=2153):
    """One active advisory preference: a single group naming `people`."""
    group = {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': people}]}
    definition = PolicyDefinition.model_validate({
        'rule': {'kind': 'staffing_combinations', 'groups': [group], 'combinations': combinations},
        'scope': {}, 'severity': 'advisory'}, context={'resolved_catalogue_line': True}).model_dump(mode='json')
    return {'id': str(uuid.UUID(int=name)), 'revision': 1, 'name': 'Synthetic staffing combinations',
            'kind': 'staffing_combinations', 'status': 'active', 'active': True, 'department_id': department_id,
            'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def greedy_additions(snapshot, names):
    original = deepcopy(snapshot)
    result = generation.generate(snapshot, 60, deterministic=True)
    assert snapshot == original
    return result, sorted((names.get(r['participant']['shift_id']), names.get(r['participant']['person_id']))
                          for r in result['additions'])


def one_place_two_trainees(data, ids, ordered):
    """Two sessions, each with the supervisor fixed and one place left (maximum 2). Y holds the open first trainee
    place with that supervisor; X holds none. `ordered` ('X' or 'Y') is the trainee the allocation order prefers."""
    from tests.golden_checks import disabled, place, shift
    from tests.golden_safety import policy

    trial = data
    for key in ('spread', 'weekly', 'prefer_second'):
        trial = disabled(trial, ids[key])
    first, second, supervisor = (ids[key] for key in ('one', 'two', 'p0'))
    x, y = sorted([ids['p2'], ids['p3']])
    policy(trial, ids['prefer_first'])['definition']['scope'].update(
        weekdays=list(range(7)), person_ids=[{'X': x, 'Y': y}[ordered]])
    trial['organisation']['week_start'] = 0
    trial['generation_options']['allocation_order'] = 'tiered'
    trial['types'][ids['duty_type']]['definition']['requirements'][0].update(minimum=1, maximum=2)
    for sid in (first, second):
        shift(trial, sid)['type_snapshot']['definition']['requirements'][0].update(minimum=1, maximum=2)
        place(trial, sid, [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True}])
    lines = policy(trial, ids['order'])['definition']['rule']['lines']
    line, = lines
    line['who'] = {'conditions': [{'field': 'person_ids', 'values': [y]}]}
    line['settings']['allocation_preference'].update(supervisor_ids=[supervisor])
    other = deepcopy(line)
    other['id'] = str(uuid.UUID(int=21531))
    other['who'] = {'conditions': [{'field': 'person_ids', 'values': [x]}]}
    other['settings']['allocation_preference'].update(first_trainee_places=False)
    lines.append(other)
    return trial, {'one': first, 'two': second, 'X': x, 'Y': y, 'S': supervisor}


def first_place_beside_a_combination(data, ids, spec):
    """Trainee X is ordered first and holds no first place; Y holds the open first place with the supervisor. Both
    sit in one group whose combination needs two places, more than the session has left."""
    trial, keys = one_place_two_trainees(data, ids, 'X')
    first, second, x, y = (keys[name] for name in ('one', 'two', 'X', 'Y'))
    names = {first: 'one', second: 'two', x: 'X', y: 'Y'}
    preference = advisory_combination(trial['workspace']['department_id'], [x, y], [[2]])
    outcomes = {}
    for label, snapshot in (('without', trial), ('with', {**trial, 'policies': [*trial['policies'], preference]})):
        result, outcomes[label] = greedy_additions(snapshot, names)
        if label == 'with':
            assert {f['shift_id'] for f in result['validation']['findings'] if f['code'] == CODE} == {first, second}
    return outcomes


def test_greedy_still_fills_an_open_first_place_on_a_session_short_of_its_combination(golden_case):
    """A candidate with the same combination profile as one already tried keeps the trial it had without the
    preference: here, the open first trainee place."""
    outcomes = golden_case('A-SPREAD-01', first_place_beside_a_combination)
    assert outcomes['without'] == outcomes['with'] == [('one', 'Y'), ('two', 'Y')]


def seeded_spread_case(data, ids, spec):
    return data, ids, spec['expect']['seed_robustness']['seeds'][0]


@pytest.fixture(scope='module')
def spread_case(golden_case):
    return golden_case('A-SPREAD-01', seeded_spread_case)


def place_contest(spread_case, ordered, group, eligible_until=None):
    """The two-session contest, with an advisory combination [[1]] over `group` ('X', 'Y' or both) when given."""
    data, ids, seed = spread_case
    trial, keys = one_place_two_trainees(data, ids, ordered)
    if eligible_until:
        for row in trial['eligibilities']:
            if row['person_id'] == keys['X']:
                row['ends_on'] = eligible_until
    if group:
        trial = with_combination(trial, [keys[g] for g in group])
    return trial, keys, seed


def with_combination(trial, people):
    """The snapshot with an advisory combination [[1]] over `people`."""
    preference = advisory_combination(trial['workspace']['department_id'], people, [[1]])
    return {**trial, 'policies': [*trial['policies'], preference]}


def cover_target(trial, keys, target, maximum=2):
    """Both sessions want `target` people (advisory cover), so every eligible trainee would fill cover."""
    from tests.golden_checks import shift

    for sid in (keys['one'], keys['two']):
        duty = shift(trial, sid)
        kind = trial['types'][duty['assignment_type_id']]
        for definition in (duty['type_snapshot']['definition'], kind['definition']):
            definition['requirements'][0].update(maximum=maximum, target=target)


def synthetic_trainees(trial, source, count):
    """`count` trainees with `source`'s ranks and clinic eligibility, built as in tests/scheduler_departments."""
    from tests.scheduler_departments import _id

    rows = {key: [r for r in trial[key] if r['person_id'] == source] for key in ('memberships', 'eligibilities')}
    people = []
    for n in range(count):
        pid = _id(3665, 'trainee', n)
        trial['people'][pid] = {**trial['people'][source], 'id': pid, 'display_name': f'Synthetic trainee {n}'}
        for key, source_rows in rows.items():
            trial[key].extend({**row, 'id': _id(3665, key, n, i), 'person_id': pid}
                              for i, row in enumerate(source_rows))
        people.append(pid)
    return people


def trainee_places(snapshot, keys, seed):
    """Each engine's trainees per session with their supervisors, read from an independently applied and validated
    draft, with its unmet combinations and filled first places. Every draft keeps the hard limits: valid, no
    mandatory deficit and no session over its maximum."""
    from packages.domain.generation import generate as greedy
    from tests.golden_checks import feasible, solve

    names = {value: key for key, value in keys.items()}
    original = deepcopy(snapshot)
    outcomes = {}
    combination = any(p['kind'] == 'staffing_combinations' for p in snapshot['policies'])
    for engine in ('greedy', 'cp_sat'):
        result = greedy(snapshot, 60, deterministic=True) if engine == 'greedy' else solve(snapshot, seed)
        assert snapshot == original
        if engine == 'cp_sat':
            # Reported verbatim; desired cover, which carries the combination rank, precedes the first places.
            assert result['solver_status'] == 'OPTIMAL', result
            objectives = [row['name'] for row in result['objectives']]
            assert 'fill:trainee_places:10' in objectives, objectives
            assert not combination or objectives.index('desired_coverage') < objectives.index(
                'fill:trainee_places:10'), objectives
        draft = feasible(snapshot, result)
        check = evaluate(draft)
        assert generation.deficit_score(check)[:2] == (0, 0)
        sessions = [s for s in draft['shifts'] if s['id'] in (keys['one'], keys['two'])]
        assert all(len(s['participants']) <= s['type_snapshot']['definition']['requirements'][0]['maximum']
                   for s in sessions)
        outcomes[engine] = {
            'trainees': sorted((names[s['id']], names.get(p['person_id'], p['person_id']),
                                names.get(p.get('supervisor_person_id')))
                               for s in sessions for p in s['participants'] if p['participation'] == 'trainee'),
            'unmet': sorted(names[f['shift_id']] for f in check['findings'] if f['code'] == CODE),
            'first_places': [(row['rank'], row['filled']) for row in check['trainee_places']],
        }
        assert all(f['severity'] == 'warning' for f in check['findings'] if f['code'] == CODE)
    return outcomes


def witness(snapshot, keys, trainee):
    """A hand-built rota: the supervisor and `trainee` paired in both sessions; its combination findings."""
    from tests.golden_checks import place

    draft = deepcopy(snapshot)
    for session in ('one', 'two'):
        place(draft, keys[session], [{'person_id': keys['S'], 'participation': 'supervisor', 'fixed': True},
                                     {'person_id': keys[trainee], 'participation': 'trainee',
                                      'supervisor_person_id': keys['S']}])
    return evaluate(draft)


def outcome(trainees, first_places, unmet=()):
    """The same pinned result from each engine; `first_places` counts Y's filled first places."""
    return dict.fromkeys(('greedy', 'cp_sat'),
                         {'trainees': trainees, 'unmet': list(unmet), 'first_places': [(10, first_places)]})


def test_a_better_staffing_combination_beats_an_optional_first_trainee_place(spread_case):
    """Y is ordered first and holds the open first place; only X meets the combination. The session has one place
    left, so the two conflict, and the combination wins in both engines."""
    trial, keys, seed = place_contest(spread_case, ordered='Y', group=None)
    assert trainee_places(trial, keys, seed) == outcome([('one', 'Y', 'S'), ('two', 'Y', 'S')], 2)
    preferred, keys, seed = place_contest(spread_case, ordered='Y', group='X')
    # A real conflict: Y alone leaves both sessions short of the combination; X alone meets it.
    shortfalls = [(f['detail']['combination_rank'], f['detail']['next_combination_missing'])
                  for f in witness(preferred, keys, 'Y')['findings'] if f['code'] == CODE]
    assert shortfalls == [(1, 1), (1, 1)]
    assert not any(f['code'] == CODE for f in witness(preferred, keys, 'X')['findings'])
    assert trainee_places(preferred, keys, seed) == outcome([('one', 'X', 'S'), ('two', 'X', 'S')], 0)


def test_equal_combination_quality_lets_the_first_trainee_place_decide(spread_case):
    """X is ordered first, Y holds the open first place, and either one meets the combination alike. The basic
    scheduler used to stop at X's trial, which already met the combination, and leave the first place open."""
    preferred, keys, seed = place_contest(spread_case, ordered='X', group='XY')
    for trainee in 'XY':
        assert witness(preferred, keys, trainee)['valid']
        assert not any(f['code'] == CODE for f in witness(preferred, keys, trainee)['findings'])
    assert trainee_places(preferred, keys, seed) == outcome([('one', 'Y', 'S'), ('two', 'Y', 'S')], 2)


def required_seat(trial, keys, sessions):
    """The seat beside the fixed supervisor is required (minimum 2) on `sessions` and stays optional (minimum 1) on
    the other session. Each session gets its own copy of its requirements, and validation must report the mandatory
    gap on exactly `sessions`, so the basic scheduler starts in its strict pass."""
    from tests.golden_checks import shift

    duties = {session: shift(trial, keys[session]) for session in ('one', 'two')}
    for duty in duties.values():
        duty['type_snapshot'] = deepcopy(duty['type_snapshot'])
    if set(sessions) == set(duties):
        kind = trial['types'][duties['one']['assignment_type_id']]
        kind['definition'] = deepcopy(kind['definition'])
        kind['definition']['requirements'][0]['minimum'] = 2
    for session in sessions:
        duties[session]['type_snapshot']['definition']['requirements'][0]['minimum'] = 2
    baseline = evaluate(trial)
    gaps = {f['shift_id'] for f in baseline['findings']
            if f['code'] in generation.PLACEMENT_GAPS and f['severity'] == 'error'}
    assert gaps == {keys[session] for session in sessions}, baseline['findings']
    assert generation._sweep_modes(baseline) == (True, False)


@pytest.mark.parametrize('sessions', [('one', 'two'), ('one',)], ids=['required', 'mixed'])
def test_a_required_seat_lets_the_first_trainee_place_break_an_equal_combination_tie(spread_case, sessions):
    """As above, but the seat is required on `sessions` (optional on session two when mixed), so the basic scheduler
    meets it in its strict pass. X is ordered first and X's trial already meets the required cover and the
    combination; Y's trial meets both alike and also fills the open first place, so Y takes each seat in both
    engines. The basic scheduler used to stop at X's trial in the strict pass, including for an optional seat later
    in that sweep."""
    fixture = deepcopy(spread_case[0])
    preferred, keys, seed = place_contest(spread_case, ordered='X', group='XY')
    required_seat(preferred, keys, sessions)
    for trainee in 'XY':
        check = witness(preferred, keys, trainee)
        assert check['valid'], check
        assert not any(f['code'] == CODE for f in check['findings'])
    assert trainee_places(preferred, keys, seed) == outcome([('one', 'Y', 'S'), ('two', 'Y', 'S')], 2)
    assert spread_case[0] == fixture


def test_the_strict_pass_never_counts_an_open_first_place_as_progress_alone(spread_case, monkeypatch):
    """Control for the tie-break above: with no combination, session two's optional seat offers only Y's open first
    place. The later pass fills it with Y; the strict pass alone, which needs stage progress, leaves it empty while
    still meeting session one's required seat."""
    fixture = deepcopy(spread_case[0])
    trial, keys, _ = place_contest(spread_case, ordered='X', group=None)
    required_seat(trial, keys, ('one',))
    names = {keys['one']: 'one', keys['two']: 'two', keys['X']: 'X', keys['Y']: 'Y'}
    outcomes = {}
    for label in ('both', 'strict'):
        if label == 'strict':
            monkeypatch.setattr(generation, '_sweep_modes', lambda baseline: (True,))
        result, outcomes[label] = greedy_additions(trial, names)
        assert result['validation']['valid'], result['validation']
        assert generation.deficit_score(result['validation'])[:2] == (0, 0)
    assert [session for session, _ in outcomes['both']] == ['one', 'two']
    assert ('two', 'Y') in outcomes['both']
    assert [session for session, _ in outcomes['strict']] == ['one']
    assert spread_case[0] == fixture


@pytest.mark.parametrize('exclusion', ['eligibility', 'mandatory_restriction'])
def test_a_staffing_combination_never_places_an_excluded_trainee(spread_case, exclusion):
    """X may not take session two: their clinic eligibility ends after session one, or a mandatory restriction (an
    always-mandatory safety kind) bars them on its weekday. In session one the combination wins; in session two only Y
    may take the place, and the first place is filled with the combination left unmet."""
    if exclusion == 'eligibility':
        preferred, keys, seed = place_contest(spread_case, ordered='Y', group='X', eligible_until='2027-01-05')
    else:
        preferred, keys, seed = place_contest(spread_case, ordered='Y', group='X')
        definition = PolicyDefinition.model_validate({
            'rule': {'kind': 'restriction', 'weekdays': [1]}, 'scope': {'person_ids': [keys['X']]},
            'severity': 'mandatory'}).model_dump(mode='json')
        restriction = {**advisory_combination(preferred['workspace']['department_id'], [keys['X']], [[1]], 36651),
                       'name': 'Synthetic Tuesday restriction', 'kind': 'restriction', 'definition': definition}
        preferred['policies'].append(restriction)
    errors = [f for f in witness(preferred, keys, 'X')['findings'] if f['severity'] == 'error']
    assert {f['shift_id'] for f in errors} == {keys['two']}, errors
    assert ({f['code'] for f in errors} == {'NOT_ELIGIBLE'} if exclusion == 'eligibility'
            else {f['rule_id'] for f in errors} == {restriction['id']}), errors
    assert trainee_places(preferred, keys, seed) == outcome(
        [('one', 'X', 'S'), ('two', 'Y', 'S')], 1, unmet=['two'])


def synthetic_policy(department_id, rule, scope, severity, name):
    """One active synthetic policy validated through the shared contract schema."""
    definition = PolicyDefinition.model_validate({'rule': rule, 'scope': scope, 'severity': severity}).model_dump(
        mode='json')
    return {'id': str(uuid.UUID(int=name)), 'revision': 1, 'name': f'Synthetic {rule["kind"]} {name}',
            'kind': rule['kind'], 'status': 'active', 'active': True, 'department_id': department_id,
            'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def test_greedy_tries_others_only_for_an_open_first_place_once_a_combination_is_met(spread_case, monkeypatch):
    """X and twelve more trainees share one combination profile and the same allocation stage, and like Y would fill
    each session's cover target. Y holds the open first place outside the group. Once a trial meets the combination,
    everyone else is tried only for that first place: the twelve hold none, so they get no trial and cannot take the
    seat. Without place_only, each of the twelve got a full trial."""
    from tests.golden_safety import policy

    data, ids, _ = spread_case
    trial, keys = one_place_two_trainees(data, ids, 'X')
    cover_target(trial, keys, 2)
    others = synthetic_trainees(trial, keys['X'], 12)
    policy(trial, ids['order'])['definition']['rule']['lines'][1]['who']['conditions'][0]['values'].extend(others)
    names = {keys['one']: 'one', keys['two']: 'two', keys['X']: 'X', keys['Y']: 'Y'}
    trials = []
    trial_run = generation.Recheck.trial
    monkeypatch.setattr(generation.Recheck, 'trial', lambda self, *args: trials.append(1) or trial_run(self, *args))
    counts = {}
    for label, snapshot in (('without', trial), ('with', with_combination(trial, [keys['X'], *others]))):
        trials.clear()
        result, additions = greedy_additions(snapshot, names)
        assert result['validation']['valid'], result['validation']
        assert generation.deficit_score(result['validation'])[:2] == (0, 0)
        counts[label] = len(trials)
    assert additions == [('one', 'X'), ('two', 'X')]
    assert counts['with'] - counts['without'] < len(others), counts


@pytest.mark.parametrize('mode', ['spent_profile', 'distinct_profile', 'overtime'])
def test_non_first_place_candidate_cannot_steal_a_met_combination_seat(spread_case, mode):
    """Y keeps open_first_places active on both sessions, while X and Z sit in the same allocation stage without any
    first place (empty tier_pairs) and fills_cover is true. X sorts first and already meets the combination on the
    first trial. Z has a larger single-session advisory hours-target reduction, so without place_only Z would steal
    the seat from X as a spent-profile candidate, a distinct-profile candidate after combination_met, or an overtime
    candidate."""
    from datetime import date
    from packages.domain.quotas import local_stamp
    from tests.golden_safety import policy

    data, ids, _ = spread_case
    trial, keys = one_place_two_trainees(data, ids, 'X')
    cover_target(trial, keys, 2)
    [z] = synthetic_trainees(trial, keys['X'], 1)
    policy(trial, ids['order'])['definition']['rule']['lines'][1]['who']['conditions'][0]['values'].append(z)
    dept = trial['workspace']['department_id']
    starts_on, ends_on = trial['workspace']['starts_on'], trial['workspace']['ends_on']
    zone = trial['organisation']['timezone']
    quota_context = {
        'start': local_stamp(date.fromisoformat(starts_on), '00:00', zone).isoformat(),
        'end': local_stamp(date.fromisoformat(ends_on), '00:00', zone).isoformat(),
        'complete': True,
        'limit_exceeded': False,
        'publications': [],
    }
    extra = [
        synthetic_policy(dept, {'kind': 'block_quota', 'starts_on': starts_on, 'ends_on': ends_on,
                                'metric': 'duties', 'comparison': 'target', 'amount': 5},
                         {'person_ids': [keys['X']]}, 'advisory', 36652),
        synthetic_policy(dept, {'kind': 'block_quota', 'starts_on': starts_on, 'ends_on': ends_on,
                                'metric': 'scheduled_hours', 'comparison': 'target', 'amount': 3},
                         {'person_ids': [z]}, 'advisory', 36653),
    ]
    if mode == 'distinct_profile':
        groups = [{'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [pid]}]} for pid in (keys['X'], z)]
        definition = PolicyDefinition.model_validate({
            'rule': {'kind': 'staffing_combinations', 'groups': groups, 'combinations': [[1, 0], [0, 1]]},
            'scope': {}, 'severity': 'advisory'}, context={'resolved_catalogue_line': True}).model_dump(mode='json')
        extra.append({**advisory_combination(dept, [keys['X']], [[1]], 36654), 'definition': definition})
    else:
        extra.append(advisory_combination(dept, [keys['X'], z], [[1]], 36654))
    if mode == 'overtime':
        extra.extend([
            synthetic_policy(dept, {'kind': 'max_duties', 'maximum': 0, 'window': 'week', 'include_overtime': False},
                             {'person_ids': [z]}, 'mandatory', 36655),
            synthetic_policy(dept, {'kind': 'allocation_overtime'}, {'person_ids': [z]}, 'advisory', 36656),
        ])
    preferred = {**trial, 'policies': [*trial['policies'], *extra], 'quota_context': quota_context}
    names = {keys['one']: 'one', keys['two']: 'two', keys['X']: 'X', keys['Y']: 'Y', z: 'Z'}
    result, additions = greedy_additions(preferred, names)
    assert result['validation']['valid'], result['validation']
    assert generation.deficit_score(result['validation'])[:2] == (0, 0)
    assert additions == [('one', 'X'), ('two', 'X')]
    assert all(not r['participant'].get('overtime') for r in result['additions'])


def test_an_open_first_place_is_filled_with_its_own_supervisor_beside_another(spread_case):
    """Both supervisors are fixed on each session and the cover target wants one trainee more. Y's open first place is
    with the second supervisor only; X is ordered first and meets the combination alike. In both engines Y takes the
    place, paired with the second supervisor, never the first."""
    from tests.golden_checks import place
    from tests.golden_safety import policy

    data, ids, seed = spread_case
    trial, keys = one_place_two_trainees(data, ids, 'X')
    keys['S2'] = ids['p1']
    for session in ('one', 'two'):
        place(trial, keys[session], [{'person_id': keys[s], 'participation': 'supervisor', 'fixed': True}
                                     for s in ('S', 'S2')])
    cover_target(trial, keys, 3, maximum=3)
    line = policy(trial, ids['order'])['definition']['rule']['lines'][0]
    line['settings']['allocation_preference'].update(supervisor_ids=[keys['S2']])
    preferred = with_combination(trial, [keys['X'], keys['Y']])
    assert trainee_places(preferred, keys, seed) == outcome([('one', 'Y', 'S2'), ('two', 'Y', 'S2')], 2)


def test_greedy_uses_an_overflow_place_for_a_combination_after_a_candidate_without_one(h):
    """X and Y meet the combination alike, but only Y may take the limit's overflow place."""
    incumbent, *others = h.seed['people']
    x, y = sorted(others)
    rank = h.configure('categories', {'name': 'Overflow rank (test)', 'starts_on': '2020-01-01'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': y, 'category_id': rank, 'starts_on': '2020-01-01'})
    h.policy({'kind': 'maximum_participants', 'maximum': 1, 'overflow_maximum': 1, 'overflow_category_ids': [rank]})
    data = h.snapshot(h.shift(h.workspace(), people=[incumbent])['workspace'])
    [sid] = data['focus_ids']
    names = {sid: 'session', x: 'X', y: 'Y'}
    preference = advisory_combination(data['workspace']['department_id'], [x, y], [[1]])
    assert greedy_additions(data, names)[1] == []
    result, additions = greedy_additions({**data, 'policies': [*data['policies'], preference]}, names)
    assert additions == [('session', 'Y')]
    assert result['validation']['valid']
    assert [f['severity'] for f in result['validation']['findings'] if f['code'] == 'CAPACITY_OVERFLOW'] == ['warning']
    assert not any(f['code'] == CODE for f in result['validation']['findings'])


def attachment(trial, keys, trainee, consultant, strength='required', name=36658):
    """`trainee` attached to `consultant` on every session, through the shared contract schema."""
    from packages.contracts.schemas import MentorshipInput

    row = MentorshipInput.model_validate({'person_id': keys[trainee], 'mentor_id': keys[consultant],
                                          'starts_on': '2027-01-01', 'strength': strength}).model_dump(mode='json')
    trial['mentorships'] = [*trial.get('mentorships', []), {
        'id': str(uuid.UUID(int=name)), 'department_id': trial['workspace']['department_id'], **row}]


def attached_contest(spread_case, consultant, capacity):
    """Each session has supervisor S (fixed, paired with fixed trainee T), a second fixed supervisor S2 and one
    required seat (minimum and maximum 4). Supervisors take `capacity` trainees each. X and Y sit in distinct groups
    of a combination [[1, 1]] that one seat cannot meet, so X's trial leaves it unmet and Y's profile still earns a full
    trial. Y holds the open first place with S2 and is attached (required) to `consultant`; X holds none."""
    from tests.golden_checks import place, shift
    from tests.golden_safety import policy

    data, ids, seed = spread_case
    trial, keys = one_place_two_trainees(data, ids, 'X')
    keys.update(S2=ids['p1'], T=ids['p4'])
    for session in ('one', 'two'):
        place(trial, keys[session], [
            {'person_id': keys['S'], 'participation': 'supervisor', 'fixed': True},
            {'person_id': keys['T'], 'participation': 'trainee', 'supervisor_person_id': keys['S'], 'fixed': True},
            {'person_id': keys['S2'], 'participation': 'supervisor', 'fixed': True}])
    duties = [shift(trial, keys[session]) for session in ('one', 'two')]
    for definition in (trial['types'][duties[0]['assignment_type_id']]['definition'],
                       *(duty['type_snapshot']['definition'] for duty in duties)):
        definition['requirements'][0].update(minimum=4, maximum=4)
        definition['supervision']['trainees_per_supervisor'] = capacity
    policy(trial, ids['order'])['definition']['rule']['lines'][0]['settings']['allocation_preference'].update(
        supervisor_ids=[keys['S2']])
    attachment(trial, keys, 'Y', consultant)
    groups = [{'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [keys[g]]}]} for g in 'XY']
    definition = PolicyDefinition.model_validate({
        'rule': {'kind': 'staffing_combinations', 'groups': groups, 'combinations': [[1, 1]]},
        'scope': {}, 'severity': 'advisory'}, context={'resolved_catalogue_line': True}).model_dump(mode='json')
    preference = {**advisory_combination(trial['workspace']['department_id'], [keys['X']], [[1]], 36657),
                  'definition': definition}
    trial['policies'] = [*trial['policies'], preference]
    baseline = evaluate(trial)
    gaps = {f['shift_id'] for f in baseline['findings']
            if f['code'] in generation.PLACEMENT_GAPS and f['severity'] == 'error'}
    assert gaps == {keys['one'], keys['two']}, baseline['findings']
    assert generation._sweep_modes(baseline) == (True, False)
    return trial, keys, seed


def seated(snapshot, keys, trainee, supervisor):
    """A hand-built rota: `trainee` paired with `supervisor` in each session's seat; its error findings."""
    from tests.golden_checks import shift

    draft = deepcopy(snapshot)
    for session in ('one', 'two'):
        duty = shift(draft, keys[session])
        duty['participants'].append({
            'id': str(uuid.uuid5(uuid.NAMESPACE_URL, keys[session] + trainee)), 'shift_id': keys[session],
            'person_id': keys[trainee], 'participation': 'trainee', 'supervisor_person_id': keys[supervisor],
            'start': duty['start'], 'end': duty['end'], 'overtime': False, 'revision': 1})
    return {(f['code'], f['person_id']) for f in evaluate(draft)['findings'] if f['severity'] == 'error'}


def test_a_required_attachment_to_a_full_consultant_keeps_the_trainee_out_of_the_seat(spread_case):
    """Y's attached consultant S is on each session but full with T, so no legal pairing seats Y: with S it breaks S's
    capacity, with S2 (Y's open first place) it breaks the attachment. X pairs legally with S2. The basic scheduler
    used to tolerate Y's own attachment error, pick Y for the first place and leave Y paired with S2 when the later
    re-pairing hit S's capacity. Both engines now seat X with S2 and leave the combination unmet."""
    fixture = deepcopy(spread_case[0])
    trial, keys, seed = attached_contest(spread_case, 'S', capacity=1)
    assert seated(trial, keys, 'X', 'S2') == set()
    assert seated(trial, keys, 'Y', 'S2') == {('ATTACHMENT_PAIRING', keys['Y'])}
    assert ('SUPERVISOR_CAPACITY', keys['S']) in seated(trial, keys, 'Y', 'S')
    expected = sorted([(session, 'T', 'S') for session in ('one', 'two')]
                      + [(session, 'X', 'S2') for session in ('one', 'two')])
    assert trainee_places(trial, keys, seed) == outcome(expected, 0, unmet=['one', 'two'])
    result, additions = greedy_additions(trial, {keys['one']: 'one', keys['two']: 'two', keys['X']: 'X'})
    assert 'required_cover_repair' not in result, result['required_cover_repair']
    assert additions == [('one', 'X'), ('two', 'X')]
    assert spread_case[0] == fixture


@pytest.mark.parametrize('consultant,capacity', [('S2', 1), ('S', 2)], ids=['attached-to-first-place', 'room-left'])
def test_a_legal_required_attachment_keeps_the_first_place_contest(spread_case, consultant, capacity):
    """Controls for the case above: Y may join legally. Attached to S2, Y fills the first place with S2 in both
    engines. With room left beside S, Y's attachment holds there, so neither engine can give Y the first place."""
    fixture = deepcopy(spread_case[0])
    trial, keys, seed = attached_contest(spread_case, consultant, capacity)
    assert seated(trial, keys, 'Y', consultant) == set()
    fixed = [(session, 'T', 'S') for session in ('one', 'two')]
    if consultant == 'S2':
        assert trainee_places(trial, keys, seed) == outcome(
            sorted(fixed + [(session, 'Y', 'S2') for session in ('one', 'two')]), 2, unmet=['one', 'two'])
    else:
        for engine, result in trainee_places(trial, keys, seed).items():
            assert result['first_places'] == [(10, 0)], (engine, result)
            assert result['unmet'] == ['one', 'two'], (engine, result)
            placed = [row for row in result['trainees'] if row[1] != 'T']
            assert [session for session, *_ in placed] == ['one', 'two'], (engine, result)
            assert all(row in {('one', 'X', 'S2'), ('two', 'X', 'S2'), ('one', 'Y', 'S'), ('two', 'Y', 'S'),
                               ('one', 'X', 'S'), ('two', 'X', 'S')} for row in placed), (engine, result)
    assert spread_case[0] == fixture


def test_a_consultant_joining_beside_their_attached_trainee_is_still_repaired(spread_case):
    """Control for the trial check: session one has S2 (fixed) with Y (unfixed, paired with S2) and one required seat.
    Only S may take it, and S's arrival makes Y's pairing with S2 an attachment error about Y, not about S. The basic
    scheduler itself still seats S and re-pairs Y with S."""
    from tests.golden_checks import place, shift

    fixture = deepcopy(spread_case[0])
    data, ids, _ = spread_case
    trial, keys = one_place_two_trainees(data, ids, 'X')
    keys['S2'] = ids['p1']
    place(trial, keys['one'], [{'person_id': keys['S2'], 'participation': 'supervisor', 'fixed': True},
                               {'person_id': keys['Y'], 'participation': 'trainee', 'supervisor_person_id': keys['S2']}])
    shift(trial, keys['one'])['type_snapshot']['definition']['requirements'][0].update(minimum=3, maximum=3)
    trial['people'] = {pid: row for pid, row in trial['people'].items() if pid in {keys['S'], keys['S2'], keys['Y']}}
    attachment(trial, keys, 'Y', 'S')
    assert not any(f['code'] == 'ATTACHMENT_PAIRING' for f in evaluate(trial)['findings'])
    names = {keys['one']: 'one', keys['two']: 'two', keys['S']: 'S', keys['Y']: 'Y'}
    result, additions = greedy_additions(trial, names)
    assert result['validation']['valid'], result['validation']
    # The basic scheduler's own pass seats S; the CP-SAT required-cover repair would hide a refused trial.
    assert 'required_cover_repair' not in result, result['required_cover_repair']
    assert ('one', 'S') in additions
    draft = apply(trial, result)
    session = {p['person_id']: p for p in shift(draft, keys['one'])['participants']}
    assert set(session) == {keys['S'], keys['S2'], keys['Y']}
    assert session[keys['Y']]['supervisor_person_id'] == keys['S']
    assert spread_case[0] == fixture
