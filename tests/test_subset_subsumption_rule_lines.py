"""Regression coverage for strict logical subset subsumption in same-context rule lines (#5669)."""
import copy
import uuid
from datetime import datetime

from packages.domain import rule_lines
from packages.domain.conditions import active_rules, conditions_match, scope_tree, with_tags
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as bounded_generate
from packages.domain.validation import evaluate

from .test_rule_catalogue_api import approve, line, propose


def _setup_resident_and_icu(h, *, icu_people, resident_people=None, icu_dates=('2026-10-01', '2026-11-01')):
    """Configure synthetic Resident rank and ICU rotation type for the requested people."""
    resident_people = list(h.seed['people'][:2] if resident_people is None else resident_people)
    resident = h.configure('categories', {'name': 'Synthetic Resident', 'starts_on': '2026-01-01'})['record']
    for pid in resident_people:
        h.command('coordinator', 'membership.create', {
            'person_id': pid, 'category_id': resident['id'], 'starts_on': '2026-01-01',
        })
    programme = h.configure('programmes', {'name': 'Synthetic Programme', 'starts_on': '2026-01-01'})['record']
    for pid in resident_people:
        h.configure('programme_memberships', {
            'person_id': pid, 'programme_id': programme['id'],
            'starts_on': '2026-01-01', 'ends_on': '2027-01-01',
        })
    cohort = h.configure('cohorts', {
        'name': 'Synthetic Cohort', 'programme_id': programme['id'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01',
    })['record']
    icu = h.configure('rotation_types', {'name': 'Synthetic ICU', 'starts_on': '2026-01-01'})['record']
    rotations = {}
    for pid in icu_people:
        rotations[pid] = h.configure('rotations', {
            'person_id': pid, 'cohort_id': cohort['id'], 'rotation_type_id': icu['id'],
            'starts_on': icu_dates[0], 'ends_on': icu_dates[1],
        })['record']
    return resident, icu, rotations


def _who_all(*conditions):
    return {'match': 'all', 'conditions': list(conditions)}


def _cond(field, *values, op='any'):
    return {'field': field, 'op': op, 'values': list(values)}


def _month_workspace(h, days, *, people_for_shift):
    workspace = h.workspace(start='2026-10-01', end='2026-11-01')
    for day in days:
        workspace = h.shift(
            workspace,
            start=f'{day}T08:00:00+02:00',
            end=f'{day}T12:00:00+02:00',
            people=list(people_for_shift),
        )['workspace']
    return workspace


def _solve_both(data):
    cp_res = cp_sat_generate(copy.deepcopy(data), 5, feasibility_only=True)
    greedy_res = bounded_generate(copy.deepcopy(data), 5)
    return cp_res, greedy_res


def test_resident_and_icu_subset_outranks_resident_across_validator_solvers_and_explainer(h):
    """Resident (max 4/mo) + Resident ∧ ICU (max 6/mo): ICU resident gets cap 6; non-ICU resident stays capped at 4."""
    icu_resident, ward_resident = h.seed['people'][0], h.seed['people'][1]
    resident, icu, _ = _setup_resident_and_icu(h, icu_people=[icu_resident], resident_people=[icu_resident, ward_resident])

    broad = line(
        who=_who_all(_cond('category_ids', resident['id'])),
        numbers={'max': {'value': 4, 'level': 'mandatory'}},
    )
    narrow = line(
        who=_who_all(_cond('category_ids', resident['id']), _cond('rotation_type_ids', icu['id'])),
        numbers={'max': {'value': 6, 'level': 'mandatory'}},
    )

    checked = h.client('coordinator').post('/api/rules/catalogue/duties_per_month/check', json={'lines': [broad, narrow]})
    assert checked.status_code == 200, checked.text
    check_body = checked.json()
    assert check_body['issues'] == []
    assert not any(w['kind'] == 'both' for w in check_body['warnings']), check_body['warnings']
    assert check_body['line_replaces'] == {narrow['id']: [{'replaced_line_id': broad['id'], 'numbers': ['max']}]}
    assert check_body['relations'][narrow['id']]['overrides'] is True
    assert check_body['relations'][narrow['id']]['both_apply'] is False

    policy = approve(h, propose(h, 'duties_per_month', [broad, narrow])['record'])
    assert rule_lines.outranking_by_number(policy) == {(0, 'max'): [1]}
    assert rule_lines.both_apply(policy) == []

    # Explainer matrix (_people_table) shows cap 6 for the ICU resident and cap 4 for the ward resident.
    explained = h.get('coordinator', '/api/rules-explained?at=2026-10-10')
    table = explained['people_table']
    assert table is not None
    col = next(c['key'] for c in table['columns'] if policy['id'] in c['rule_ids'])
    resident_row = next(row for row in table['rows'] if row['kind'] == 'rank' and row['id'] == resident['id'])
    icu_row = next(row for row in table['rows'] if row['kind'] == 'person' and row['id'] == icu_resident and row['rank_id'] == resident['id'])
    ward_under_resident = [row for row in table['rows'] if row['kind'] == 'person' and row['id'] == ward_resident and row['rank_id'] == resident['id']]
    assert resident_row['cells'][col]['line_id'] == broad['id']
    assert icu_row['cells'][col]['line_id'] == narrow['id']
    assert not ward_under_resident or col not in ward_under_resident[0]['cells']

    # ICU resident working 5 duties in October: 0 findings, and CP-SAT + bounded-greedy fill all 5 open duties.
    five_days = ('2026-10-04', '2026-10-06', '2026-10-08', '2026-10-10', '2026-10-12')
    icu_ws = _month_workspace(h, five_days, people_for_shift=[icu_resident])
    snap = h.snapshot(icu_ws)
    before = copy.deepcopy(snap)
    result = evaluate(snap)
    assert snap == before  # domain evaluator never mutates caller snapshots
    assert not any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in result['findings']), result['findings']

    open_ws = _month_workspace(h, five_days, people_for_shift=[])
    open_icu = h.snapshot(open_ws)
    open_icu['eligibilities'] = [r for r in open_icu['eligibilities'] if r['person_id'] == icu_resident]
    cp_res, greedy_res = _solve_both(open_icu)
    assert cp_res['status'] == 'candidate_feasible' and len(cp_res['additions']) == 5, cp_res
    assert greedy_res['status'] == 'candidate_feasible' and len(greedy_res['additions']) == 5, greedy_res

    # Non-ICU resident working 5 duties in October: fails QUOTA_ABOVE_MAXIMUM, and solvers cannot fill all 5.
    ward_ws = _month_workspace(h, five_days, people_for_shift=[ward_resident])
    ward_result = evaluate(h.snapshot(ward_ws))
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['person_id'] == ward_resident for f in ward_result['findings'])

    open_ward = h.snapshot(open_ws)
    open_ward['eligibilities'] = [r for r in open_ward['eligibilities'] if r['person_id'] == ward_resident]
    cp_ward, greedy_ward = _solve_both(open_ward)
    assert cp_ward['status'] in {'requirements_conflict', 'candidate_with_gaps'}, cp_ward
    assert greedy_ward['status'] in {'requirements_conflict', 'candidate_with_gaps'}, greedy_ward


