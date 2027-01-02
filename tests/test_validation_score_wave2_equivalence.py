"""Wave 2 Lane V: strict bit-for-bit equivalence, deterministic work budgets, and cache/tenancy isolation."""
from collections import Counter
import copy
from datetime import date, timedelta
import json
import random
import uuid
from zoneinfo import ZoneInfo

import pytest

from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain import (
    allocation_score,
    candidate_evidence,
    conditions,
    date_sets,
    fairness,
    input_manifest,
    quotas,
    score,
    solver_rules,
    validation,
    validation_scope,
)
from packages.domain import finding_causes
from packages.domain.time import aware, local_stamp


def _id(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'wave2-lane-v:' + name))


def _public(check: dict) -> dict:
    return {k: v for k, v in check.items() if k not in validation.INTERNAL_CHECK_KEYS}


def _stamp_previous(check: dict, data: dict) -> dict:
    stamped = copy.deepcopy(check)
    stamped['evaluated_at'] = '2026-10-01T00:00:00+00:00'
    stamped['input_manifest'] = copy.deepcopy(data['input_manifest'])
    stamped['fingerprint'] = data['fingerprint']
    stamped['diagnostic_version'] = finding_causes.DIAGNOSTIC_VERSION
    stamped['fix_list_context'] = {'sources': {}}
    return stamped


