"""Direct cover proofs reuse each duty's evidence without changing the prepared plan."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import GenerationOptions
from packages.domain import candidate_evidence as candidates, cp_sat
from packages.domain.solver_control import Cancelled, SolverControl
from packages.domain.time import aware
from tests.test_preparation_commitments import snapshot


@pytest.fixture
def rota(monkeypatch):
    data = snapshot(sessions=2, people=4)
    data['policies'] = []
    data['people'] = dict(reversed(data['people'].items()))
    for index, shift in enumerate(data['shifts']):
        shift.update(participants=[], locked=bool(index))
    monkeypatch.setattr(candidates, 'clock_now', lambda: aware('2026-10-01T00:00:00Z'))
    return data


def test_duty_lookup_once_per_shift_even_with_interleaved_evidence(rota):
    comparisons = []

    class EvidenceDuty(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            comparisons.append(other)
            return super().__eq__(other)

    # All rows for a duty share a key, distinct from the equal ID on the shift.
    keys = list(map(EvidenceDuty, rota['focus_ids']))
    rows = [{'person_id': pid, 'shift_id': key, 'exclusions': []}
            for pid in reversed(rota['people']) for key in reversed(keys)]
    first, second = rota['focus_ids']
    proof, = candidates.direct_coverage_shortages(rota, rows, {first})
    assert proof['shift_id'] == second
    assert [item['person_id'] for item in proof['candidates']] == list(rota['people'])
    assert comparisons == [first, second]


@pytest.mark.parametrize('all_trainees, total', [(False, 31), (True, 28)])
def test_sparse_duplicates_preserve_booked_cover_supervision_and_budget(rota, monkeypatch, all_trainees, total):
    first, second = rota['shifts']
    booked, trainee, *others = rota['people']
    first['participants'] = [{'person_id': booked, 'participation': 'staff',
                              'start': first['start'], 'end': first['end']}]
    rota['availability'] = [{'id': 'leave', 'person_id': booked, 'kind': 'approved_leave',
                             'start': '2026-10-01T10:00:00+02:00', 'end': first['end']}]
    definition = first['type_snapshot']['definition']
    definition['supervision'] = {'capability_id': 'supervisor', 'trainees_per_supervisor': 1,
                                 'trainee_category_ids': ['trainee']}
    rows = [candidates.candidate_evidence(rota, pid, first) for pid in (trainee, booked)]
    rows.insert(0, {**rows[-1], 'exclusions': []})
    rows[-1]['exclusions'].append({'code': 'OVERTIME_NOT_ALLOWED'})
    before = deepcopy((rota, rows))
    checks = 0

    def check():
        nonlocal checks
        checks += 1
        if checks == stop:
            raise Cancelled()

    def run(evidence):
        return candidates.direct_coverage_shortages(
            {**rota, '_check_budget': check}, evidence, {first['id']},
            definitions={first['id']: definition},
            population_filter=lambda shift, pid: pid not in others,
            trainee_checker=lambda supervision, pid, start, end, shift: all_trainees or pid == trainee)

    stop = None
    expected = run([])
    assert checks == total
    fallback = []
    original = candidates.candidate_evidence

    def observe(data, pid, shift):
        fallback.append((shift['id'], pid))
        return original(data, pid, shift)

    monkeypatch.setattr(candidates, 'candidate_evidence', observe)
    checks = 0
    assert run(rows) == expected
    assert fallback == ([(first['id'], pid) for pid in others]
                        + [(second['id'], pid) for pid in rota['people']])
    assert checks == total
    partial, locked = expected
    if all_trainees:
        assert partial['available_person_ids'] == []
        assert partial['candidates'][1]['exclusions'][0]['code'] == 'SUPERVISION_UNAVAILABLE'
    else:
        assert partial['available_person_ids'] == [trainee]
        assert [r['code'] for r in partial['candidates'][0]['exclusions']] == ['UNAVAILABLE']
    assert locked['shift_id'] == second['id'] and locked['available_upper_bound'] == 0
    for stop in range(1, total + 1):
        checks = 0
        with pytest.raises(Cancelled):
            run(rows)
        assert checks == stop
    assert (rota, rows) == before


def test_prepared_binary_and_ordered_diagnostics_match_recomputed_evidence(rota, monkeypatch, tmp_path):
    before = deepcopy(rota)

    def prepare():
        result = cp_sat._prepare(rota, 1, 1, SolverControl(), GenerationOptions(), True, False)
        model = result['model']
        assert model.proto.variables and model.proto.constraints and not model.validate()
        path = tmp_path / 'model.pb'
        assert model.export_to_file(str(path))
        assert result['evidence'] and result['shortages']
        return path.read_bytes(), result['evidence'], result['shortages']

    indexed = prepare()

    def recompute(data, evidence, editable, **kwargs):
        return candidates.direct_coverage_shortages(data, [], editable, **kwargs)

    monkeypatch.setattr(cp_sat, 'direct_coverage_shortages', recompute)
    assert prepare() == indexed
    assert rota == before