def test_person_and_icu_subset_outranks_person_line(h):
    """Dr A (max 4/mo) + Dr A ∧ ICU (max 2/mo): Dr A on ICU all month gets cap 2; off ICU gets cap 4."""
    dr_a = h.seed['people'][0]
    _, icu, rotations = _setup_resident_and_icu(h, icu_people=[dr_a], resident_people=[dr_a])

    broad = line(
        who=_who_all(_cond('person_ids', dr_a)),
        numbers={'max': {'value': 4, 'level': 'mandatory'}},
    )
    narrow = line(
        who=_who_all(_cond('person_ids', dr_a), _cond('rotation_type_ids', icu['id'])),
        numbers={'max': {'value': 2, 'level': 'mandatory'}},
    )
    policy = approve(h, propose(h, 'duties_per_month', [broad, narrow])['record'])
    assert rule_lines.outranking_by_number(policy) == {(0, 'max'): [1]}
    assert rule_lines.both_apply(policy) == []

    three_days = ('2026-10-04', '2026-10-06', '2026-10-08')
    ws = _month_workspace(h, three_days, people_for_shift=[dr_a])
    res_on_icu = evaluate(h.snapshot(ws))
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['person_id'] == dr_a for f in res_on_icu['findings'])

    # With only 2 duties on ICU: passes with 0 findings.
    two_days = ('2026-10-04', '2026-10-06')
    ws_two = _month_workspace(h, two_days, people_for_shift=[dr_a])
    res_two = evaluate(h.snapshot(ws_two))
    assert not any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in res_two['findings'])

    # Solvers refuse to fill 3 duties for Dr A while on ICU.
    open_ws = _month_workspace(h, three_days, people_for_shift=[])
    open_data = h.snapshot(open_ws)
    open_data['eligibilities'] = [r for r in open_data['eligibilities'] if r['person_id'] == dr_a]
    cp_res, greedy_res = _solve_both(open_data)
    assert cp_res['status'] in {'requirements_conflict', 'candidate_with_gaps'}, cp_res
    assert greedy_res['status'] in {'requirements_conflict', 'candidate_with_gaps'}, greedy_res

    # Control: when Dr A is not on ICU, 3 duties pass under Dr A (max 4/mo).
    off_icu = h.snapshot(ws)
    off_icu['rotations'] = [r for r in off_icu['rotations'] if r['id'] != rotations[dr_a]['id']]
    res_off_icu = evaluate(off_icu)
    assert not any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in res_off_icu['findings'])


