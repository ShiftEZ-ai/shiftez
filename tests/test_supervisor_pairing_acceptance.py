"""Acceptance tests for per-supervisor trainee pairing completeness & visibility (Area 2).

Covers companion_count='supervisor' across validator, CP-SAT, greedy scheduler,
normalized_check, and fix_list causes. Synthetic data only.
"""
import copy
from uuid import NAMESPACE_URL, uuid5

from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import _generate as greedy_generate
from packages.domain.rota_summary import normalized_check, rota_summary, with_fix_list_context
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply


START = '2026-10-04T08:00:00+02:00'
END = '2026-10-04T12:00:00+02:00'


def _uid(*parts):
    return str(uuid5(NAMESPACE_URL, 'supervisor-pairing-acceptance:' + ':'.join(map(str, parts))))


def _pairing_scenario(h, *, n_supervisors=4, n_trainees=4, fixed_supervisors=4,
                      trainees_per_supervisor=2, session_min=None, session_max=None):
    """Build a synthetic supervised clinic with companion_count='supervisor'."""
    sup_cat = h.seed['category']
    trainee_cat = h.seed['trainee_category']
    sup_cap = h.seed['supervisor_capability']
    req = {}
    if session_min is not None:
        req['minimum'] = session_min
    if session_max is not None:
        req['maximum'] = session_max
    typ = h.configure('assignment_types', {
        'name': 'Synthetic paired clinic ' + _uid(n_supervisors, n_trainees, fixed_supervisors)[:8],
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [req] if req else [],
            'supervision': {
                'trainee_category_ids': [trainee_cat],
                'capability_id': sup_cap,
                'trainees_per_supervisor': trainees_per_supervisor,
                'require_pairing': True,
            },
        },
    })['record']
    w = h.shift(h.workspace(), typ=typ['id'], start=START, end=END, people=[])['workspace']
    data = h.snapshot(w)
    source = h.seed['people'][0]
    source_person = data['people'][source]
    base = {key: [r for r in data[key] if r['person_id'] == source]
            for key in ('memberships', 'eligibilities', 'grants')}
    data.pop('_person_rows', None)
    data.update(people={}, memberships=[], eligibilities=[], grants=[], availability=[], rotations=[], policies=[])

    supervisors, trainees = [], []
    for i in range(n_supervisors):
        pid = _uid('sup', i)
        supervisors.append(pid)
        data['people'][pid] = {**source_person, 'id': pid, 'display_name': f'Supervisor {i + 1}'}
        for key, rows in base.items():
            for j, row in enumerate(rows):
                entry = {**row, 'id': _uid(key, pid, j), 'person_id': pid}
                if key == 'memberships':
                    entry['category_id'] = sup_cat
                data[key].append(entry)

    for i in range(n_trainees):
        pid = _uid('trn', i)
        trainees.append(pid)
        data['people'][pid] = {**source_person, 'id': pid, 'display_name': f'Trainee {i + 1}'}
        for key, rows in base.items():
            if key == 'grants':
                continue
            for j, row in enumerate(rows):
                entry = {**row, 'id': _uid(key, pid, j), 'person_id': pid}
                if key == 'memberships':
                    entry['category_id'] = trainee_cat
                data[key].append(entry)

    shift = data['shifts'][0]
    shift['participants'] = [
        {'id': _uid('assign', pid), 'person_id': pid, 'start': START, 'end': END,
         'participation': 'supervisor', 'overtime': False, 'fixed': True}
        for pid in supervisors[:fixed_supervisors]
    ]
    for ident, location in data['locations'].items():
        location['capacity'] = n_supervisors + n_trainees + 2
        data['place_capacity']['limits'][ident] = n_supervisors + n_trainees + 2

    rule_id = _uid('companion-rule')
    data['policies'] = [{
        'id': rule_id,
        'name': 'One trainee per supervisor',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'mandatory',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trainee_cat]}]}},
            'rule': {
                'kind': 'minimum_cover',
                'minimum': 1,
                'companion_count': 'supervisor',
                'when_conditions': {'conditions': [{'field': 'category_ids', 'values': [sup_cat]}]},
            },
        },
    }]
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}
    return data, supervisors, trainees, rule_id


def test_four_supervisors_and_four_trainees_produce_four_distinct_named_pairings(h):
    data, supervisors, trainees, _ = _pairing_scenario(h, n_supervisors=4, n_trainees=4, fixed_supervisors=4)

    # CP-SAT scheduler
    cp_result = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)
    assert cp_result['status'] == 'candidate_feasible', cp_result
    cp_draft = apply(copy.deepcopy(data), cp_result)
    cp_check = evaluate(cp_draft)
    assert cp_check['valid'], cp_check['findings']
    cp_pairs = {p['person_id']: p.get('supervisor_person_id')
                for p in cp_draft['shifts'][0]['participants'] if p['person_id'] in trainees}
    assert len(cp_pairs) == 4
    assert set(cp_pairs.values()) == set(supervisors)

    # Greedy (basic) scheduler — even without an explicit spread_evenly rule
    greedy_result = greedy_generate(copy.deepcopy(data), 15)
    assert greedy_result['status'] == 'candidate_feasible', greedy_result
    greedy_draft = apply(copy.deepcopy(data), greedy_result)
    greedy_check = evaluate(greedy_draft)
    assert greedy_check['valid'], greedy_check['findings']
    greedy_pairs = {p['person_id']: p.get('supervisor_person_id')
                    for p in greedy_draft['shifts'][0]['participants'] if p['person_id'] in trainees}
    assert len(greedy_pairs) == 4
    assert set(greedy_pairs.values()) == set(supervisors)


