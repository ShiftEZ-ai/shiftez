"""Quota baselines in one ordered replacement preview, against the unindexed plan."""
from copy import deepcopy

import pytest

from apps.api.services import issues, staffing
from packages.domain.recurrence import with_series_state
from tests.rota_strategies import policy, snapshot, uid
from tests.test_replace_ranking import reference_replacements


def _batch(days=4):
    return snapshot({
        'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 3, 'cover': {'day': [1, 1]},
        'duties': [[day, 'day'] for day in range(days)], 'rules': [],
        'placed': [[day, 0] for day in range(days)], 'leave': [[0, day] for day in range(days)],
    })


def _preview(data, monkeypatch):
    targets = {(sid, uid('p0')): [sid] for sid in reversed(data['focus_ids'])}
    people = {uid('p1'), uid('p2')}
    original = deepcopy(data)
    expected = reference_replacements(data, targets, people)
    calls, evaluate = [], staffing.evaluate

    def observe(view, **kwargs):
        result = evaluate(view, **kwargs)
        if view.get('_staffing_baseline') == 'quota_baseline':
            calls.append((set(view['quota_subjects']), result))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(staffing, 'evaluate', observe)
        plan = issues.best_replacements(data, targets, people)
    assert data == original
    assert plan == expected
    return [row['replacement_id'] for row in plan], calls


@pytest.mark.parametrize('incremental_balance', [False, True])
def test_empty_quota_baseline_is_shared_only_within_one_preview(monkeypatch, incremental_balance):
    data = _batch()
    if incremental_balance:
        data['policies'] = [policy('balance', {
            'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'period': 'rota',
        }, severity='advisory')]
    picks, calls = _preview(data, monkeypatch)
    assert set(picks) == {uid('p1'), uid('p2')}
    assert len(calls) == 1
    audience, checked = calls[0]
    assert audience == set(data['people'])
    assert checked['quota_report'] is None and checked['findings'] == []

    data['availability'].append(dict(data['availability'][0], id=uid('extra'), person_id=picks[0]))
    changed, calls = _preview(data, monkeypatch)
    assert changed[0] == picks[1] != picks[0]
    assert len(calls) == 1


def test_lazy_empty_quota_baseline_checks_each_new_subject(monkeypatch):
    picks, calls = _preview(_batch(3), monkeypatch)
    assert picks[0] == picks[2] != picks[1]
    assert [subjects for subjects, _ in calls] == [{uid('p0'), picks[0]}, {picks[1]}]


def _quota(person, start='2027-06-14'):
    return policy('maximum', {
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 0,
        'starts_on': start, 'ends_on': '2027-06-19',
    }, {'person_id': person})


def test_real_quota_changes_the_winner_and_refreshes_moved_people(monkeypatch):
    data = _batch()
    picks, _ = _preview(data, monkeypatch)
    data['policies'] = [_quota(picks[0])]
    data['quota_context'] = {'complete': True, 'start': '2027-06-01T00:00:00+00:00',
                             'end': '2027-07-01T00:00:00+00:00', 'publications': []}
    changed, calls = _preview(data, monkeypatch)
    assert changed == [picks[1]] * 4 and changed[0] != picks[0]
    assert all(result['quota_report']['complete'] for _, result in calls)
    for person in (uid('p0'), changed[0]):
        assert sum(person in subjects for subjects, _ in calls) == 4


@pytest.mark.parametrize('case', ['outside', 'warning', 'note', 'budget', 'capacity', 'goals', 'incomplete'])
def test_empty_window_alone_does_not_skip_rechecks(case, monkeypatch):
    data = _batch(3)
    if case == 'outside':
        data['policies'] = [_quota(uid('p1'), '2027-06-18')]
    elif case == 'warning':
        data['_live_validity_changes'] = [{'catalogue': 'locations', 'name': 'Room',
                                          'before': {'active': True}, 'after': {'active': False}}]
    elif case == 'note':
        data['_rules_note'] = 'Unknown rules'
    elif case == 'budget':
        data['_check_budget'] = lambda: None
    elif case == 'capacity':
        data['shifts'][0]['capacity_slots'] = [
            {'capacity_slot_key': pid, 'person_id': pid} for pid in (uid('p1'), uid('p2'))]
        data = with_series_state(data)
    elif case == 'goals':
        data['policies'] = [policy('balance', {
            'kind': 'balance_goal', 'metric': 'weekends', 'aim': 'equal_share', 'period': 'rota',
        }, severity='advisory')]
    elif case == 'incomplete':
        data['quota_context'] = {'complete': False}
    picks, calls = _preview(data, monkeypatch)
    assert all(picks) and len(calls) == 3
    assert all(result['quota_report'] is None for _, result in calls)
    if case == 'warning':
        assert all(result['findings'][0]['code'] == 'CATALOGUE_VALIDITY_CHANGED' for _, result in calls)


@pytest.mark.parametrize('code', ['QUOTA_SCOPE_LIMIT', 'QUOTA_CONTEXT_MISSING'])
def test_unresolved_quota_checks_keep_every_place_open(code, monkeypatch):
    data = _batch()
    if code == 'QUOTA_SCOPE_LIMIT':
        data['quota_context'] = {'limit_exceeded': True}
    else:
        data['policies'] = [_quota(uid('p1'))]
        data['quota_context'] = {'complete': False}
    picks, calls = _preview(data, monkeypatch)
    assert picks == [None] * 4
    assert len(calls) >= len(picks)
    assert all(not result['quota_report']['complete'] and result['findings'][0]['code'] == code
               for _, result in calls)