def test_mid_month_rotation_change_cannot_split_tier2_subset_quota(h):
    """Resident (max 4/mo) + Resident ∧ ICU (max 4/mo): leaving ICU mid-month with 4+4=8 duties MUST fail."""
    dr_b = h.seed['people'][0]
    resident, icu, rotations = _setup_resident_and_icu(
        h, icu_people=[dr_b], resident_people=[dr_b], icu_dates=('2026-10-01', '2026-10-15'),
    )

    broad = line(
        who=_who_all(_cond('category_ids', resident['id'])),
        numbers={'max': {'value': 4, 'level': 'mandatory'}},
    )
    narrow = line(
        who=_who_all(_cond('category_ids', resident['id']), _cond('rotation_type_ids', icu['id'])),
        numbers={'max': {'value': 4, 'level': 'mandatory'}},
    )
    policy = approve(h, propose(h, 'duties_per_month', [broad, narrow])['record'])
    assert rule_lines.outranking_by_number(policy) == {(0, 'max'): [1]}
    assert rule_lines.both_apply(policy) == []

    # Verify the broad copy carries the whole-window anti-split guard.
    copies = active_rules([policy])
    broad_copy = next(c for c in copies if c['template_line']['id'] == broad['id'])
    assert broad_copy.get('_outrank_whole_window') is True

    eight_days = (
        '2026-10-04', '2026-10-06', '2026-10-08', '2026-10-10',
        '2026-10-16', '2026-10-18', '2026-10-20', '2026-10-22',
    )
    ws = _month_workspace(h, eight_days, people_for_shift=[dr_b])
    result = evaluate(h.snapshot(ws))
    rows = [r for r in result['quota_report']['rows'] if r['policy_id'] == policy['id']]
    assert sorted(r['actual'] for r in rows) == [4, 8], rows
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['person_id'] == dr_b for f in result['findings'])

    # Both solvers must refuse to assign all 8 duties.
    open_ws = _month_workspace(h, eight_days, people_for_shift=[])
    open_data = h.snapshot(open_ws)
    open_data['eligibilities'] = [r for r in open_data['eligibilities'] if r['person_id'] == dr_b]
    cp_res, greedy_res = _solve_both(open_data)
    assert cp_res['status'] in {'requirements_conflict', 'candidate_with_gaps'}, cp_res
    assert greedy_res['status'] in {'requirements_conflict', 'candidate_with_gaps'}, greedy_res

    # Control: full-month ICU with 4 duties passes cleanly.
    full_month = h.snapshot(ws)
    for rot in full_month['rotations']:
        if rot['id'] == rotations[dr_b]['id']:
            rot['ends_on'] = '2026-11-01'
    full_month['shifts'] = full_month['shifts'][:4]
    full_month['focus_ids'] = [s['id'] for s in full_month['shifts']]
    full_res = evaluate(full_month)
    assert not any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in full_res['findings'])


