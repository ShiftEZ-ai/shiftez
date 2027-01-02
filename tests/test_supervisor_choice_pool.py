"""A supervisor choice and its explanations share qualification checks."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from apps.api.services import staffing, supervisor_options
from packages.domain import supervisor_reasons, validation
from tests.rota_strategies import RANK, uid
from tests.test_closure_supervision import BACKUP, TRAINEE, USUAL, supervised


def _night():
    data = supervised(minimum=False, backups=1, placed=range(3), duties=('night',))
    data['availability'] = []
    return data, {p['person_id']: p for p in data['shifts'][0]['participants']}


def _choices(data, visible, *, grants=True):
    before = deepcopy(data)
    result = supervisor_options._choices(
        data, data['shifts'][0]['id'], TRAINEE, visible,
        {'grants': grants, 'planner': True})
    assert data == before
    return result


def _codes(decision):
    return [[r['code'] for r in row['reasons']] for row in decision['intervals']]


@pytest.mark.parametrize('disjoint', [False, True])
def test_check_overnight_pool_once_even_if_no_common_supervisor(monkeypatch, disjoint):
    data, seats = _night()
    data['grants'][0]['ends_on'] = '2027-06-15'
    if disjoint:
        data['grants'][1]['starts_on'] = '2027-06-15'
    else:
        seat = seats[TRAINEE]
        seat['segments'] = [
            {'start': seat['start'], 'end': '2027-06-14T23:00:00+00:00'},
            {'start': '2027-06-15T02:00:00+00:00', 'end': seat['end']}]

    intervals = Mock(wraps=validation.trainee_intervals)
    context = Mock(wraps=staffing.supervision_pool_context)
    coverage = Mock(wraps=supervisor_reasons.rule_coverage_people)
    for module in (validation, supervisor_options):
        monkeypatch.setattr(module, 'trainee_intervals', intervals)
    for module in (staffing, supervisor_options):
        monkeypatch.setattr(module, 'supervision_pool_context', context)
    monkeypatch.setattr(supervisor_reasons, 'rule_coverage_people', coverage)

    result = _choices(data, {USUAL, BACKUP})
    assert result['eligible_ids'] == ([] if disjoint else [BACKUP])
    usual, backup = result['decisions']
    assert usual['supervisor_person_id'] == USUAL
    assert backup['supervisor_person_id'] == BACKUP
    assert _codes(usual) == [[], ['GRANT_EXPIRED']]
    assert _codes(backup) == ([['GRANT_NOT_YET_VALID'], []] if disjoint else [[], []])
    assert (intervals.call_count, context.call_count, coverage.call_count) == (1, 1, 2)
    restricted = _choices(data, {USUAL}, grants=False)
    [decision] = restricted['decisions']
    assert decision['intervals'][1]['reasons'] == [supervisor_options.RESTRICTED]
    assert (intervals.call_count, context.call_count, coverage.call_count) == (2, 2, 4)


def test_hidden_required_supervisor_still_takes_part_in_pairing_trials(monkeypatch):
    data, seats = _night()
    data['memberships'][1]['category_id'] = RANK
    assert _choices(data, {USUAL}) == {
        'supervision_configured': True, 'is_trainee': False,
        'eligible_ids': [], 'decisions': []}
    seats[TRAINEE]['participation'] = 'trainee'
    seats[BACKUP]['participation'] = 'supervisor'
    data['mentorships'] = [dict(id=uid('link'), person_id=TRAINEE, mentor_id=BACKUP,
                                strength='required', starts_on='2020-01-01')]
    trials = Mock(wraps=staffing.pairing_check)
    monkeypatch.setattr(staffing, 'pairing_check', trials)
    result = _choices(data, {USUAL})
    assert result['eligible_ids'] == []
    [decision] = result['decisions']
    assert decision['supervisor_person_id'] == USUAL
    assert _codes(decision) == [['ATTACHMENT_ELSEWHERE'], ['ATTACHMENT_ELSEWHERE']]
    tried = [call.args[3][-1]['supervisor_person_id'] for call in trials.call_args_list]
    assert tried == [None, USUAL, BACKUP]
