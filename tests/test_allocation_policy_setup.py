"""Allocation matching owns setup per expanded line and answers per evaluation cache."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from packages.domain import allocation_score, conditions, generation
from packages.domain.conditions import EvaluationSnapshot, OVERRIDDEN
from packages.domain.score_normalization import SCORE_SCALE
from packages.domain.solver_control import TimeLimit
from tests.test_schedule_score import shift
from tests.test_weighted_preferences import _rule, _snapshot


def preference(scope):
    return _rule('shared', {'kind': 'allocation_preference', 'priority': 7}, scope=scope)


def rota():
    sessions = [shift(str(day), day, ['a', 'b']) for day in range(1, 7)]
    sessions[-1]['cancelled'] = True
    data = _snapshot(sessions, [preference({'person_id': pid}) for pid in 'ab'])
    data['focus_ids'].remove('1')
    return data


@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize('room, expected', [('l', [('a', 'p', 1, SCORE_SCALE)]), ('other', [])])
def test_empty_location_catalogue_still_matches_the_duty_room(explicit, room, expected):
    policy = _rule('p', {'kind': 'allocation_preference', 'priority': -5},
                   scope={'person_id': 'a', 'location_id': room})
    data = _snapshot([shift('s', 2, ['a'])], [policy])
    data['locations'] = {}
    assert '_line_index_cache' not in data

    rows = allocation_score.allocation_score_items(data, math=allocation_score._Numbers() if explicit else None)
    assert [(row['person_id'], row['policy']['id'], row['active'], row['loss']) for row in rows] == expected


def test_first_pass_reuses_setup_but_checks_every_focused_duty():
    data = rota()
    before = deepcopy(data)
    with (
        patch.object(generation.json, 'dumps', wraps=generation.json.dumps) as dumps,
        patch.object(generation, 'named_people', wraps=generation.named_people) as named,
        patch.object(generation, 'person_free', wraps=generation.person_free) as free,
        patch.object(conditions, '_fact_token', wraps=conditions._fact_token) as tokens,
        patch.object(generation, '_allocation_policy_matches',
                     wraps=generation._allocation_policy_matches) as matches,
    ):
        rows = allocation_score.allocation_score_items({**data, '_scope_matches_cache': {}})
    assert [(p['definition']['scope']['person_id'], s['id'], pid)
            for (_, p, s, pid), _ in matches.call_args_list] == [
        (pid, sid, pid) for pid in 'ab' for sid in '2345']
    assert [row['person_id'] for row in rows if row['policy']] == ['a', 'b']
    assert (dumps.call_count, named.call_count, free.call_count, tokens.call_count) == (2, 2, 2, 1)
    assert data == before


def test_view_with_a_new_answer_cache_rechecks_the_same_session():
    data = rota()
    policy, session = data['policies'][1], data['shifts'][1]
    original = EvaluationSnapshot({**data, '_allocation_match_cache': {}})
    other = original.view(_allocation_match_cache={})
    with (
        patch.object(generation.json, 'dumps', wraps=generation.json.dumps) as dumps,
        patch.object(generation, '_allocation_policy_matches',
                     wraps=generation._allocation_policy_matches) as matches,
    ):
        for view in (original, other, original, other):
            assert generation.allocation_policy_matches(view, policy, session, 'a')
            assert not generation.allocation_policy_matches(view, policy, session, 'b')
    assert [call.args[0] is original for call in matches.call_args_list] == [True, False]
    assert dumps.call_count == 1


def test_full_metadata_cache_falls_back_without_evicting_or_mixing_lines(monkeypatch):
    data = rota()
    view = EvaluationSnapshot({**data, '_allocation_match_cache': {}})
    monkeypatch.setattr(conditions, '_SCOPE_CACHE_LIMIT', 1)
    first, second = data['policies'][1:]
    with patch.object(generation, 'named_people', wraps=generation.named_people) as named:
        for session in data['shifts'][1:5]:
            for policy, expected in ((first, [True, False]), (second, [False, True])):
                assert [generation.allocation_policy_matches(view, policy, session, pid)
                        for pid in 'ab'] == expected
    assert named.call_count == 1 + 4
    assert ('allocation', id(first)) in view.policy_meta
    assert ('allocation', id(second)) not in view.policy_meta


def test_setup_rejects_a_different_expanded_line_at_the_same_key():
    data = rota()
    view = EvaluationSnapshot({**data, '_allocation_match_cache': {}})
    first, second = data['policies'][1:]
    session = data['shifts'][1]
    assert generation.allocation_policy_matches(view, first, session, 'a')
    view.policy_meta['allocation', id(second)] = view.policy_meta['allocation', id(first)]
    assert generation.allocation_policy_matches(view, second, session, 'b')
    assert not generation.allocation_policy_matches(view, second, session, 'a')


def test_new_evaluations_read_changed_people_duties_and_override_dates():
    data = rota()
    general = preference({'category_ids': ['rank'], 'conditions': {'conditions': [
        {'field': OVERRIDDEN, 'op': 'none', 'values': ['specific']}]}})
    specific = preference({'person_id': 'a', 'service_ids': ['clinic']})
    specific.update(id='specific', starts_on='2026-10-03', ends_on='2026-10-04')
    data['policies'] = [general, specific]
    sessions = data['shifts'][1:5]
    for session in sessions:
        session['service_ids'] = ['clinic']
    sessions[-1].update(start='2026-10-03T23:00:00+00:00', end='2026-10-04T02:00:00+00:00')

    def answers():
        view = EvaluationSnapshot({**data, '_allocation_match_cache': {}})
        return [[generation.allocation_policy_matches(view, p, s, 'a') for s in sessions]
                for p in data['policies']]

    assert answers() == [[True, False, True, False], [False, True, False, False]]
    sessions[1]['service_ids'] = ['other']
    assert answers() == [[True, True, True, False], [False, False, False, False]]
    data['memberships'][0]['ends_on'] = '2026-10-03'
    specific['ends_on'] = '2026-10-05'
    assert answers() == [[True, False, False, False], [False, False, True, True]]


@pytest.mark.parametrize('explicit', [False, True])
def test_ordered_scores_and_cancellation_match_uncached_conditions(monkeypatch, explicit):
    data = rota()
    data['policies'].append(preference({'conditions': {'match': 'any', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': ['a']},
        {'field': 'service_ids', 'op': 'any', 'values': ['clinic']}]}}))
    data['shifts'][2]['service_ids'] = ['clinic']
    data['policies'][-1]['definition']['rule']['priority'] = -5
    participants = {(s['id'], p['person_id']): p for s in data['shifts'] for p in s['participants']}
    choices = dict.fromkeys(participants, 1)
    choices['3', 'b'] = 0
    options = dict(choices=choices, participants=participants, math=allocation_score._Numbers(),
                   overtime_choices={('2', 'a'): 1}, pairings={}) if explicit else {}
    before = deepcopy((data, options.get('choices')))

    def run(stop=None):
        calls = 0

        def check():
            nonlocal calls
            calls += 1
            if calls == stop:
                raise TimeLimit()

        rows = allocation_score.allocation_score_items({**data, '_check_budget': check}, **options)
        return rows, calls

    rows, checks = run()
    assert any(row['active'] and row['loss'] for row in rows)
    with pytest.raises(TimeLimit):
        run(checks - 1)

    def uncached(view, policy, session, pid):
        return generation.allocation_policy_matches({**view, '_allocation_match_cache': None},
                                                     policy, session, pid)

    monkeypatch.setattr(allocation_score, 'allocation_policy_matches', uncached)
    assert run() == (rows, checks)
    assert (data, options.get('choices')) == before
