"""Observed placement scoring can share static session selections, never the seats or person checks."""
from collections import Counter
from copy import deepcopy

import pytest

from packages.domain import allocation_score, score, validation
from tests.test_domain_validation_large_scale_speed import _multi_clinic_department, _policy
from tests.test_validation_score_wave2_equivalence import _id


def _placements():
    data, clinics, staff = _multi_clinic_department(n_clinics=3, people_per_clinic=5, n_days=2)
    target = data['shifts'][1]
    supervisor, _, trainee, candidate, _ = staff[clinics[1]]
    target['participants'][1]['supervisor_person_id'] = supervisor
    # Neither the cancelled duty nor the one outside focus should give the third line a match.
    data['shifts'][2]['cancelled'] = True
    data['focus_ids'].remove(data['shifts'][6]['id'])
    dept = data['department']['id']
    lines = [{'id': _id('preference-' + clinic),
              'where': {'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
              'numbers': {'priority': {'value': priority, 'level': 'medium'}}}
             for clinic, priority in zip(clinics, (3, -4, 5), strict=True)]
    data['policies'] += [
        _policy('Clinics', dept, {'kind': 'catalogue', 'id': 'preferences', 'lines': lines}),
        _policy('Location', dept, {'kind': 'allocation_preference', 'priority': 2},
                scope={'location_id': target['location_id'], 'person_id': candidate}, severity='advisory'),
        _policy('Teaching', dept, {'kind': 'allocation_preference', 'priority': 1},
                scope={'tags': ['teaching-cohort']}, severity='advisory'),
        _policy('Extra hours', dept, {'kind': 'allocation_overtime'},
                scope={'person_id': candidate}, severity='advisory'),
    ]
    data['wishes'] = [{'id': candidate, 'person_id': candidate, 'kind': 'prefer_off', 'first_day': '2026-03-25',
                       'last_day': '2026-03-25', 'weight': 1}]
    proposals = {candidate: {'participation': 'trainee', 'supervisor_person_id': supervisor, 'overtime': True}}
    return data, clinics, target, [supervisor, candidate, trainee], proposals


@pytest.fixture
def matches(monkeypatch):
    counts = Counter()
    match = allocation_score.session_matches

    def counted(source, scope, shift):
        counts['dynamic' if scope.get('tags') else 'static'] += 1
        return match(source, scope, shift)

    monkeypatch.setattr(allocation_score, 'session_matches', counted)
    return counts


def test_static_preference_matches_once_per_expanded_line_and_batch(monkeypatch, matches):
    data, clinics, target, people, proposals = _placements()
    applicability, items, scores = [], [], []
    applies = allocation_score.allocation_policy_matches
    allocate, evaluate_score = allocation_score.allocation_score_items, score.schedule_score

    def person_check(source, policy, shift, pid):
        applicability.append((policy['name'], shift['id'], pid, shift['participants']))
        return applies(source, policy, shift, pid)

    def allocations(*args, **kwargs):
        items.append(allocate(*args, **kwargs))
        return items[-1]

    def scored(source, checked, *args, **kwargs):
        scores.append((checked, evaluate_score(source, checked, *args, **kwargs)))
        return scores[-1][1]

    monkeypatch.setattr(allocation_score, 'allocation_policy_matches', person_check)
    monkeypatch.setattr(allocation_score, 'allocation_score_items', allocations)
    monkeypatch.setattr(score, 'schedule_score', scored)

    def run(order, **options):
        matches.clear()
        applicability.clear()
        items.clear()
        scores.clear()
        effects = score.placement_effects({**data, **options}, checked, target['id'], order, proposals=proposals)
        return list(effects.items()), scores.copy(), items.copy(), applicability.copy()

    for changed in (False, True):
        if changed:
            room = _id('another-room')
            data['locations'][room] = {**data['locations'][target['location_id']], 'id': room}
            target.update(service_ids=[clinics[2]], location_id=room)
            data['focus_ids'] = [s['id'] for s in data['shifts'][:4]]
        checked = validation.evaluate(data, explain_findings=False)
        original = deepcopy((data, checked))
        for order in (people, people[::-1]):
            # Budgeted scoring must visit every group and every shift for the base and all three trials.
            expected = run(order, _check_budget=lambda: None)
            assert matches == {'static': 4 * 3 * 4, 'dynamic': (3 if changed else 6) * 4}
            assert len(scores) == len(items) == 4 and items[0] != items[2] and applicability
            active = [p for row in items[0] if row['active'] and (p := row['policy']) and p['name'] == 'Clinics']
            assert len({p['id'] for p in active}) == 1
            assert {p['definition']['rule']['priority'] for p in active} == {3, 5 if changed else -4}
            assert dict(expected[0])[people[1]]['wishes'] == [{'text': 'off Wed 25 Mar', 'granted': False}]
            assert run(order) == expected
            assert (data, checked) == original
            assert matches == {'static': 4 * 3, 'dynamic': (3 if changed else 6) * 4}


def test_budget_can_interrupt_static_group_matching_on_a_later_trial(matches):
    data, _, target, people, proposals = _placements()
    checked = validation.evaluate(data, explain_findings=False)
    base = score.schedule_score(data, checked, limit=0)
    original = deepcopy((data, checked, base))
    matches.clear()

    def interrupt():
        if matches['static'] > 4 * 3:
            raise TimeoutError('second trial')

    with pytest.raises(TimeoutError, match='second trial'):
        score.placement_effects({**data, '_check_budget': interrupt}, checked, target['id'], people,
                                base_score=base, proposals=proposals)
    assert matches == {'static': 13, 'dynamic': 6}
    assert (data, checked, base) == original


def test_over_limit_lines_fall_back_to_matching_and_empty_lines_still_cost_space(monkeypatch, matches):
    data, _, target, people, proposals = _placements()
    checked = validation.evaluate(data, explain_findings=False)
    base = score.schedule_score(data, checked, limit=0)
    expected = score.placement_effects(data, checked, target['id'], people, base_score=base, proposals=proposals)
    # One slot admits only the empty line. With no slots even that line must be scanned again.
    for limit, scans in ((1, 3 * 3 + 1), (0, 4 * 3)):
        monkeypatch.setattr(allocation_score, '_SCOPE_CACHE_LIMIT', limit)
        matches.clear()
        assert score.placement_effects(data, checked, target['id'], people, base_score=base, proposals=proposals) == expected
        assert matches == {'static': scans * 3, 'dynamic': 6 * 3}


def test_explicit_choices_and_symbolic_math_ignore_observed_matches(matches):
    data, *_ = _placements()
    prepared = validation.prepare_assignment_trials(data)
    batch = {**prepared, '_placement_sessions': allocation_score._PlacementSessions()}
    allocation_score.allocation_score_items(batch)
    for options in ({'choices': {}}, {'math': allocation_score._Numbers()}):
        expected = allocation_score.allocation_score_items(prepared, **options)
        matches.clear()
        assert expected and allocation_score.allocation_score_items(batch, **options) == expected
        assert matches == {'static': 12, 'dynamic': 6}


def test_why_keeps_complete_ordered_rows_and_scores_with_preference_lines(monkeypatch, matches):
    from apps.api.services import staffing
    from packages.contracts.schemas import WhyInput
    from tests.clock_support import freeze_clock

    freeze_clock(monkeypatch)
    data, _, target, _, _ = _placements()
    data['workspace']['revision'] = 1
    value = WhyInput(workspace_id=data['workspace']['id'], expected_revision=1, shift_ids=[target['id']])
    original = deepcopy(data)
    with monkeypatch.context() as fresh:
        fresh.setattr(allocation_score, '_SCOPE_CACHE_LIMIT', 0)
        expected = staffing.why(data, {}, value)
    full = matches.copy()
    matches.clear()
    actual = staffing.why(data, {}, value)
    assert actual == expected
    rows = actual['sessions'][0]['rows']
    scored = [row for row in rows if 'effect' in row]
    assert {row['group'] for row in scored} == {'assigned', 'free'}
    assert full == {'static': 12 * (1 + len(scored)), 'dynamic': 6 * (1 + len(scored))}
    assert matches == {'static': 12 * 2, 'dynamic': full['dynamic']}
    assert data == original
