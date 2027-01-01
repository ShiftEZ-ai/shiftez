"""Byte-identical parity, immutability, effective-date safety, and hoisted work guards for Issue #4731."""
from collections import Counter
import copy
from datetime import datetime, timedelta
import gc
from zoneinfo import ZoneInfo

import pytest

from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain import conditions, finding_causes, leadership, score, validation
from packages.domain.rota_summary import rota_summary
from tests.fact_guard import facts_stay_fixed
from tests.golden_checks import place
from tests.test_validation_evaluate_parity import without_answers
from tests.test_validation_score_wave2_equivalence import _id, _rich_department


def _assert_full_parity(data, monkeypatch, *, session_parts=False):
    """Compare optimized evaluate() + rota_summary() + schedule_score() byte-for-byte against uncached reference."""
    before = copy.deepcopy(data)
    with facts_stay_fixed() as guarded:
        checked = validation.evaluate(data, explain_findings=True, session_parts=session_parts)
    assert guarded, 'EvaluationSnapshot and bound caches must be exercised under facts_stay_fixed()'
    assert data == before and list(data) == list(before)

    checked_summary = rota_summary(checked, compact=True)
    checked_score = score.schedule_score(data, checked)

    with monkeypatch.context() as patch:
        without_answers(patch)
        reference = validation.evaluate(data, explain_findings=True, session_parts=session_parts)
    ref_summary = rota_summary(reference, compact=True)
    ref_score = score.schedule_score(data, reference)

    assert repr(checked) == repr(reference)
    assert repr(checked_summary) == repr(ref_summary)
    assert repr(checked_score) == repr(ref_score)
    return checked


