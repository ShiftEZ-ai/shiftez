"""The solver may share raw qualification across duty modes only when both grants agree."""

import cProfile
from copy import deepcopy

import pytest

from packages.contracts.schemas import GenerationOptions
from packages.domain import candidate_evidence, cp_sat, validation
from packages.domain.solver_control import Cancelled, SolverControl
from packages.domain.time import aware
from tests.rota_strategies import CLINIC, DEPARTMENT, participant, policy, snapshot, uid
from tests.test_golden_department import _instrument_preparation


def _rota():
    data = snapshot({
        'first': '2027-03-27', 'zone': 'Europe/London', 'people': 4,
        'duties': [[0, 'night'], [2, 'day']], 'cover': {'night': [1, 2], 'day': [1, 2]},
        'placed': [], 'leave': [], 'rules': [],
    })
    data['policies'].append(policy('offer', {'kind': 'allocation_overtime'}, severity='advisory'))
    data['eligibilities'][0]['duty_mode'] = 'any'
    return data


def _prepare(data, control, *, feasibility=False, **kwargs):
    return cp_sat._prepare(data, 10, 1, control, GenerationOptions(mode='rebalance'), feasibility,
                           False, deterministic=True, **kwargs)


def _profile(data, **kwargs):
    # Count the original function without replacing the hook that selects the fast path.
    profiler = cProfile.Profile()
    checks = []
    control = SolverControl(check_budget=lambda: checks.append(1))
    prepared = profiler.runcall(_prepare, data, control, **kwargs)
    assert 'model' in prepared, prepared.get('issues')
    calls = sum(entry.callcount for entry in profiler.getstats() if entry.code is validation.qualified.__code__)
    evaluator = 'PrepareCandidateEvidence.shift_reader.<locals>.evaluate'
    evidence_calls = sum(entry.callcount for entry in profiler.getstats()
                         if getattr(entry.code, 'co_qualname', '') == evaluator)
    return prepared, calls, len(checks), evidence_calls


def _compare(data, monkeypatch, tmp_path, *, saved, expected_counts=None, **kwargs):
    monkeypatch.setattr(candidate_evidence, 'clock_now', lambda: aware('2027-03-01T00:00:00+00:00'))
    original = deepcopy(data)
    actual, calls, checks, evaluations = _profile(data, **kwargs)
    assert data == original
    modes = []
    canonical = cp_sat.qualified

    def both(view, pid, shift, definition, a, b):
        modes.append((shift['id'], pid, shift.get('overtime')))
        return canonical(view, pid, shift, definition, a, b)

    with monkeypatch.context() as patch:
        patch.setattr(cp_sat, 'qualified', both)
        expected, baseline, baseline_checks, baseline_evaluations = _profile(data, **kwargs)
    assert data == original
    assert modes
    assert baseline - calls == saved
    assert evaluations == baseline_evaluations
    if expected_counts is not None:
        assert (baseline, calls, evaluations) == expected_counts
    assert checks == baseline_checks
    assert actual['participants'] == expected['participants']
    if not kwargs.get('_for_reconciliation'):
        assert actual['evidence']
        for key in ('evidence', 'shortages', 'score_program', 'decisions', 'result'):
            assert actual[key] == expected[key], key
    # The installed OR-Tools Python binding exposes binary serialization through export_to_file.
    for label, prepared in [('actual', actual), ('expected', expected)]:
        assert prepared['model'].export_to_file(str(tmp_path / f'{label}.bin'))
    expected_bytes = (tmp_path / 'expected.bin').read_bytes()
    assert expected_bytes and (tmp_path / 'actual.bin').read_bytes() == expected_bytes
    return actual


@pytest.mark.parametrize('feasibility', [False, True])
def test_default_grants_avoid_two_lookups_per_candidate(monkeypatch, tmp_path, feasibility):
    data = _rota()
    result = _compare(data, monkeypatch, tmp_path, saved=16, feasibility=feasibility)
    assert len(result['overtime_choices']) == len(result['decisions']) == 8
    assert all(report['eligible_and_available'] for report in result['evidence'])


def test_dated_qualification_is_separate_from_restrictions_and_existing_bookings(monkeypatch, tmp_path):
    data = _rota()
    night, day = data['shifts']
    booked = participant(night['id'], uid('p0'), night['start'], night['end'])
    night['participants'] = [{**booked, 'overtime': True, 'override_reason': 'Reviewed absence'}]
    fixed = participant(day['id'], uid('p1'), day['start'], day['end'])
    day['participants'] = [{**fixed, 'fixed': True}]
    data['availability'] = [{'id': uid('away'), 'person_id': uid('p0'), 'kind': 'approved_leave',
                             'start': night['start'], 'end': night['end']}]
    data['policies'].append(policy('blocked', {'kind': 'restriction', 'weekdays': list(range(7))},
                                   {'person_id': uid('p2')}))
    data['eligibilities'][3]['starts_on'] = '2027-03-28'
    result = _compare(data, monkeypatch, tmp_path, saved=14)
    assert (night['id'], uid('p0')) in result['decisions']
    assert (day['id'], uid('p1')) not in result['decisions']
    assert (night['id'], uid('p3')) not in result['choices']
    assert (day['id'], uid('p3')) in result['choices']
    assert all(pid != uid('p2') for _, pid in result['choices'])
    assert {'UNAVAILABLE', 'RESTRICTION', 'ELIGIBILITY_MISSING'} <= {
        reason['code'] for row in result['evidence'] for reason in row['exclusions']}
    assert any(row.get('fixed') for row in result['evidence'])