def test_incomparable_peers_still_both_apply_and_strictest_binds(h):
    """Resident vs Part-Time Tag and Resident vs ICU alone stay incomparable: both_apply reported, strictest binds."""
    person_id = h.seed['people'][0]
    resident, icu, _ = _setup_resident_and_icu(h, icu_people=[person_id], resident_people=[person_id])
    # Tag person as part_time
    p = next(x for x in h.get('admin', '/api/catalogues')['people'] if x['id'] == person_id)
    h.configure('people', {k: p[k] for k in ('display_name', 'active', 'title', 'short_code', 'colour')} | {'tags': ['part_time']},
                p['id'], p['revision'])

    # Case 1: Resident (max 4/mo) vs Part-Time Tag (max 2/mo)
    rank_line = line(who=_who_all(_cond('category_ids', resident['id'])), numbers={'max': {'value': 4, 'level': 'mandatory'}})
    tag_line = line(who=_who_all(_cond('tags', 'part_time')), numbers={'max': {'value': 2, 'level': 'mandatory'}})
    checked = h.client('coordinator').post('/api/rules/catalogue/duties_per_month/check', json={'lines': [rank_line, tag_line]}).json()
    assert any(w['kind'] == 'both' for w in checked['warnings']), checked['warnings']
    assert checked['line_replaces'] == {}

    policy = approve(h, propose(h, 'duties_per_month', [rank_line, tag_line], acknowledged=[rank_line['id'], tag_line['id']])['record'])
    assert rule_lines.outranking_by_number(policy) == {}
    assert rule_lines.both_apply(policy) == [(0, 1)]

    # Strictest (2) binds on 3 duties.
    ws = _month_workspace(h, ('2026-10-04', '2026-10-06', '2026-10-08'), people_for_shift=[person_id])
    res = evaluate(h.snapshot(ws))
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['person_id'] == person_id for f in res['findings'])

    # Case 2: Resident (max 4/mo) vs ICU Rotation alone (max 6/mo)
    icu_only = line(who=_who_all(_cond('rotation_type_ids', icu['id'])), numbers={'max': {'value': 6, 'level': 'mandatory'}})
    checked_icu = h.client('coordinator').post('/api/rules/catalogue/duties_per_month/check', json={'lines': [rank_line, icu_only]}).json()
    assert any(w['kind'] == 'both' for w in checked_icu['warnings']), checked_icu['warnings']
    assert checked_icu['line_replaces'] == {}


