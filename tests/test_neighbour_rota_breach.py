"""A neighbouring rota that already breaks a person's limit neither fails auto-schedule nor excuses more work.

Validation reports such a breach only where the rota being scheduled gives that person work, so the solver must leave
them out there. A breach the rota's own kept work already takes part in is reported, and may be joined but not grown.
"""
import copy

import pytest

from packages.domain.cp_sat import generate
from packages.domain.generation import generate as bounded_generate
from packages.domain.validation import evaluate

DAYS = {'kind': 'max_consecutive_days', 'maximum': 2}
WEEKENDS = {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2}
DAILY = {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}
WEEKLY = {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}


def _rota(h, rule, neighbour, kept, open_session, minimum=0, locked=True):
    """One person: `neighbour` duties are published in another rota, `kept` ones stay in this rota."""
    person = h.seed['people'][0]
    h.policy(rule)
    w = h.workspace(end='2026-10-25')
    for start, end in (*neighbour, *kept, open_session):
        people = [] if (start, end) == open_session else [person]
        w = h.shift(w, start=f'2026-10-{start}:00+02:00', end=f'2026-10-{end}:00+02:00', people=people)['workspace']
    data = h.snapshot(w)
    data['people'] = {person: data['people'][person]}
    ordered = sorted(data['shifts'], key=lambda s: s['start'])
    spans = sorted([*((*span, 'neighbour') for span in neighbour), *((*span, 'kept') for span in kept),
                    (*open_session, 'open')])
    target = None
    for shift, (_, _, role) in zip(ordered, spans, strict=True):
        requirement = {'minimum': 0, 'target': None, 'maximum': None, 'from_minute': 0, 'to_minute': None,
                       'capabilities': [], 'distinct_capability_seats': False}
        if role == 'neighbour':
            shift['workspace_id'] = 'published-neighbour'
            data['focus_ids'].remove(shift['id'])
        elif role == 'kept':
            shift['locked'] = locked
        else:
            target = shift
            requirement.update(minimum=minimum, target=1, maximum=1)
        shift['type_snapshot']['definition']['requirements'] = [requirement]
    return data, target


def _errors(validation):
    return [f['code'] for f in validation['findings'] if f['severity'] == 'error']


NEIGHBOUR_BREACHES = [
    # The open session starts in a day, weekend or window the neighbouring work already fills, so assigning it breaches.
    pytest.param(DAYS, [('10T08:00', '10T16:00'), ('11T08:00', '11T16:00'), ('11T22:00', '12T08:00')],
                 ('12T14:00', '12T22:00'), id='days'),
    pytest.param(WEEKENDS, [('10T08:00', '10T12:00'), ('17T08:00', '17T12:00')], ('17T14:00', '17T18:00'), id='weekends'),
    pytest.param(DAILY, [('13T08:00', '13T12:00'), ('13T16:00', '13T20:00')], ('13T13:00', '13T15:00'), id='duties-a-day'),
    pytest.param(WEEKLY, [('13T08:00', '13T12:00'), ('15T16:00', '15T20:00')], ('14T08:00', '14T12:00'), id='duties-a-week'),
]


@pytest.mark.parametrize('rule, neighbour, open_session', NEIGHBOUR_BREACHES)
def test_a_neighbouring_breach_leaves_the_session_open_instead_of_failing(h, rule, neighbour, open_session):
    data, _ = _rota(h, rule, neighbour, [], open_session)
    assert _errors(evaluate(data)) == []  # leaving the session empty is valid
    for options in ({}, {'feasibility_only': True}):
        result = generate(data, 5, **options)
        assert result['status'] in {'candidate', 'candidate_feasible'}, result.get('message')
        assert result['additions'] == []
        assert _errors(result['validation']) == []


@pytest.mark.parametrize('rule, neighbour, open_session', NEIGHBOUR_BREACHES)
def test_a_required_place_is_a_conflict_not_an_excuse(h, rule, neighbour, open_session):
    data, _ = _rota(h, rule, neighbour, [], open_session, minimum=1)
    assigned = copy.deepcopy(data)
    target = next(shift for shift in assigned['shifts'] if not shift['participants'])
    source = next(participant for shift in assigned['shifts'] for participant in shift['participants'])
    target['participants'] = [{**source, 'id': 'open-participant', 'shift_id': target['id'],
                              'person_id': next(iter(assigned['people'])), 'start': target['start'], 'end': target['end']}]
    assigned_errors = _errors(evaluate(assigned))
    assert assigned_errors
    if rule['kind'] == 'max_duties':
        assert 'MAX_DUTIES' in assigned_errors
    result = generate(data, 5, feasibility_only=True)
    assert result['status'] == 'requirements_conflict', result.get('message')