@pytest.mark.parametrize('mode', ['any', 'regular', 'overtime'])
@pytest.mark.parametrize('source', ['composite', 'rotation'])
def test_composite_and_rotation_modes(monkeypatch, tmp_path, source, mode):
    data = _rota()
    grant = data['eligibilities'][0]
    if source == 'composite':
        other = uid('other')
        data['services'][other] = {**data['services'][CLINIC], 'id': other}
        data['shifts'][0]['service_ids'].append(other)
        for duty in (data['shifts'][0]['type_snapshot'], data['types'][uid('night')]):
            duty['definition'].update(allow_shared_services=True, shared_duty_reason='Reviewed shared night duty')
        grant.update(scope_service_ids=[CLINIC, other], duty_mode=mode)
    else:
        data['eligibilities'].remove(grant)
        rotation = uid('rotation')
        data['rotation_types'][rotation] = {'id': rotation, 'department_id': DEPARTMENT, 'name': 'Synthetic'}
        data['rotations'] = [{'id': uid('placement'), 'rotation_type_id': rotation,
                              'person_id': uid('p0'), 'starts_on': '2027-03-27',
                              'ends_on': '2027-03-28', 'department_available': True}]
        data['rotation_type_service_grants'] = [{'rotation_type_id': rotation, 'service_id': CLINIC,
                                                  'department_id': DEPARTMENT, 'duty_mode': mode}]
    result = _compare(data, monkeypatch, tmp_path, saved=16 if mode == 'any' else 0)
    assert (uid('d0'), uid('p0')) in result['overtime_choices']
    assert (uid('d1'), uid('p0')) not in result['decisions']
    report = next(row for row in result['evidence'] if row['shift_id'] == uid('d0')
                  and row['person_id'] == uid('p0'))
    assert report['eligible_and_available'] == (mode != 'overtime')
    if source == 'composite' and mode == 'overtime':
        assert result['shortages'][0]['code'] == 'INSUFFICIENT_WHOLE_DUTY_CANDIDATES'


@pytest.mark.parametrize('mode', ['any', 'overtime'])
def test_extra_cover_uses_effective_definition(monkeypatch, tmp_path, mode):
    data = _rota()
    data['eligibilities'][0]['duty_mode'] = mode
    data['types'][uid('night')]['definition']['extra_cover'] = True
    data['shifts'][0]['type_snapshot']['definition']['extra_cover'] = True
    result = _compare(data, monkeypatch, tmp_path, saved=16 if mode == 'any' else 0)
    assert result['participants'][uid('d0'), uid('p0')]['overtime']


@pytest.mark.parametrize('reconcile', [False, True])
def test_reused_report_cannot_authorize_matching_ids_in_another_organisation(monkeypatch, tmp_path, reconcile):
    data = _rota()
    first = _prepare(data, SolverControl())
    report = next(row for row in first['evidence'] if row['person_id'] == uid('p0'))
    assert report['eligible_and_available']
    second = deepcopy(data)
    second['organisation']['id'] = uid('other-organisation')
    second['eligibilities'].pop(0)
    result = _compare(second, monkeypatch, tmp_path, saved=7 if reconcile else 14,
                      _candidate_evidence=[report], _for_reconciliation=reconcile)
    if not reconcile:
        assert result['result']['candidate_evidence_reused'] == 1
    assert all(pid != uid('p0') for _, pid in result['choices'])


def test_custom_evidence_keeps_both_checks(monkeypatch, tmp_path):
    data = _rota()
    data['eligibilities'].pop()
    monkeypatch.setattr(cp_sat, 'candidate_evidence', lambda *args: candidate_evidence.candidate_evidence(*args))
    _compare(data, monkeypatch, tmp_path, saved=0)


@pytest.mark.parametrize('reconcile', [False, True])
def test_custom_qualification_receives_both_modes_in_order(monkeypatch, reconcile):
    calls = []

    def overtime_only(view, pid, shift, definition, a, b):
        calls.append((shift['id'], pid, shift['overtime']))
        return shift['overtime']

    data = _rota()
    data['organisation']['id'] = uid('custom-organisation')
    monkeypatch.setattr(cp_sat, 'qualified', overtime_only)
    result = _prepare(data, SolverControl(), _for_reconciliation=reconcile)
    assert calls == [(sid, pid, mode) for sid in sorted(data['focus_ids'])
                     for pid in sorted(data['people']) for mode in (False, True)]
    assert len(result['overtime_choices']) == 8


