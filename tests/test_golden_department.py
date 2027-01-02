from copy import deepcopy
from itertools import pairwise
import time

import pytest

from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2, entry_kinds
from packages.contracts.schemas import CatalogueRule, NEVER_OVERRIDDEN
from packages.domain import cp_sat, solver_summary
from packages.domain.conditions import active_rules
from packages.domain.fill_priority import allocation_tier
from packages.domain.generation import MANIFEST as GENERATION_LIMITS, allocation_settings
from packages.domain.recurrence import absence_closure_policy_for
from packages.domain.validation import evaluate, finding_observations
from scripts.golden_department import api_transport, day, load_department, seed_department
from scripts.golden_scenarios import command_key
from tests.golden_checks import place
from tests.scheduler_departments import apply
from tests.synthetic_departments import seed_synthetic, sessions_by_occurrence


COUNTS = {'micro': (20, 82), 'medium': (60, 324), 'department': (160, 829), 'stress': (480, 1497)}
DIMENSIONS = {'person_ids', 'category_ids', 'capability_ids', 'programme_ids', 'rotation_type_ids',
              'cohort_ids', 'tags', 'service_ids', 'location_ids', 'assignment_type_ids', 'weekdays', 'time'}
WITNESS = [
    ('clinic-0-early', 0, ['p000', 'p001', 'p002', 'p003']),
    ('clinic-0-teaching', 1, ['p001', 'p002', 'p005', 'p006']),
    ('clinic-0-teaching', 2, ['p008']),
    ('daily-night', 0, ['p010']),
    ('daily-night', 1, ['p010']),
    ('daily-night', 3, ['p004']),
    *[('daily-night', d, ['p015']) for d in (5, 6, 7)],
    ('clinic-0-early', 2, ['p010']),
    ('clinic-0-early', 3, ['p010']),
    ('daily-response-am', 5, ['p011']),
    ('daily-response-am', 7, ['p011']),
    ('daily-response-am', 12, ['p011']),
    ('daily-response-pm', 5, ['p012']),
    ('clinic-0-late', 0, ['p013']),
    ('clinic-0-early', 1, ['p013']),
    ('clinic-0-early', 4, ['p014']),
    ('clinic-0-mid', 4, ['p014']),
    ('language-cover', 9, ['p014']),
    *[('clinic-0-mid', d, ['p005', 'p007']) for d in (0, 1, 2, 3)],
    ('clinic-0-late', 3, ['p007']),
]


def proposals(spec):
    return {row['key']: row['payload'] for row in spec['commands'] if row['kind'] == 'rule.propose'}


def test_department_pack_covers_catalogue_and_dimensions():
    catalogue = {entry['id']: entry for entry in RULE_CATALOGUE_V2}
    for size, (people, sessions) in COUNTS.items():
        spec = load_department(size)
        assert load_department(size) == spec
        rules = proposals(spec)
        assert rules.keys() == spec['expect']['bindings'].keys() == catalogue.keys()
        assert (len(spec['people']), spec['session_count']) == (people, sessions)
        assert people <= GENERATION_LIMITS['max_people'] and sessions <= GENERATION_LIMITS['max_sessions']
        keys = [row['key'] for row in spec['commands']]
        assert len(keys) == len(set(keys))
        dimensions, line_ids, kinds = set(), set(), set()
        for key, body in rules.items():
            # Command references are resolved by the public seed path. Use the same UUID shape for contract validation.
            def resolve(value):
                if isinstance(value, str) and value.startswith('$'):
                    return command_key(spec, value[1:])
                if isinstance(value, dict):
                    return {key: resolve(part) for key, part in value.items()}
                if isinstance(value, list):
                    return list(map(resolve, value))
                return value

            rule = CatalogueRule.model_validate({
                'kind': 'catalogue', 'id': key, 'catalogue_version': body['catalogue_version'],
                'lines': resolve(body['lines']),
            })
            for line in rule.lines:
                assert line.id not in line_ids
                line_ids.add(line.id)
                for select in (line.who, line.where):
                    if select is not None:
                        dimensions.update(select.fields())
                if len(line.weekdays) < 7:
                    dimensions.add('weekdays')
                if (line.start_time, line.end_time) != ('00:00', '24:00'):
                    dimensions.add('time')
            kinds.update(entry_kinds(catalogue[key]))
        assert DIMENSIONS <= dimensions
        assert NEVER_OVERRIDDEN <= kinds
        if size == 'department':
            assert 200 <= len(line_ids) <= 400
        if size == 'stress':
            assert 850 <= len(line_ids) <= 1100
            assert sum(row['kind'] == 'workspace.publish' for row in spec['commands']) == 12
            assert spec['historical_sessions'] == 353


