"""A health read counts exactly the same causes as a reader who opens the Fix list."""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from apps.api.services.planning import health
from apps.api.services.workspace_reads import _validation_stamp_summary
from packages.domain import finding_identity, rota_summary as domain
from packages.domain.finding_causes import DUTIES_DURING_APPROVED_LEAVE
from packages.domain.rota_summary import remember_fix_list, rota_summary
from .test_fix_list_work import gap_check


def checked_health(check, accepted=(), cache=None):
    workspace = SimpleNamespace(validation=check, accepted_issues=accepted)
    before = deepcopy(check)
    compact = rota_summary(check, accepted_issues=accepted, compact=True)
    assert compact['fix_list'] == rota_summary(check, accepted_issues=accepted)['fix_list']
    expected = health(workspace, summary=compact)
    assert health(workspace) == expected
    cache = {} if cache is None else cache
    assert health(workspace, summary_cache=cache) == expected
    assert cache and rota_summary(check, accepted_issues=accepted, compact=True, cache=cache) == compact
    assert check == before
    return expected


def test_uncached_health_skips_finding_hashes_but_shared_cache_keeps_evidence(monkeypatch):
    check = gap_check(4, 2)
    workspace = SimpleNamespace(validation=check)
    compact = rota_summary(check, compact=True)
    expected = health(workspace, summary=compact)
    hashed = []
    public_key = finding_identity.public_finding_key

    def counted(finding):
        hashed.append(finding)
        return public_key(finding)

    monkeypatch.setattr(finding_identity, 'public_finding_key', counted)
    actual = health(workspace)
    assert actual == expected
    assert set(actual['summary']['fix_list']) == {'summary'}
    assert actual['summary']['fix_list']['summary']['checks_must'] == 12
    assert hashed == []
    assert domain.health_summary(check)['fix_list'] == {k: v for k, v in compact['fix_list'].items() if k != 'causes'}
    assert hashed == []
    cache = {}
    assert health(workspace, summary_cache=cache) == expected
    assert len(hashed) == len(check['findings'])
    assert rota_summary(check, compact=True, cache=cache) == compact


def test_health_counts_leave_duties_once_and_attributes_advisory_gains():
    check = gap_check(2, 1)
    check['findings'] += [
        {'code': 'UNAVAILABLE', 'severity': 'error', 'person_id': 'one', 'shift_id': 'shift-0',
         'classification': DUTIES_DURING_APPROVED_LEAVE, 'start': f'2026-10-01T0{hour}:00:00Z', 'message': 'Away'}
        for hour in (8, 9)]
    check['findings'] += [
        {'code': 'REST', 'severity': 'warning', 'rule_id': 'rest', 'message': 'Short rest'},
        {'code': 'BALANCE_GOAL', 'severity': 'warning', 'person_id': 'one', 'message': 'Balance'}]
    check['score'] = {'score': 59, 'raw': 90, 'contributions': [
        {'component': 'rules', 'rule_id': 'rest', 'points': 1.2},
        {'component': 'fairness', 'points': 2.3}]}
    result = checked_health(check)
    totals = result['summary']['fix_list']['summary']
    assert result['errors'] == 6 and totals['checks_must'] == 5 and totals['submit_blocked']
    assert (totals['could'], totals['checks_could'], totals['fairness_checks'], totals['could_score_gain']) == (2, 1, 1, 3.5)


def test_health_recounts_history_and_required_cover_even_when_compact_stamp_matches():
    check = gap_check(2, 0)
    check.update(evaluated_at='2026-10-01T09:00:00Z', fingerprint='saved')
    remember_fix_list(None, check, submitted=True)
    cache = {}
    first = checked_health(check, cache=cache)
    assert first['open_places'] == 2
    history = deepcopy(check)
    history['fix_list_state']['since']['ids'] = ['cleared']
    assert _validation_stamp_summary(history) == _validation_stamp_summary(check)
    changed = checked_health(history, cache=cache)
    assert len(cache) == 1
    assert changed['summary']['fix_list']['summary']['since'] == {'at': check['evaluated_at'], 'new': 1, 'cleared': 1}
    required = deepcopy(check)
    required['findings'][0]['detail']['required'] = 3
    assert _validation_stamp_summary(required) == _validation_stamp_summary(check)
    increased = checked_health(required, cache=cache)
    assert increased['open_places'] == 4
    assert increased['summary']['fix_list']['summary']['must'] == 2
    assert increased['summary']['fix_list']['summary']['since']['new'] == 1


