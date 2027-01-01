"""Readiness must report the same missing records as checking each duty individually."""
from copy import deepcopy
from functools import partial
from types import SimpleNamespace

import pytest

from apps.api.services import planning_context
from packages.domain import cp_sat, validation
from packages.domain.conditions import EvaluationSnapshot
from packages.domain.generation_scope import population_allows
from tests.rota_strategies import CLINIC, DEPARTMENT, snapshot, uid

pytestmark = pytest.mark.unit


def rota(people=1, days=2, rules=()):
    return snapshot({
        'zone': 'Asia/Riyadh', 'first': '2027-06-14', 'people': people,
        'duties': [[day, 'night'] for day in range(days)], 'cover': {'night': [1, 1]},
        'rules': rules, 'leave': [], 'placed': [],
    })


def rotation_grant(data, mode='any', start='2027-06-14', end='2027-06-18'):
    data['eligibilities'] = []
    # Keep the parent records valid across every duty so only the placement changes at start/end.
    term = {'department_id': DEPARTMENT, 'starts_on': '2027-06-01', 'ends_on': '2027-07-01', 'active': True}
    programme, cohort, kind = uid('programme'), uid('cohort'), uid('rotation')
    data['programmes'][programme] = {**term, 'id': programme}
    data['cohorts'][cohort] = {**term, 'id': cohort, 'programme_id': programme}
    data['rotation_types'][kind] = {**term, 'id': kind}
    data['programme_memberships'] = [
        {**term, 'id': uid(f'enrolment-{pid}'), 'person_id': pid, 'programme_id': programme}
        for pid in data['people']]
    data['rotations'] = [
        {'id': uid(f'rotation-{pid}'), 'department_id': DEPARTMENT, 'person_id': pid, 'cohort_id': cohort,
         'rotation_type_id': kind, 'department_available': True,
         'starts_on': start, 'ends_on': end}
        for pid in data['people']]
    data['rotation_type_service_grants'] = [
        {'id': uid('grant'), 'department_id': DEPARTMENT, 'rotation_type_id': kind, 'programme_id': programme,
         'service_id': CLINIC, 'duty_mode': mode, 'duty_type_ids': [uid('night')]}]


def check_both_orders(monkeypatch, data, *, scoped=False):
    group = validation._completeness_peers

    def individually(source, shifts):
        return [peer for shift in shifts for peer in group(source, [shift])]

    before = deepcopy(data)
    duties = data['shifts']
    allowed = partial(population_allows, data) if scoped else None
    for order in (duties, duties[::-1]):
        with monkeypatch.context() as patch:
            patch.setattr(validation, '_completeness_peers', individually)
            expected = validation.record_completeness_issues(data, order, population_filter=allowed)
        assert validation.record_completeness_issues(data, order, population_filter=allowed) == expected
        assert data == before
    return expected


@pytest.mark.parametrize('grant', ['direct', 'composite', 'rotation'])
@pytest.mark.parametrize('mode', ['regular', 'overtime'])
@pytest.mark.parametrize('shape', ['extra_cover', 'overtime'])
def test_mode_specific_grants_preserve_each_allowed_duty(monkeypatch, grant, mode, shape):
    data = rota(people=3)
    regular, extra = data['shifts']
    if shape == 'extra_cover':
        # Two revisions of the same duty type retain their own issued settings.
        extra['type_revision'] = 2
        extra['type_snapshot']['definition']['extra_cover'] = True
    else:
        extra['overtime'] = True
    if grant == 'rotation':
        rotation_grant(data, mode)
    else:
        if grant == 'composite':
            data['services'][uid('other')] = {**data['services'][CLINIC], 'id': uid('other')}
            for duty in data['shifts']:
                duty['service_ids'].append(uid('other'))
                duty['type_snapshot']['definition'].update(allow_shared_services=True, shared_duty_reason='Joint cover')
        for row in data['eligibilities']:
            row['duty_mode'] = mode
            if grant == 'composite':
                row['scope_service_ids'] = list(reversed(regular['service_ids']))

    data['types'][uid('night')].update(revision=extra['type_revision'],
                                      definition=deepcopy(extra['type_snapshot']['definition']))
    eligible, missing = (regular, extra) if mode == 'regular' else (extra, regular)
    data['planning_population'] = {eligible['id']: [uid('p0'), uid('p1')], missing['id']: [uid('p0')]}
    source = EvaluationSnapshot({**data, '_person_rows': validation.index_person_rows(data)})
    assert validation.record_completeness_issues(source, [eligible]) == []
    [issue] = check_both_orders(monkeypatch, source, scoped=True)
    assert (issue['code'], issue['service_id'], issue['sample_person_ids']) == (
        'ELIGIBILITY_MISSING', CLINIC, [uid('p0')])
    assert issue['evidence_state'] == ('unknown' if grant == 'rotation' else 'confirmed_ineligible')
    assert 'Synthetic person' not in str(issue)