def check_outcomes(h, size, record_property, seed=0):
    department = seed_synthetic(h, size, seed=seed)
    spec, receipt = department.spec, department.receipt
    ids = receipt['ids']
    data = h.snapshot(receipt['workspace'])
    sessions = sessions_by_occurrence(data, ids, spec)
    assert len(data['focus_ids']) == len(sessions) == spec['session_count']
    historical_sessions = 0
    for month in range(1, spec['history_months'] + 1):
        published = h.detail(receipt['records'][f'history-{month}-publish'])
        assert published['workspace']['publication_id']
        assert all(len(shift['participants']) == 1 for shift in published['shifts'])
        historical_sessions += len(published['shifts'])
    assert historical_sessions == spec['historical_sessions']
    assert set(ids[person] for person in spec['people']) <= set(data['people'])
    by_id = {ids[key]: key for key in spec['expect']['bindings']}
    data['generation_options'] = receipt['generation_options']
    effective = active_rules(data['policies'], context=data)
    assert {rule['id'] for rule in effective} >= by_id.keys()
    safety = {(rule['definition']['rule']['kind'], rule['definition']['severity'])
              for rule in effective if rule['id'] in by_id
              and rule['definition']['rule']['kind'] in NEVER_OVERRIDDEN}
    assert safety == {(kind, 'mandatory') for kind in NEVER_OVERRIDDEN} | {('minimum_cover', 'advisory')}

    broken = deepcopy(data)
    examples = sessions_by_occurrence(broken, ids, spec)
    for series, offset, people in WITNESS:
        place(broken, examples[series, day(offset)]['id'], [ids[person] for person in people])
    training = examples['clinic-0-teaching', day(1)]
    for p in training['participants']:
        if p['person_id'] in {ids['p005'], ids['p006']}:
            p.update(participation='trainee', supervisor_person_id=ids['p001'])
        else:
            p['participation'] = 'supervisor'
    validation = evaluate(broken)
    assert {row['required'] for row in validation['coverage'] if row['shift_id'] == training['id']} == {1}
    findings = list(finding_observations(validation))
    bindings = {(by_id[f['rule_id']], f['code']) for f in findings if f.get('rule_id') in by_id}
    missing = {(key, code) for key, codes in spec['expect']['bindings'].items() for code in codes} - bindings
    assert not missing, ('missing binding findings', sorted(missing), sorted(bindings))
    limits = {f['person_id'] for f in findings if f['code'] == 'MAX_DUTIES'}
    assert ids['p007'] in limits and ids['p005'] not in limits
    assert any(f['code'] == 'BALANCE_GOAL' and f['rule_id'] == ids['fair_share']
               and (f['detail'] or {}).get('planned', 0) > 0 for f in findings)

    # These two catalogue entries affect allocation objectives, so their witness is a priority delta.
    expansion = {**broken, 'policies': active_rules(broken['policies'], context=broken)}
    night = examples['daily-night', day(3)]
    pid = ids['p004']
    for key, measure in [('allocation_order', allocation_tier),
                         ('preferences', lambda data, shift, person: allocation_settings(data, shift, person)[0])]:
        without = {**expansion, 'policies': [p for p in expansion['policies'] if p['id'] != ids[key]]}
        assert measure(expansion, night, pid) > measure(without, night, pid), key
    # A closure policy governs sessions without a finding, so its witness is the policy each session resolves.
    closure = absence_closure_policy_for(expansion, training)
    assert closure['policy_id'] == ids['absence_closure'] and closure['allow_closure'] and not closure['auto_close']
    assert absence_closure_policy_for(expansion, night) is None

    result = cp_sat.generate(data, spec['expect']['search_seconds'], workers=1)
    record_property('golden_solver_status', result['solver_status'])
    record_property('golden_solver_timings', str(result.get('phase_timings')))
    record_property('people', len(data['people']))
    record_property('sessions', len(sessions))
    record_property('policies', len(data['policies']))
    assert result['solver_status'] in spec['expect']['statuses'], (size, result['status'], result.get('phase_timings'))
    assert result['status'] == 'candidate_feasible', result['status']
    assert result['additions']
    record_property('additions', len(result['additions']))
    after = apply(data, result)
    arrival = day(spec['people']['p015']['first_day'])
    departure = day(spec['people']['p016']['last_day'])
    for (_, duty_day), shift in sessions_by_occurrence(after, ids, spec).items():
        assigned = {p['person_id'] for p in shift['participants']}
        assert duty_day >= arrival or ids['p015'] not in assigned
        assert duty_day < departure or ids['p016'] not in assigned
    checked = evaluate(after)
    assert checked['error_count'] == 0, [(f['code'], f.get('rule_id')) for f in checked['findings'] if f['severity'] == 'error']
    shortages = {f['shift_id']: f for f in finding_observations(checked)
                 if f['code'] == 'SCOPED_COVERAGE_GAP' and f['rule_id'] == ids['people_per_session']}
    expected = {sessions[key, day(value['day'])]['id']: value['count'] for key, value in spec['expect']['shortages'].items()}
    assert shortages.keys() == expected.keys(), [(key, d, shortages[row['id']]['detail'])
        for (key, d), row in sessions.items() if row['id'] in shortages]
    for sid, count in expected.items():
        finding = shortages[sid]
        assert finding['severity'] == 'warning'
        assert finding['detail']['required'] - finding['detail']['available'] == count

    if size == 'micro':
        replay = seed_department(spec, *api_transport(h.client))
        assert replay['ids'] == ids
        assert replay['input_sha256'] == receipt['input_sha256']
        assert replay['workspace']['revision'] == receipt['workspace']['revision']
    return result, len(effective)


