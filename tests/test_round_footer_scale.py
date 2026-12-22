"""Count the work required by the recorded weighted footer as the pairing graph grows."""
from copy import deepcopy
from datetime import datetime
import json
from time import thread_time
from uuid import NAMESPACE_URL, uuid5

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, score
from packages.domain.solver_control import SolverControl
from .clock_support import freeze_clock
from .test_allocation_quality import require_paired_cover, supervised_round


def test_supervisor_doubling_keeps_linear_footer_work(h, monkeypatch, record_property):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    typ, _ = supervised_round(h, 0, single_trainee=True)
    trainee, supervisor, other = h.seed['people']
    require_paired_cover(h, typ, {'person_id': supervisor})
    source = h.snapshot(h.shift(h.workspace(), typ=typ, people=[])['workspace'])
    options = GenerationOptions(mode='fill_gaps', allocation_order='weighted')
    source.update(generation_options=options.model_dump(mode='json'), generation_defaults=options.model_dump(mode='json'))

    def prepare(count):
        data = deepcopy(source)
        for original, copies in [(trainee, 49), (other, count - 2)]:
            for i in range(copies):
                pid = str(uuid5(NAMESPACE_URL, original + str(i)))
                data['people'][pid] = {**source['people'][original], 'id': pid}
                for field in ('memberships', 'eligibilities', 'grants'):
                    for row in source[field]:
                        if row['person_id'] == original:
                            data[field].append({**row, 'person_id': pid, 'id': str(uuid5(NAMESPACE_URL, row['id'] + pid))})
        start = thread_time()
        prepared = cp_sat._prepare(data, 10, 1, SolverControl(), options, False, False, deterministic=True)
        cpu = thread_time() - start
        assert 'model' in prepared, prepared.get('issues')
        assert len(prepared['pairings']) == 50 * count
        program = prepared['score_program']
        assert program['components']['preferences']
        terms = sum(len(arg['terms']) for _, _, operands in program['ops'] for arg in operands if isinstance(arg, dict))
        # Only the original supervisor triggers companion cover. Complete all derived
        # variables in the real model before evaluating the recorded footer.
        model = prepared['model']
        [duty] = data['shifts']
        sid = duty['id']
        for (shift_id, pid), choice in prepared['choices'].items():
            assert shift_id == sid
            present = prepared['participants'][sid, pid]['participation'] != 'trainee' or pid == trainee
            model.add(choice == int(present))
        model.add(prepared['pairings'][sid, trainee, supervisor] == 1)
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        assert solver.solve(model) == cp_model.OPTIMAL
        solution = list(solver.response_proto.solution)
        start = thread_time()
        live = score.compiled_progress_score(program, solution, prepared['scoring'])
        live_cpu = thread_time() - start
        metrics = {'terms': terms, 'operations': len(program['ops']), 'bytes': len(json.dumps(program))}
        record_property(f'supervisors_{count}', json.dumps(metrics))
        record_property(f'supervisors_{count}_prepare_cpu', cpu)
        record_property(f'supervisors_{count}_live_cpu', live_cpu)
        assert live is not None, metrics
        return metrics, live

    small, first = prepare(50)
    large, second = prepare(100)
    for key in ('terms', 'operations', 'bytes'):
        assert large[key] <= 2.25 * small[key], (small, large)
    assert first['components']['preferences'] == pytest.approx(.02)
    assert second['components']['preferences'] == pytest.approx(.01)
