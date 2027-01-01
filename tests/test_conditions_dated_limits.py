"""Dated facts behind weekly limits, with and without evaluation caches."""
import pytest

from packages.domain import conditions
from packages.domain.conditions import (
    OUTRANKED, PERSON_FACTS, EvaluationSnapshot, asked_of_people, asks_only, resolved_rule_context,
)
from packages.domain.cp_sat_workload import add_workload_limits
from packages.domain.time import aware
from packages.domain.validation import deciding, evaluate, finding_observations
from tests.rota_strategies import CLINIC, RANK, policy, uid
from tests.test_blank_strength import ADVICE, BLANK, MUST, rule
from tests.test_changes_inside_a_duty import world
from tests.test_cp_sat_workload_speedup_parity import _build_direct_inputs
from tests.test_lines_inside_a_week import HELD, catalogue, held
from tests.test_replaced_limits import all_of, one_of
from tests.test_rolling_window_model import rosters

pytestmark = pytest.mark.unit


def cached_evaluation(raw):
    return EvaluationSnapshot({**raw, '_line_index_cache': {}, '_person_dates_cache': {},
                               '_policy_applies_cache': {}, '_policy_applies_kinds': True})


def decisions(result):
    return result, result.others, result.alone, result.through


def weekly_limit(scope, *, winner=None, fixed=False):
    """A resolved maximum, optionally replaced by a more specific line."""
    cap = policy('weekly limit', {'kind': 'max_hours', 'hours': 48, 'window': 'week'})
    cap['_counted_scope'] = scope
    if winner is not None:
        key = uid('narrower')
        cap['_catalogue_sources'] = {key: {
            **cap, 'key': key, 'policy_id': cap['id'], 'tier': 2, 'exclude_fixed_schedule': fixed,
            'definition': {**cap['definition'], 'scope': winner},
        }}
        scope = {**scope, **all_of({**one_of(OUTRANKED, key), 'op': 'none'})}
    cap['definition']['scope'] = scope
    return cap


def checked(raw, cached, cap, pid, shifts):
    entries = [(s, {'person_id': pid, 'overtime': False, 'start': s['start']}, aware(s['start']), aware(s['end']), 1)
               for s in shifts]
    actual = deciding(cached, cap, pid, entries, 1)
    assert decisions(actual) == decisions(deciding(raw, cap, pid, entries, 1))
    return actual


@pytest.mark.parametrize('fixed', [False, True])
def test_personal_winner_still_needs_the_named_persons_current_rank(fixed):
    clinic = {'service_ids': [CLINIC]}
    winner = {**clinic, 'person_ids': [uid('p0')], 'category_ids': [RANK]}
    cap = weekly_limit(clinic, winner=winner, fixed=fixed)
    raw = world([(1, 'day', 'own', ()), (8, 'day', 'own', ()), (1, 'day', 'elsewhere', ())],
                [cap], [('p0', 'rank', 7), ('p1', 'rank', 7)])
    raw['_fixed_schedule_people'] = {uid('p0')} if fixed else set()
    cached = cached_evaluation(raw)
    assert asks_only(cached, cap['definition']['scope']) == (None if fixed else (True, True))
    assert (asked_of_people(cached, cap) is None) == fixed
    before, after, _ = raw['shifts']
    for who in ('p0', 'p1'):
        rows = checked(raw, cached, cap, uid(who), raw['shifts'])
        assert [r[0] for r in rows] == ([after] if who == 'p0' and not fixed else [before, after])