@pytest.mark.parametrize('boundary', ['start', 'end'])
def test_department_rotation_grants_follow_start_even_across_midnight(monkeypatch, boundary):
    data = rota()
    rotation_grant(data, start='2027-06-15' if boundary == 'start' else '2027-06-14',
                   end='2027-06-16' if boundary == 'start' else '2027-06-15')
    overnight, midnight = data['shifts']
    midnight.update(start='2027-06-15T00:00:00+03:00', end='2027-06-15T08:00:00+03:00')
    eligible = midnight if boundary == 'start' else overnight
    assert validation.record_completeness_issues(data, [eligible]) == []
    [issue] = check_both_orders(monkeypatch, data)
    assert (issue['code'], issue['effective_state_counts']) == ('ELIGIBILITY_MISSING', {'missing': 1})


@pytest.mark.parametrize('membership', ['missing', 'expired'])
def test_programme_grant_requires_membership_throughout_duty(monkeypatch, membership):
    data = rota()
    rotation_grant(data)
    if membership == 'missing':
        data['programme_memberships'].clear()
    else:
        # The first night starts before expiry but finishes after it.
        data['programme_memberships'][0]['ends_on'] = '2027-06-15'
    [issue] = check_both_orders(monkeypatch, data)
    assert (issue['code'], issue['service_id']) == ('ELIGIBILITY_MISSING', CLINIC)
    for duty in data['shifts']:
        assert validation.record_completeness_issues(data, [duty]) == [issue]


@pytest.mark.parametrize('grant', ['absent', 'unrelated', 'away', 'legacy', 'any'])
def test_repeated_duties_share_work_without_relevant_grants(monkeypatch, grant):
    data = rota(days=4)
    legacy = data['eligibilities']
    rotation_grant(data, mode='regular', start='2027-06-15', end='2027-06-16')
    if grant == 'unrelated':
        data['rotation_type_service_grants'][0]['rotation_type_id'] = uid('other')
    elif grant == 'away':
        data['rotations'][0]['department_available'] = False
    else:
        data['rotation_type_service_grants'] = []
    if grant in ('legacy', 'any'):
        data['eligibilities'] = legacy
        if grant == 'any':
            legacy[0]['duty_mode'] = 'any'
    data['shifts'][1]['type_snapshot']['definition']['extra_cover'] = True
    assert len(validation._completeness_peers(data, data['shifts'])) == 1
    issues = check_both_orders(monkeypatch, data)
    assert [row['code'] for row in issues] == ([] if grant in ('legacy', 'any') else ['ELIGIBILITY_MISSING'])


@pytest.mark.parametrize('gap', [True, False])
def test_readiness_and_solver_report_the_same_rotation_gap(monkeypatch, gap):
    data = rota(people=2, rules=[[{'kind': 'min_rest', 'hours': 18}, None]])
    first, second = data['shifts']
    # The solver walks duties by ID. Put the covered duty last in both readers.
    first['id'], second['id'] = sorted(data['focus_ids'])
    direct = data['eligibilities'][1]
    rotation_grant(data, start='2027-06-15' if gap else '2027-06-14')
    data['rotations'] = data['rotations'][:1]
    data['eligibilities'] = [direct]
    expected = validation.record_completeness_issues(data, [first])
    assert [row['code'] for row in expected] == (['ELIGIBILITY_MISSING'] if gap else [])
    assert validation.record_completeness_issues(data, [second]) == []

    # Supply the authorised context in memory, leaving readiness aggregation intact.
    source = validation.prepare_assignment_trials(data)
    monkeypatch.setattr(planning_context, 'context', lambda *_: (None, source, data['shifts'], {}))
    db = SimpleNamespace(in_nested_transaction=lambda: True)
    readiness = planning_context.readiness(db, None, data['workspace']['id'], None)
    solved = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert (solved['status'], solved['solver_status']) == ('candidate_feasible', 'OPTIMAL')
    assert readiness['candidate_pool_issues'] == solved.get('record_completeness_issues', []) == expected
    assert readiness['failure_class'] == ('data' if gap else None)
    assert readiness['failure_classes'] == ({'data': 1} if gap else {})
    assigned = {row['shift_id']: row['participant']['person_id'] for row in solved['additions']}
    assert set(assigned.values()) == set(data['people'])  # Mandatory rest prevents working both nights.
    if gap:
        assert assigned[first['id']] == direct['person_id']
        [warning] = solved['precheck_issues']
        assert (warning['classification'], warning['severity'], warning['count'], warning['samples']) == (
            'unresolved', 'warning', 1, [{'person_id': uid('p0')}])
        for key in ('code', 'failure_class', 'remediation_type', 'evidence_state', 'owner_roles', 'remediation_path'):
            assert warning[key] == expected[0][key]
    else:
        assert not solved.get('precheck_issues')