def test_safety_rules_never_outrank_even_under_strict_subset(h):
    """ALWAYS_MANDATORY_KINDS (rest_between_duties) never outrank even when Resident ∧ ICU ⊂ Resident."""
    person_id = h.seed['people'][0]
    resident, icu, _ = _setup_resident_and_icu(h, icu_people=[person_id], resident_people=[person_id])

    broad = line(
        who=_who_all(_cond('category_ids', resident['id'])),
        numbers={'min': {'value': 11, 'level': 'mandatory'}},
    )
    narrow = line(
        who=_who_all(_cond('category_ids', resident['id']), _cond('rotation_type_ids', icu['id'])),
        numbers={'min': {'value': 4, 'level': 'mandatory'}},
    )
    policy = approve(h, propose(h, 'rest_between_duties', [broad, narrow])['record'])
    assert rule_lines.outranking_by_number(policy) == {}
    assert rule_lines.both_apply(policy) == [(0, 1)]
    assert rule_lines.weaker_lines(policy, {broad['id']: {person_id}, narrow['id']: {person_id}}) == [(1, 0, ['min'])]

    # Two shifts only 6 hours apart: satisfies narrow (4h) but violates broad (11h) -> MUST fail!
    ws = h.workspace(start='2026-10-04', end='2026-10-11')
    ws = h.shift(ws, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[person_id])['workspace']
    ws = h.shift(ws, start='2026-10-05T18:00:00+02:00', end='2026-10-05T22:00:00+02:00', people=[person_id])['workspace']
    res = evaluate(h.snapshot(ws))
    assert any(f['code'] == 'MIN_REST' and f['severity'] == 'error' and f['detail']['required_hours'] == 11
               for f in res['findings']), res['findings']

    # CP-SAT refuses to assign the second shift when the first is fixed.
    data = h.snapshot(ws)
    earlier, later = sorted(data['shifts'], key=lambda s: s['start'])
    earlier['participants'][0]['fixed'] = True
    later['participants'] = []
    data['eligibilities'] = [r for r in data['eligibilities'] if r['person_id'] == person_id]
    cp_res = cp_sat_generate(data, 5, feasibility_only=True)
    assert cp_res['status'] in {'requirements_conflict', 'candidate_with_gaps'}, cp_res