def test_indexed_grants_are_also_checked(monkeypatch, tmp_path):
    data = _rota()

    # The synthetic index intentionally differs from the default rota's source rows.
    data['organisation']['id'] = uid('indexed-organisation')

    def index_with_overtime(view):
        index = validation.index_person_rows(view)
        rows = index['eligibilities'][uid('p0')]
        rows[0] = {**rows[0], 'duty_mode': 'overtime'}
        return index

    monkeypatch.setattr(cp_sat, 'index_person_rows', index_with_overtime)
    result = _compare(data, monkeypatch, tmp_path, saved=0)
    assert (uid('d0'), uid('p0')) in result['overtime_choices']
    assert all(not row['eligible_and_available'] for row in result['evidence'] if row['person_id'] == uid('p0'))


@pytest.mark.parametrize('reconcile', [False, True])
@pytest.mark.parametrize('cancel_after', [2, 6])
def test_candidate_loops_still_cancel(cancel_after, reconcile):
    data = _rota()
    checks = None

    def progress(event):
        nonlocal checks
        if event['stage'] == 'preparing' and event.get('prepared_sessions') == 0:
            checks = 0

    def cancelled():
        nonlocal checks
        if checks is None:
            return False
        checks += 1
        return checks == cancel_after

    with pytest.raises(Cancelled):
        _prepare(data, SolverControl(progress=progress, cancelled=cancelled), _for_reconciliation=reconcile)
    assert checks == cancel_after


def test_reconciliation_skips_ineligible_people_before_evidence(monkeypatch, tmp_path):
    data = _rota()
    data['eligibilities'].pop()
    # Four people over two duties. Both passes must reject p3 before reading evidence.
    result = _compare(data, monkeypatch, tmp_path, saved=8, expected_counts=(16, 8, 6), _for_reconciliation=True)
    assert len(result['choices']) == 6
    assert all(pid != uid('p3') for _, pid in result['choices'])


def test_cached_report_supplies_no_raw_qualification():
    data = _rota()
    data.update(_candidate_evidence_cache={}, _candidate_evidence_policy_source=data['policies'],
                _qualification_failures_cache={}, _person_dates_cache={})
    reader = candidate_evidence.PrepareCandidateEvidence(data)
    night = data['shifts'][0]

    def read(qualifications):
        evaluate = reader.shift_reader(night, night['type_snapshot']['definition'], aware(night['start']),
                                       aware(night['end']), qualifications=qualifications)
        return evaluate(data, uid('p0'))

    fresh, reused = {}, {}
    assert read(fresh) == read(reused)
    assert fresh == {uid('p0'): True}
    assert reused == {}


def test_effective_extra_cover_and_issued_definition_differ(monkeypatch, tmp_path):
    data = _rota()
    night = data['shifts'][0]
    current = {**night['type_snapshot']['definition'], 'extra_cover': True}
    data['_draft_type_safety'] = {validation.draft_type_safety_key(night): [current, False]}
    data['policies'].clear()
    result = _compare(data, monkeypatch, tmp_path, saved=16)
    reasons = [row['exclusions'][0]['code'] for row in result['evidence'] if row['shift_id'] == night['id']]
    assert reasons == ['OVERTIME_NOT_ALLOWED'] * len(data['people'])
    assert all(sid != night['id'] for sid, _ in result['choices'])


def test_deterministic_search_preserves_status_and_assignments(monkeypatch):
    data = _rota()
    original = deepcopy(data)
    actual = cp_sat.generate(data, 5, workers=1, deterministic=True)
    monkeypatch.setattr(cp_sat, 'qualified', lambda *args: validation.qualified(*args))
    expected = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert data == original
    assert actual['status'] == 'candidate_feasible'
    assert actual['additions']
    for key in ('status', 'solver_status', 'weighted_status', 'optimality_proven', 'additions', 'removals'):
        assert actual[key] == expected[key], key


@pytest.mark.parametrize(('mode', 'shared'), [('any', True), ('regular', False)])
def test_golden_preparation_timing_keeps_the_same_qualification_path(monkeypatch, mode, shared):
    data = _rota()
    data['eligibilities'][0]['duty_mode'] = mode
    decisions = []
    can_share = cp_sat._can_share_mode_qualification

    def decide(view):
        decisions.append(can_share(view))
        return decisions[-1]

    monkeypatch.setattr(cp_sat, '_can_share_mode_qualification', decide)
    _, *work = _profile(data)
    phases = {}
    _instrument_preparation(monkeypatch, phases)
    _, *timed_work = _profile(data)
    assert decisions == [shared, shared]
    assert timed_work == work
    assert len(phases['prepare_candidates']) == 1
    assert 'prepare_other' not in phases