@pytest.mark.parametrize('ends', ['cohorts', 'programmes', 'rotation_types', 'rotations'])
def test_rotation_needs_a_current_cohort_programme_and_type(ends):
    scope = {'rotation_type_id': uid('placement'), 'service_ids': [CLINIC], **all_of(one_of('cohort_ids', uid('cohort')))}
    cap = weekly_limit(scope)
    raw = world([(1, 'day', 'own', ()), (8, 'day', 'own', ()), (1, 'day', 'elsewhere', ())], [cap])
    raw['people'][uid('p2')] = {**raw['people'][uid('p1')], 'id': uid('p2')}
    dates = {'starts_on': '2027-06-01', 'ends_on': '2027-07-01'}
    raw['rotation_types'] = {uid('placement'): {'id': uid('placement'), **dates}}
    raw['cohorts'] = {uid('cohort'): {'id': uid('cohort'), 'programme_id': uid('programme'), **dates}}
    raw['rotations'] = [{'person_id': uid(person), 'rotation_type_id': uid('placement'), 'cohort_id': uid('cohort'), **dates}
                        for person in ('p0', 'p1')]
    for row in raw[ends] if ends == 'rotations' else raw[ends].values():
        row['ends_on'] = '2027-06-21'
    cached = cached_evaluation(raw)
    assert asks_only(cached, scope) == (True, True)
    assert {line['field'] for line in asked_of_people(cached, cap)} == {'cohort_ids', 'rotation_type_ids'}
    for who in ('p0', 'p1', 'p2'):
        rows = checked(raw, cached, cap, uid(who), raw['shifts'])
        assert [r[0] for r in rows] == ([] if who == 'p2' else raw['shifts'][:1])


@pytest.mark.parametrize('order', [(None, uid('p1')), (uid('p1'), None)])
def test_a_session_only_question_is_distinct_from_a_person_with_no_matching_record(order):
    cap = weekly_limit(all_of(HELD['programme']))
    raw = world([(1, 'day', 'own', ())], [cap])
    cached = cached_evaluation(raw)
    for person in order:
        rows = checked(raw, cached, cap, person, raw['shifts'])
        assert [r[0] for r in rows] == (raw['shifts'] if person is None else [])


def test_duties_reuse_the_answer_only_while_the_winners_facts_agree(monkeypatch):
    cap = weekly_limit({}, winner={'category_ids': [RANK]})
    raw = world([(day, 'day', 'own', ()) for day in (1, 2, 8)], [cap], [('p1', 'rank', 7)])
    cached = cached_evaluation(raw)
    calls = []
    applies = conditions.scope_applies

    def counted(data, scope, person, shift, a, b):
        calls.append((person, a))
        return applies(data, scope, person, shift, a, b)

    monkeypatch.setattr(conditions, 'scope_applies', counted)
    for person, expected in (('p0', [False, False, False]), ('p1', [True, True, False])):
        actual = [bool(conditions.own_hours(cached, cap, uid(person), shift, aware(shift['start']), aware(shift['end'])))
                  for shift in raw['shifts']]
        assert actual == expected
    assert len(calls) == 2  # one decision with the rank, one without


def test_eligibility_with_no_service_is_distinct_from_no_eligibility():
    raw = world([(1, 'day', 'own', ())], [])
    raw['eligibilities'] = [{'person_id': uid('p0'), 'service_id': None, 'starts_on': '2027-06-01', 'ends_on': '2027-07-01'}]
    line = {'field': 'eligible_service_ids', 'op': 'not_empty', 'values': []}
    [shift] = raw['shifts']
    a, b = aware(shift['start']), aware(shift['end'])
    facts = PERSON_FACTS[line['field']]
    assert facts(raw, uid('p0'), line, a, b) == frozenset({'None'})
    assert facts(raw, uid('p1'), line, a, b) == frozenset()


@pytest.mark.parametrize('clinic', [False, True])
@pytest.mark.parametrize('order', [('p0', 'p1'), ('p1', 'p0')])
def test_overnight_week_parts_outranked_mid_duty_change_order_parity(clinic, order):
    """Only p0 has the narrower rank for the whole night. Both have it on Monday."""
    scope = {'service_ids': [CLINIC]} if clinic else {}
    cap = weekly_limit(scope, winner={**scope, 'category_ids': [RANK]})
    raw = world([(6, 'night', 'own', ()), (7, 'day', 'own', ())], [cap], [('p1', 'rank', 7)])
    night, day = raw['shifts']
    midnight = aware('2027-06-21T00:00:00+00:00')
    parts = [(aware(night['start']), midnight), (midnight, aware(night['end']))]
    for batches in (([night],), ([night, day],), ([day], [night]), ([night], [day])):
        cached = cached_evaluation(raw)
        for who in order:
            for shifts in batches:
                rows = checked(raw, cached, cap, uid(who), shifts)
                assert [r[2:4] for r in rows] == (parts if who == 'p1' and night in shifts else [])


