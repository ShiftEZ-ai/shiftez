"""Cold readiness may share qualification work, never the duty-specific warnings."""
from copy import deepcopy

import pytest

from packages.domain import validation
from packages.domain.conditions import EvaluationSnapshot
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, snapshot, uid

pytestmark = pytest.mark.unit


def rota(days=1):
    data = snapshot({
        'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 3,
        'duties': [[day, kind] for day in range(days) for kind in ('day', 'late')],
        'cover': {'day': [1, 1], 'late': [1, 1]}, 'rules': [], 'leave': [], 'placed': [],
    })
    data['eligibilities'].pop()
    return data


def calls_for_scan(monkeypatch):
    calls = []
    qualify = validation.qualification_failures

    def counted(data, pid, shift, definition, a, b):
        calls.append((pid, shift['id']))
        return qualify(data, pid, shift, definition, a, b)

    monkeypatch.setattr(validation, 'qualification_failures', counted)
    return calls


def everyone(shift, pid):
    return True


@pytest.mark.parametrize('view', [dict, EvaluationSnapshot])
def test_one_check_per_person_keeps_both_warnings_and_last_representatives(monkeypatch, view):
    data = view(rota(days=2))
    original = deepcopy(data)
    calls = calls_for_scan(monkeypatch)
    scan = validation.record_completeness_issues
    for duties in (data['shifts'], data['shifts'][::-1]):
        calls.clear()
        expected = scan(data, duties, population_filter=everyone)
        assert calls == [(pid, duty['id']) for pid in sorted(data['people']) for duty in duties[-2:]]
        calls.clear()
        checks = []
        actual = scan(view({**data, '_check_budget': lambda checks=checks: checks.append(1)}), duties)
        assert actual == expected
        assert len(checks) == len(data['people'])
        assert calls == [(pid, duties[-2]['id']) for pid in sorted(data['people'])]
        assert [row['assignment_type_id'] for row in actual] == sorted(data['types'])
        assert len({row['finding_key'] for row in actual}) == 2
        assert all(row['code'] == 'ELIGIBILITY_MISSING' and row['effective_state_counts'] == {'missing': 1}
                   and row['sample_person_ids'] == [uid('p2')] for row in actual)
    assert data == original


@pytest.mark.parametrize('difference', [
    'department', 'missing_department', 'location', 'service', 'rank', 'programme', 'supervision',
    'overtime', 'extra_cover', 'composite', 'rotation_grant', 'open_window',
])
def test_distinct_qualification_inputs_and_fallbacks(monkeypatch, difference):
    data = rota()
    first, second = data['shifts']
    definition = second['type_snapshot']['definition']
    if difference == 'department':
        data['types'][uid('late')]['department_id'] = uid('other')
    elif difference == 'missing_department':
        for row in data['types'].values():
            row.pop('department_id')
    elif difference == 'location':
        second['location_id'] = uid('other')
    elif difference == 'service':
        second['service_ids'] = [uid('other')]
    elif difference == 'rank':
        definition['allowed_category_ids'] = [uid('other')]
    elif difference == 'programme':
        second['required_programme_ids'] = [uid('other')]
    elif difference == 'supervision':
        definition['supervision'] = {'programme_required': True, 'trainee_category_ids': [RANK]}
    elif difference in ('overtime', 'extra_cover', 'composite'):
        data['eligibilities'][0]['duty_mode'] = 'regular'
        if difference == 'extra_cover':
            definition['extra_cover'] = True
        else:
            second['overtime'] = True
        if difference == 'composite':
            for duty in data['shifts']:
                duty['service_ids'].append(uid('other'))
            data['eligibilities'][0]['scope_service_ids'] = list(reversed(first['service_ids']))
    elif difference == 'rotation_grant':
        data['rotations'] = [{'person_id': uid('p2'), 'rotation_type_id': uid('rotation')}]
        data['rotation_type_service_grants'] = [{
            'rotation_type_id': uid('rotation'), 'department_id': DEPARTMENT,
            'service_id': CLINIC, 'duty_type_ids': [uid('day')],
        }]
    elif difference == 'open_window':
        del data['workspace']['ends_on']

    original = deepcopy(data)
    calls = calls_for_scan(monkeypatch)
    for duties in (data['shifts'], data['shifts'][::-1]):
        expected = validation.record_completeness_issues(data, duties, population_filter=everyone)
        calls.clear()
        assert expected and validation.record_completeness_issues(data, duties) == expected
        assert len(calls) == 2 * len(data['people'])
        if difference == 'rotation_grant':
            assert [row['assignment_type_id'] for row in expected] == [uid('late')]
    assert data == original


def test_shared_composite_grant_stops_at_the_exclusive_end(monkeypatch):
    data = rota(days=2)
    for duty in data['shifts']:
        duty['service_ids'].append(uid('other'))
    for row in data['eligibilities']:
        row.update(scope_service_ids=[uid('other'), CLINIC], ends_on='2027-06-15')
    calls = calls_for_scan(monkeypatch)
    for duties in (data['shifts'], data['shifts'][::-1]):
        expected = validation.record_completeness_issues(data, duties, population_filter=everyone)
        calls.clear()
        assert validation.record_completeness_issues(data, duties) == expected
        assert len(calls) == 2 * len(data['people'])
        ended = [row for row in expected if row['code'] == 'ELIGIBILITY_ENDED']
        assert len(ended) == 2 and all(row['people'] == 2 for row in ended)


def test_cutovers_split_answers_and_scoped_duties_keep_their_people(monkeypatch):
    data = rota(days=3)
    data['eligibilities'][0]['ends_on'] = '2027-06-15'
    data['people'][uid('p1')].update(active=False, inactive_from='2027-06-16')
    data['rotations'] = [{'person_id': uid('p2'), 'starts_on': '2027-06-15',
                          'ends_on': '2027-06-16', 'exclude_service_ids': [CLINIC]}]
    calls = calls_for_scan(monkeypatch)
    for duties in (data['shifts'], data['shifts'][::-1]):
        expected = validation.record_completeness_issues(data, duties, population_filter=everyone)
        calls.clear()
        assert validation.record_completeness_issues(data, duties) == expected
        assert len(calls) == 3 * len(data['people'])
        assert {row['code'] for row in expected} == {'PERSON_INACTIVE', 'ELIGIBILITY_MISSING', 'ELIGIBILITY_ENDED'}
        calls.clear()
        [scoped] = validation.record_completeness_issues(
            data, duties, population_filter=lambda duty, pid: duty['id'] == uid('d5') and pid == uid('p0'))
        assert calls == [(uid('p0'), uid('d5'))]
        assert scoped['code'] == 'ELIGIBILITY_ENDED' and scoped['assignment_type_id'] == uid('late')


def test_budget_stop_does_not_leave_partial_answers(monkeypatch):
    data = rota()
    calls = calls_for_scan(monkeypatch)

    def check():
        if calls:
            raise TimeoutError('stop after first person')

    with pytest.raises(TimeoutError, match='stop after first person'):
        validation.record_completeness_issues({**data, '_check_budget': check}, data['shifts'])
    assert len(calls) == 1
    data['eligibilities'].clear()
    issues = validation.record_completeness_issues(data, data['shifts'])
    assert [row['people'] for row in issues] == [3, 3]
