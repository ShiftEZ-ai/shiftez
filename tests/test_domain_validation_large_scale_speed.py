"""Parity, immutability, safety-invariant, and operation-bound regressions for large-scale domain validation."""
import copy
from datetime import datetime, timedelta, timezone
import gc
import sys
from zoneinfo import ZoneInfo

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import conditions, fairness, finding_causes, leadership, score, validation, weekly_rounds
from packages.domain.conditions import EvaluationSnapshot
from tests.test_validation_evaluate_parity import assert_same_as_reference
from tests.test_validation_score_wave2_equivalence import _id, _rich_department


def _policy(name, dept, rule, *, scope=None, severity='mandatory', starts_on='2020-01-01', ends_on=None,
            policy_id=None, exception_allowed=False):
    definition = PolicyDefinition.model_validate({
        'rule': rule,
        'scope': scope or {},
        'severity': severity,
        'exception_allowed': exception_allowed,
    }).model_dump(mode='json')
    return {
        'id': policy_id or _id(f'w3l15:{name}'),
        'name': name,
        'kind': rule['kind'],
        'department_id': dept,
        'status': 'active',
        'active': True,
        'revision': 1,
        'starts_on': starts_on,
        'ends_on': ends_on,
        'definition': definition,
    }


def _multi_clinic_department(*, n_clinics=6, people_per_clinic=6, n_days=7, tz_name='Europe/London',
                             start_day=(2026, 3, 25)):
    """Synthetic multi-clinic department spanning DST/midnight boundaries, leadership, supervision, restrictions and fairness."""
    data = _rich_department(n_people=n_clinics * people_per_clinic, n_days=1, shifts_per_day=1)
    dept = data['workspace']['department_id']
    tz = ZoneInfo(tz_name)
    data['organisation']['timezone'] = tz_name

    # Build N clinics (services), 2 categories (consultant + trainee), and 2 duty types (day clinic + night on-call).
    base_service = next(iter(data['services'].values()))
    base_location = next(iter(data['locations'].values()))
    base_type = next(iter(data['types'].values()))

    clinics = [_id(f'w3l15:clinic-{i}') for i in range(n_clinics)]
    data['services'] = {
        sid: {**base_service, 'id': sid, 'name': f'Clinic {i}', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        for i, sid in enumerate(clinics)
    }

    consultant_cat = _id('w3l15:cat-consultant')
    trainee_cat = _id('w3l15:cat-trainee')
    sup_cap_id = _id('w3l15:cap-supervisor')
    data['categories'] = {
        consultant_cat: {'id': consultant_cat, 'name': 'Consultant', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        trainee_cat: {'id': trainee_cat, 'name': 'Trainee', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
    }
    data.setdefault('capabilities', {})[sup_cap_id] = {
        'id': sup_cap_id, 'name': 'Clinical Supervisor', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
    }

    day_type_id = _id('w3l15:type-day')
    night_type_id = _id('w3l15:type-night')
    day_def = copy.deepcopy(base_type['definition'])
    day_def['requirements'] = [{'from_minute': 0, 'to_minute': None, 'minimum': 2, 'target': 3, 'maximum': 4,
                                'capabilities': [], 'distinct_capability_seats': False}]
    day_def['supervision'] = {
        'trainee_category_ids': [trainee_cat],
        'capability_id': sup_cap_id,
        'trainees_per_supervisor': 2,
        'require_pairing': True,
        'programme_required': False,
    }
    day_def.pop('lead', None)

    night_def = copy.deepcopy(base_type['definition'])
    night_def['requirements'] = [{'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': 2, 'maximum': 3,
                                  'capabilities': [], 'distinct_capability_seats': False}]
    night_def.pop('supervision', None)
    night_def.pop('lead', None)

    data['types'] = {
        day_type_id: {**base_type, 'id': day_type_id, 'name': 'Day Clinic', 'definition': day_def, 'revision': 1,
                      'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        night_type_id: {**base_type, 'id': night_type_id, 'name': 'Night Duty', 'definition': night_def, 'revision': 1,
                        'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
    }

    # Partition staff cleanly across clinics so QualifiedPeople service indexing has real selectivity.
    people = sorted(data['people'])
    data['memberships'] = []
    data['eligibilities'] = []
    data['grants'] = []
    clinic_people = {sid: [] for sid in clinics}
    for idx, pid in enumerate(people):
        c_idx = idx // people_per_clinic
        sid = clinics[c_idx]
        clinic_people[sid].append(pid)
        is_cons = (idx % people_per_clinic) < 2
        cat = consultant_cat if is_cons else trainee_cat
        data['people'][pid]['tags'] = ['teaching-cohort'] if idx % 5 == 0 else []
        data['memberships'].append({
            'id': _id(f'w3l15:mem-{pid}'),
            'person_id': pid,
            'department_id': dept,
            'category_id': cat,
            'starts_on': '2020-01-01',
            'ends_on': None,
        })
        if is_cons:
            data['grants'].append({
                'id': _id(f'w3l15:grant-{pid}'),
                'person_id': pid,
                'department_id': dept,
                'capability_id': sup_cap_id,
                'service_id': None,
                'active': True,
                'starts_on': '2020-01-01',
                'ends_on': None,
            })
        data['eligibilities'].append({
            'id': _id(f'w3l15:elig-{pid}-{sid}'),
            'person_id': pid,
            'service_id': sid,
            'active': True,
            'starts_on': '2020-01-01',
            'ends_on': None,
        })

    # Generate day shifts (08:00-13:00 local) across all clinics + cross-midnight night shifts (20:00-08:00 local).
    loc_id = base_location['id']
    start_date = datetime(start_day[0], start_day[1], start_day[2], tzinfo=tz).date()
    end_date = start_date + timedelta(days=n_days)
    data['workspace']['starts_on'] = start_date.isoformat()
    data['workspace']['ends_on'] = end_date.isoformat()

    shifts = []
    for d in range(n_days):
        day = start_date + timedelta(days=d)
        day_s = datetime(day.year, day.month, day.day, 8, 0, tzinfo=tz).astimezone(timezone.utc)
        day_e = datetime(day.year, day.month, day.day, 13, 0, tzinfo=tz).astimezone(timezone.utc)
        for c_idx, sid in enumerate(clinics):
            shift_id = _id(f'w3l15:day-{d}-{c_idx}')
            staff = clinic_people[sid]
            parts = []
            # Leave some shifts empty (for FindingCauses.coverage) and populate others with leads/trainees/supervisors.
            if (d + c_idx) % 3 != 0:
                cons, trainee = staff[0], staff[2]
                parts.append({
                    'id': _id(f'w3l15:p-{shift_id}-c'),
                    'person_id': cons,
                    'start': day_s.isoformat(),
                    'end': day_e.isoformat(),
                    'participation': 'supervisor',
                    'overtime': False,
                    'team_lead': (d % 2 == 0),
                    'supervisor_person_id': None,
                })
                parts.append({
                    'id': _id(f'w3l15:p-{shift_id}-t'),
                    'person_id': trainee,
                    'start': day_s.isoformat(),
                    'end': day_e.isoformat(),
                    'participation': 'trainee',
                    'overtime': False,
                    'team_lead': False,
                    'supervisor_person_id': cons if (d + c_idx) % 2 == 0 else None,
                })
            shifts.append({
                'id': shift_id,
                'workspace_id': data['workspace']['id'],
                'department_id': dept,
                'assignment_type_id': day_type_id,
                'type_revision': 1,
                'type_snapshot': {'revision': 1, 'name': 'Day Clinic', 'active': True, 'starts_on': '2020-01-01',
                                  'ends_on': None, 'definition': day_def},
                'service_ids': [sid],
                'location_id': loc_id,
                'start': day_s.isoformat(),
                'end': day_e.isoformat(),
                'locked': False,
                'cancelled': False,
                'closed': False,
                'attributes': {},
                'participants': parts,
            })

        # Add one cross-midnight night shift per day on Clinic 0 (crosses DST spring-forward on 2026-03-29).
        night_s = datetime(day.year, day.month, day.day, 20, 0, tzinfo=tz).astimezone(timezone.utc)
        next_day = day + timedelta(days=1)
        night_e = datetime(next_day.year, next_day.month, next_day.day, 8, 0, tzinfo=tz).astimezone(timezone.utc)
        night_id = _id(f'w3l15:night-{d}')
        night_staff = clinic_people[clinics[0]][1] if d < 4 else clinic_people[clinics[0]][3]
        shifts.append({
            'id': night_id,
            'workspace_id': data['workspace']['id'],
            'department_id': dept,
            'assignment_type_id': night_type_id,
            'type_revision': 1,
            'type_snapshot': {'revision': 1, 'name': 'Night Duty', 'active': True, 'starts_on': '2020-01-01',
                              'ends_on': None, 'definition': night_def},
            'service_ids': [clinics[0]],
            'location_id': loc_id,
            'start': night_s.isoformat(),
            'end': night_e.isoformat(),
            'locked': False,
            'cancelled': False,
            'closed': False,
            'attributes': {},
            'participants': [{
                'id': _id(f'w3l15:p-{night_id}'),
                'person_id': night_staff,
                'start': night_s.isoformat(),
                'end': night_e.isoformat(),
                'participation': 'staff',
                'overtime': False,
                'team_lead': False,
                'supervisor_person_id': None,
            }],
        })

    data['shifts'] = shifts
    data['focus_ids'] = [s['id'] for s in shifts]

    # Policies: per-clinic staffing (mandatory + advisory), team lead, supervision limit, mandatory duty runs,
    # named + tag + clock + leave-buffer restrictions, and balance_goal.
    policies = []
    for c_idx, sid in enumerate(clinics):
        policies.append(_policy(
            f'Min cover clinic {c_idx}', dept,
            {'kind': 'minimum_cover', 'minimum': 2},
            scope={'service_ids': [sid], 'assignment_type_id': day_type_id, 'weekdays': [0, 1, 2, 3, 4]},
            severity='mandatory',
        ))
        policies.append(_policy(
            f'Morning cover clinic {c_idx}', dept,
            {'kind': 'minimum_cover', 'minimum': 3},
            scope={'service_ids': [sid], 'assignment_type_id': day_type_id, 'weekdays': [0, 1, 2, 3, 4],
                   'start_time': '08:00', 'end_time': '12:00'},
            severity='mandatory',
        ))
        policies.append(_policy(
            f'Max cap clinic {c_idx}', dept,
            {'kind': 'maximum_participants', 'maximum': 3, 'overflow_maximum': 1,
             'overflow_category_ids': [trainee_cat]},
            scope={'service_ids': [sid], 'assignment_type_id': day_type_id},
            severity='mandatory',
        ))
        policies.append(_policy(
            f'Lead clinic {c_idx}', dept,
            {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty',
             'count_scope': 'duty'},
            scope={'service_ids': [sid], 'assignment_type_id': day_type_id, 'category_ids': [consultant_cat]},
            severity='mandatory',
        ))

    # Mandatory clinical safety rules (ALWAYS_MANDATORY_KINDS): consecutive duty days + duty-run rest + min_rest.
    policies.append(_policy(
        'Mandatory consecutive night cap', dept,
        {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [night_type_id], 'maximum': 2},
        severity='mandatory',
    ))
    policies.append(_policy(
        'Mandatory rest after night run', dept,
        {'kind': 'rest_after_duty_run', 'assignment_type_ids': [night_type_id], 'run_days': 2, 'hours': 48},
        severity='mandatory',
    ))
    policies.append(_policy(
        'Mandatory min rest', dept,
        {'kind': 'min_rest', 'hours': 11},
        severity='mandatory',
    ))
    policies.append(_policy(
        'Supervision capacity', dept,
        {'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [trainee_cat], 'maximum': 1},
        scope={'assignment_type_id': day_type_id},
        severity='mandatory',
    ))
    # Restrictions: named person, unnamed tag + Wednesday clock window, overnight restriction, and leave-buffer.
    restricted_person = clinic_people[clinics[0]][0]
    policies.append(_policy(
        'Named restriction', dept,
        {'kind': 'restriction', 'weekdays': [0, 1, 2, 3, 4, 5, 6], 'start_time': '00:00', 'end_time': '24:00'},
        scope={'person_ids': [restricted_person], 'weekdays': [3, 4]},
        severity='mandatory',
    ))
    policies.append(_policy(
        'Weekly duty cap', dept,
        {'kind': 'max_duties', 'window': 'week', 'maximum': 1},
        scope={'assignment_type_id': day_type_id},
        severity='mandatory',
        exception_allowed=True,
    ))
    policies.append(_policy(
        'Teaching cohort Wed restriction', dept,
        {'kind': 'restriction', 'weekdays': [0, 1, 2, 3, 4, 5, 6], 'start_time': '00:00', 'end_time': '24:00'},
        scope={'location_id': loc_id, 'weekdays': [2], 'start_time': '09:00', 'end_time': '13:00',
               'conditions': {'match': 'all', 'conditions': [{'field': 'tags', 'op': 'any', 'values': ['teaching-cohort']}]}},
        severity='mandatory',
    ))
    policies.append(_policy(
        'Overnight restriction', dept,
        {'kind': 'restriction', 'weekdays': [5, 6], 'start_time': '22:00', 'end_time': '06:00'},
        scope={'person_ids': [clinic_people[clinics[0]][1]]},
        severity='mandatory',
    ))
    leave_person = clinic_people[clinics[1]][0]
    leave_day = start_date + timedelta(days=2)
    data['availability'] = [{
        'id': _id('w3l15:leave-1'),
        'person_id': leave_person,
        'kind': 'annual_leave',
        'start': datetime(leave_day.year, leave_day.month, leave_day.day, 0, 0, tzinfo=tz).astimezone(timezone.utc).isoformat(),
        'end': datetime(leave_day.year, leave_day.month, leave_day.day, 23, 59, tzinfo=tz).astimezone(timezone.utc).isoformat(),
    }]
    policies.append(_policy(
        'Leave buffer restriction', dept,
        {'kind': 'restriction', 'weekdays': [0, 1, 2, 3, 4, 5, 6], 'start_time': '00:00', 'end_time': '24:00',
         'leave_buffer_days': 1},
        scope={'person_ids': [leave_person]},
        severity='mandatory',
    ))
    # Explicit balance goal (exercises fairness.balance_goals + workload_parameters + workload_normalization).
    policies.append(_policy(
        'Fair share workload', dept,
        {'kind': 'balance_goal', 'metric': 'workload', 'aim': 'workload_spread', 'period': 'rota',
         'share_by': 'available_days', 'weight': 1},
        severity='advisory',
    ))

    data['policies'] = policies
    return data, clinics, clinic_people


def test_dst_safety_leadership_restrictions_and_fairness_exact_parity_and_immutability(monkeypatch):
    """Exact bit-for-bit parity (findings, causes, coverage, goals, score) and zero snapshot mutation across edge cases."""
    data, clinics, clinic_people = _multi_clinic_department(
        n_clinics=4, people_per_clinic=5, n_days=7, tz_name='Europe/London', start_day=(2026, 3, 25))

    # Add an approved exception on the weekly duty cap and an out-of-bounds participant interval.
    duty_cap_policy = next(p for p in data['policies'] if p['name'] == 'Weekly duty cap')
    data['exceptions'] = [{
        'id': _id('w3l15:exc-1'),
        'status': 'approved',
        'active': True,
        'policy_id': duty_cap_policy['id'],
        'policy_revision': duty_cap_policy['revision'],
        'person_id': clinic_people[clinics[0]][0],
        'starts_on': '2026-03-01',
        'ends_on': '2026-04-30',
    }]
    # Schedule the 4-night runner on a day shift 24h after their night run ends (< 48h mandatory rest_after_duty_run).
    night_runner = clinic_people[clinics[0]][1]
    day5_shift = next(s for s in data['shifts'] if s['service_ids'] == [clinics[0]] and s['start'].startswith('2026-03-30T07'))
    day5_shift['participants'].append({
        'id': _id('w3l15:p-post-night-rest-breach'),
        'person_id': night_runner,
        'start': day5_shift['start'],
        'end': day5_shift['end'],
        'participation': 'supervisor',
        'overtime': False,
        'team_lead': False,
        'supervisor_person_id': None,
    })
    # Push one participant's start 2 hours before shift start to exercise out-of-bounds participant restriction filtering.
    target_shift = next(s for s in data['shifts'] if s['participants'] and s['service_ids'] == [clinics[1]])
    early_start = (validation.aware(target_shift['start']) - timedelta(hours=2)).isoformat()
    target_shift['participants'][0]['start'] = early_start
    # Add an override_reason on an unavailable participant to exercise override handling.
    leave_person = clinic_people[clinics[1]][0]
    for s in data['shifts']:
        for p in s['participants']:
            if p['person_id'] == leave_person and s['start'].startswith('2026-03-27'):
                p['override_reason'] = 'emergency_cover'

    for explain in (True, False):
        before = copy.deepcopy(data)
        checked = validation.evaluate(data, explain_findings=explain)
        assert data == before and list(data) == list(before)
        with monkeypatch.context() as patch:
            patch.setattr(validation, 'EvaluationSnapshot', lambda facts: facts)
            for mod in (conditions, validation):
                patch.setattr(mod, 'bound_fact_cache', lambda cache, d: None)
            reference = validation.evaluate(data, explain_findings=explain)
        assert repr(checked) == repr(reference)
        assert score.schedule_score(data, checked) == score.schedule_score(data, reference)

    codes = {f['code'] for f in checked['findings']}
    # Mandatory safety rules, supervision, leadership, restrictions, and exceptions must all fire as expected.
    assert {'CONSECUTIVE_DUTY_DAYS', 'REST_AFTER_DUTY_RUN', 'SCOPED_COVERAGE_GAP', 'COVERAGE_TARGET',
            'SUPERVISION_PAIRING', 'LEAD_GAP', 'RESTRICTION', 'RULE_EXCEPTION', 'FULL_ASSIGNMENT_REQUIRED'} <= codes


def test_fall_back_dst_and_concurrent_lead_parity(monkeypatch):
    """Autumn DST fall-back (25-hour day) and concurrent_duties team lead parity against uncached reference."""
    data, clinics, _ = _multi_clinic_department(
        n_clinics=3, people_per_clinic=4, n_days=4, tz_name='Europe/London', start_day=(2026, 10, 23))
    dept = data['workspace']['department_id']
    consultant_cat = next(cid for cid, c in data['categories'].items() if c['name'] == 'Consultant')
    day_type_id = next(tid for tid, t in data['types'].items() if t['name'] == 'Day Clinic')
    data['policies'].append(_policy(
        'Concurrent shared lead', dept,
        {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 2, 'continuity': 'continuous',
         'count_scope': 'concurrent_duties'},
        scope={'service_ids': clinics[:2], 'assignment_type_id': day_type_id, 'category_ids': [consultant_cat]},
        severity='mandatory',
    ))
    checked = assert_same_as_reference(data, monkeypatch)
    assert checked['findings'] and checked['coverage']


def test_setup_policies_and_qualified_people_avoid_cross_clinic_quadratic_work(monkeypatch):
    """Multi-clinic indexing keeps SetupPolicies and QualifiedPeople proportional to matching clinics, not clinics^2."""
    n_clinics = 6
    people_per_clinic = 6
    data, clinics, _ = _multi_clinic_department(n_clinics=n_clinics, people_per_clinic=people_per_clinic, n_days=3)

    # 1. SetupPolicies must index by required service_ids so clinic A's shifts never check clinic B's service-scoped rules.
    setup_calls = []
    orig_excludes = validation.setup_excludes

    def counting_excludes(ctx, policy, shift):
        setup_calls.append((policy['id'], shift['id']))
        return orig_excludes(ctx, policy, shift)

    monkeypatch.setattr(validation, 'setup_excludes', counting_excludes)
    snap = EvaluationSnapshot(data)
    staffing_policies = [p for p in data['policies'] if p['kind'] in {'minimum_cover', 'maximum_participants'}]
    # 3 service-scoped staffing rules per clinic -> 18 total.
    assert len(staffing_policies) == n_clinics * 3
    index = validation.SetupPolicies(snap, staffing_policies)
    for sid in clinics:
        shift = next(s for s in data['shifts'] if s['service_ids'] == [sid] and s['type_snapshot']['definition'].get('supervision'))
        matched = index(shift)
        assert len(matched) == 3
    # Naive scan would call setup_excludes n_clinics * (n_clinics * 3) = 108 times; indexed scan calls it only 18 times.
    assert len(setup_calls) == n_clinics * 3

    # 2. QualifiedPeople pre-indexes active eligibilities by service_id, skipping staff from other clinics.
    qual_calls = []
    orig_qualified = validation.qualified

    def counting_qualified(ctx, pid, shift, definition, a, b):
        qual_calls.append((pid, shift['id']))
        return orig_qualified(ctx, pid, shift, definition, a, b)

    monkeypatch.setattr(validation, 'qualified', counting_qualified)
    causes = finding_causes.FindingCauses(snap)
    target = next(s for s in data['shifts'] if s['service_ids'] == [clinics[0]] and s['type_snapshot']['definition'].get('supervision'))
    a, b = validation.aware(target['start']), validation.aware(target['end'])
    able = causes.qualified_people(target, target['type_snapshot']['definition'], a, b)
    assert len(able) == people_per_clinic
    # Only the 6 staff eligible for clinic 0 should be checked, never all 36 staff across all 6 clinics.
    assert len(qual_calls) == people_per_clinic


def test_evaluate_avoids_redundant_active_rules_and_clock_scope_intervals(monkeypatch):
    """evaluate() resolves active_rules once (not again in fairness.balance_goals) and caches repeated clock windows."""
    data, _, _ = _multi_clinic_department(n_clinics=6, people_per_clinic=5, n_days=5)

    active_calls = []
    orig_active_val = validation.active_rules
    orig_active_cond = conditions.active_rules

    def wrap_active(orig):
        def inner(*args, **kwargs):
            active_calls.append(1)
            return orig(*args, **kwargs)
        return inner

    scope_iv_calls = []
    orig_scope_iv = validation.scope_intervals

    def counting_scope_iv(*args, **kwargs):
        scope_iv_calls.append(1)
        return orig_scope_iv(*args, **kwargs)

    monkeypatch.setattr(validation, 'active_rules', wrap_active(orig_active_val))
    monkeypatch.setattr(conditions, 'active_rules', wrap_active(orig_active_cond))
    monkeypatch.setattr(validation, 'scope_intervals', counting_scope_iv)

    checked = validation.evaluate(data)
    assert checked['goals']
    # active_rules must run exactly once for the whole evaluate() call (fairness.balance_goals reuses _active_policies).
    assert len(active_calls) == 1
    cached_scope_iv = len(scope_iv_calls)

    # Compare against uncached reference to confirm clock & boundary caching eliminates redundant scope_intervals work.
    scope_iv_calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(validation, 'EvaluationSnapshot', lambda facts: facts)
        for mod in (conditions, validation):
            patch.setattr(mod, 'bound_fact_cache', lambda cache, d: None)
        reference = validation.evaluate(data)
    assert repr(checked) == repr(reference)
    assert cached_scope_iv < len(scope_iv_calls) * 0.65


def test_weekly_rounds_empty_rules_does_not_import_solver_control(monkeypatch):
    """round_report with no weekly round rules returns None immediately without importing ortools/solver_control."""
    monkeypatch.delitem(sys.modules, 'packages.domain.solver_control', raising=False)
    result = weekly_rounds.round_report({}, [], [], [], lambda *a, **kw: None, lambda: None)
    assert result is None
    assert 'packages.domain.solver_control' not in sys.modules


def test_evaluation_snapshot_gc_has_no_reference_cycles():
    """Per-call caches (including leadership SetupPolicies) leave zero leaked EvaluationSnapshot objects without GC."""
    data, _, _ = _multi_clinic_department(n_clinics=3, people_per_clinic=4, n_days=3)
    validation.evaluate(data)  # Warm one-time imports.
    gc.collect()
    gc.disable()
    try:
        result = validation.evaluate(data)
        assert result['findings']
        leaked = [obj for obj in gc.get_objects() if type(obj) is EvaluationSnapshot]
        assert not leaked
    finally:
        gc.enable()


def test_org_wide_mandatory_team_lead_policy_applies_identically_to_reference(monkeypatch):
    """Org-wide (department_id=None) mandatory team_lead_requirement policies are never dropped by SetupPolicies."""
    data, clinics, clinic_people = _multi_clinic_department(n_clinics=3, people_per_clinic=4, n_days=3)
    consultant_cat = next(cid for cid, c in data['categories'].items() if c['name'] == 'Consultant')
    day_type_id = next(tid for tid, t in data['types'].items() if t['name'] == 'Day Clinic')

    # Replace department-scoped lead policies with organisation-wide (department_id=None) mandatory lead policies:
    # unrestricted by service, service-scoped, and concurrent_duties.
    data['policies'] = [p for p in data['policies'] if p['kind'] != 'team_lead_requirement']
    org_any = _policy(
        'Org-wide mandatory lead (all clinics)', None,
        {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty',
         'count_scope': 'duty'},
        scope={'assignment_type_id': day_type_id, 'category_ids': [consultant_cat]},
        severity='mandatory',
    )
    org_srv = _policy(
        'Org-wide mandatory lead (clinic 0)', None,
        {'kind': 'team_lead_requirement', 'minimum': 2, 'maximum': 2, 'continuity': 'continuous',
         'count_scope': 'duty'},
        scope={'service_ids': [clinics[0]], 'assignment_type_id': day_type_id, 'category_ids': [consultant_cat]},
        severity='mandatory',
    )
    org_concurrent = _policy(
        'Org-wide concurrent lead (clinics 0-1)', None,
        {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 2, 'continuity': 'continuous',
         'count_scope': 'concurrent_duties'},
        scope={'service_ids': clinics[:2], 'assignment_type_id': day_type_id, 'category_ids': [consultant_cat]},
        severity='mandatory',
    )
    data['policies'].extend([org_any, org_srv, org_concurrent])

    # Flag a trainee (non-consultant) as team_lead on one day shift so LEAD_NOT_QUALIFIED also fires.
    flagged_shift = next(
        s for s in data['shifts']
        if s['assignment_type_id'] == day_type_id and s['participants'] and s['service_ids'] == [clinics[2]]
    )
    trainee_part = next(p for p in flagged_shift['participants'] if p['participation'] == 'trainee')
    trainee_part['team_lead'] = True

    # Direct SetupPolicies + leadership.requirements + concurrent_groups verification.
    snap = EvaluationSnapshot(data)
    leadership.prepare(snap)
    c0_shift = next(s for s in data['shifts'] if s['assignment_type_id'] == day_type_id and s['service_ids'] == [clinics[0]])
    c2_shift = flagged_shift
    c0_reqs = leadership.requirements(snap, c0_shift, c0_shift['start'], c0_shift['end'])
    c2_reqs = leadership.requirements(snap, c2_shift, c2_shift['start'], c2_shift['end'])
    assert {r['policy']['id'] for r in c0_reqs} == {org_any['id'], org_srv['id'], org_concurrent['id']}
    assert {r['policy']['id'] for r in c2_reqs} == {org_any['id']}
    assert any(g['requirement']['policy']['id'] == org_concurrent['id']
               for g in leadership.concurrent_groups(snap, c0_shift))

    # Full evaluate() parity against uncached plain-dict reference (which bypasses EvaluationSnapshot & _leadership_cache).
    before = copy.deepcopy(data)
    checked = validation.evaluate(data, explain_findings=True)
    assert data == before
    with monkeypatch.context() as patch:
        patch.setattr(validation, 'EvaluationSnapshot', lambda facts: facts)
        for mod in (conditions, validation):
            patch.setattr(mod, 'bound_fact_cache', lambda cache, d: None)
        orig_prepare = leadership.prepare

        def uncached_prepare(d):
            orig_prepare(d)
            d.pop('_leadership_cache', None)

        patch.setattr(leadership, 'prepare', uncached_prepare)
        reference = validation.evaluate(data, explain_findings=True)

    assert repr(checked) == repr(reference)
    assert score.schedule_score(data, checked) == score.schedule_score(data, reference)
    lead_codes = {f['code'] for f in checked['findings']}
    assert {'LEAD_GAP', 'LEAD_NOT_QUALIFIED'} <= lead_codes
    cited_policy_ids = {
        src.get('policy_id')
        for f in checked['findings']
        if f['code'] in {'LEAD_GAP', 'LEAD_NOT_QUALIFIED'}
        for src in (f.get('detail') or {}).get('lead_sources') or ()
    } | {f.get('rule_id') for f in checked['findings'] if f['code'] in {'LEAD_GAP', 'LEAD_NOT_QUALIFIED'}}
    assert {org_any['id'], org_srv['id']} <= cited_policy_ids


def test_public_finding_key_respects_issue_key_monkeypatch_after_first_call(monkeypatch):
    """public_finding_key never freezes rota_summary.issue_key in a module-global cache."""
    from packages.domain import finding_identity, rota_summary
    from packages.domain.input_manifest import digest

    sample = {'code': 'COVERAGE_GAP', 'rule_id': 'r1', 'shift_id': 's1', 'person_id': None, 'start': '2026-10-04T08:00:00+00:00'}
    first = finding_identity.public_finding_key(sample)
    assert first == digest(rota_summary.issue_key(sample))

    calls = []

    def custom_issue_key(finding):
        calls.append(finding['code'])
        return 'custom-monkeypatched-key'

    monkeypatch.setattr(rota_summary, 'issue_key', custom_issue_key)
    second = finding_identity.public_finding_key(sample)
    assert calls == ['COVERAGE_GAP']
    assert second == digest('custom-monkeypatched-key')
    assert second != first