@pytest.mark.parametrize('seed', [0, 7])
def test_micro_department(cp_sat_engine, seed, record_property):
    check_outcomes(cp_sat_engine, 'micro', record_property, seed)


def _clocks():
    return time.perf_counter(), time.process_time()


def _instrument_preparation(monkeypatch, phases, clocks=_clocks):
    """Partition each inclusive _prepare sample at bulk calls, never per duty or candidate."""
    from packages.domain import cp_sat_quotas, cp_sat_workload

    prepare = cp_sat._prepare
    active = []
    boundaries = []

    def instrument(module, attribute, entering, leaving=None):
        original = getattr(module, attribute)
        boundaries.append(entering)
        if leaving:
            boundaries.append(leaving)

        def marked(*args, **kwargs):
            if not active:
                return original(*args, **kwargs)
            marks = active[-1]
            marks.append((entering, clocks()))
            result = original(*args, **kwargs)
            if leaving:
                marks.append((leaving, clocks()))
            return result

        monkeypatch.setattr(module, attribute, marked)

    # Each label starts a new interval. Setup includes validation and model
    # initialisation. Constraints start with shortage checks. The tail includes
    # balance goals, remaining constraints, objectives and saved rota scoring.
    # Time the constructor on the real class. The solver compares a method of this
    # class with its default before it shares qualification work, so replacing the
    # class would break that check or time the slower fallback.
    instrument(cp_sat.PrepareCandidateEvidence, '__init__', 'candidates')
    instrument(cp_sat, 'direct_coverage_shortages', 'constraints')
    instrument(cp_sat_workload, 'add_workload_limits', 'workload', 'day_pairing_and_runs')
    instrument(cp_sat_quotas, 'add_quotas', 'quotas', 'tail')

    def measured(*args, **kwargs):
        marks = []
        active.append(marks)
        try:
            start = clocks()
            result = prepare(*args, **kwargs)
            end = clocks()
        finally:
            active.pop()
        total = (end[0] - start[0], end[1] - start[1])
        phases.setdefault('prepare', []).append(total)
        # A repair can skip shortage checks. Don't attribute a partial build
        # to the wrong interval or silently include it in the normal samples.
        if [name for name, _ in marks] != boundaries:
            phases.setdefault('prepare_other', []).append(total)
        else:
            intervals = pairwise([('setup', start), *marks, (None, end)])
            for (name, (wall, cpu)), (_, (next_wall, next_cpu)) in intervals:
                phases.setdefault(f'prepare_{name}', []).append((next_wall - wall, next_cpu - cpu))
        return result

    monkeypatch.setattr(cp_sat, '_prepare', measured)