def weekly_hours(what, acquired, days):
    limits = catalogue({'kind': 'max_hours', 'window': 'week'}, 'hours',
                       ('general', 24, None, {}), ('group', 60, all_of(HELD[what]), {}))
    work = [(day, 'night' if day == 6 else 'day', 'elsewhere', ('p0',)) for day in days]
    return held(world(work, limits), what, acquired, '2027-06-21')


@pytest.mark.parametrize('cached', [False, True], ids=['plain', 'cached'])
@pytest.mark.parametrize('what', HELD)
@pytest.mark.parametrize('acquired,days,errors,status', [
    (False, (2, 3, 4, 6), [], 'OPTIMAL'),
    (True, (2, 3, 4, 6), [('2027-06-21', 28, 24)], 'INFEASIBLE'),
    (False, (2, 3, 4, 6, 8, 9, 10), [('2027-06-28', 32, 24)], 'INFEASIBLE'),
], ids=['ends', 'begins-over-limit', 'ends-over-next-limit'])
def test_weekly_hours_check_and_solver_agree_across_sunday_night(what, acquired, days, errors, status, cached):
    """Three days plus Sunday night give 28 hours before midnight and eight in the new week."""
    data = weekly_hours(what, acquired, days)
    findings = [(row['end'][:10], row['detail']['actual'], row['detail']['maximum'])
                for row in finding_observations(evaluate(data))
                if row['code'] == 'MAX_HOURS' and row['severity'] == 'error' and row['person_id'] == uid('p0')]
    model, inputs, by_person, pairings = _build_direct_inputs(resolved_rule_context(data))
    add_workload_limits(model, cached_evaluation(inputs) if cached else inputs, by_person, pairings, lambda *args: None)
    for person, rows in by_person.items():
        for *_, choice in rows:
            model.add(choice == int(person == uid('p0')))  # Require exactly the duties the validator checked.
    actual, schedules = rosters(model, [row[-1] for row in by_person[uid('p0')]])
    assert (findings, actual) == (errors, status)
    assert schedules == ({(1,) * len(days)} if status == 'OPTIMAL' else set())


@pytest.mark.parametrize('what', HELD)
@pytest.mark.parametrize('acquired', [False, True], ids=['ends', 'begins'])
def test_weekly_numbers_change_at_midnight_inside_a_split_duty(what, acquired):
    """When numbers count together, the narrower and general lines own opposite parts of the night."""
    data = weekly_hours(what, acquired, (5, 6, 8))
    raw = resolved_rule_context(data)
    [general] = [p for p in raw['policies'] if '_others' in p and p['definition']['rule']['hours'] == 24]
    before, night, after = [(s, s['participants'][0], aware(s['start']), aware(s['end'])) for s in data['shifts']]
    midnight = aware('2027-06-21T00:00:00+00:00')
    early, late = (night[2], midnight), (midnight, night[3])
    expected, other = (early, late) if acquired else (late, early)
    reference = deciding(raw, general, uid('p0'), [night])
    for warm in ([], [before], [after]):
        cached = cached_evaluation(raw)
        if warm:
            deciding(cached, general, uid('p0'), warm)
        actual = deciding(cached, general, uid('p0'), [night])
        assert decisions(actual) == decisions(reference)
        assert [row[2:4] for row in actual] == [expected]
        assert [row[2:4] for row in actual.others] == [other]


@pytest.mark.parametrize('acquired', [False, True], ids=['ends', 'begins'])
def test_a_blank_strength_inherits_advice_only_for_the_week_with_the_rank(acquired):
    limit = rule('workload, hours', (MUST, ADVICE, BLANK))
    data = held(world([(6, 'night', 'own', ('p0',))], [limit]), 'rank', acquired, '2027-06-21')
    raw = resolved_rule_context(data)
    [personal] = [p for p in raw['policies'] if '_others' in p and p['template_line']['line'] == 2
                  and p['definition']['severity'] == 'advisory']
    [night] = raw['shifts']
    midnight = aware('2027-06-21T00:00:00+00:00')
    expected = (midnight, aware(night['end'])) if acquired else (aware(night['start']), midnight)
    rows = checked(raw, cached_evaluation(raw), personal, uid('p0'), [night])
    assert [r[2:4] for r in rows] == [expected]