def test_health_rechecks_acknowledgement_against_original_evidence_after_a_turn():
    check = gap_check(1, 0)
    check['coverage'][0].update(status='covered', available_eligible=1)
    check['fix_list_context']['sources'][json.dumps(['limit', None, None])] = {
        'name': 'Limit', 'kind': 'max_duties', 'catalogue_id': 'workload_limit'}
    check['findings'] = [{'code': 'MAX_DUTIES', 'severity': 'error', 'rule_id': 'limit', 'person_id': 'one',
                          'shift_id': 'shift-0', 'message': 'Exceeded'}]
    cause, = rota_summary(check)['fix_list']['causes']
    accepted = {'cause_id': cause['id'], 'key': cause['finding_keys'][0],
                'evidence_hash': cause['evidence_hash'], 'reason': 'Reviewed'}
    assert checked_health(check, [accepted])['summary']['fix_list']['summary']['acknowledged'] == 1
    check['findings'][0].update(shift_id='shift-1', detail={'stood_on': 'shift-0'})
    assert not checked_health(check, [accepted])['summary']['fix_list']['summary']['submit_blocked']
    stale = {**accepted, 'evidence_hash': 'obsolete'}
    assert checked_health(check, [stale])['summary']['fix_list']['summary']['submit_blocked']


def test_health_keeps_legacy_safety_and_rejects_incomplete_history():
    check = gap_check(1, 0)
    del check['fix_list_context']
    assert checked_health(check)['summary']['fix_list']['summary']['submit_blocked']
    check['fix_list_state'] = {'since': None}
    with pytest.raises(KeyError, match='previous_ids'):
        health(SimpleNamespace(validation=check))


def test_health_obeys_the_current_setting_for_an_older_published_gap():
    check = gap_check(1, 0)
    check['scope'] = 'published_changes'
    check['findings'][0]['already_published'] = True
    for stops in (True, False):
        workspace = SimpleNamespace(validation=check, older_problems_stop=stops)
        current = {**check, 'older_problems_stop': stops}
        result = health(workspace)
        assert result == health(workspace, summary=rota_summary(current))
        totals = result['summary']['fix_list']['summary']
        assert totals['submit_blocked'] is stops
        assert (totals['must'], totals['could']) == ((1, 0) if stops else (0, 1))


@pytest.mark.parametrize(('cause', 'missing'), [
    ({'code': 'capacity_short', 'eligible_people': 1}, 'required'),
    ({'code': 'unfilled', 'maximum': {'rule_id': 'max'}}, 'line'),
    ({'code': 'unfilled', 'limit_blocks': {'limits': [{}]}}, 'count'),
])
def test_health_does_not_hide_malformed_mandatory_evidence(cause, missing):
    check = gap_check(1, 1)
    check['findings'][1]['cause'] = cause
    with pytest.raises(KeyError, match=missing):
        health(SimpleNamespace(validation=check))


def test_health_still_checks_issue_keys_on_separate_change_findings():
    check = gap_check(1, 0)
    check['change_findings'] = [{'severity': 'error', 'code': 'REST', 'detail': {'transfer_id': 3}}]
    with pytest.raises(TypeError):
        health(SimpleNamespace(validation=check))


@pytest.mark.parametrize(('case', 'error'), [
    ('eligible_people', TypeError),
    ('weekday', IndexError),
    ('closure_message', TypeError),
    ('line_slot', TypeError),
    ('maximum', AttributeError),
    ('remediation_type', TypeError),
    ('non_json', TypeError),
    ('mixed_keys', TypeError),
])
def test_health_rejects_the_same_malformed_evidence_as_the_fix_list(case, error):
    check = gap_check(2 if case == 'eligible_people' else 1, int(case == 'line_slot'))
    finding = check['findings'][-1]
    if case == 'eligible_people':
        finding['cause']['eligible_people'] = '0'
    elif case == 'weekday':
        check['fix_list_context']['sessions']['shift-0'].update(assignment_type_name='Duty', weekday=7)
    elif case == 'closure_message':
        finding.update(code='CALENDAR_CLOSED', display={'closed_days': ['2026-10-01']})
        del finding['message']
    elif case == 'line_slot':
        finding.update(code='LEAD_COUNT_CONFLICT',
                       detail={'rule_lines': [{'policy_id': 'rule-0', 'line_index': 0, 'slot': []}]})
    elif case == 'maximum':
        finding['cause']['maximum'] = 'invalid'
    elif case == 'remediation_type':
        finding['remediation_type'] = ['schedule']
    elif case == 'non_json':
        finding['detail']['extra'] = {1, 2}
    elif case == 'mixed_keys':
        finding['detail'][1] = 'extra'

    workspace = SimpleNamespace(validation=check)
    with pytest.raises(error) as full:
        rota_summary(check)
    with pytest.raises(error) as compact:
        rota_summary(check, compact=True)
    with pytest.raises(error) as cached:
        health(workspace, summary_cache={})
    with pytest.raises(error) as direct:
        health(workspace)
    assert full.value.args == compact.value.args == cached.value.args == direct.value.args
