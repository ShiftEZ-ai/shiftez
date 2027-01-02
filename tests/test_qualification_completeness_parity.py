"""Qualification and completeness reuse must preserve dated evidence and mandatory rest."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import GenerationOptions
from packages.domain import candidate_evidence, cp_sat, validation
from packages.domain.conditions import EvaluationSnapshot
from packages.domain.solver_control import SolverControl
from packages.domain.time import aware
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, snapshot, uid


def rota(people):
    data = snapshot({
        'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': people,
        'duties': [[day, 'day'] for day in range(4)], 'cover': {'day': [1, 1]},
        'rules': [[{'kind': 'min_rest', 'hours': 18}, None]], 'leave': [], 'placed': [],
    })
    data['eligibilities'][0]['ends_on'] = '2027-06-14'
    return data


@pytest.mark.parametrize('view', [dict, EvaluationSnapshot])
@pytest.mark.unit
def test_qualification_matches_fresh_evidence_across_duty_modes_and_dates(view):
    data = rota(4)
    data['eligibilities'][1]['duty_mode'] = 'overtime'
    data['rotations'] = [{'id': 'exclusion', 'person_id': uid('p2'), 'starts_on': '2027-06-16',
                          'exclude_service_ids': [CLINIC]}]
    data['_duty_categories'] = {RANK: {**data['categories'][RANK], 'ends_on': '2027-06-17'}}
    original = deepcopy(data)
    cached = view({**data, '_qualification_failures_cache': {}, '_person_dates_cache': {}, '_line_index_cache': {}})
    for duty in data['shifts']:
        a, b = aware(duty['start']), aware(duty['end'])
        definition = validation._effective_type_definition_view(cached, duty)
        for pid in data['people']:
            members = validation.department_memberships(cached, pid, DEPARTMENT, a, b)
            expected = [m for m in data['memberships'] if m['person_id'] == pid
                        and m['category_id'] in validation.categories_for(data, pid, a, b, for_duty=True)]
            assert members == expected
            for overtime in (False, True):
                shift = {**duty, 'overtime': overtime}
                failures = validation.qualification_failures(data, pid, shift, definition, a, b)
                assert list(validation._cached_qualification_failures(cached, pid, shift, definition, a, b)) == failures
                assert validation.qualified(cached, pid, shift, definition, a, b) == (not failures)
                codes = {f['code'] for f in failures}
                assert ('MEMBERSHIP_MISSING' in codes) == (duty is data['shifts'][-1])
                if pid == uid('p1'):
                    assert ('ELIGIBILITY_MISSING' in codes) == (not overtime)
                if pid == uid('p2'):
                    assert [f.get('existing_record_ids') for f in failures if f.get('rotation_scope')] == (
                        [['exclusion']] if duty in data['shifts'][2:] else [])
    assert data == original


@pytest.mark.parametrize('extra_first', [False, True])
@pytest.mark.unit
def test_setup_memo_separates_revisions_and_reuses_the_effective_mode(extra_first):
    from tests.test_qualification_mode import PERSON, inputs, revisions

    data = revisions(extra_first=extra_first, mode='regular')
    first, second = data['shifts']
    second.update(start=first['start'], end=first['end'])
    view = EvaluationSnapshot({**data, '_qualification_failures_cache': {}})
    duties = [inputs(data, duty) for duty in (first, second)]
    for args in duties * 2:
        assert validation.qualified(view, PERSON, *args) is (not args[1]['extra_cover'])
    for duty, definition, a, b in duties:
        setup = validation._qualification_setup(view, duty, definition)
        overtime = {**duty, 'overtime': True}
        assert not validation.qualified(view, PERSON, overtime, definition, a, b)
        # An explicit overtime booking on extra cover still asks for the same grant.
        booked = validation._qualification_setup(view, overtime, definition)
        assert (booked is setup) is definition['extra_cover']


@pytest.mark.parametrize('department', [None, '', '  ', 42])
@pytest.mark.unit
def test_unusable_department_never_inherits_authority_from_workspace(department):
    data = rota(2)
    duty = data['shifts'][0]
    data['types'][duty['assignment_type_id']]['department_id'] = department
    for view in (data, EvaluationSnapshot(data)):
        assert validation.type_department(view, duty) is None
        assert validation.type_department(view, {**duty, 'assignment_type_id': 'absent'}) is None
        assert not validation.qualified(view, uid('p1'), duty, duty['type_snapshot']['definition'],
                                        aware(duty['start']), aware(duty['end']))


@pytest.mark.unit
def test_completeness_reuses_only_matching_records_and_preserves_population(monkeypatch):
    data = rota(3)
    data['eligibilities'].pop()
    data['eligibilities'][1]['starts_on'] = '2027-06-16'
    original = deepcopy(data)
    states = []
    record_state = validation.qualification_record_state

    def counted(source, pid, duty, failure):
        states.append((pid, failure['code']))
        return record_state(source, pid, duty, failure)

    monkeypatch.setattr(validation, 'qualification_record_state', counted)
    for view in (data, EvaluationSnapshot(data)):
        states.clear()
        ended, missing = validation.record_completeness_issues(view, data['shifts'])
        assert (ended['code'], ended['effective_state_counts'], ended['evidence_state']) == (
            'ELIGIBILITY_ENDED', {'historical': 1}, 'confirmed_ineligible')
        assert (missing['code'], missing['effective_state_counts'], missing['evidence_state']) == (
            'ELIGIBILITY_MISSING', {'future': 1, 'missing': 1}, 'unknown')
        # Two peer groups on opposite sides of the start date share one planning window.
        assert len(states) == 3
        filtered = validation.record_completeness_issues(
            view, data['shifts'], population_filter=lambda duty, pid: pid != uid('p2') and duty['id'] == uid('d0'))
        assert filtered[0] == ended
        assert filtered[1]['sample_person_ids'] == [uid('p1')]
        assert filtered[1]['evidence_state'] == 'confirmed_ineligible'
    assert data == original


@pytest.mark.unit
def test_without_a_workspace_window_evidence_follows_the_last_eligible_duty():
    data = rota(1)
    del data['workspace']['ends_on']
    data['eligibilities'][0].update(starts_on='2027-06-15', ends_on='2027-06-17', duty_mode='overtime')
    # Before the grant it is future, then current but for the wrong duty mode, then ended.
    [missing] = validation.record_completeness_issues(data, data['shifts'][:3])
    assert missing['code'] == 'ELIGIBILITY_MISSING' and missing['effective_state'] == 'current'
    [filtered] = validation.record_completeness_issues(
        data, data['shifts'], population_filter=lambda duty, pid: duty['id'] == uid('d0'))
    assert filtered['effective_state'] == 'future'


@pytest.mark.parametrize(('people', 'status', 'solver_status'), [
    (3, 'candidate_feasible', 'OPTIMAL'), (2, 'requirements_conflict', 'INFEASIBLE'),
])
@pytest.mark.unit
def test_prepared_model_and_mandatory_rest_match_uncached_candidates(monkeypatch, people, status, solver_status):
    """Only 16 hours separate duties. With one expired grant, the remaining people must alternate."""
    data = rota(people)
    original = deepcopy(data)

    def prepare():
        return cp_sat._prepare(data, 10, 1, SolverControl(), GenerationOptions(), False, False, deterministic=True)

    fast = prepare()
    solved = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert data == original
    calls = []

    def uncached(source, pid, duty):
        calls.append((pid, duty['id']))
        return candidate_evidence.candidate_evidence(
            {k: v for k, v in source.items() if not k.startswith('_qualification') and k != '_candidate_evidence_cache'},
            pid, duty)

    monkeypatch.setattr(cp_sat, 'candidate_evidence', uncached)
    monkeypatch.setattr(validation, '_cached_qualification_failures', validation.qualification_failures)
    reference = prepare()
    assert len(set(calls)) == people * len(data['shifts'])
    assert str(fast['model'].proto) == str(reference['model'].proto)
    assert fast['score_program'] == reference['score_program']
    assert fast['evidence'] == reference['evidence']
    assert [row['eligible_and_available'] for row in fast['evidence'] if row['person_id'] == uid('p0')] == [False] * 4
    assert (solved['status'], solved['solver_status']) == (status, solver_status)
    assignments = {row['shift_id']: row['participant']['person_id'] for row in solved['additions']}
    if status == 'candidate_feasible':
        assigned = [assignments[duty['id']] for duty in data['shifts']]
        assert set(assigned) == {uid('p1'), uid('p2')}
        assert assigned[:2] == assigned[2:] and assigned[0] != assigned[1]
        assert not any(row['severity'] == 'error' for row in validation.finding_observations(solved['validation']))
    else:
        assert not assignments
    assert data == original


def test_golden_clinic_qualification_and_completeness_match_cold_snapshot(h):
    """Exercise the API snapshot shape used for generation, with current and saved records."""
    from packages.domain.generation_scope import population_allows, selected_session_ids
    from packages.domain.recurrence import inactive
    from tests.synthetic_departments import seed_synthetic

    data = seed_synthetic(h, 's', 'clinic', seed=0).snapshot()
    original = deepcopy(data)
    cached = EvaluationSnapshot({**data, '_qualification_failures_cache': {}, '_line_index_cache': {},
                                 '_person_dates_cache': {}, '_person_rows': validation.index_person_rows(data)})
    selected = set(selected_session_ids(data))
    duties = [row for row in data['shifts'] if row['id'] in selected and not inactive(row)]
    assert duties and data['people']
    for duty in duties[:12]:
        a, b = aware(duty['start']), aware(duty['end'])
        definition = validation._effective_type_definition_view(cached, duty)
        for pid in data['people']:
            for shift in (duty, {**duty, 'overtime': True}):
                expected = validation.qualification_failures(data, pid, shift, definition, a, b)
                assert list(validation._cached_qualification_failures(cached, pid, shift, definition, a, b)) == expected
                assert validation.qualified(cached, pid, shift, definition, a, b) == (not expected)
    for population in (None, lambda duty, pid: population_allows(data, duty, pid)):
        assert validation.record_completeness_issues(cached, duties, population_filter=population) == (
            validation.record_completeness_issues(data, duties, population_filter=population))
    assert data == original