def test_selector_edge_cases_or_negation_tags_and_blank_inheritance():
    """Soundness on match='any', op='none', _who_group tags, and blank-number / blank-strength inheritance."""
    res, icu, p1, tag_a, tag_b = (str(uuid.uuid4()) for _ in range(5))

    def made(*lines, entry='duties_per_month'):
        return {
            'id': 'rule', 'name': entry, 'kind': 'catalogue', 'status': 'active', 'active': True,
            'department_id': 'd', 'revision': 1, 'starts_on': '2026-01-01', 'ends_on': None,
            'definition': {'rule': {'kind': 'catalogue', 'id': entry, 'settings': {}, 'lines': list(lines)}},
        }

    # 1. match='any' (Resident OR ICU) is NOT a subset of Resident, nor vice versa.
    or_policy = made(
        line(who=_who_all(_cond('category_ids', res)), numbers={'max': {'value': 4, 'level': 'mandatory'}}),
        line(who={'match': 'any', 'conditions': [_cond('category_ids', res), _cond('rotation_type_ids', icu)]},
             numbers={'max': {'value': 6, 'level': 'mandatory'}}),
        entry='duties_per_week',
    )
    assert rule_lines.outranking_by_number(or_policy) == {}
    assert rule_lines.both_apply(or_policy) == [(0, 1)]

    # 2. op='none' (NOT ICU) is fail-closed: neither subsumes Resident.
    neg_policy = made(
        line(who=_who_all(_cond('category_ids', res)), numbers={'max': {'value': 4, 'level': 'mandatory'}}),
        line(who=_who_all(_cond('rotation_type_ids', icu, op='none')), numbers={'max': {'value': 6, 'level': 'mandatory'}}),
        entry='duties_per_week',
    )
    assert rule_lines.outranking_by_number(neg_policy) == {}
    assert rule_lines.both_apply(neg_policy) == [(0, 1)]

    # 3. Distinct _who_group person tags whose current members happen to overlap/nest do NOT subsume each other,
    #    whereas TagA ∧ ICU DOES subsume TagA, and Resident ∧ TagA DOES subsume both Resident and TagA.
    tag_policy = made(
        line(who=_who_all(_cond('person_ids', tag_a)), numbers={'max': {'value': 4, 'level': 'mandatory'}}),
        line(who=_who_all(_cond('person_ids', tag_b)), numbers={'max': {'value': 6, 'level': 'mandatory'}}),
        line(who=_who_all(_cond('person_ids', tag_a), _cond('rotation_type_ids', icu)), numbers={'max': {'value': 5, 'level': 'mandatory'}}),
        line(who=_who_all(_cond('category_ids', res)), numbers={'max': {'value': 3, 'level': 'mandatory'}}),
        line(who=_who_all(_cond('category_ids', res), _cond('person_ids', tag_a)), numbers={'max': {'value': 7, 'level': 'mandatory'}}),
        entry='duties_per_week',
    )
    tagged = with_tags({
        'tags': {
            tag_a: {'name': 'TeamA', 'members': {'people': [p1]}},
            tag_b: {'name': 'TeamB', 'members': {'people': [p1]}},
        },
        'people': {p1: {}},
        'policies': [tag_policy],
    })['policies'][0]
    assert rule_lines.outranking_by_number(tagged) == {(0, 'max'): [2, 4], (3, 'max'): [4]}
    assert (0, 1) in rule_lines.both_apply(tagged)
    assert (0, 2) not in rule_lines.both_apply(tagged)
    assert (0, 4) not in rule_lines.both_apply(tagged)
    assert (3, 4) not in rule_lines.both_apply(tagged)

    # 4. Blank-number inheritance: Resident (min 2, max 4) + Resident ∧ ICU (max 6) inherits min 2 from Resident
    #    even when Everyone (min 1, max 4) is also present.
    l_all = line(numbers={'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 4, 'level': 'mandatory'}},
                 starts_on='2026-10-01', ends_on='2026-11-01')
    l_res = line(who=_who_all(_cond('category_ids', res)),
                 numbers={'min': {'value': 2, 'level': 'mandatory'}, 'max': {'value': 4, 'level': 'mandatory'}},
                 starts_on='2026-10-01', ends_on='2026-11-01')
    l_icu = line(who=_who_all(_cond('category_ids', res), _cond('rotation_type_ids', icu)),
                 numbers={'max': {'value': 6, 'level': 'mandatory'}},
                 starts_on='2026-10-01', ends_on='2026-11-01')
    inherit_policy = made(l_all, l_res, l_icu)
    got = rule_lines.inherited(inherit_policy, {l_all['id']: {p1}, l_res['id']: {p1}, l_icu['id']: {p1}})
    assert got[l_icu['id']]['min']['value'] == 2
    assert got[l_icu['id']]['min']['from'] == l_res['id']

    # 5. Blank-strength inheritance across same-tier subset chain:
    #    Resident (mandatory) -> Resident ∧ ICU (high) -> Resident ∧ ICU ∧ night tag (blank level -> inherits high).
    s_res = line(who=_who_all(_cond('category_ids', res)), numbers={'max': {'value': 4, 'level': 'mandatory'}})
    s_icu = line(who=_who_all(_cond('category_ids', res), _cond('rotation_type_ids', icu)),
                 numbers={'max': {'value': 6, 'level': 'high'}})
    s_night = line(who=_who_all(_cond('category_ids', res), _cond('rotation_type_ids', icu), _cond('tags', 'night')),
                   numbers={'max': {'value': 7, 'level': None}})
    strength_policy = made(s_res, s_icu, s_night, entry='duties_per_week')
    copies = active_rules([strength_policy])
    night_copies = [c for c in copies if c['template_line']['id'] == s_night['id']]
    assert {c['definition']['severity'] for c in night_copies} == {'mandatory', 'advisory'}
    cohort_id = str(uuid.uuid4())
    data = {
        'organisation': {'timezone': 'UTC', 'week_start': 0},
        'people': {p1: {'active': True, 'tags': ['night']}},
        'categories': {res: {'active': True, 'starts_on': '2026-01-01', 'ends_on': None}},
        'cohorts': {cohort_id: {'active': True, 'starts_on': '2026-01-01', 'ends_on': None}},
        'memberships': [{'person_id': p1, 'department_id': 'd', 'category_id': res, 'starts_on': '2026-01-01', 'ends_on': None}],
        'rotations': [{'person_id': p1, 'department_id': 'd', 'cohort_id': cohort_id, 'rotation_type_id': icu,
                       'department_available': True, 'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}],
        'rotation_types': {icu: {'active': True, 'starts_on': '2026-01-01', 'ends_on': None}},
        'policies': copies,
    }
    a = datetime.fromisoformat('2026-10-05T08:00:00+00:00')
    b = datetime.fromisoformat('2026-10-05T12:00:00+00:00')
    matched_levels = [
        (c['definition']['severity'], c['definition']['strength'])
        for c in night_copies
        if conditions_match(data, scope_tree(c['definition']['scope']), p1, None, a, b)
    ]
    assert matched_levels == [('advisory', 'high')], matched_levels


def test_line_relations_compares_same_tier_and_lower_tier_candidates_uniformly():
    """Regression: line_relations(_include_subsumption=True) must compare cross-tier and same-tier
    broader candidates without raising TypeError when reason/where/settings tie."""
    res, icu, p_a, p_b = (str(uuid.uuid4()) for _ in range(4))

    def made(*lines, entry='duties_per_week'):
        return {
            'id': 'rule', 'name': entry, 'kind': 'catalogue', 'status': 'active', 'active': True,
            'department_id': 'd', 'revision': 1, 'starts_on': '2026-01-01', 'ends_on': None,
            'definition': {'rule': {'kind': 'catalogue', 'id': entry, 'settings': {}, 'lines': list(lines)}},
        }

    # Exact shape from test_only_this_hint_reads_every_day_and_only_when_two_lines_could_cover:
    # tier-2 category line + tier-3 shared person line vs tier-3 narrower person line with different weekdays.
    by_rank = line(who=_who_all(_cond('category_ids', res)), numbers={'max': {'value': 2, 'level': 'mandatory'}})
    both_people = line(who=_who_all(_cond('person_ids', p_a, p_b)), numbers={'max': {'value': 4, 'level': 'mandatory'}})
    one_person = line(who=_who_all(_cond('person_ids', p_b)), weekdays=[0, 1], numbers={'max': {'value': 5, 'level': 'mandatory'}})
    would = {by_rank['id']: {p_a, p_b}, both_people['id']: {p_a, p_b}, one_person['id']: {p_b}}

    for ordered, expected_line_no in (
        ([by_rank, both_people, one_person], 2),
        ([both_people, by_rank, one_person], 1),
    ):
        policy = made(*ordered)
        rel = rule_lines.line_relations(policy, would, _include_subsumption=True)[one_person['id']]
        assert rel['line_id'] == both_people['id']
        assert rel['line_no'] == expected_line_no
        assert rel['reason'] == 'where_differs'
        assert rel['overrides'] is False

        # Default (without _include_subsumption) keeps cross-tier-only parity with pairwise_relations.
        cross_only = rule_lines.line_relations(policy, would)[one_person['id']]
        assert cross_only['line_id'] == by_rank['id']
        assert cross_only['reason'] == 'where_differs'

    # Same-tier chain alongside an everyone line: nearest superset wins with _include_subsumption=True.
    everyone = line(numbers={'max': {'value': 2, 'level': 'mandatory'}})
    resident = line(who=_who_all(_cond('category_ids', res)), numbers={'max': {'value': 4, 'level': 'mandatory'}})
    res_icu = line(who=_who_all(_cond('category_ids', res), _cond('rotation_type_ids', icu)),
                   numbers={'max': {'value': 6, 'level': 'mandatory'}})
    res_icu_night = line(
        who=_who_all(_cond('category_ids', res), _cond('rotation_type_ids', icu), _cond('tags', 'night')),
        numbers={'max': {'value': 7, 'level': 'mandatory'}},
    )
    chain_policy = made(everyone, resident, res_icu, res_icu_night)
    chain_would = {row['id']: {p_a} for row in (everyone, resident, res_icu, res_icu_night)}
    rel_sub = rule_lines.line_relations(chain_policy, chain_would, _include_subsumption=True)
    assert rel_sub[res_icu_night['id']]['line_id'] == res_icu['id']
    assert rel_sub[res_icu_night['id']]['overrides'] is True
    assert rel_sub[res_icu['id']]['line_id'] == resident['id']
    assert rel_sub[res_icu['id']]['overrides'] is True
    rel_cross = rule_lines.line_relations(chain_policy, chain_would)
    assert rel_cross[res_icu_night['id']]['line_id'] == everyone['id']