@pytest.mark.parametrize('locked', [True, False], ids=['locked', 'unlocked'])
@pytest.mark.parametrize('kept_day, joins', [('10', True), ('13', False)])
def test_a_breach_the_rota_already_shares_may_be_joined_not_grown(h, kept_day, joins, locked):
    """Days 10 to 13 are worked. With this rota's own kept duty on the first, the breach is reported on every later day
    already; with it on the last, a duty on the 12th would report a new breach on the days before."""
    neighbour = [(f'{day}T08:00', f'{day}T12:00') for day in ('10', '11', '12', '13') if day != kept_day]
    data, target = _rota(h, DAYS, neighbour, [(f'{kept_day}T08:00', f'{kept_day}T12:00')], ('12T14:00', '12T18:00'),
                         locked=locked)
    data['generation_options'] = {'mode': 'fill_gaps'}  # people already placed stay, in a locked session or not
    before = _errors(evaluate(data))
    assert before and set(before) == {'CONSECUTIVE_DAYS'}
    result = generate(data, 5)
    assert result['status'] in {'candidate', 'candidate_with_gaps'}, result.get('message')
    assert [a['shift_id'] for a in result['additions']] == ([target['id']] if joins else [])
    assert _errors(result['validation']) == before


def _assign_open(data, target):
    assigned = copy.deepcopy(data)
    shift = next(row for row in assigned['shifts'] if row['id'] == target['id'])
    source = next(participant for row in assigned['shifts'] for participant in row['participants'])
    shift['participants'] = [{**source, 'id': 'open-participant', 'shift_id': shift['id'],
                             'person_id': next(iter(assigned['people'])), 'start': shift['start'], 'end': shift['end']}]
    return assigned


def _assert_all_engines_place(data, target):
    assert _errors(evaluate(_assign_open(data, target))) == []
    for engine in (generate, bounded_generate):
        options = {'feasibility_only': True} if engine is generate else {}
        result = engine(copy.deepcopy(data), 5, deterministic=True, **options)
        assert result['status'] in {'candidate', 'candidate_feasible'}, result.get('message')
        assert {row['shift_id'] for row in result['additions']} == {target['id']}
        assert _errors(result['validation']) == []


@pytest.mark.parametrize('neighbour, kept, open_session', [
    ([], [('13T08:00', '13T12:00')], ('12T22:00', '13T07:00')),
    ([('13T08:00', '13T12:00')], [], ('12T22:00', '13T07:00')),
    ([], [('12T22:00', '13T07:00')], ('13T08:00', '13T12:00')),
], ids=['locked-day-before-overnight', 'neighbour-day-before-overnight', 'locked-overnight-before-day'])
def test_calendar_duty_limits_keep_start_sliced_parity_across_engines(h, neighbour, kept, open_session):
    data, target = _rota(h, DAILY, neighbour, kept, open_session, minimum=1)
    _assert_all_engines_place(data, target)


def test_rolling_duty_limit_keeps_a_later_locked_duty_out_of_the_open_window(h):
    rule = {'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 7}
    data, target = _rota(h, rule, [], [('17T23:00', '18T07:00')], ('10T22:00', '11T09:00'), minimum=1)
    _assert_all_engines_place(data, target)


def test_week_strength_boundary_keeps_friday_night_parity_with_locked_monday(h):
    from tests.test_blank_dated import ADVICE, BLANK, MUST, rule, world

    policy = rule('a limit a week', [(1, 7, ADVICE, None, 5), (1, 7, MUST, 5, None), (3, 1, BLANK, None, None)])
    data = world([4, 7], placed=False, duty='night')
    data['organisation']['week_start'] = 5
    data['policies'] = [policy]
    person_id = next(iter(data['people']))
    locked = data['shifts'][1]
    locked['participants'] = [{'id': 'locked-participant', 'shift_id': locked['id'], 'person_id': person_id,
                                'start': locked['start'], 'end': locked['end']}]
    locked['locked'] = True
    target = data['shifts'][0]
    _assert_all_engines_place(data, target)


def test_prior_day_overnight_neighbour_duties_remain_allowed_by_all_engines(h):
    data, _ = _rota(h, DAILY,
                    [('12T22:00', '13T07:00'), ('13T08:00', '13T12:00'), ('13T16:00', '13T20:00')],
                    [], ('13T13:00', '13T15:00'))
    assert _errors(evaluate(data)) == []
    for engine in (generate, bounded_generate):
        options = {'feasibility_only': True} if engine is generate else {}
        result = engine(copy.deepcopy(data), 5, deterministic=True, **options)
        assert result['status'] in {'candidate', 'candidate_feasible'}, result.get('message')
        assert result['additions'] == []
        assert _errors(result['validation']) == []