def _rich_department(
    *,
    org_tag: str = 'org-a',
    dept_tag: str = 'dept-a',
    tz: str = 'Etc/GMT-2',
    n_people: int = 36,
    n_days: int = 14,
    shifts_per_day: int = 6,
    include_overlaps: bool = True,
    include_rot_leave: bool = True,
    include_quotas: bool = True,
    include_shapes: bool = True,
) -> dict:
    """Synthetic department exercising universal/scoped rules, overlaps, rotation leave, shapes, quotas, goals, and prefs."""
    org = _id(org_tag)
    dept = _id(f'{org_tag}:{dept_tag}')
    rank = _id(f'{org_tag}:{dept_tag}:rank')
    room = _id(f'{org_tag}:{dept_tag}:room')
    room_type = _id(f'{org_tag}:{dept_tag}:room-type')
    duty = _id(f'{org_tag}:{dept_tag}:duty')
    rot_type = _id(f'{org_tag}:{dept_tag}:rot-type')
    people = [_id(f'{org_tag}:{dept_tag}:person-{n:03}') for n in range(n_people)]
    services = [_id(f'{org_tag}:{dept_tag}:clinic-{n}') for n in range(4)]
    definition = TypeDefinition(requirements=[{'minimum': 1, 'maximum': 3}]).model_dump(mode='json')
    start_d = date(2026, 10, 1)
    end_d = start_d + timedelta(days=n_days)
    ws_id = _id(f'{org_tag}:{dept_tag}:workspace')
    offset = '+02:00' if tz == 'Etc/GMT-2' else '+00:00'

    data = {
        'organisation': {'id': org, 'timezone': tz, 'week_start': 6},
        'department': {'id': dept},
        'workspace': {
            'id': ws_id,
            'department_id': dept,
            'status': 'draft',
            'starts_on': start_d.isoformat(),
            'ends_on': end_d.isoformat(),
            'content_revision': 1,
            'rule_adjustments': [],
            'target_overrides': [],
        },
        'people': {
            pid: {'id': pid, 'display_name': f'Synthetic Clinician {n:03}', 'active': True, 'tags': []}
            for n, pid in enumerate(people)
        },
        'categories': {rank: {'id': rank, 'active': True, 'starts_on': '2020-01-01'}},
        'services': {
            sid: {'id': sid, 'name': f'Clinic {n}', 'active': True, 'mode': 'physical'}
            for n, sid in enumerate(services)
        },
        'locations': {
            room: {
                'id': room,
                'name': 'Synthetic Suite',
                'parent_id': None,
                'location_type_id': room_type,
                'capacity': 100,
            }
        },
        'location_types': {room_type: {'id': room_type, 'active': True}},
        'closures': [],
        'types': {
            duty: {
                'id': duty,
                'department_id': dept,
                'name': 'Clinic',
                'active': True,
                'starts_on': '2020-01-01',
                'revision': 1,
                'definition': definition,
            }
        },
        'capabilities': {},
        'programmes': {},
        'rotation_types': {
            rot_type: {'id': rot_type, 'name': 'Ward Rotation', 'active': True, 'leave_policy': 'not_allowed'}
        },
        'cohorts': {},
        'memberships': [
            {
                'id': _id(f'mem-{pid}'),
                'person_id': pid,
                'department_id': dept,
                'category_id': rank,
                'starts_on': '2020-01-01',
            }
            for pid in people
        ],
        'eligibilities': [
            {
                'id': _id(f'elig-{pid}-{sid}'),
                'person_id': pid,
                'service_id': sid,
                'starts_on': '2020-01-01',
                'active': True,
            }
            for pid in people
            for sid in services
        ],
        'grants': [],
        'availability': [],
        'rotations': [],
        'programme_memberships': [],
        'exceptions': [],
        'policies': [],
        'shifts': [],
        'focus_ids': [],
        'quota_context': {
            'complete': True,
            'start': f'{start_d.isoformat()}T00:00:00{offset}',
            'end': f'{end_d.isoformat()}T00:00:00{offset}',
            'publications': [],
        },
    }

    for day in range(n_days):
        on = start_d + timedelta(days=day)
        for slot in range(shifts_per_day):
            hour = 8 + 4 * (slot % 3)
            start = f'{on}T{hour:02}:00:00{offset}'
            end = f'{on}T{hour + 4:02}:00:00{offset}'
            sid = _id(f'{org_tag}:{dept_tag}:shift-{day}-{slot}')
            assigned = [people[(day * shifts_per_day + slot * 2 + k) % n_people] for k in range(2)]
            data['shifts'].append({
                'id': sid,
                'workspace_id': ws_id,
                'start': start,
                'end': end,
                'cancelled': False,
                'locked': False,
                'assignment_type_id': duty,
                'type_revision': 1,
                'attributes': {},
                'location_id': room,
                'service_ids': [services[slot % len(services)]],
                'type_snapshot': {'id': duty, 'name': 'Clinic', 'definition': copy.deepcopy(definition)},
                'participants': [
                    {
                        'id': _id(f'{sid}:{pid}'),
                        'person_id': pid,
                        'start': start,
                        'end': end,
                        'participation': 'staff',
                        'overtime': pid in people[:8] and day % 2 == 0,
                    }
                    for pid in assigned
                ],
            })
            data['focus_ids'].append(sid)

    if include_overlaps and n_people >= 6 and len(data['shifts']) >= 7:
        # Force deterministic time overlaps for two unaffected clinicians across simultaneous shifts.
        for idx, pid in ((0, people[4 % n_people]), (3, people[15 % n_people])):
            s_a, s_b = data['shifts'][idx], data['shifts'][idx + 3]
            if s_a['start'] == s_b['start']:
                for row in (s_a, s_b):
                    if all(p['person_id'] != pid for p in row['participants']):
                        row['participants'].append({
                            'id': _id(f"ov-{row['id']}-{pid}"),
                            'person_id': pid,
                            'start': row['start'],
                            'end': row['end'],
                            'participation': 'staff',
                            'overtime': False,
                        })

    if include_rot_leave:
        p_rot = people[10 % n_people]
        data['rotations'].append({
            'id': _id(f'rot-{p_rot}'),
            'person_id': p_rot,
            'rotation_type_id': rot_type,
            'starts_on': start_d.isoformat(),
            'ends_on': (start_d + timedelta(days=7)).isoformat(),
            'department_available': True,
        })
        data['availability'].append({
            'id': _id(f'leave-{p_rot}'),
            'person_id': p_rot,
            'kind': 'approved_leave',
            'start': f'{(start_d + timedelta(days=2)).isoformat()}T00:00:00{offset}',
            'end': f'{(start_d + timedelta(days=4)).isoformat()}T00:00:00{offset}',
        })

    def add_policy(name, rule, scope=None, severity='mandatory'):
        data['policies'].append({
            'id': _id(f'{org_tag}:{dept_tag}:pol-{name}'),
            'name': name,
            'kind': rule['kind'],
            'department_id': dept,
            'status': 'active',
            'active': True,
            'revision': 1,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'rule': rule,
                'scope': scope or {},
                'severity': severity,
            }).model_dump(mode='json'),
        })

    # Universal-scope clinical safety rules
    add_policy('min-rest', {'kind': 'min_rest', 'hours': 12})
    add_policy('max-hours', {'kind': 'max_hours', 'hours': 20, 'window': 'week'})
    add_policy('max-duties', {'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    add_policy('max-consec-days', {'kind': 'max_consecutive_days', 'maximum': 3})
    add_policy('max-consec-wknd', {'kind': 'max_consecutive_weekends', 'maximum': 1})

    if include_shapes:
        add_policy('shape-run', {'kind': 'run_length', 'minimum': 2}, severity='advisory')
        add_policy('shape-off', {'kind': 'days_off_run', 'minimum': 2}, severity='advisory')
        add_policy(
            'shape-together',
            {'kind': 'together_apart', 'person_ids': people[:3], 'mode': 'together'},
            severity='advisory',
        )

    if include_quotas:
        add_policy(
            'quota-min',
            {
                'kind': 'block_quota',
                'starts_on': start_d.isoformat(),
                'ends_on': end_d.isoformat(),
                'metric': 'duties',
                'comparison': 'minimum',
                'amount': 3,
            },
            severity='mandatory',
        )
        add_policy(
            'quota-max',
            {
                'kind': 'block_quota',
                'starts_on': start_d.isoformat(),
                'ends_on': end_d.isoformat(),
                'metric': 'duties',
                'comparison': 'maximum',
                'amount': 4,
            },
            severity='advisory',
        )
        add_policy(
            'quota-target',
            {
                'kind': 'block_quota',
                'starts_on': start_d.isoformat(),
                'ends_on': end_d.isoformat(),
                'metric': 'duties',
                'comparison': 'target',
                'amount': 3,
            },
            severity='advisory',
        )

    # Allocation preferences (person_free positive + negative, plus person-scoped positive) and overtime
    for n in range(4):
        scope = (
            {'service_ids': [services[n % len(services)]]}
            if n < 2
            else {
                'conditions': {'conditions': [{'field': 'service_ids', 'values': [services[n % len(services)]]}]},
                'start_time': '12:00',
                'end_time': '16:00',
            }
        )
        add_policy(
            f'pref-{n}',
            {'kind': 'allocation_preference', 'priority': 5 if n % 2 else -3},
            scope,
            severity='advisory',
        )
    add_policy(
        'pref-person-pos',
        {'kind': 'allocation_preference', 'priority': 4},
        {'person_id': people[2], 'service_ids': [services[0]]},
        severity='advisory',
    )
    for n, pid in enumerate(people[:6]):
        add_policy(f'ot-{n}', {'kind': 'allocation_overtime'}, {'person_id': pid}, severity='advisory')

    # Fairness goals (equal share + workload spread)
    add_policy(
        'fair-duties',
        {'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'period': 'rota'},
        severity='advisory',
    )
    add_policy(
        'fair-workload',
        {'kind': 'balance_goal', 'metric': 'workload', 'aim': 'workload_spread', 'period': 'rota'},
        severity='advisory',
    )

    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    return data


def test_incremental_evaluate_and_score_are_bit_identical_across_edit_chain():
    """Sequential assignment edits (overlaps, shapes, quotas, goals, rotation leave) match full evaluate bit-for-bit."""
    rng = random.Random(20261222)
    data = _rich_department()
    people = list(data['people'])
    previous = validation.evaluate(data, session_parts=True)
    # Confirm the fixture actually produces overlaps, rotation leave, shapes, quotas, and goals.
    codes = {f['code'] for f in previous['findings']}
    assert 'TIME_OVERLAP' in codes
    assert 'ROTATION_LEAVE_NOT_ALLOWED' in codes
    assert {'QUOTA_BELOW_MINIMUM', 'QUOTA_ABOVE_MAXIMUM', 'QUOTA_BELOW_TARGET', 'QUOTA_ABOVE_TARGET'} & codes
    assert previous.get('quota_report') and previous.get('goals')

    for step in range(10):
        before_shifts = copy.deepcopy(data['shifts'])
        prev_stamped = _stamp_previous(json.loads(json.dumps(previous)), data)

        # Mutate 1-2 shifts in varied ways: replace, remove, add overlapping seat, toggle overtime.
        target_idx = rng.randrange(len(data['shifts']))
        shift = data['shifts'][target_idx]
        if step % 4 == 0 and shift['participants']:
            # Replace one participant with another person
            replacement = people[(step * 7 + 3) % len(people)]
            if all(p['person_id'] != replacement for p in shift['participants']):
                shift['participants'][0] = {
                    **shift['participants'][0],
                    'id': _id(f'edit-{step}-{replacement}'),
                    'person_id': replacement,
                }
        elif step % 4 == 1 and len(shift['participants']) > 1:
            shift['participants'].pop()
        elif step % 4 == 2:
            # Add a person already working a simultaneous shift to create a fresh TIME_OVERLAP
            peer = next((s for s in data['shifts'] if s['id'] != shift['id'] and s['start'] == shift['start'] and s['participants']), None)
            cand = peer['participants'][0]['person_id'] if peer else people[step % len(people)]
            if all(p['person_id'] != cand for p in shift['participants']):
                shift['participants'].append({
                    'id': _id(f'add-{step}-{cand}'),
                    'person_id': cand,
                    'start': shift['start'],
                    'end': shift['end'],
                    'participation': 'staff',
                    'overtime': True,
                })
        elif shift['participants']:
            shift['participants'][0]['overtime'] = not shift['participants'][0].get('overtime', False)

        data['input_manifest'] = input_manifest.manifest(data)
        data['fingerprint'] = data['input_manifest']['token']

        scope = validation.incremental_edit_scope(
            data,
            {'workspace': data['workspace'], 'shifts': before_shifts},
            prev_stamped,
            {},
        )
        assert scope is not None, f'Step {step}: expected incremental scope'
        inc = validation.evaluate({**data, '_partial': scope}, session_parts=True)
        full = validation.evaluate(data, session_parts=True)

        assert _public(inc) == _public(full), f'Step {step}: incremental != full'
        assert score.schedule_score(data, inc) == score.schedule_score(data, full), f'Step {step}: score mismatch'
        previous = inc


def test_allocation_score_fast_path_matches_canonical_reference():
    """Observed allocation_score_items matches canonical math=Numbers evaluation bit-for-bit, including active==0 items."""
    data = _rich_department(n_people=20, n_days=10, shifts_per_day=4)
    # Remove one overtime person from all shifts to prove active==0 overtime items are still emitted identically.
    unassigned_ot = list(data['people'])[5]
    for s in data['shifts']:
        s['participants'] = [p for p in s['participants'] if p['person_id'] != unassigned_ot]

    # Add a mid-rota dated person_free preference (no date condition) and a date-conditioned preference.
    dept = data['workspace']['department_id']
    data['policies'].append({
        'id': _id('pref-mid-rota'),
        'name': 'pref-mid-rota',
        'kind': 'allocation_preference',
        'department_id': dept,
        'status': 'active',
        'active': True,
        'revision': 1,
        'starts_on': '2026-10-04',
        'ends_on': '2026-10-07',
        'definition': PolicyDefinition.model_validate({
            'rule': {'kind': 'allocation_preference', 'priority': 6},
            'scope': {'service_ids': [next(iter(data['services']))]},
            'severity': 'advisory',
        }).model_dump(mode='json'),
    })
    data['policies'].append({
        'id': _id('pref-dated'),
        'name': 'pref-dated',
        'kind': 'allocation_preference',
        'department_id': dept,
        'status': 'active',
        'active': True,
        'revision': 1,
        'starts_on': '2026-10-03',
        'ends_on': '2026-10-08',
        'definition': PolicyDefinition.model_validate({
            'rule': {'kind': 'allocation_preference', 'priority': 3},
            'scope': {
                'conditions': {
                    'conditions': [{'field': 'date', 'op': 'after', 'value': {'kind': 'absolute', 'value': '2026-10-04'}}]
                }
            },
            'severity': 'advisory',
        }).model_dump(mode='json'),
    })

    rules = conditions.active_rules(data['policies'], context=data)
    view = {**data, 'policies': rules, '_line_index_cache': {}, '_policy_applies_cache': {},
            '_policy_applies_people': True, '_allocation_match_cache': {}, '_scope_interval_cache': {},
            '_scope_matches_cache': {}, '_person_dates_cache': {}}
    fast_items = allocation_score.allocation_score_items(view)
    # Passing math=_Numbers() forces the canonical unoptimized path.
    # For negative-priority preferences, observed mode omits active==0 items for unassigned people (existing contract);
    # all active items, all positive-priority items, and all overtime items (including active==0) must match bit-for-bit.
    canonical_items = allocation_score.allocation_score_items(view, math=allocation_score._Numbers())
    assert [item for item in fast_items if item['active']] == [item for item in canonical_items if item['active']]
    assert [item for item in fast_items if item['label'] == 'overtime allocation'] == [
        item for item in canonical_items if item['label'] == 'overtime allocation'
    ]
    assert [
        item for item in fast_items
        if item['label'] == 'missed positive allocation priority' and item['active']
    ] == [
        item for item in canonical_items
        if item['label'] == 'missed positive allocation priority' and item['active']
    ]
    assert any(item['person_id'] == unassigned_ot and item['label'] == 'overtime allocation' and item['active'] == 0
               for item in fast_items)


def test_member_days_interval_fast_path_matches_day_by_day_reference():
    """Fast interval _member_days agrees with naive day-by-day membership/rotation/leave scan on edge cases."""
    data = _rich_department(n_people=6, n_days=21, shifts_per_day=1, include_overlaps=False, include_rot_leave=False)
    dept = data['workspace']['department_id']
    zone = data['organisation']['timezone']
    p0, p1, p2, p3 = list(data['people'])[:4]
    # Overlapping + split memberships
    data['memberships'] = [
        {'id': 'm1', 'person_id': p0, 'department_id': dept, 'category_id': next(iter(data['categories'])),
         'starts_on': '2026-10-02', 'ends_on': '2026-10-10'},
        {'id': 'm2', 'person_id': p0, 'department_id': dept, 'category_id': next(iter(data['categories'])),
         'starts_on': '2026-10-08', 'ends_on': '2026-10-18'},
        {'id': 'm3', 'person_id': p1, 'department_id': dept, 'category_id': next(iter(data['categories'])),
         'starts_on': '2020-01-01', 'ends_on': None},
        {'id': 'm4', 'person_id': p2, 'department_id': dept, 'category_id': next(iter(data['categories'])),
         'starts_on': '2020-01-01', 'ends_on': None},
    ]
    # Away rotation carving out a middle hole
    data['rotations'] = [
        {'id': 'r1', 'person_id': p0, 'starts_on': '2026-10-05', 'ends_on': '2026-10-09', 'department_available': False},
        {'id': 'r2', 'person_id': p1, 'starts_on': '2026-10-01', 'ends_on': '2026-10-22', 'department_available': False},
    ]
    # Partial-day leave: one covers noon (away), one ends before noon (not away), one starts after noon (not away)
    data['availability'] = [
        {'id': 'a1', 'person_id': p0, 'kind': 'approved_leave',
         'start': '2026-10-11T10:00:00+02:00', 'end': '2026-10-11T14:00:00+02:00'},
        {'id': 'a2', 'person_id': p0, 'kind': 'recorded_leave',
         'start': '2026-10-12T08:00:00+02:00', 'end': '2026-10-12T12:00:00+02:00'},
        {'id': 'a3', 'person_id': p0, 'kind': 'actual_absence',
         'start': '2026-10-13T12:00:01+02:00', 'end': '2026-10-13T18:00:00+02:00'},
    ]
    first, last = date(2026, 10, 1), date(2026, 10, 22)

    def naive(pid):
        mems = [r for r in data['memberships'] if r['person_id'] == pid and r['department_id'] == dept]
        rots = [r for r in data['rotations'] if r['person_id'] == pid and not r.get('department_available', True)]
        lvs = [(aware(r['start']), aware(r['end'])) for r in data['availability']
               if r['person_id'] == pid and r.get('kind') in fairness.AWAY]
        inside = lambda r, d: str(r['starts_on']) <= d and (not r.get('ends_on') or d < str(r['ends_on']))
        out, d = [], first
        while d < last:
            t = d.isoformat()
            if any(inside(r, t) for r in mems) and not any(inside(r, t) for r in rots):
                noon = local_stamp(d, '12:00', zone)
                if not any(a <= noon < b for a, b in lvs):
                    out.append(d)
            d += timedelta(days=1)
        return out

    data['_person_rows'] = validation.index_person_rows(data)
    for pid in (p0, p1, p2, p3):
        assert fairness._member_days(data, pid, first, last) == naive(pid)


def test_work_count_budgets_universal_scope_incremental_and_allocation_score(monkeypatch):
    """Deterministic work-count guards: universal scopes avoid scope_segments, incremental bounds per-person work."""
    data = _rich_department(n_people=30, n_days=10, shifts_per_day=4)
    # Remove scoped allocation preferences for the universal-scope evaluate budget check.
    universal_only = copy.deepcopy(data)
    universal_only['policies'] = [
        p for p in universal_only['policies']
        if conditions.is_universal_scope(p['definition']['scope'])
        and p['definition']['rule']['kind'] not in {'block_quota'}
    ]
    seg_calls = 0
    real_segments = conditions.scope_segments

    def count_segments(*args, **kwargs):
        nonlocal seg_calls
        seg_calls += 1
        yield from real_segments(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(conditions, 'scope_segments', count_segments)
        validation.evaluate(universal_only, session_parts=True)
    assert seg_calls == 0, f'Universal-scope rules must bypass scope_segments, got {seg_calls} calls'

    # Incremental work budget: editing 1 shift visits ONLY affected people in overlaps and quotas,
    # and skips eligible_people for ordinary balance_goals (workload_spread still calls workload_normalization once).
    data_no_workload = copy.deepcopy(data)
    data_no_workload['policies'] = [
        p for p in data_no_workload['policies']
        if not (p['definition']['rule']['kind'] == 'balance_goal' and p['definition']['rule']['metric'] == 'workload')
    ]
    data_no_workload['input_manifest'] = input_manifest.manifest(data_no_workload)
    data_no_workload['fingerprint'] = data_no_workload['input_manifest']['token']
    previous = validation.evaluate(data_no_workload, session_parts=True)
    before_shifts = copy.deepcopy(data_no_workload['shifts'])
    prev_stamped = _stamp_previous(json.loads(json.dumps(previous)), data_no_workload)
    people = list(data_no_workload['people'])
    edited = data_no_workload['shifts'][0]
    new_pid = next(pid for pid in people if all(p['person_id'] != pid for p in edited['participants']))
    edited['participants'][0] = {**edited['participants'][0], 'id': _id('inc-budget'), 'person_id': new_pid}
    data_no_workload['input_manifest'] = input_manifest.manifest(data_no_workload)
    data_no_workload['fingerprint'] = data_no_workload['input_manifest']['token']
    scope = validation.incremental_edit_scope(
        data_no_workload, {'workspace': data_no_workload['workspace'], 'shifts': before_shifts}, prev_stamped, {}
    )
    assert scope is not None and len(scope['people']) == 2

    counts = Counter()
    real_overlaps = validation.evaluate_overlaps
    real_quotas = quotas.evaluate_quotas
    real_elig = candidate_evidence.candidate_eligible

    def counted_overlaps(d, **kwargs):
        counts['overlap_people'] += len(kwargs.get('commitments') or {})
        return real_overlaps(d, **kwargs)

    def counted_quotas(d, *args, **kwargs):
        subj = d.get('quota_subjects')
        counts['quota_subjects'] += len(subj) if subj is not None else len(d['people'])
        return real_quotas(d, *args, **kwargs)

    def counted_elig(*args, **kwargs):
        counts['candidate_eligible'] += 1
        return real_elig(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(validation, 'evaluate_overlaps', counted_overlaps)
        mp.setattr(quotas, 'evaluate_quotas', counted_quotas)
        mp.setattr(candidate_evidence, 'candidate_eligible', counted_elig)
        inc = validation.evaluate({**data_no_workload, '_partial': scope}, session_parts=True)
    assert counts['overlap_people'] <= len(scope['people'])
    assert counts['quota_subjects'] == len(scope['people'])
    assert counts['candidate_eligible'] == 0

    # bounded_assignment_scope must not expand pure per-person rules to all people/sessions.
    pure_data = copy.deepcopy(data_no_workload)
    pure_data['policies'] = [
        p for p in pure_data['policies']
        if p['definition']['rule']['kind'] in validation_scope.PURE_PERSON_RULE_KINDS
    ]
    bscope = validation_scope.bounded_assignment_scope(pure_data, [before_shifts[0]], [data_no_workload['shifts'][0]])
    base_scope = validation_scope.assignment_scope(pure_data, [before_shifts[0]], [data_no_workload['shifts'][0]])
    assert bscope is not None
    assert bscope['people'] == base_scope['people']
    assert len(bscope['people']) < len(pure_data['people'])
    assert len(bscope['shifts']) < len(pure_data['shifts'])

    # allocation_score_items work budget: person_free positive preferences evaluate once per unique signature,
    # not once per (person x shift), and overtime checks skip unassigned shifts once an assigned match exists.
    score_calls = Counter()
    real_apm = allocation_score.allocation_policy_matches
    real_ot = allocation_score.allocation_overtime_allowed

    def counted_apm(*args, **kwargs):
        score_calls['allocation_policy_matches'] += 1
        return real_apm(*args, **kwargs)

    def counted_ot(*args, **kwargs):
        score_calls['overtime'] += 1
        return real_ot(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(allocation_score, 'allocation_policy_matches', counted_apm)
        mp.setattr(allocation_score, 'allocation_overtime_allowed', counted_ot)
        score.schedule_score(data_no_workload, inc)
    # 40 shifts x 30 people would be 1,200 calls per policy; signature caching bounds it far below len(shifts) * len(people).
    assert score_calls['allocation_policy_matches'] < len(data_no_workload['shifts']) * 5
    # 6 overtime people x ~4 assigned shifts each, far below 6 * 40 = 240.
    assert 0 < score_calls['overtime'] < 6 * len(data_no_workload['shifts']) // 2


@pytest.mark.parametrize(
    'mutation',
    ['organisation_id', 'organisation_tz', 'department_id', 'policy_change', 'availability_add',
     'membership_change', 'workspace_dates'],
)
def test_incremental_receipt_invalidates_on_any_non_assignment_or_tenant_change(mutation):
    """Any policy, availability, membership, date, department, or org change rejects incremental reuse."""
    data = _rich_department(n_people=10, n_days=7, shifts_per_day=2)
    previous = _stamp_previous(validation.evaluate(data, session_parts=True), data)
    before = {'workspace': copy.deepcopy(data['workspace']), 'shifts': copy.deepcopy(data['shifts'])}

    mutated = copy.deepcopy(data)
    if mutation == 'organisation_id':
        mutated['organisation']['id'] = _id('other-org')
    elif mutation == 'organisation_tz':
        mutated['organisation']['timezone'] = 'UTC'
    elif mutation == 'department_id':
        other_dept = _id('other-dept')
        mutated['department']['id'] = other_dept
        mutated['workspace']['department_id'] = other_dept
    elif mutation == 'policy_change':
        mutated['policies'][0]['definition']['rule']['hours'] = 24
    elif mutation == 'availability_add':
        pid = next(iter(mutated['people']))
        mutated['availability'].append({
            'id': _id('new-leave'),
            'person_id': pid,
            'kind': 'recorded_leave',
            'start': '2026-10-02T00:00:00+02:00',
            'end': '2026-10-03T00:00:00+02:00',
        })
    elif mutation == 'membership_change':
        mutated['memberships'][0]['ends_on'] = '2026-10-04'
    elif mutation == 'workspace_dates':
        mutated['workspace']['ends_on'] = '2026-10-14'

    mutated['input_manifest'] = input_manifest.manifest(mutated)
    mutated['fingerprint'] = mutated['input_manifest']['token']
    assert validation.incremental_edit_scope(mutated, before, previous, {}) is None


@pytest.mark.parametrize('edit_kind', ['shift_time_change', 'shift_service_change'])
def test_session_setup_edit_disables_assignment_only_shortcuts_and_matches_full(edit_kind):
    """Session content edits (time/service changes) mark assignment_only=False and match full evaluate bit-for-bit."""
    data = _rich_department(n_people=10, n_days=7, shifts_per_day=2)
    previous = _stamp_previous(validation.evaluate(data, session_parts=True), data)
    before = {'workspace': copy.deepcopy(data['workspace']), 'shifts': copy.deepcopy(data['shifts'])}

    mutated = copy.deepcopy(data)
    if edit_kind == 'shift_time_change':
        mutated['shifts'][0]['end'] = '2026-10-01T13:00:00+02:00'
    else:
        other_svc = next(sid for sid in mutated['services'] if sid not in mutated['shifts'][0]['service_ids'])
        mutated['shifts'][0]['service_ids'] = [other_svc]

    mutated['input_manifest'] = input_manifest.manifest(mutated)
    mutated['fingerprint'] = mutated['input_manifest']['token']
    scope = validation.incremental_edit_scope(mutated, before, previous, {})
    assert scope is not None and scope['assignment_only'] is False
    inc = validation.evaluate({**mutated, '_partial': scope}, session_parts=True)
    full = validation.evaluate(mutated, session_parts=True)
    assert _public(inc) == _public(full)
    assert score.schedule_score(mutated, inc) == score.schedule_score(mutated, full)


def test_request_local_caches_never_leak_across_organisations_or_departments():
    """Even if cache dicts are shared across snapshots, org/dept/timezone differences never leak wrong answers."""
    org_a = _rich_department(org_tag='org-alpha', dept_tag='dept-1', tz='Etc/GMT-2', n_people=6, n_days=5, shifts_per_day=2)
    org_b = _rich_department(org_tag='org-beta', dept_tag='dept-2', tz='UTC', n_people=6, n_days=5, shifts_per_day=2)

    shared_caches = {
        '_policy_applies_cache': {},
        '_workload_matches_cache': {},
        '_line_index_cache': {},
        '_scope_matches_cache': {},
        '_scope_interval_cache': {},
        '_person_dates_cache': {},
    }

    # Evaluate org_a populating shared_caches, then evaluate org_b with the same dicts and verify exact match with fresh run.
    res_a_fresh = validation.evaluate(org_a, session_parts=True)
    res_b_fresh = validation.evaluate(org_b, session_parts=True)

    res_a_shared = validation.evaluate({**org_a, **shared_caches}, session_parts=True)
    res_b_shared = validation.evaluate({**org_b, **shared_caches}, session_parts=True)
    assert _public(res_a_shared) == _public(res_a_fresh)
    assert _public(res_b_shared) == _public(res_b_fresh)

    # Cross-department policy_applies must still fail closed even when a universal policy is cached.
    pol_a = org_a['policies'][0]
    shift_b = org_b['shifts'][0]
    a_b, b_b = aware(shift_b['start']), aware(shift_b['end'])
    view_b = {**org_b, '_policy_applies_cache': shared_caches['_policy_applies_cache']}
    assert validation.policy_applies(view_b, pol_a, next(iter(org_b['people'])), shift_b, a_b, b_b) is False

    # Same policy ID with changed department_id or timezone never leaks via universal goal_applies cache.
    goal_a = next(p for p in org_a['policies'] if p['definition']['rule']['kind'] == 'balance_goal')
    assert fairness.goal_applies(view_b, goal_a, next(iter(org_b['people'])), shift_b, a_b, b_b) is False

    # Shared _line_index_cache with changed locations hierarchy never leaks via session_matches signature cache.
    room = shift_b['location_id']
    parent = _id('parent-wing')
    loc_scope = {'location_id': parent}
    view_locs_1 = {**org_b, '_line_index_cache': shared_caches['_line_index_cache'],
                   'locations': {room: {'id': room, 'parent_id': parent}, parent: {'id': parent, 'parent_id': None}}}
    view_locs_2 = {**org_b, '_line_index_cache': shared_caches['_line_index_cache'],
                   'locations': {room: {'id': room, 'parent_id': None}, parent: {'id': parent, 'parent_id': None}}}
    assert validation.session_matches(view_locs_1, loc_scope, shift_b) is True
    assert validation.session_matches(view_locs_2, loc_scope, shift_b) is False


def test_qualified_interval_cache_respects_live_duty_category_expiry():
    """Live _duty_categories expiry mid-rota must invalidate qualified() across the expiry boundary."""
    data = _rich_department(n_people=4, n_days=6, shifts_per_day=1, include_overlaps=False, include_rot_leave=False)
    rank = next(iter(data['categories']))
    pid = next(iter(data['people']))
    # Captured rank has no end date, but live _duty_categories expires on day 3 (2026-10-04).
    data['_duty_categories'] = {
        rank: {'id': rank, 'active': True, 'starts_on': '2020-01-01', 'ends_on': '2026-10-04'},
    }
    data['_person_rows'] = validation.index_person_rows(data)
    data['_person_dates_cache'] = {}
    data['_qualification_cache'] = {}
    data['_categories_cache'] = {}
    early_shift = data['shifts'][0]  # 2026-10-01 (before expiry)
    late_shift = data['shifts'][4]   # 2026-10-05 (after expiry)
    defn = early_shift['type_snapshot']['definition']
    assert validation.qualified(data, pid, early_shift, defn, aware(early_shift['start']), aware(early_shift['end'])) is True
    assert validation.qualified(data, pid, late_shift, defn, aware(late_shift['start']), aware(late_shift['end'])) is False


def test_incremental_fallback_for_incomplete_quota_context():
    """Incomplete quota_context cleanly falls back to full evaluate_quotas and stays bit-identical."""
    data = _rich_department(n_people=10, n_days=7, shifts_per_day=2)
    data['quota_context']['complete'] = False
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    previous = validation.evaluate(data, session_parts=True)
    before_shifts = copy.deepcopy(data['shifts'])
    prev_stamped = _stamp_previous(json.loads(json.dumps(previous)), data)

    edited = data['shifts'][0]
    new_pid = next(pid for pid in data['people'] if all(p['person_id'] != pid for p in edited['participants']))
    edited['participants'][0] = {**edited['participants'][0], 'id': _id('fallback-q'), 'person_id': new_pid}
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']

    scope = validation.incremental_edit_scope(
        data, {'workspace': data['workspace'], 'shifts': before_shifts}, prev_stamped, {}
    )
    assert scope is not None
    inc = validation.evaluate({**data, '_partial': scope}, session_parts=True)
    full = validation.evaluate(data, session_parts=True)
    assert _public(inc) == _public(full)


def every_catalogue_rule():
    """A department whose rota is checked with a filled-in rule of each of the 30 RULE_CATALOGUE entries."""
    from packages.contracts.rule_catalogue import RULE_CATALOGUE

    dept_data = _rich_department(n_people=14, n_days=10, shifts_per_day=2)
    dept = dept_data['workspace']['department_id']
    people = sorted(dept_data['people'])
    seniors, trainees = people[:7], people[7:]
    svcs = sorted(dept_data['services'])
    rank_sen = next(iter(dept_data['categories']))
    rank_trn = _id('allcat:rank-trn')
    cap_sup = _id('allcat:cap-sup')
    cap_lead = _id('allcat:cap-lead')
    prog = _id('allcat:prog')
    room_a = next(iter(dept_data['locations']))
    room_b = _id('allcat:room-b')
    duty_day = next(iter(dept_data['types']))
    duty_sup = _id('allcat:duty-sup')
    start_s = dept_data['workspace']['starts_on']
    end_s = dept_data['workspace']['ends_on']
    off = '+02:00'

    dept_data['categories'][rank_trn] = {'id': rank_trn, 'name': 'Trainee', 'active': True, 'starts_on': '2020-01-01'}
    dept_data['capabilities'] = {
        cap_sup: {'id': cap_sup, 'name': 'Supervisor', 'active': True},
        cap_lead: {'id': cap_lead, 'name': 'Lead', 'active': True},
    }
    dept_data['programmes'] = {prog: {'id': prog, 'name': 'Residency', 'active': True}}
    dept_data['locations'][room_b] = {**dept_data['locations'][room_a], 'id': room_b, 'name': 'Suite B'}
    sup_def = TypeDefinition(
        requirements=[{'minimum': 1, 'maximum': 3}],
        supervision={'capability_id': cap_sup, 'trainee_category_ids': [rank_trn],
                     'trainees_per_supervisor': 2, 'programme_required': True},
    ).model_dump(mode='json')
    dept_data['types'][duty_sup] = {
        'id': duty_sup, 'department_id': dept, 'name': 'Supervised', 'active': True,
        'starts_on': '2020-01-01', 'revision': 1, 'definition': sup_def,
    }
    for m in dept_data['memberships']:
        if m['person_id'] in trainees:
            m['category_id'] = rank_trn
    dept_data['programme_memberships'] = [
        {'id': _id(f'allcat:pm-{pid}'), 'person_id': pid, 'programme_id': prog, 'starts_on': '2020-01-01'}
        for pid in trainees
    ]
    dept_data['grants'] = [
        {'id': _id(f'allcat:gr-{cap}-{pid}'), 'person_id': pid, 'department_id': dept,
         'capability_id': cap, 'service_id': None, 'starts_on': '2020-01-01', 'revoked': False}
        for pid in seniors for cap in (cap_sup, cap_lead)
    ]
    dept_data['availability'].append({
        'id': _id('allcat:ext'), 'person_id': seniors[1], 'kind': 'external_commitment',
        'start': f'{start_s}T09:00:00{off}', 'end': f'{start_s}T11:00:00{off}',
    })
    for idx, sh in enumerate(dept_data['shifts']):
        if idx % 2 == 1:
            sh['assignment_type_id'] = duty_sup
            sh['location_id'] = room_b
            sh['type_snapshot'] = {'id': duty_sup, 'name': 'Supervised', 'definition': copy.deepcopy(sup_def)}

    cat_specs = [
        ('team_leads', [{'id': 'l1', 'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [duty_day]}]}, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 2, 'level': 'mandatory'}}}], {}),
        ('people_per_session', [{'id': 'l1', 'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'target': {'value': 2, 'level': 'medium'}, 'max': {'value': 4, 'level': 'mandatory'}, 'apply': {'level': 'medium'}}, 'settings': {'staffing_combinations': {'groups': [{'conditions': [{'field': 'category_ids', 'values': [rank_sen]}]}, {'conditions': [{'field': 'category_ids', 'values': [rank_trn]}]}], 'combinations': [[1, 1], [2, 0]]}}}], {}),
        ('kind_per_session', [{'id': 'l1', 'who': {'conditions': [{'field': 'category_ids', 'values': [rank_sen]}]}, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'}}}], {}),
        ('supervision', [{'id': 'l1', 'who': {'conditions': [{'field': 'category_ids', 'values': [rank_sen]}]}, 'numbers': {'max': {'value': 1, 'level': 'mandatory'}}}], {}),
        ('duties_per_week', [{'id': 'l1', 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}}], {}),
        ('duties_per_month', [{'id': 'l1', 'starts_on': start_s, 'ends_on': end_s, 'numbers': {'max': {'value': 8, 'level': 'medium'}}}], {}),
        ('duties_per_period', [{'id': 'l1', 'numbers': {'max': {'value': 1, 'level': 'mandatory'}}}], {'max_duties': {'window': 'day'}}),
        ('hours_per_week', [{'id': 'l1', 'numbers': {'max': {'value': 24, 'level': 'mandatory'}}}], {}),
        ('hours_per_period', [{'id': 'l1', 'numbers': {'max': {'value': 10, 'level': 'mandatory'}}}], {'max_hours': {'window': 'day'}}),
        ('session_units_per_week', [{'id': 'l1', 'starts_on': start_s, 'ends_on': end_s, 'numbers': {'max': {'value': 5, 'level': 'medium'}}}], {}),
        ('other_counts_per_period', [{'id': 'l1', 'starts_on': start_s, 'ends_on': end_s, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}], {'block_quota': {'metric': 'session_units'}}),
        ('days_in_a_row', [{'id': 'l1', 'numbers': {'max': {'value': 3, 'level': 'mandatory'}}}, {'id': 'l2', 'numbers': {'min': {'value': 2, 'level': 'medium'}}}], {}),
        ('days_off_together', [{'id': 'l1', 'numbers': {'min': {'value': 2, 'level': 'medium'}}}], {}),
        ('weekends_in_a_row', [{'id': 'l1', 'numbers': {'max': {'value': 1, 'level': 'mandatory'}}}], {}),
        ('weekend_shape', [{'id': 'l1', 'numbers': {'apply': {'level': 'medium'}}}], {'weekend_shape': {'shape': 'complete'}}),
        ('shift_order', [{'id': 'l1', 'numbers': {'apply': {'level': 'medium'}}}], {'shift_succession': {'type_order': [duty_day, duty_sup]}}),
        ('rest_between_duties', [{'id': 'l1', 'numbers': {'min': {'value': 12, 'level': 'mandatory'}}}], {}),
        ('not_after', [{'id': 'l1', 'numbers': {'apply': {'level': 'mandatory'}}}], {'forbidden_transition': {'from_type_ids': [duty_sup], 'to_type_ids': [duty_day]}}),
        ('consecutive_duty_days', [{'id': 'l1', 'numbers': {'max': {'value': 2, 'level': 'mandatory'}}}], {'max_consecutive_duty_days': {'assignment_type_ids': [duty_day]}}),
        ('rest_after_duty_run', [{'id': 'l1', 'numbers': {'min': {'value': 24, 'level': 'mandatory'}}}], {'rest_after_duty_run': {'assignment_type_ids': [duty_day], 'run_days': 2}}),
        ('rest_after_series', [{'id': 'l1', 'numbers': {'apply': {'level': 'medium'}}}], {'shift_succession': {'from_type_ids': [duty_day], 'series_length': 2, 'rest_days': 1}}),
        ('travel_between_places', [{'id': 'l1', 'numbers': {'min': {'value': 30, 'level': 'mandatory'}}}], {'travel_buffer': {'from_location_id': room_a, 'to_location_id': room_b}}),
        ('together_apart', [{'id': 'l1', 'numbers': {'apply': {'level': 'medium'}}}], {'together_apart': {'mode': 'apart', 'person_ids': trainees[:2]}}),
        ('companion_cover', [{'id': 'l1', 'who': {'conditions': [{'field': 'category_ids', 'values': [rank_sen]}]}, 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}], {'minimum_cover': {'when_person_ids': [trainees[0]]}}),
        ('protected_time', [{'id': 'l1', 'who': {'conditions': [{'field': 'person_ids', 'values': [trainees[1]]}]}, 'weekdays': [4], 'start_time': '08:00', 'end_time': '12:00', 'numbers': {'apply': {'level': 'mandatory'}}}], {}),
        ('keep_off', [{'id': 'l1', 'who': {'conditions': [{'field': 'person_ids', 'values': [trainees[2]]}]}, 'weekdays': [5], 'start_time': '08:00', 'end_time': '12:00', 'numbers': {'apply': {'level': 'mandatory'}}}], {}),
        ('allocation_order', [
            {'id': 'l1', 'where': {'conditions': [{'field': 'service_ids', 'values': [svcs[0]]}]}, 'numbers': {'session_priority': {'value': 5, 'level': 'medium'}}},
            {'id': 'l2', 'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [duty_sup]}]}, 'numbers': {'session_priority': {'value': 4, 'level': 'medium'}}, 'settings': {'allocation_preference': {'priority': 0, 'first_trainee_places': True}}},
        ], {'allocation_preference': {'priority': 0}}),
        ('preferences', [{'id': 'l1', 'where': {'conditions': [{'field': 'service_ids', 'values': [svcs[1]]}]}, 'numbers': {'priority': {'value': 4, 'level': 'medium'}}}], {}),
        ('overtime_offers', [{'id': 'l1', 'who': {'conditions': [{'field': 'person_ids', 'values': seniors[:3]}]}, 'numbers': {'apply': {'level': 'medium'}}}], {'allocation_overtime': {'volunteer_required': False}}),
        ('fair_share', [{'id': 'l1', 'numbers': {'apply': {'level': 'medium'}}}], {'balance_goal': {'metric': 'duties'}}),
    ]
    assert {cid for cid, _, _ in cat_specs} == {e['id'] for e in RULE_CATALOGUE}
    dept_data['policies'] = [
        {
            'id': _id(f'allcat:pol-{cid}'),
            'name': f'cat-{cid}',
            'kind': 'catalogue',
            'department_id': dept,
            'status': 'active',
            'active': True,
            'revision': 1,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'rule': {
                    'kind': 'catalogue', 'id': cid, 'on': True, 'settings': settings,
                    'lines': [{**ln, 'id': _id(f'allcat:{cid}:{ln["id"]}')} for ln in lines],
                },
                'scope': {},
                'severity': 'mandatory',
            }).model_dump(mode='json'),
        }
        for cid, lines, settings in cat_specs
    ]
    return dept_data


def test_all_rule_catalogue_categories_and_allocation_order_equivalence():
    """All 30 RULE_CATALOGUE categories (incl. allocation_order, first_trainee_places, staffing_combinations,
    duty_runs, rotations, external work, partial segments) stay bit-identical across incremental & full evaluation."""
    dept_data = every_catalogue_rule()
    people = sorted(dept_data['people'])
    dept_data['input_manifest'] = input_manifest.manifest(dept_data)
    dept_data['fingerprint'] = dept_data['input_manifest']['token']

    previous = validation.evaluate(dept_data, session_parts=True)
    for step in range(3):
        before_shifts = copy.deepcopy(dept_data['shifts'])
        prev_stamped = _stamp_previous(json.loads(json.dumps(previous)), dept_data)
        target = dept_data['shifts'][step * 2]
        cand = people[(step * 3 + 2) % len(people)]
        if target['participants'] and all(p['person_id'] != cand for p in target['participants']):
            target['participants'][0] = {**target['participants'][0], 'id': _id(f'allcat:ed-{step}-{cand}'), 'person_id': cand}
        dept_data['input_manifest'] = input_manifest.manifest(dept_data)
        dept_data['fingerprint'] = dept_data['input_manifest']['token']
        scope = validation.incremental_edit_scope(
            dept_data, {'workspace': dept_data['workspace'], 'shifts': before_shifts}, prev_stamped, {}
        )
        assert scope is not None
        inc = validation.evaluate({**dept_data, '_partial': scope}, session_parts=True)
        full = validation.evaluate(dept_data, session_parts=True)
        assert _public(inc) == _public(full)
        assert score.schedule_score(dept_data, inc) == score.schedule_score(dept_data, full)
        previous = inc


def test_scope_matches_cache_invalidates_on_shallow_copy_and_fact_edits():
    """Sharing _scope_matches_cache / _categories_cache / _capabilities_cache across modified copies never leaks."""
    data = _rich_department(n_people=6, n_days=5, shifts_per_day=2, include_overlaps=False, include_rot_leave=False)
    pid = next(iter(data['people']))
    rank = next(iter(data['categories']))
    shift = data['shifts'][0]
    a, b = aware(shift['start']), aware(shift['end'])
    scope = {'category_ids': [rank]}

    cached = {**data, '_scope_matches_cache': {}, '_categories_cache': {}, '_capabilities_cache': {},
              '_line_index_cache': {}, '_person_dates_cache': {}}
    assert conditions.scope_matches_throughout(cached, scope, pid, shift, a, b, rotation_at=a) is True
    assert conditions.scope_matches_throughout(cached, scope, pid, shift, a, b) is True
    assert rank in validation.categories_for(cached, pid, a, b)

    # Shallow copy changing memberships must immediately return False / empty set despite sharing cache dicts.
    no_memberships = {**cached, 'memberships': []}
    assert conditions.scope_matches_throughout(no_memberships, scope, pid, shift, a, b, rotation_at=a) is False
    assert conditions.scope_matches_throughout(no_memberships, scope, pid, shift, a, b) is False
    assert validation.categories_for(no_memberships, pid, a, b) == set()

    # In-place list mutation (.clear()) must also invalidate via length check.
    inplace = copy.deepcopy(data)
    inplace['_scope_matches_cache'] = {}
    inplace['_categories_cache'] = {}
    assert conditions.scope_matches_throughout(inplace, scope, pid, shift, a, b, rotation_at=a) is True
    inplace['memberships'].clear()
    assert conditions.scope_matches_throughout(inplace, scope, pid, shift, a, b, rotation_at=a) is False
    assert validation.categories_for(inplace, pid, a, b) == set()

    # Shallow copy changing grants must invalidate capabilities_for.
    cap = _id('cap-inval')
    dept = data['workspace']['department_id']
    with_grant = {
        **data,
        'capabilities': {cap: {'id': cap, 'active': True}},
        'grants': [{'id': _id('g1'), 'person_id': pid, 'department_id': dept,
                    'capability_id': cap, 'service_id': None, 'starts_on': '2020-01-01', 'revoked': False}],
        '_capabilities_cache': {},
    }
    assert cap in validation.capabilities_for(with_grant, pid, shift, a, b)
    assert validation.capabilities_for({**with_grant, 'grants': []}, pid, shift, a, b) == set()

    # Shallow copies replacing programmes, cohorts, or rotation_types must also invalidate bound_fact_cache.
    prog_id, cohort_id, rot_type_id = _id('bf:prog'), _id('bf:cohort'), _id('bf:rtype')
    base_ext = {
        **data,
        'programmes': {prog_id: {'id': prog_id, 'name': 'Prog', 'active': True}},
        'cohorts': {cohort_id: {'id': cohort_id, 'name': 'Cohort', 'programme_id': prog_id, 'active': True}},
        'rotation_types': {rot_type_id: {'id': rot_type_id, 'name': 'Ward', 'active': True}},
        'programme_memberships': [{'id': _id('bf:pm'), 'person_id': pid, 'programme_id': prog_id,
                                   'cohort_id': cohort_id, 'starts_on': '2020-01-01', 'ends_on': None}],
        'rotations': [{'id': _id('bf:rot'), 'person_id': pid, 'rotation_type_id': rot_type_id,
                       'cohort_id': cohort_id, 'starts_on': '2020-01-01', 'ends_on': None}],
        '_scope_matches_cache': {},
    }
    prog_scope = {'programme_id': prog_id}
    rot_scope = {'rotation_type_id': rot_type_id}
    assert conditions.scope_matches_throughout(base_ext, prog_scope, pid, shift, a, b, rotation_at=a) is True
    assert conditions.scope_matches_throughout({**base_ext, 'programmes': {}}, prog_scope, pid, shift, a, b, rotation_at=a) is False
    assert conditions.bound_fact_cache(base_ext['_scope_matches_cache'], {**base_ext, 'cohorts': {}}) is None
    assert conditions.scope_matches_throughout(base_ext, rot_scope, pid, shift, a, b, rotation_at=a) is True
    assert conditions.scope_matches_throughout({**base_ext, 'rotation_types': {}}, rot_scope, pid, shift, a, b, rotation_at=a) is False


def test_location_ancestry_cache_invalidates_on_inplace_parent_edit():
    """Mutating a location's parent_id in-place immediately updates session_matches, scope_matches_throughout, and setup."""
    data = _rich_department(n_people=4, n_days=4, shifts_per_day=1, include_overlaps=False, include_rot_leave=False)
    shift = data['shifts'][0]
    room = shift['location_id']
    loc_type = data['locations'][room]['location_type_id']
    wing_a, wing_b = _id('loc-wing-a'), _id('loc-wing-b')
    data['locations'][wing_a] = {'id': wing_a, 'name': 'Wing A', 'parent_id': None,
                                 'location_type_id': loc_type, 'capacity': 50, 'active': True}
    data['locations'][wing_b] = {'id': wing_b, 'name': 'Wing B', 'parent_id': None,
                                 'location_type_id': loc_type, 'capacity': 50, 'active': False}
    data['locations'][room]['parent_id'] = wing_a

    view = {**data, '_line_index_cache': {}, '_scope_matches_cache': {}}
    scope_a = {'location_id': wing_a}
    scope_b = {'location_id': wing_b}
    pid = next(iter(data['people']))
    a, b = aware(shift['start']), aware(shift['end'])

    assert validation.session_matches(view, scope_a, shift) is True
    assert validation.session_matches(view, scope_b, shift) is False
    assert conditions.scope_matches_throughout(view, scope_a, pid, shift, a, b) is True
    assert conditions.scope_matches_throughout(view, scope_b, pid, shift, a, b) is False

    # Mutate parent_id IN-PLACE (same dict object identity!) to inactive wing_b.
    view['locations'][room]['parent_id'] = wing_b
    assert validation.session_matches(view, scope_a, shift) is False
    assert validation.session_matches(view, scope_b, shift) is True
    assert conditions.scope_matches_throughout(view, scope_a, pid, shift, a, b) is False
    assert conditions.scope_matches_throughout(view, scope_b, pid, shift, a, b) is True

    # validate_session_setup must also reflect the in-place parent change on a subsequent call.
    codes_before = []
    view['locations'][room]['parent_id'] = wing_a
    validation.validate_session_setup(view, shift, view['shifts'], shift['type_snapshot']['definition'],
                                      lambda code, *args, **kwargs: codes_before.append(code))
    assert 'LOCATION_INACTIVE' not in codes_before
    codes_after = []
    view['locations'][room]['parent_id'] = wing_b
    validation.validate_session_setup(view, shift, view['shifts'], shift['type_snapshot']['definition'],
                                      lambda code, *args, **kwargs: codes_after.append(code))
    assert 'LOCATION_INACTIVE' in codes_after


def test_is_universal_scope_rejects_unknown_falsy_keys():
    """Any unknown scope key (even falsy) or non-None conditions value must force the slow path."""
    assert conditions.is_universal_scope({}) is True
    assert conditions.is_universal_scope({'weekdays': [0, 1, 2, 3, 4, 5, 6], 'start_time': '00:00', 'end_time': '24:00'}) is True
    assert conditions.is_universal_scope({'person_id': None, 'service_ids': [], 'conditions': None}) is True
    for unknown in ({'unknown_flag': False}, {'future_filter': []}, {'extra_field': None},
                    {'custom_text': ''}, {'_private_flag': False}):
        assert conditions.is_universal_scope(unknown) is False, unknown
    for cond in ({'all': []}, {'any': []}, {'match': 'all', 'conditions': []}, {}, {'field': 'tags', 'op': 'any', 'values': []}):
        assert conditions.is_universal_scope({'conditions': cond}) is False, cond


def test_recorded_origin_main_baseline_parity(monkeypatch):
    """Prove exact bit-for-bit parity against unmodified origin/main (aed9ceb69f) recorded outputs (full & incremental)."""
    from collections import Counter
    import hashlib
    from packages.domain.validation import finding_observations

    from packages.domain import fairness, finding_causes

    # The recorded aed9ceb69f digests include engine_version and the input_manifest fingerprints, so pinning the
    # versions they were recorded with checks exact domain-output parity without recording the digests again.
    monkeypatch.setattr(validation, 'ENGINE_VERSION', 'manual-core-73')
    monkeypatch.setattr(solver_rules, 'COMPILER_VERSION', 'cp-sat-69')
    monkeypatch.setattr(score, 'VERSION', 'score-v15')
    monkeypatch.setattr(fairness, 'VERSION', 'fairness-v15')
    monkeypatch.setattr(finding_causes, 'DIAGNOSTIC_VERSION', 'finding-causes-v4')
    d0 = _rich_department(n_people=10, n_days=7, shifts_per_day=2)
    d1 = copy.deepcopy(d0)
    sh = d1['shifts'][0]
    new_pid = next(pid for pid in sorted(d1['people']) if all(p['person_id'] != pid for p in sh['participants']))
    sh['participants'][0] = {**sh['participants'][0], 'id': _id('main-ref-edit'), 'person_id': new_pid}
    d1['input_manifest'] = input_manifest.manifest(d1)
    d1['fingerprint'] = d1['input_manifest']['token']

    # Recorded verbatim from unmodified origin/main commit aed9ceb69f (PYTHONHASHSEED=0; contracts hash excluded so
    # unrelated schema additions do not churn this domain-output digest).
    expected = [
        {
            'valid': False, 'errors': 5, 'warnings': 22, 'n_findings': 27,
            'codes': [('BALANCE_GOAL', 8), ('QUOTA_ABOVE_TARGET', 2), ('QUOTA_BELOW_MINIMUM', 4),
                      ('QUOTA_BELOW_TARGET', 4), ('ROTATION_LEAVE_NOT_ALLOWED', 1),
                      ('RUN_TOO_SHORT', 4), ('WORK_TOGETHER', 4)],
            'score': 59, 'publishable': False,
            'components': {'coverage': 1.0, 'rules': 0.9231, 'fairness': 0.5929, 'preferences': 0.5549, 'stability': None},
            'n_alloc_items': 37, 'alloc_sha': 'a7409669f6880e84',
            'pub_sha': 'd74c1814cb6fab22', 'score_sha': '50cf3cb2e589536a',
        },
        {
            'valid': False, 'errors': 5, 'warnings': 25, 'n_findings': 30,
            'codes': [('BALANCE_GOAL', 8), ('DAYS_OFF_SHORT', 1), ('QUOTA_ABOVE_TARGET', 2),
                      ('QUOTA_BELOW_MINIMUM', 4), ('QUOTA_BELOW_TARGET', 4),
                      ('ROTATION_LEAVE_NOT_ALLOWED', 1), ('RUN_TOO_SHORT', 4), ('WORK_TOGETHER', 6)],
            'score': 59, 'publishable': False,
            'components': {'coverage': 1.0, 'rules': 0.9231, 'fairness': 0.5929, 'preferences': 0.5429, 'stability': None},
            'n_alloc_items': 37, 'alloc_sha': '668bfd0c7d9a18b9',
            'pub_sha': '211a6ed224cacaee', 'score_sha': '5c01accb0983740b',
        },
    ]

    def check_against_baseline(data, ev, exp):
        pub = _public(ev)
        # The recorded digests predate finding_key and evidence_state: only those added keys are set aside.
        assert all(f['finding_key'] for f in finding_observations(pub))

        def recorded_fields(value):
            if isinstance(value, dict):
                return {k: recorded_fields(v) for k, v in value.items() if k not in {'finding_key', 'evidence_state'}}
            return [recorded_fields(v) for v in value] if isinstance(value, list) else value
        pub_domain = {k: recorded_fields(v) if k == 'findings' else v for k, v in pub.items() if k != 'contracts'}
        sc = score.schedule_score(data, ev)
        rules = conditions.active_rules(data['policies'], context=data)
        ai = allocation_score.allocation_score_items({**data, 'policies': rules})
        ai_norm = [(it['person_id'], it['policy']['id'] if isinstance(it.get('policy'), dict) else None,
                    it['label'], str(it['weight']), str(it['loss']), str(it['active'])) for it in ai]
        assert pub['valid'] == exp['valid']
        assert pub['error_count'] == exp['errors']
        assert pub['warning_count'] == exp['warnings']
        assert len(pub['findings']) == exp['n_findings']
        assert sorted(Counter(f['code'] for f in pub['findings']).items()) == exp['codes']
        assert sc['score'] == exp['score']
        assert sc['publishable'] == exp['publishable']
        assert {k: v['value'] for k, v in sc['components'].items()} == exp['components']
        assert len(ai_norm) == exp['n_alloc_items']
        assert hashlib.sha256(json.dumps(ai_norm, sort_keys=True).encode()).hexdigest()[:16] == exp['alloc_sha']
        assert hashlib.sha256(json.dumps(pub_domain, sort_keys=True, default=str).encode()).hexdigest()[:16] == exp['pub_sha']
        assert hashlib.sha256(json.dumps(sc, sort_keys=True, default=str).encode()).hexdigest()[:16] == exp['score_sha']

    ev0 = validation.evaluate(d0, session_parts=True)
    check_against_baseline(d0, ev0, expected[0])

    # Step 1: BOTH full evaluate() and incremental evaluate() must match recorded 02a3ce32b baseline verbatim!
    ev1_full = validation.evaluate(d1, session_parts=True)
    check_against_baseline(d1, ev1_full, expected[1])

    prev0 = _stamp_previous(json.loads(json.dumps(ev0)), d0)
    scope1 = validation.incremental_edit_scope(d1, {'workspace': d0['workspace'], 'shifts': d0['shifts']}, prev0, {})
    assert scope1 is not None and scope1['assignment_only'] is True
    ev1_inc = validation.evaluate({**d1, '_partial': scope1}, session_parts=True)
    check_against_baseline(d1, ev1_inc, expected[1])


def test_allocation_score_unsupervised_duty_with_supervisor_preferences_no_crash():
    """Unsupervised duties with supervisor/mentor/supervisor-group allocation preferences must not raise TypeError."""
    data = _rich_department(n_people=6, n_days=4, shifts_per_day=1, include_overlaps=False, include_rot_leave=False)
    dept = data['workspace']['department_id']
    people = sorted(data['people'])
    trainee, supervisor = people[0], people[1]
    data['mentorships'] = [{'id': _id('unsup:m1'), 'person_id': trainee, 'mentor_id': supervisor, 'starts_on': '2020-01-01', 'ends_on': None}]
    for sh in data['shifts']:
        sh['participants'] = [
            {'id': _id(f'unsup:{sh["id"]}:{trainee}'), 'person_id': trainee,
             'start': sh['start'], 'end': sh['end'], 'participation': 'staff', 'overtime': False}
        ]
    for name, body in (
        ('named_sup', {'priority': 5, 'supervisor_ids': [supervisor]}),
        ('mentor', {'priority': 5, 'supervisor_relationship': 'mentor'}),
        ('bal_sup', {'priority': 5, 'balance_by': 'supervisor'}),
        ('bal_sup_group', {'priority': 5, 'balance_by': 'supervisor_group', 'supervisor_ids': [supervisor]}),
    ):
        d = copy.deepcopy(data)
        d['policies'] = [{
            'id': _id(f'unsup-pol:{name}'), 'name': name, 'kind': 'allocation_preference',
            'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
            'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'rule': {'kind': 'allocation_preference', **body},
                'scope': {}, 'severity': 'advisory',
            }).model_dump(mode='json'),
        }]
        d['input_manifest'] = input_manifest.manifest(d)
        d['fingerprint'] = d['input_manifest']['token']
        ev = validation.evaluate(d)
        sc = score.schedule_score(d, ev)
        assert isinstance(sc['score'], (int, float)), name


def test_companion_supervisor_cover_on_unsupervised_duty_incremental_parity():
    """companion_count='supervisor' on unsupervised duties must load supervisor commitments in partial & incremental paths."""
    data = _rich_department(n_people=6, n_days=4, shifts_per_day=2, include_overlaps=False, include_rot_leave=False)
    dept = data['workspace']['department_id']
    rank = next(iter(data['categories']))
    people = sorted(data['people'])
    sup_pid, other_pid = people[0], people[1]
    # Put sup_pid as 'supervisor' on two overlapping unsupervised shifts on day 0, plus other_pid on day 1.
    s0, s1, s2 = data['shifts'][0], data['shifts'][1], data['shifts'][2]
    s1['start'], s1['end'] = s0['start'], s0['end']
    s0['participants'] = [{'id': _id('comp:s0'), 'person_id': sup_pid, 'start': s0['start'], 'end': s0['end'],
                           'participation': 'supervisor', 'overtime': False}]
    s1['participants'] = [{'id': _id('comp:s1'), 'person_id': sup_pid, 'start': s1['start'], 'end': s1['end'],
                           'participation': 'supervisor', 'overtime': False}]
    s2['participants'] = [{'id': _id('comp:s2'), 'person_id': other_pid, 'start': s2['start'], 'end': s2['end'],
                           'participation': 'staff', 'overtime': False}]
    data['shifts'] = [s0, s1, s2]
    data['focus_ids'] = [s0['id'], s1['id'], s2['id']]
    data['policies'] = [{
        'id': _id('comp:pol'), 'name': 'Companion supervisor cover', 'kind': 'minimum_cover',
        'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({
            'rule': {
                'kind': 'minimum_cover', 'minimum': 1, 'companion_count': 'supervisor',
                'when_conditions': {'conditions': [{'field': 'category_ids', 'values': [rank]}]},
            },
            'scope': {}, 'severity': 'mandatory',
        }).model_dump(mode='json'),
    }]
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    prev = validation.evaluate(data, session_parts=True)
    before_shifts = copy.deepcopy(data['shifts'])

    mutated = copy.deepcopy(data)
    mutated['shifts'][2]['participants'] = []
    mutated['input_manifest'] = input_manifest.manifest(mutated)
    mutated['fingerprint'] = mutated['input_manifest']['token']
    full = validation.evaluate(mutated, session_parts=True)

    scope = validation.incremental_edit_scope(
        mutated, {'workspace': data['workspace'], 'shifts': before_shifts},
        _stamp_previous(json.loads(json.dumps(prev)), data), {},
    )
    assert scope is not None
    inc = validation.evaluate({**mutated, '_partial': scope}, session_parts=True)
    assert _public(inc) == _public(full)

    # Also verify non-complete partial (admission check) with both explain_findings=True and False.
    bscope = validation_scope.bounded_assignment_scope(mutated, [before_shifts[0]], [mutated['shifts'][0]])
    if bscope is not None:
        for explain in (True, False):
            part = validation_scope.evaluate_assignments(mutated, bscope, explain_findings=explain)
            full_s0_codes = sorted(f['code'] for f in full['findings'] if f.get('shift_id') == s0['id'])
            part_s0_codes = sorted(f['code'] for f in part['findings'] if f.get('shift_id') == s0['id'])
            assert part_s0_codes == full_s0_codes


@pytest.mark.parametrize('rule_kind', ['block_quota', 'max_duties'])
def test_incremental_edit_scope_detects_override_reason_changes(rule_kind):
    """Adding or removing override_reason on the same assignment ID must trigger incremental recomputation."""
    data = _rich_department(n_people=4, n_days=5, shifts_per_day=1, include_overlaps=False, include_rot_leave=False)
    dept = data['workspace']['department_id']
    people = sorted(data['people'])
    a_pid, b_pid = people[0], people[1]
    data['shifts'] = data['shifts'][:3]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    for idx, (pid, reason) in enumerate(((a_pid, None), (a_pid, 'Approved exception reason'), (b_pid, None))):
        sh = data['shifts'][idx]
        sh['participants'] = [{
            'id': _id(f'ovr:{idx}'), 'person_id': pid, 'start': sh['start'], 'end': sh['end'],
            'participation': 'staff', 'overtime': False, 'override_reason': reason,
        }]
    rule = ({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
             'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']}
            if rule_kind == 'block_quota'
            else {'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    data['policies'] = [{
        'id': _id(f'ovr-pol:{rule_kind}'), 'name': f'Limit {rule_kind}', 'kind': rule_kind,
        'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({
            'rule': rule, 'scope': {}, 'severity': 'mandatory', 'exception_allowed': True,
        }).model_dump(mode='json'),
    }]
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    prev = validation.evaluate(data, session_parts=True)
    before_shifts = copy.deepcopy(data['shifts'])

    # Remove override_reason on assignment 1 (same assignment ID, same person).
    mutated = copy.deepcopy(data)
    mutated['shifts'][1]['participants'][0]['override_reason'] = None
    mutated['input_manifest'] = input_manifest.manifest(mutated)
    mutated['fingerprint'] = mutated['input_manifest']['token']

    scope = validation.incremental_edit_scope(
        mutated, {'workspace': data['workspace'], 'shifts': before_shifts},
        _stamp_previous(json.loads(json.dumps(prev)), data), {},
    )
    assert scope is not None and a_pid in scope['people']
    inc = validation.evaluate({**mutated, '_partial': scope}, session_parts=True)
    full = validation.evaluate(mutated, session_parts=True)
    assert _public(inc) == _public(full)
    assert score.schedule_score(mutated, inc) == score.schedule_score(mutated, full)
    assert full['error_count'] >= 1 and inc['error_count'] == full['error_count']


def test_incremental_quotas_refresh_renamed_person_and_rule_names():
    """Renaming a person or a quota policy while editing another person's shift refreshes quota rows cleanly."""
    data = _rich_department(n_people=4, n_days=5, shifts_per_day=1, include_overlaps=False, include_rot_leave=False)
    dept = data['workspace']['department_id']
    people = sorted(data['people'])
    a_pid, b_pid = people[0], people[1]
    data['shifts'] = data['shifts'][:3]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    for idx, pid in enumerate((a_pid, a_pid, b_pid)):
        sh = data['shifts'][idx]
        sh['participants'] = [{
            'id': _id(f'ren:{idx}'), 'person_id': pid, 'start': sh['start'], 'end': sh['end'],
            'participation': 'staff', 'overtime': False,
        }]
    data['policies'] = [{
        'id': _id('ren:pol'), 'name': 'Original Quota', 'kind': 'block_quota',
        'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({
            'rule': {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
                     'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']},
            'scope': {}, 'severity': 'mandatory',
        }).model_dump(mode='json'),
    }]
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']
    prev = validation.evaluate(data, session_parts=True)
    before_shifts = copy.deepcopy(data['shifts'])

    for mode in ('rename_person', 'rename_rule'):
        mutated = copy.deepcopy(data)
        mutated['shifts'][2]['participants'] = []
        if mode == 'rename_person':
            mutated['people'][a_pid]['display_name'] = 'Renamed Synthetic Clinician'
        else:
            mutated['policies'][0]['name'] = 'Renamed Quota Policy'
            mutated['policies'][0]['revision'] = 2
        mutated['input_manifest'] = input_manifest.manifest(mutated)
        mutated['fingerprint'] = mutated['input_manifest']['token']
        scope = validation.incremental_edit_scope(
            mutated, {'workspace': data['workspace'], 'shifts': before_shifts},
            _stamp_previous(json.loads(json.dumps(prev)), data), {},
        )
        assert scope is not None
        inc = validation.evaluate({**mutated, '_partial': scope}, session_parts=True)
        full = validation.evaluate(mutated, session_parts=True)
        assert _public(inc) == _public(full), mode


def test_extended_features_programmes_cohorts_mentorships_date_sets_resources_series_equivalence():
    """Programmes, cohorts, mentorships, date sets, resource pools, recurring-series hints, and trial ranking stay bit-identical."""
    data = _rich_department(n_people=10, n_days=8, shifts_per_day=2)
    dept = data['workspace']['department_id']
    people = sorted(data['people'])
    prog_id, cohort_id, pool_id, dset_id, series_id = (
        _id('ext:prog'), _id('ext:cohort'), _id('ext:pool'), _id('ext:dset'), _id('ext:series')
    )
    data['programmes'] = {prog_id: {'id': prog_id, 'name': 'Fellowship', 'active': True}}
    data['cohorts'] = {cohort_id: {'id': cohort_id, 'name': 'Cohort 2026', 'active': True}}
    for rot in data['rotations']:
        rot['cohort_id'] = cohort_id
    data['programme_memberships'] = [
        {'id': _id(f'ext:pm-{pid}'), 'person_id': pid, 'programme_id': prog_id,
         'cohort_id': cohort_id, 'starts_on': '2020-01-01', 'ends_on': '2027-01-01'}
        for pid in people[:5]
    ]
    data['mentorships'] = [
        {'id': _id(f'ext:m-{i}'), 'person_id': people[i], 'mentor_id': people[5 + i],
         'starts_on': '2020-01-01', 'ends_on': None, 'strength': 'preferred'}
        for i in range(4)
    ]
    data['date_sets'] = {
        dset_id: {
            'id': dset_id, 'department_id': dept, 'name': 'Teaching Days', 'active': True, 'revision': 1,
            'entries': [{'id': _id('ext:dset-entry'), 'name': 'Grand Rounds', 'repeat': 'once',
                         'first_day': '2026-10-03', 'last_day': '2026-10-05'}],
        }
    }
    data['resource_pools'] = {
        pool_id: {'id': pool_id, 'department_id': dept, 'name': 'Scanner', 'capacity': 1, 'active': True}
    }
    data['series'] = {
        series_id: {'id': series_id, 'department_id': dept, 'usual_assignees_fixed': False,
                    'usual_assignee_ids': [people[0], people[1]]}
    }
    for idx, sh in enumerate(data['shifts']):
        if idx < 4:
            sh['type_snapshot']['definition']['resources'] = [
                {'resource_pool_id': pool_id, 'units': 1, 'from_minute': 0}
            ]
        if idx % 3 == 0:
            sh['series_id'] = series_id
    # The same mentor supervises their trainee on 1 October (outside the date set) and on 3 October (inside it).
    trainee, mentor = people[2], people[7]
    outside, inside = data['shifts'][1], data['shifts'][4]
    for sh in (outside, inside):
        sh['participants'] = [
            {'id': _id(f"ext:pair-{sh['id']}-{pid}"), 'person_id': pid, 'start': sh['start'], 'end': sh['end'],
             'participation': role, 'overtime': False}
            for pid, role in ((mentor, 'supervisor'), (trainee, 'staff'))
        ]
    data['policies'].extend([
        {
            'id': _id('ext:pol-prog'), 'name': 'Fellowship week cap', 'kind': 'max_duties',
            'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
            'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'rule': {'kind': 'max_duties', 'maximum': 3, 'window': 'week'},
                'scope': {'programme_id': prog_id, 'conditions': {'conditions': [
                    {'field': 'cohort_ids', 'op': 'any', 'values': [cohort_id]},
                ]}},
                'severity': 'mandatory',
            }).model_dump(mode='json'),
        },
        {
            'id': _id('ext:pol-dset'), 'name': 'Teaching days preference', 'kind': 'allocation_preference',
            'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
            'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'rule': {'kind': 'allocation_preference', 'priority': 4, 'supervisor_relationship': 'mentor'},
                'scope': {'conditions': {'conditions': [
                    {'field': 'date_set_ids', 'op': 'any', 'values': [dset_id]},
                ]}},
                'severity': 'advisory',
            }).model_dump(mode='json'),
        },
    ])
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']

    def teaching_days_kept(snapshot):
        """How many duties each person has that meet the date-set preference."""
        prepared = {**snapshot, '_date_set_cache': date_sets.prepare_date_sets(snapshot)}
        return {row['person_id']: row['active'] for row in allocation_score.allocation_score_items(prepared)
                if row['policy'] and row['policy']['id'] == _id('ext:pol-dset') and row['active']}

    assert [aware(sh['start']).astimezone(ZoneInfo('Etc/GMT-2')).day for sh in (outside, inside)] == [1, 3]
    assert teaching_days_kept(data) == {trainee: 1}  # Only the duty inside the date set counts.

    ev0 = validation.evaluate(data, session_parts=True)
    # Check placement_effects (fill/swap option ranking) using shared prepared trials vs fresh full evaluations.
    effects = score.placement_effects(data, ev0, data['shifts'][0]['id'], people[:4])
    assert len(effects) == 4

    # Multi-shift edit across series + resource-pool shifts: incremental must equal full bit-for-bit.
    before_shifts = copy.deepcopy(data['shifts'])
    mutated = copy.deepcopy(data)
    for idx, cand in ((0, people[7]), (3, people[8]), (4, people[9])):
        sh = mutated['shifts'][idx]
        assert all(p['person_id'] != cand for p in sh['participants'])
        sh['participants'][0] = {**sh['participants'][0], 'id': _id(f'ext:ed-{idx}'), 'person_id': cand}
    assert teaching_days_kept(mutated) == {}  # The edit takes the mentor off the date-set duty.
    mutated['input_manifest'] = input_manifest.manifest(mutated)
    mutated['fingerprint'] = mutated['input_manifest']['token']

    scope = validation.incremental_edit_scope(
        mutated, {'workspace': data['workspace'], 'shifts': before_shifts},
        _stamp_previous(json.loads(json.dumps(ev0)), data), {},
    )
    assert scope is not None
    inc = validation.evaluate({**mutated, '_partial': scope}, session_parts=True)
    full = validation.evaluate(mutated, session_parts=True)
    assert _public(inc) == _public(full)
    assert score.schedule_score(mutated, inc) == score.schedule_score(mutated, full)