def _multi_clinic_department(*, n_people=24, n_days=14, n_clinics=4, timezone='UTC', start_day='2026-10-01'):
    """Synthetic multi-clinic department with workload lines, leads, restrictions, skills, programmes, and rotations."""
    data = _rich_department(n_people=n_people, n_days=n_days, shifts_per_day=n_clinics)
    data['organisation']['timezone'] = timezone
    zone = ZoneInfo(timezone)
    base_date = datetime.fromisoformat(f'{start_day}T00:00:00').date()
    end_date = base_date + timedelta(days=n_days)
    data['workspace']['starts_on'] = base_date.isoformat()
    data['workspace']['ends_on'] = end_date.isoformat()

    dept = data['workspace']['department_id']
    people = sorted(data['people'])
    base_service = next(iter(data['services']))
    base_location = next(iter(data['locations']))
    base_type = next(iter(data['types']))

    # Create n_clinics distinct services + parent/child locations + 2 duty types (early, late).
    services = []
    locations = []
    wing = _id('4731:wing')
    data['locations'][wing] = {**data['locations'][base_location], 'id': wing, 'name': 'Wing', 'parent_id': None}
    for k in range(n_clinics):
        sid = _id(f'4731:clinic-{k}')
        data['services'][sid] = {**data['services'][base_service], 'id': sid, 'name': f'Clinic {k}'}
        services.append(sid)
        lid = _id(f'4731:room-{k}')
        data['locations'][lid] = {**data['locations'][base_location], 'id': lid, 'name': f'Room {k}', 'parent_id': wing}
        locations.append(lid)

    early_type = _id('4731:early')
    late_type = _id('4731:late')
    base_def = TypeDefinition.model_validate({'requirements': [{'minimum': 1, 'maximum': 3}]}).model_dump(mode='json')
    data['types'][early_type] = {**copy.deepcopy(data['types'][base_type]), 'id': early_type, 'name': 'Early', 'definition': copy.deepcopy(base_def)}
    data['types'][late_type] = {**copy.deepcopy(data['types'][base_type]), 'id': late_type, 'name': 'Late', 'definition': copy.deepcopy(base_def)}

    # Ranks, skills, programmes, cohorts, rotation types.
    consultant = _id('4731:consultant')
    resident = _id('4731:resident')
    data['categories'][consultant] = {'id': consultant, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    data['categories'][resident] = {'id': resident, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}

    skill_a = _id('4731:skill-a')
    data['capabilities'][skill_a] = {'id': skill_a, 'name': 'Skill A', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}

    prog_a = _id('4731:prog-a')
    cohort_a = _id('4731:cohort-a')
    rot_a = _id('4731:rot-a')
    data['programmes'] = {prog_a: {'id': prog_a, 'name': 'Prog A', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}}
    data['cohorts'] = {cohort_a: {'id': cohort_a, 'name': 'Cohort A', 'programme_id': prog_a, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}}
    data['rotation_types'] = {rot_a: {'id': rot_a, 'name': 'Rot A', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}}

    data['memberships'] = []
    data['eligibilities'] = []
    data['grants'] = []
    data['programme_memberships'] = []
    data['rotations'] = []
    data['availability'] = []

    for idx, pid in enumerate(people):
        home_clinic = services[idx % n_clinics]
        rank = consultant if idx % 3 == 0 else resident
        data['memberships'].append({
            'id': _id(f'4731:mem:{pid}'), 'person_id': pid, 'department_id': dept,
            'category_id': rank, 'starts_on': '2020-01-01', 'ends_on': None,
        })
        data['eligibilities'].append({
            'id': _id(f'4731:elig:{pid}'), 'person_id': pid, 'service_id': home_clinic,
            'starts_on': '2020-01-01', 'ends_on': None,
        })
        if idx % 2 == 0:
            data['grants'].append({
                'id': _id(f'4731:grant:{pid}'), 'person_id': pid, 'department_id': dept,
                'capability_id': skill_a, 'service_id': home_clinic,
                'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False,
            })
        if idx % 4 == 1:
            data['programme_memberships'].append({
                'id': _id(f'4731:pm:{pid}'), 'person_id': pid, 'department_id': dept,
                'programme_id': prog_a, 'starts_on': '2020-01-01', 'ends_on': '2027-01-01',
            })
            data['rotations'].append({
                'id': _id(f'4731:rot:{pid}'), 'person_id': pid, 'department_id': dept,
                'cohort_id': cohort_a, 'rotation_type_id': rot_a, 'service_id': home_clinic,
                'starts_on': '2020-01-01', 'ends_on': '2027-01-01', 'department_available': True,
            })
        if idx % 5 == 0:
            data['people'][pid]['tags'] = ['teaching-group']

    # Build shifts: 2 shifts per clinic per day (early 08:00-12:00, late 13:00-17:00).
    base_shift = copy.deepcopy(data['shifts'][0])
    shifts = []
    for day_offset in range(n_days):
        day = base_date + timedelta(days=day_offset)
        for k in range(n_clinics):
            for slot_name, tid, h0, h1 in (('early', early_type, 8, 12), ('late', late_type, 13, 17)):
                sid = _id(f'4731:shift:{day_offset}:{k}:{slot_name}')
                a = datetime(day.year, day.month, day.day, h0, 0, tzinfo=zone)
                b = datetime(day.year, day.month, day.day, h1, 0, tzinfo=zone)
                shifts.append({
                    **copy.deepcopy(base_shift),
                    'id': sid, 'workspace_id': data['workspace']['id'],
                    'assignment_type_id': tid, 'type_revision': data['types'][tid]['revision'],
                    'type_snapshot': copy.deepcopy(data['types'][tid]),
                    'location_id': locations[k], 'service_ids': [services[k]],
                    'start': a.isoformat(), 'end': b.isoformat(),
                    'locked': False, 'cancelled': False, 'closed': False,
                    'attributes': {}, 'participants': [],
                })
    data['shifts'] = shifts
    data['focus_ids'] = [s['id'] for s in shifts]

    # Build policies: per-clinic workload limits (with flat programme_id/rotation_type_id + category_ids + overrides),
    # team lead requirements, weekday-restricted protection, shape rules, and cover minima.
    policies = []

    def add_policy(key, name, rule, scope, *, severity='mandatory', starts_on='2020-01-01', ends_on=None, overrides=None):
        defn = {'rule': rule, 'scope': scope, 'severity': severity}
        if overrides:
            defn['overrides'] = overrides
        validated = PolicyDefinition.model_validate(defn).model_dump(mode='json')
        pid = _id(f'4731:pol:{key}')
        policies.append({
            'id': pid, 'name': name, 'kind': rule['kind'], 'department_id': dept,
            'status': 'active', 'active': True, 'revision': 1,
            'starts_on': starts_on, 'ends_on': ends_on, 'definition': validated,
        })
        return pid

    for k, clinic_id in enumerate(services):
        base_id = add_policy(f'wl-base-{k}', f'Clinic {k} weekly cap',
                             {'kind': 'max_duties', 'maximum': 6, 'window': 'week'},
                             {'service_ids': [clinic_id]}, severity='advisory')
        add_policy(f'wl-res-{k}', f'Clinic {k} resident cap',
                   {'kind': 'max_duties', 'maximum': 4, 'window': 'week'},
                   {'service_ids': [clinic_id], 'category_ids': [resident]},
                   severity='advisory', overrides=[base_id])
        add_policy(f'wl-prog-{k}', f'Clinic {k} programme cap',
                   {'kind': 'max_duties', 'maximum': 5, 'window': 'week'},
                   {'service_ids': [clinic_id], 'programme_id': prog_a},
                   severity='advisory', overrides=[base_id])
        add_policy(f'wl-rot-{k}', f'Clinic {k} rotation cap',
                   {'kind': 'max_duties', 'maximum': 5, 'window': 'week'},
                   {'service_ids': [clinic_id], 'rotation_type_id': rot_a},
                   severity='advisory', overrides=[base_id])
        add_policy(f'lead-{k}', f'Clinic {k} team lead',
                   {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty'},
                   {'service_ids': [clinic_id], 'assignment_type_id': early_type, 'category_ids': [consultant]})
        add_policy(f'cover-{k}', f'Clinic {k} minimum cover',
                   {'kind': 'minimum_cover', 'minimum': 1},
                   {'service_ids': [clinic_id]})
        add_policy(f'skill-cover-{k}', f'Clinic {k} skill cover',
                   {'kind': 'minimum_cover', 'minimum': 1},
                   {'service_ids': [clinic_id], 'conditions': {'conditions': [
                       {'field': 'capability_ids', 'op': 'any', 'values': [skill_a]}]}})

    # Wednesday-only morning restriction for tagged learners at Wing.
    add_policy('wed-teaching', 'Protected Wednesday teaching',
               {'kind': 'restriction', 'weekdays': [2], 'start_time': '08:00', 'end_time': '12:00'},
               {'location_id': wing, 'conditions': {'conditions': [
                   {'field': 'tags', 'op': 'any', 'values': ['teaching-group']}]}})

    # Named-person shape rules (days in a row + duty alternation).
    add_policy('shape-run', 'Max run',
               {'kind': 'run_length', 'maximum': 3},
               {'person_ids': [people[0]]}, severity='advisory')
    add_policy('shape-alt', 'Duty alternation',
               {'kind': 'duty_alternation', 'alternation_unit': 'day'},
               {'person_ids': people[:2], 'assignment_type_id': early_type}, severity='advisory')

    data['policies'] = policies
    return data, {
        'services': services, 'locations': locations, 'people': people,
        'consultant': consultant, 'resident': resident, 'skill_a': skill_a,
        'prog_a': prog_a, 'cohort_a': cohort_a, 'rot_a': rot_a,
        'early_type': early_type, 'late_type': late_type,
        'base_date': base_date, 'zone': zone,
    }


def test_ordinary_and_high_breach_rotas_match_reference_and_cut_repeated_work(monkeypatch):
    """Both ordinary and high-breach multi-clinic rotas match the uncached reference byte-for-byte with hoisted work."""
    data, meta = _multi_clinic_department(n_people=24, n_days=14, n_clinics=4)
    services, people = meta['services'], meta['people']

    # Ordinary draft: assign each shift to eligible people from that clinic.
    ordinary = copy.deepcopy(data)
    by_clinic = {cid: [p for i, p in enumerate(people) if services[i % len(services)] == cid] for cid in services}
    for idx, shift in enumerate(ordinary['shifts']):
        cid = shift['service_ids'][0]
        pool = by_clinic[cid]
        pick = pool[idx % len(pool)]
        place(ordinary, shift['id'], [pick])

    # High-breach draft: assign 2 people round-robin across all clinics -> ~75% NOT_ELIGIBLE + many gaps/leads.
    high_breach = copy.deepcopy(data)
    turn = 0
    for shift in high_breach['shifts']:
        place(high_breach, shift['id'], [people[turn % len(people)], people[(turn + 1) % len(people)]])
        turn += 2

    # 1. Exact byte-for-bit parity (findings, causes, Fix list, score) + mutation guard on both drafts.
    checked_ord = _assert_full_parity(ordinary, monkeypatch, session_parts=True)
    checked_hb = _assert_full_parity(high_breach, monkeypatch, session_parts=True)
    hb_codes = Counter(f['code'] for f in checked_hb['findings'])
    assert hb_codes['NOT_ELIGIBLE'] >= 100
    assert hb_codes['LEAD_GAP'] >= 20
    assert hb_codes['SCOPED_COVERAGE_GAP'] >= 20
    assert checked_ord['coverage'] and checked_hb['coverage']

    # 2. Deterministic work-reduction guards:
    # (a) active_rules runs only once per evaluate();
    # (b) qualification_failures is NOT recomputed per NOT_ELIGIBLE finding (reuses _qualification_failures_cache);
    # (c) scope_segments is hoisted per (scope, person, relevant_setup, interval) rather than per shift;
    # (d) FindingCauses.leave_classification caches approved_leave_duty_ids per person.
    counts = Counter()
    orig_active = conditions.active_rules
    orig_qf = validation.qualification_failures
    orig_seg = conditions.scope_segments
    orig_leave = finding_causes.approved_leave_duty_ids

    def count_active(*args, **kwargs):
        counts['active_rules'] += 1
        return orig_active(*args, **kwargs)

    def count_qf(*args, **kwargs):
        counts['qualification_failures'] += 1
        return orig_qf(*args, **kwargs)

    def count_seg(*args, **kwargs):
        counts['scope_segments'] += 1
        return orig_seg(*args, **kwargs)

    def count_leave(*args, **kwargs):
        counts['approved_leave_duty_ids'] += 1
        return orig_leave(*args, **kwargs)

    # Add an approved leave row so leave_classification is exercised across multiple UNAVAILABLE findings.
    hb_with_leave = copy.deepcopy(high_breach)
    leave_pid = people[0]
    first_day = meta['base_date']
    hb_with_leave['availability'].append({
        'id': _id('4731:leave:0'), 'person_id': leave_pid, 'kind': 'approved_leave',
        'start': datetime(first_day.year, first_day.month, first_day.day, 0, 0, tzinfo=meta['zone']).isoformat(),
        'end': datetime(first_day.year, first_day.month, first_day.day + 10, 0, 0, tzinfo=meta['zone']).isoformat(),
    })

    with monkeypatch.context() as patch:
        patch.setattr(conditions, 'active_rules', count_active)
        patch.setattr(validation, 'active_rules', count_active)
        patch.setattr(validation, 'qualification_failures', count_qf)
        patch.setattr(conditions, 'scope_segments', count_seg)
        patch.setattr(finding_causes, 'approved_leave_duty_ids', count_leave)
        res = validation.evaluate(hb_with_leave, explain_findings=True)

    assert res['findings']
    # active_rules runs at evaluate() entry and at most once more for fairness.balance_goals (overrides=False);
    # recurrence/quotas/leadership reuse _active_policies instead of re-expanding 10+ times.
    assert counts['active_rules'] <= 2, counts
    # Each (person, clinic) qualification is computed at most once across all 14 days (24 * 4 = 96),
    # never re-run per NOT_ELIGIBLE finding (~160+ findings across 112 shifts).
    assert 0 < counts['qualification_failures'] <= len(people) * len(services), counts
    # approved_leave_duty_ids is computed at most once per person with an UNAVAILABLE finding.
    unavail_people = {f['person_id'] for f in res['findings'] if f['code'] == 'UNAVAILABLE'}
    assert unavail_people and counts['approved_leave_duty_ids'] <= len(unavail_people), counts
    # Hoisting keeps scope_segments far below naive (policies * assignments) evaluation.
    total_assignments = sum(len(s['participants']) for s in hb_with_leave['shifts'])
    assert counts['scope_segments'] < total_assignments * 6, (counts, total_assignments)


def test_effective_dated_mid_rota_changes_midnight_duties_and_dst_never_miscache(monkeypatch):
    """Mid-rota rank, clinic-skill, programme, rotation, tag, leave, rule-date, midnight, and DST edges stay exact."""
    # Start across Europe/London autumn clock-change weekend (2026-10-25 is fall-back Sunday).
    data, meta = _multi_clinic_department(
        n_people=12, n_days=10, n_clinics=3, timezone='Europe/London', start_day='2026-10-20',
    )
    people, services, locations = meta['people'], meta['services'], meta['locations']
    zone, base_date = meta['zone'], meta['base_date']
    cutover = (base_date + timedelta(days=5)).isoformat()  # 2026-10-25 (DST transition day!)
    dept = data['workspace']['department_id']

    # 1. Mid-rota rank promotion for people[1]: resident until cutover, consultant from cutover onward.
    for row in data['memberships']:
        if row['person_id'] == people[1]:
            row['ends_on'] = cutover
    data['memberships'].append({
        'id': _id('4731:mid:rank'), 'person_id': people[1], 'department_id': dept,
        'category_id': meta['consultant'], 'starts_on': cutover, 'ends_on': None,
    })

    # 2. Mid-rota clinic-specific skill grant for people[2]: only at clinic 0 before cutover, only at clinic 1 after.
    data['grants'] = [g for g in data['grants'] if g['person_id'] != people[2]]
    data['grants'].extend([
        {'id': _id('4731:mid:grant0'), 'person_id': people[2], 'department_id': dept,
         'capability_id': meta['skill_a'], 'service_id': services[0],
         'starts_on': '2020-01-01', 'ends_on': cutover, 'revoked': False},
        {'id': _id('4731:mid:grant1'), 'person_id': people[2], 'department_id': dept,
         'capability_id': meta['skill_a'], 'service_id': services[1],
         'starts_on': cutover, 'ends_on': None, 'revoked': False},
    ])

    # 3. Mid-rota programme & rotation end for people[5], and away rotation for people[3] after cutover.
    for row in data['programme_memberships']:
        if row['person_id'] == people[5]:
            row['ends_on'] = cutover
    for row in data['rotations']:
        if row['person_id'] == people[5]:
            row['ends_on'] = cutover
    data['rotations'].append({
        'id': _id('4731:mid:away'), 'person_id': people[3], 'department_id': dept,
        'cohort_id': meta['cohort_a'], 'rotation_type_id': meta['rot_a'], 'service_id': services[0],
        'starts_on': cutover, 'ends_on': '2027-01-01', 'department_available': False,
    })

    # 4. Mid-rota effective-dated overriding policy (tests selector-source boundary s_points!).
    base_pol = next(p for p in data['policies'] if p['name'] == 'Clinic 0 weekly cap')
    override_def = PolicyDefinition.model_validate({
        'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
        'scope': {'service_ids': [services[0]], 'category_ids': [meta['consultant']]},
        'severity': 'advisory',
        'overrides': [base_pol['id']],
    }).model_dump(mode='json')
    data['policies'].append({
        'id': _id('4731:mid:override'), 'name': 'Mid-rota consultant cap', 'kind': 'max_duties',
        'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
        'starts_on': cutover, 'ends_on': None, 'definition': override_def,
    })

    # 5. Add a midnight-spanning duty crossing the exact cutover / DST boundary (2026-10-24 22:00 -> 2026-10-25 06:00).
    overnight_start = datetime(2026, 10, 24, 22, 0, tzinfo=zone)
    overnight_end = datetime(2026, 10, 25, 6, 0, tzinfo=zone)
    overnight_id = _id('4731:shift:overnight-dst')
    data['shifts'].append({
        **copy.deepcopy(data['shifts'][0]),
        'id': overnight_id, 'workspace_id': data['workspace']['id'],
        'assignment_type_id': meta['early_type'], 'type_revision': data['types'][meta['early_type']]['revision'],
        'type_snapshot': copy.deepcopy(data['types'][meta['early_type']]),
        'location_id': locations[0], 'service_ids': [services[0]],
        'start': overnight_start.isoformat(), 'end': overnight_end.isoformat(),
        'locked': False, 'cancelled': False, 'closed': False,
        'attributes': {}, 'participants': [],
    })
    data['focus_ids'].append(overnight_id)

    # 6. Populate multi-shift days + midnight-spanning duty + approved leave overlapping one shift.
    for idx, shift in enumerate(data['shifts']):
        if shift['id'] == overnight_id:
            place(data, shift['id'], [people[1], people[2]])
        else:
            p_a = people[idx % len(people)]
            p_b = people[(idx + 3) % len(people)]
            place(data, shift['id'], [p_a, p_b])
    data['availability'].append({
        'id': _id('4731:mid:leave'), 'person_id': people[0], 'kind': 'approved_leave',
        'start': datetime(2026, 10, 25, 0, 0, tzinfo=zone).isoformat(),
        'end': datetime(2026, 10, 27, 0, 0, tzinfo=zone).isoformat(),
    })

    checked = _assert_full_parity(data, monkeypatch, session_parts=True)
    codes = {f['code'] for f in checked['findings']}
    assert {'NOT_ELIGIBLE', 'EXTERNAL_ROTATION', 'UNAVAILABLE', 'LEAD_GAP', 'MAX_DUTIES'} <= codes


def test_zero_lingering_evaluation_snapshots_after_evaluate():
    """All hoisted caches live on ephemeral EvaluationSnapshot/local dicts and are freed when evaluate() returns."""
    data, meta = _multi_clinic_department(n_people=12, n_days=7, n_clinics=3)
    for idx, shift in enumerate(data['shifts']):
        place(data, shift['id'], [meta['people'][idx % len(meta['people'])]])

    validation.evaluate(data, explain_findings=True)  # Warm imports/constants first.

    def lingering():
        return [obj for obj in gc.get_objects() if type(obj) is conditions.EvaluationSnapshot]

    gc.collect()
    gc.disable()
    try:
        assert not lingering()
        result = validation.evaluate(data, explain_findings=True)
        assert result['findings']
        assert not lingering()
    finally:
        gc.enable()


@pytest.mark.parametrize('canonical_invalid', [False, True], ids=['snapshot_only', 'canonical'])
def test_invalid_type_definition_validation_error_does_not_leak_evaluation_snapshot(canonical_invalid):
    """Caching TypeDefinition validation errors must not retain ValidationError tracebacks or EvaluationSnapshot."""
    data, _ = _multi_clinic_department(n_people=6, n_days=2, n_clinics=1)
    cap_id = '00000000-0000-0000-0000-000000000001'
    shifts = data['shifts'][:2]
    data['shifts'] = shifts
    data['focus_ids'] = [s['id'] for s in shifts]
    bad_def = copy.deepcopy(shifts[0]['type_snapshot']['definition'])
    bad_def['requirements'][0]['capabilities'] = [{'capability_id': cap_id, 'minimum': 1}]
    bad_def['requirements'][0]['distinct_capability_seats'] = True
    for shift in shifts:
        shift['type_snapshot']['definition'] = bad_def
    if canonical_invalid:
        data['types'][shifts[0]['assignment_type_id']]['definition'] = bad_def

    def lingering():
        return [obj for obj in gc.get_objects() if type(obj) is conditions.EvaluationSnapshot]

    gc.collect()
    assert not lingering()
    checked = validation.evaluate(data, explain_findings=False)
    invalid = [f for f in checked['findings'] if f['code'] == 'CUSTOM_FIELD_INVALID']
    assert len(invalid) == 2
    assert invalid[0]['message'] == invalid[1]['message']
    assert 'Distinct seats require at least two capability clauses' in invalid[0]['message']
    del checked, invalid
    gc.collect()
    assert not lingering()


def test_applicable_policies_omitted_policies_key_does_not_raise_keyerror():
    """Minimal snapshots omitting both 'policies' and '_active_policies' must not treat None is None as a cache hit."""
    from packages.domain import quotas

    minimal = {'workspace': {'department_id': 'dept-1', 'starts_on': '2026-10-19', 'ends_on': '2026-10-26'}}
    assert quotas.applicable_policies(minimal) == []


def test_evaluate_accepts_resolved_rule_context_without_person_rows():
    """resolved_rule_context() sets _active_policies without _person_rows; evaluate() must still index person rows."""
    data, meta = _multi_clinic_department(n_people=6, n_days=3, n_clinics=2)
    place(data, data['shifts'][0]['id'], [meta['people'][0]])
    ctx = conditions.resolved_rule_context(data)
    assert '_active_policies' in ctx and '_person_rows' not in ctx
    assert validation.evaluate(ctx)['findings'] == validation.evaluate(data)['findings']


def test_duty_bounds_not_bypassed_by_snapshot_caches_or_hoisted_segments(monkeypatch):
    """Post-midnight duty_bounds must never be bypassed by EvaluationSnapshot caches, pure-person caches, or scope_segments."""
    start = conditions.aware('2026-10-03T20:00:00+02:00')
    counted_start = conditions.aware('2026-10-04T00:00:00+02:00')
    end = conditions.aware('2026-10-04T08:00:00+02:00')
    sat_clock_scope = {'weekdays': [5]}
    sat_override = {
        'id': 'sat-override', 'department_id': 'd', 'status': 'active', 'active': True,
        'definition': {'scope': sat_clock_scope, 'severity': 'mandatory', 'rule': {'kind': 'max_duties', 'maximum': 1}},
    }
    base_overridden_scope = {
        'category_ids': ['new'],
        'conditions': {'match': 'all', 'conditions': [
            {'field': conditions.OVERRIDDEN, 'op': 'none', 'values': ['sat-override']},
        ]},
    }
    pure_static_scope = {'conditions': {'match': 'all', 'conditions': [
        {'field': 'tags', 'op': 'any', 'values': ['night-team']},
    ]}}
    pure_interval_scope = {'category_ids': ['new']}

    raw = {
        'organisation': {'timezone': 'Etc/GMT-2', 'week_start': 6},
        'workspace': {'id': 'w', 'department_id': 'd', 'starts_on': '2026-10-03', 'ends_on': '2026-10-11'},
        'people': {'p': {'id': 'p', 'active': True, 'tags': ['night-team']}},
        'types': {'t': {'id': 't', 'department_id': 'd'}},
        'locations': {}, 'services': {}, 'shifts': [],
        'memberships': [
            {'person_id': 'p', 'department_id': 'd', 'category_id': 'old', 'starts_on': '2020-01-01', 'ends_on': '2026-10-04'},
            {'person_id': 'p', 'department_id': 'd', 'category_id': 'new', 'starts_on': '2026-10-04'},
        ],
        'categories': {'old': {'id': 'old', 'active': True}, 'new': {'id': 'new', 'active': True}},
        'grants': [], 'programme_memberships': [], 'rotations': [], 'capabilities': {}, 'programmes': {},
        'cohorts': {}, 'rotation_types': {},
        'policies': [sat_override],
    }
    shift = {
        'id': 's', 'workspace_id': 'w', 'assignment_type_id': 't', 'service_ids': [], 'location_id': None,
        'start': start.isoformat(), 'end': end.isoformat(), 'type_snapshot': {'definition': {}},
    }
    snap = conditions.EvaluationSnapshot(raw)
    snap['_scope_matches_cache'] = {}
    snap['_line_index_cache'] = {}

    # 1. P0-1 + P0-3: Warm EvaluationSnapshot with duty_bounds=None, then call with duty_bounds=(start, end)
    # and rotation_at=None. Saturday clock scope misses Sunday [00:00, 08:00) without bounds, but matches with bounds.
    assert not conditions.scope_matches_throughout(snap, sat_clock_scope, 'p', shift, counted_start, end)
    assert conditions.scope_matches_throughout(
        snap, sat_clock_scope, 'p', shift, counted_start, end, duty_bounds=(start, end))
    assert list(conditions.scope_segments(snap, sat_clock_scope, 'p', shift, counted_start, end)) == [
        (counted_start, end, False)]
    assert list(conditions.scope_segments(
        snap, sat_clock_scope, 'p', shift, counted_start, end, duty_bounds=(start, end))) == [
        (counted_start, end, True)]

    # Nested OVERRIDDEN check under rotation_at=None must also propagate duty_bounds into rule_holds -> scope_matches_throughout.
    assert conditions.scope_matches_throughout(snap, base_overridden_scope, 'p', shift, counted_start, end)
    assert not conditions.scope_matches_throughout(
        snap, base_overridden_scope, 'p', shift, counted_start, end, duty_bounds=(start, end))
    assert list(conditions.scope_segments(
        snap, base_overridden_scope, 'p', shift, counted_start, end, duty_bounds=(start, end))) == [
        (counted_start, end, False)]

    # 2. P0-2: Rotation-aware pure_static and pure_interval caches must never serve a duty_bounds=None entry
    # for a non-None duty_bounds call (and must invoke scope_segments with the supplied duty_bounds).
    seen_bounds = []
    orig_segments = conditions.scope_segments

    def spy_segments(*args, **kwargs):
        seen_bounds.append(kwargs.get('duty_bounds'))
        return orig_segments(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(conditions, 'scope_segments', spy_segments)
        for pure_scope in (pure_static_scope, pure_interval_scope):
            seen_bounds.clear()
            assert conditions.scope_matches_throughout(
                snap, pure_scope, 'p', shift, counted_start, end, rotation_at=counted_start)
            assert seen_bounds == [None]
            assert conditions.scope_matches_throughout(
                snap, pure_scope, 'p', shift, counted_start, end, rotation_at=counted_start,
                duty_bounds=(start, end))
            assert seen_bounds == [None, (start, end)]