def test_preparation_intervals_account_for_full_and_partial_builds(monkeypatch):
    from packages.domain import cp_sat_quotas, cp_sat_workload

    def build(value, *, repair):
        evidence = cp_sat.PrepareCandidateEvidence(value).data
        if not repair:
            cp_sat.direct_coverage_shortages(evidence)
        cp_sat_workload.add_workload_limits(evidence)
        return cp_sat_quotas.add_quotas(evidence)

    def identity(value):
        return value

    def construct(self, value):
        self.data = value

    monkeypatch.setattr(cp_sat, '_prepare', build)
    monkeypatch.setattr(cp_sat.PrepareCandidateEvidence, '__init__', construct)
    monkeypatch.setattr(cp_sat, 'direct_coverage_shortages', identity)
    monkeypatch.setattr(cp_sat_workload, 'add_workload_limits', identity)
    monkeypatch.setattr(cp_sat_quotas, 'add_quotas', identity)
    phases = {}
    ticks = iter((i ** 2, i) for i in range(15))
    _instrument_preparation(monkeypatch, phases, ticks.__next__)
    value = object()
    assert cp_sat._prepare(value, repair=False) is value
    assert cp_sat_quotas.add_quotas(value) is value  # Outside _prepare, no sample.
    assert cp_sat._prepare(value, repair=True) is value
    assert phases == {
        'prepare': [(49, 7), (132, 6)],
        'prepare_setup': [(1, 1)], 'prepare_candidates': [(3, 1)],
        'prepare_constraints': [(5, 1)], 'prepare_workload': [(7, 1)],
        'prepare_day_pairing_and_runs': [(9, 1)], 'prepare_quotas': [(11, 1)],
        'prepare_tail': [(13, 1)], 'prepare_other': [(132, 6)],
    }


@pytest.mark.cpu_budget
@pytest.mark.parametrize('size', ['micro', 'medium', 'department', 'stress'])
def test_scale_department(pg, size, record_property, monkeypatch):
    # Time the real solve once. Preparation also calls evaluate, but only the
    # solution check receives the coverage reconciliation callback.
    evaluate_solution = cp_sat.evaluate
    run_receipt = cp_sat._run_receipt
    checks_started = None
    phases = {}

    def timed(name, operation, *args, **kwargs):
        wall, cpu = _clocks()
        result = operation(*args, **kwargs)
        end_wall, end_cpu = _clocks()
        phases.setdefault(name, []).append((end_wall - wall, end_cpu - cpu))
        return result

    def check(data, *args, **kwargs):
        if '_on_scoped_cover_gap' in data:
            return timed('post_solve', evaluate_solution, data, *args, **kwargs)
        return evaluate_solution(data, *args, **kwargs)

    def capture_receipt(snapshot, result, control, *args, **kwargs):
        nonlocal checks_started
        receipt = run_receipt(snapshot, result, control, *args, **kwargs)
        # The outer run issues its receipt last, even if it attempted a nested repair.
        checks_started = control.context.get('checks_started_seconds')
        return receipt

    def instrument(module, attribute, phase):
        original = getattr(module, attribute)
        monkeypatch.setattr(module, attribute, lambda *a, **kw: timed(phase, original, *a, **kw))

    instrument(cp_sat, 'generate', 'generate')
    _instrument_preparation(monkeypatch, phases)
    instrument(solver_summary, 'summarise', 'summary')
    monkeypatch.setattr(cp_sat, 'evaluate', check)
    monkeypatch.setattr(cp_sat, '_run_receipt', capture_receipt)
    result, effective_rules = check_outcomes(pg, size, record_property)
    assert {'generate', 'prepare', 'post_solve'} <= phases.keys()
    assert 'prepare_candidates' in phases
    record_property('effective_rules', effective_rules)
    record_property('search_budget_seconds', result['time_limit_seconds'])
    record_property('search_seconds', result['phase_timings']['search_seconds'])
    # Both offsets use the solver's monotonic start. This includes the scoped
    # post_solve evaluate call, summary and finalisation through the receipt.
    assert checks_started is not None and 0 <= checks_started <= result['elapsed_seconds']
    record_property('post_solve_total_wall_seconds', result['elapsed_seconds'] - checks_started)
    for name, samples in phases.items():
        record_property(f'{name}_calls', len(samples))
        record_property(f'{name}_wall_seconds', sum(wall for wall, _ in samples))
        record_property(f'{name}_cpu_seconds', sum(cpu for _, cpu in samples))