@pytest.mark.parametrize('strength', ['medium', 'off'])
def test_mandatory_share_cap_incremental_and_partial_parity(strength):
    """Mandatory share caps (#4048) must never drop a newly assigned person in incremental or partial swap checks."""
    data = _rich_department(n_people=6, n_days=5, shifts_per_day=2, include_overlaps=False, include_rot_leave=False)
    dept = data['workspace']['department_id']
    people = sorted(data['people'])
    types = sorted(data['types'])
    capped_type = types[0]
    uncapped_type = _id(f'scap:{strength}:uncapped-type')
    data['types'][uncapped_type] = {
        **copy.deepcopy(data['types'][capped_type]),
        'id': uncapped_type, 'name': 'Uncapped Clinic',
    }
    p_existing, p_new = people[0], people[1]

    # Put only p_existing on initial shifts (2 capped + 2 uncapped = 50% <= 50%); p_new starts with 0 duties.
    for idx, sh in enumerate(data['shifts'][:4]):
        sh['assignment_type_id'] = capped_type if idx % 2 == 0 else uncapped_type
        sh['type_snapshot'] = {'id': sh['assignment_type_id'], 'revision': 1,
                               'definition': copy.deepcopy(data['types'][sh['assignment_type_id']]['definition'])}
        sh['participants'] = [{
            'id': _id(f'scap:{strength}:init:{idx}'), 'person_id': p_existing,
            'start': sh['start'], 'end': sh['end'], 'participation': 'staff', 'overtime': False,
        }]
    data['shifts'] = data['shifts'][:4]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    data['policies'] = [{
        'id': _id(f'scap:{strength}:pol'), 'name': 'Mandatory 50% capped clinic share', 'kind': 'balance_goal',
        'department_id': dept, 'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({
            'rule': {
                'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
                'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
                'within': {'match': 'all', 'conditions': [
                    {'field': 'assignment_type_ids', 'op': 'any', 'values': [capped_type]},
                ]},
            },
            'scope': {},
            'severity': 'mandatory',
            'strength': strength,
        }).model_dump(mode='json'),
    }]
    data['input_manifest'] = input_manifest.manifest(data)
    data['fingerprint'] = data['input_manifest']['token']

    prev = validation.evaluate(data, session_parts=True)
    assert prev['valid'] is True
    assert all(r['person_id'] != p_new for g in prev.get('goals', []) for r in g.get('people', []))

    # Assign previously unassigned p_new onto a capped_type shift -> 1/1 = 100% > 50% mandatory share cap!
    before_shifts = copy.deepcopy(data['shifts'])
    mutated = copy.deepcopy(data)
    mutated['shifts'][0]['participants'] = [{
        'id': _id(f'scap:{strength}:new'), 'person_id': p_new,
        'start': mutated['shifts'][0]['start'], 'end': mutated['shifts'][0]['end'],
        'participation': 'staff', 'overtime': False,
    }]
    mutated['input_manifest'] = input_manifest.manifest(mutated)
    mutated['fingerprint'] = mutated['input_manifest']['token']

    full = validation.evaluate(mutated, session_parts=True)
    assert full['valid'] is False
    assert any(f['code'] == 'BALANCE_GOAL' and f['severity'] == 'error' and f['person_id'] == p_new
               for f in full['findings'])

    scope = validation.incremental_edit_scope(
        mutated, {'workspace': data['workspace'], 'shifts': before_shifts},
        _stamp_previous(json.loads(json.dumps(prev)), data), {},
    )
    assert scope is not None
    inc = validation.evaluate({**mutated, '_partial': scope}, session_parts=True)
    assert _public(inc) == _public(full)
    assert score.schedule_score(mutated, inc) == score.schedule_score(mutated, full)

    # Also verify non-complete partial swap check with _balance_focus catches p_new's mandatory share cap error.
    part = validation.evaluate({
        **mutated,
        '_partial': {'shifts': {mutated['shifts'][0]['id']}, 'people': {p_new}, 'dates': set()},
        '_balance_focus': list(mutated['focus_ids']),
    })
    assert any(f['code'] == 'BALANCE_GOAL' and f['severity'] == 'error' and f['person_id'] == p_new
               for f in part['person_findings'])