def test_single_trainee_pairing_does_not_satisfy_other_three_supervisors_and_renders_named_shortfalls(h):
    data, supervisors, trainees, rule_id = _pairing_scenario(h, n_supervisors=4, n_trainees=4, fixed_supervisors=4)
    data['shifts'][0]['participants'].append({
        'id': _uid('assign', trainees[0]),
        'person_id': trainees[0],
        'start': START,
        'end': END,
        'participation': 'trainee',
        'supervisor_person_id': supervisors[0],
        'overtime': False,
    })

    check = evaluate(data)
    assert not check['valid']
    [gap] = [f for f in check['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == rule_id]
    assert gap['detail']['required'] == 4
    assert gap['detail']['available'] == 1
    assert gap['detail']['supervisor_shortfalls'] == {sup: 1 for sup in supervisors[1:]}
    assert len(gap['detail']['supervisor_shortfalls']) == 3

    # normalized_check must preserve pairing shortfall diagnostics
    normalized = normalized_check(check)
    [norm_gap] = [f for f in normalized['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == rule_id]
    assert norm_gap['detail']['supervisor_shortfalls'] == {sup: 1 for sup in supervisors[1:]}

    # fix_list must render named supervisor shortfall details instead of clearing fact_sentence
    summary = rota_summary(with_fix_list_context(check, data), data['shifts'])
    [cause] = [c for c in summary['fix_list']['causes'] if any(e.get('rule_id') == rule_id for e in c['evidence'])]
    assert 'Supervisor 1' not in cause['sentence']
    for label in ('Supervisor 2', 'Supervisor 3', 'Supervisor 4'):
        assert label in cause['sentence'], cause['sentence']
    assert 'short 1' in cause['sentence']
    assert [(row['display_name'], row['shortfall']) for row in cause['supervisor_shortfalls']] == [
        ('Supervisor 2', 1), ('Supervisor 3', 1), ('Supervisor 4', 1),
    ]
    [issue_ref] = [f for f in summary['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == rule_id]
    assert issue_ref['supervisor_shortfalls'] == {sup: 1 for sup in supervisors[1:]}


def test_insufficient_trainees_reports_exact_shortfall_without_falsely_crediting_other_supervisors(h):
    data, supervisors, trainees, rule_id = _pairing_scenario(h, n_supervisors=4, n_trainees=2, fixed_supervisors=4)
    for sup, trn in zip(supervisors[:2], trainees):
        data['shifts'][0]['participants'].append({
            'id': _uid('assign', trn),
            'person_id': trn,
            'start': START,
            'end': END,
            'participation': 'trainee',
            'supervisor_person_id': sup,
            'overtime': False,
        })

    check = evaluate(data)
    assert not check['valid']
    [gap] = [f for f in check['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == rule_id]
    assert gap['detail']['required'] == 4
    assert gap['detail']['available'] == 2
    assert gap['detail']['supervisor_shortfalls'] == {supervisors[2]: 1, supervisors[3]: 1}

    # Even if both trainees pile onto supervisor[0], supervisor[0] is capped at its own minimum (1):
    # available must be 1 (not 2!), and supervisors[1..3] remain short.
    piled = copy.deepcopy(data)
    for p in piled['shifts'][0]['participants']:
        if p['person_id'] in trainees:
            p['supervisor_person_id'] = supervisors[0]
    piled_check = evaluate(piled)
    [piled_gap] = [f for f in piled_check['findings']
                   if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == rule_id]
    assert piled_gap['detail']['required'] == 4
    assert piled_gap['detail']['available'] == 1
    assert piled_gap['detail']['supervisor_shortfalls'] == {sup: 1 for sup in supervisors[1:]}


def test_mutable_supervisor_pool_spreads_trainees_across_active_supervisors_before_opening_more(h):
    # 2 active fixed supervisors + 2 mutable supervisors in pool + 2 mutable trainees,
    # session requires at least 4 people total: trainees must pair across the 2 active supervisors
    # without opening extra unpaired supervisors.
    data, supervisors, trainees, _ = _pairing_scenario(
        h, n_supervisors=4, n_trainees=2, fixed_supervisors=2, session_min=4, session_max=6,
    )

    for name, solver in (('cp_sat', lambda d: cp_sat_generate(d, 15, workers=1, deterministic=True)),
                         ('greedy', lambda d: greedy_generate(d, 15))):
        result = solver(copy.deepcopy(data))
        assert result['status'] == 'candidate_feasible', (name, result)
        draft = apply(copy.deepcopy(data), result)
        check = evaluate(draft)
        assert check['valid'], (name, check['findings'])
        present_sups = [p['person_id'] for p in draft['shifts'][0]['participants'] if p['person_id'] in supervisors]
        paired_sups = [p.get('supervisor_person_id') for p in draft['shifts'][0]['participants']
                       if p['person_id'] in trainees]
        assert set(present_sups) == set(supervisors[:2]), (name, present_sups)
        assert set(paired_sups) == set(supervisors[:2]), (name, paired_sups)