def test_finding_causes_coverage_roles_keeps_canonical_three_tuple_keys():
    """FindingCauses.coverage_roles preserves (shift_id, a, b) keys even across shared-pool peers."""
    from packages.domain.finding_causes import FindingCauses

    data = _rich_department(n_people=4, n_days=2, shifts_per_day=2, include_overlaps=False, include_rot_leave=False)
    s1, s2 = data['shifts'][0], data['shifts'][1]
    # Make both shifts share the exact same type/services/location/window so they hit the shared pool cache.
    s2['assignment_type_id'] = s1['assignment_type_id']
    s2['service_ids'] = list(s1['service_ids'])
    s2['location_id'] = s1['location_id']
    s2['start'] = s1['start']
    s2['end'] = s1['end']
    a, b = aware(s1['start']), aware(s1['end'])

    # Configure supervision on the shared duty type so coverage() reads self.coverage_roles[role_key].
    cap_id = _id('fc-sup-cap')
    cat_id = next(iter(data['categories']))
    data['capabilities'] = {cap_id: {'id': cap_id, 'name': 'Sup', 'active': True}}
    sup_pid = next(iter(data['people']))
    data['grants'] = [{
        'id': _id('fc-sup-grant'), 'person_id': sup_pid, 'department_id': data['workspace']['department_id'],
        'capability_id': cap_id, 'service_id': None, 'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False,
    }]
    sup_cfg = {
        'trainee_category_ids': [cat_id], 'capability_id': cap_id,
        'trainees_per_supervisor': 2, 'require_named_supervisor': False,
    }
    data['types'][s1['assignment_type_id']]['definition']['supervision'] = sup_cfg
    s1['type_snapshot']['definition']['supervision'] = sup_cfg
    s2['type_snapshot']['definition']['supervision'] = sup_cfg

    causes = FindingCauses(data)
    r1 = causes.coverage('SUPERVISION_GAP', s1['id'], a, b, {'trainees': 1})
    r2 = causes.coverage('SUPERVISION_GAP', s2['id'], a, b, {'trainees': 1})
    assert r1['cause']['possible'] == r2['cause']['possible']
    assert (s1['id'], a, b) in causes.coverage_roles
    assert (s2['id'], a, b) in causes.coverage_roles
    assert all(len(k) == 3 and k[0] in {s1['id'], s2['id']} for k in causes.coverage_roles)


def test_freeze_key_and_staffing_policy_key_are_solver_resume_packable():
    """freeze_key never emits Python type objects, keeping staffing_policy_key checkpoint-serializable."""
    from packages.domain import solver_resume

    nested = {'flag': True, 'zero': 0, 'one': 1, 'off': False, 'items': [True, 1, {'inner': False}]}
    frozen = conditions.freeze_key(nested)
    assert conditions.freeze_key(True) != conditions.freeze_key(1)
    assert conditions.freeze_key(False) != conditions.freeze_key(0)
    packed = solver_resume.pack(frozen)
    assert solver_resume.unpack(packed, None) == frozen

    policy = {
        'id': _id('pack:pol'), 'status': 'active', 'active': True, 'department_id': _id('pack:dept'),
        'starts_on': '2026-01-01', 'ends_on': None,
        'definition': {'severity': 'mandatory', 'strength': 'high', 'scope': {'active_only': True},
                       'rule': {'kind': 'minimum_staffing', 'minimum': 2}},
    }
    key = validation.staffing_policy_key(policy)
    assert solver_resume.unpack(solver_resume.pack(key), None) == key
