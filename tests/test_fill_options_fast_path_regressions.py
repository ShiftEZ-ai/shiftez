"""Regression tests for the verified fill_options & Replace ranking fast paths.

Covers every one of the 9 Verdict #2 equivalence bugs plus stored-vs-unstored parity
and outgoing newly-adjacent MIN_REST pairs against independent canonical validation.
"""
import copy
from datetime import date, timedelta
import json
import random
from typing import get_args
import uuid

from apps.api.services import staffing
from packages.contracts import schemas as s
from packages.domain.feasibility import compare_findings
from packages.domain.validation import evaluate, finding_observations


def _uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'fill-options-fast-path:' + name))


def _policy(name: str, rule: dict, scope: dict | None = None, *, dept: str, severity: str = 'mandatory',
            revision: int = 1, kind: str | None = None) -> dict:
    definition = s.PolicyDefinition.model_validate({
        'rule': rule,
        'scope': scope or {},
        'severity': severity,
    }).model_dump(mode='json')
    return {
        'id': _uid('pol:' + name),
        'name': name,
        'kind': kind or rule['kind'],
        'department_id': dept,
        'status': 'active',
        'active': True,
        'revision': revision,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': definition,
    }


def _world(*, n_people: int = 8, days: int = 42, supervised_type: bool = True):
    """Build a synthetic multi-week snapshot (>2 shifts so fast partial paths activate)."""
    dept = _uid('dept')
    org = _uid('org')
    ws = _uid('ws')
    room = _uid('room')
    room_type = _uid('room-type')
    svc_a, svc_b = _uid('svc-a'), _uid('svc-b')
    rank_staff, rank_trainee = _uid('rank-staff'), _uid('rank-trainee')
    cap_sup = _uid('cap-sup')
    type_plain, type_sup, type_night = _uid('type-plain'), _uid('type-sup'), _uid('type-night')

    plain_def = s.TypeDefinition(requirements=[{'minimum': 1, 'maximum': 4}]).model_dump(mode='json')
    night_def = s.TypeDefinition(requirements=[{'minimum': 1, 'maximum': 4}]).model_dump(mode='json')
    sup_def = s.TypeDefinition(
        requirements=[{'minimum': 1, 'maximum': 4}],
        supervision={
            'trainee_category_ids': [rank_trainee],
            'capability_id': cap_sup,
            'trainees_per_supervisor': 2,
            'require_pairing': True,
        },
    ).model_dump(mode='json')

    people_ids = [_uid(f'p-{i:02}') for i in range(n_people)]
    supervisors = people_ids[:2]
    trainees = people_ids[2:4]
    staff = people_ids[4:]

    start_date = date(2026, 10, 5)
    end_date = start_date + timedelta(days=days)

    data = {
        'organisation': {'id': org, 'timezone': 'Europe/London', 'week_start': 0},
        'department': {'id': dept},
        'workspace': {
            'id': ws, 'department_id': dept, 'status': 'draft',
            'starts_on': start_date.isoformat(), 'ends_on': end_date.isoformat(),
            'content_revision': 1, 'rule_adjustments': [], 'target_overrides': [],
        },
        'people': {
            pid: {'id': pid, 'display_name': f'Synthetic Person {i:02}', 'active': True, 'tags': []}
            for i, pid in enumerate(people_ids)
        },
        'categories': {
            rank_staff: {'id': rank_staff, 'active': True, 'starts_on': '2020-01-01'},
            rank_trainee: {'id': rank_trainee, 'active': True, 'starts_on': '2020-01-01'},
        },
        'services': {
            svc_a: {'id': svc_a, 'name': 'Clinic A', 'active': True, 'mode': 'physical'},
            svc_b: {'id': svc_b, 'name': 'Clinic B', 'active': True, 'mode': 'physical'},
        },
        'locations': {
            room: {'id': room, 'name': 'Suite 1', 'parent_id': None, 'location_type_id': room_type, 'capacity': 100},
        },
        'location_types': {room_type: {'id': room_type, 'active': True}},
        'closures': [],
        'types': {
            type_plain: {'id': type_plain, 'department_id': dept, 'name': 'Day', 'active': True,
                         'starts_on': '2020-01-01', 'revision': 1, 'definition': plain_def},
            type_night: {'id': type_night, 'department_id': dept, 'name': 'Night', 'active': True,
                         'starts_on': '2020-01-01', 'revision': 1, 'definition': night_def},
            **({type_sup: {'id': type_sup, 'department_id': dept, 'name': 'Supervised', 'active': True,
                           'starts_on': '2020-01-01', 'revision': 1, 'definition': sup_def}} if supervised_type else {}),
        },
        'capabilities': {
            cap_sup: {'id': cap_sup, 'name': 'Supervisor', 'active': True, 'starts_on': '2020-01-01'},
        },
        'programmes': {},
        'rotation_types': {},
        'cohorts': {},
        'memberships': [
            {'id': _uid('mem-' + pid), 'person_id': pid, 'department_id': dept,
             'category_id': rank_trainee if pid in trainees else rank_staff, 'starts_on': '2020-01-01'}
            for pid in people_ids
        ],
        'eligibilities': [
            {'id': _uid('elig-' + pid + sid), 'person_id': pid, 'service_id': sid,
             'starts_on': '2020-01-01', 'active': True}
            for pid in people_ids for sid in (svc_a, svc_b)
        ],
        'grants': [
            {'id': _uid('grant-' + pid), 'person_id': pid, 'department_id': dept,
             'capability_id': cap_sup, 'service_id': None, 'starts_on': '2020-01-01'}
            for pid in supervisors
        ],
        'availability': [],
        'rotation_leave_availability': [],
        'rotations': [],
        'programme_memberships': [],
        'exceptions': [],
        'policies': [],
        'shifts': [],
        'focus_ids': [],
        'fingerprint': _uid('fp-base').replace('-', '') * 2,
    }
    ctx = {
        'dept': dept, 'ws': ws, 'room': room, 'svc_a': svc_a, 'svc_b': svc_b,
        'rank_staff': rank_staff, 'rank_trainee': rank_trainee, 'cap_sup': cap_sup,
        'type_plain': type_plain, 'type_sup': type_sup, 'type_night': type_night,
        'supervisors': supervisors, 'trainees': trainees, 'staff': staff, 'people': people_ids,
    }
    return data, ctx


def _add_shift(data, ctx, name, day: date, start_hour: int, hours: int, *,
               kind: str = 'plain', service_id: str | None = None, participants=()):
    tid = ctx[f'type_{kind}']
    typ = data['types'][tid]
    start = f'{day.isoformat()}T{start_hour:02}:00:00+00:00'
    end_dt_day = day + timedelta(days=(start_hour + hours) // 24)
    end_hr = (start_hour + hours) % 24
    end = f'{end_dt_day.isoformat()}T{end_hr:02}:00:00+00:00'
    sid = _uid('shift:' + name)
    parts = []
    for idx, spec in enumerate(participants):
        if isinstance(spec, str):
            pid, sup_id = spec, None
        else:
            pid, sup_id = spec
        parts.append({
            'id': _uid(f'seat:{name}:{idx}:{pid}'),
            'shift_id': sid,
            'person_id': pid,
            'start': start,
            'end': end,
            'participation': 'staff',
            'overtime': False,
            'supervisor_person_id': sup_id,
            'fixed': False,
            'team_lead': False,
            'segments': [],
        })
    row = {
        'id': sid,
        'workspace_id': ctx['ws'],
        'start': start,
        'end': end,
        'cancelled': False,
        'closed': False,
        'locked': False,
        'assignment_type_id': tid,
        'type_revision': 1,
        'attributes': {},
        'location_id': ctx['room'],
        'service_ids': [service_id or ctx['svc_a']],
        'type_snapshot': {'id': tid, 'name': typ['name'], 'definition': copy.deepcopy(typ['definition'])},
        'participants': parts,
    }
    data['shifts'].append(row)
    data['focus_ids'].append(sid)
    return row


def test_bug1_weekend_expansion_never_drops_consecutive_weekends():
    """Bug #1: _scoped_person_duties must expand across weekend runs before returning []."""
    data, ctx = _world(days=56)
    data['policies'].append(_policy(
        'max-consec-wk',
        {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2},
        dept=ctx['dept'],
    ))
    cand = ctx['staff'][0]
    other = ctx['staff'][1]
    # Give candidate >24 weekday/weekend duties so _scoped_person_duties actually slices,
    # including a Saturday shift on Oct 10 (7 days before target Saturday Oct 17) with nothing within 48h.
    _add_shift(data, ctx, 'wk1', date(2026, 10, 10), 9, 4, participants=[cand])
    for d_off in range(16, 54):
        d = date(2026, 10, 5) + timedelta(days=d_off)
        if d.weekday() < 5:
            _add_shift(data, ctx, f'wd-{d_off}', d, 9, 4, participants=[cand])
    target = _add_shift(data, ctx, 'wk2-target', date(2026, 10, 17), 9, 4, participants=[other])

    index = staffing.people_index(data)
    mine = index['duties'][cand]
    assert len(mine) > 24
    scoped = staffing._scoped_person_duties(
        index, cand, mine,
        staffing.aware(target['start']) if hasattr(staffing, 'aware') else __import__('packages.domain.time', fromlist=['aware']).aware(target['start']),
        __import__('packages.domain.time', fromlist=['aware']).aware(target['end']),
    )
    assert any(d[0]['start'].startswith('2026-10-10') for d in scoped)

    [row], _ = staffing.check_people(data, target, None, {cand})
    assert row['status'] == 'blocked'
    assert any(f['code'] == 'CONSECUTIVE_WEEKENDS' for f in row['findings'])
    best_rows, _ = staffing.check_people(data, target, None, {cand}, best=True)
    assert best_rows == []


def test_bug2_and_bug3_allocation_preference_session_priority_and_open_trainee_place():
    """Bugs #2 & #3: catalogue allocation_order expands to allocation_preference + session_priority."""
    # Case A: Mandatory allocation_order (svc_a priority 20 unfilled -> filling svc_b priority 10 breaches ALLOCATION_ORDER).
    data, ctx = _world(days=14)
    cat_def = s.PolicyDefinition.model_validate({
        'severity': 'mandatory',
        'scope': {},
        'rule': {
            'kind': 'catalogue',
            'catalogue_version': 2,
            'id': 'allocation_order',
            'on': True,
            'settings': {},
            'lines': [
                {
                    'id': _uid('ord-1'),
                    'where': {'conditions': [{'field': 'service_ids', 'values': [ctx['svc_a']]}]},
                    'numbers': {'session_priority': {'value': 20, 'level': 'mandatory'}},
                    'settings': {'allocation_preference': {'order_scope': 'department'}},
                },
                {
                    'id': _uid('ord-2'),
                    'where': {'conditions': [{'field': 'service_ids', 'values': [ctx['svc_b']]}]},
                    'numbers': {'session_priority': {'value': 10, 'level': 'mandatory'}},
                    'settings': {'allocation_preference': {'order_scope': 'department'}},
                },
            ],
        },
    }).model_dump(mode='json')
    data['policies'].append({
        'id': _uid('pol:alloc-order'), 'name': 'Allocation order', 'kind': 'catalogue',
        'department_id': ctx['dept'], 'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None, 'definition': cat_def,
    })
    sup = ctx['supervisors'][0]
    trainee = ctx['trainees'][0]
    staff_cand = ctx['staff'][0]
    # Priority tier 20 (svc_a) is unfilled while pri-low (svc_b) already meets its minimum (1);
    # adding a second person to pri-low above minimum breaches mandatory ALLOCATION_ORDER.
    _add_shift(data, ctx, 'pri-high', date(2026, 10, 6), 8, 4, kind='plain', service_id=ctx['svc_a'], participants=[])
    target = _add_shift(data, ctx, 'pri-low', date(2026, 10, 6), 8, 4, kind='plain', service_id=ctx['svc_b'], participants=[ctx['staff'][1]])
    _add_shift(data, ctx, 'pad-3', date(2026, 10, 7), 8, 4, kind='plain', service_id=ctx['svc_a'], participants=[sup])

    index = staffing.people_index(data)
    assert index['all_rules_partial_safe'] is False

    [row], _ = staffing.check_people(data, target, None, {staff_cand})
    trial = copy.deepcopy(data)
    t_sh = next(s for s in trial['shifts'] if s['id'] == target['id'])
    t_sh['participants'].append({
        'id': _uid('cand-seat'), 'shift_id': target['id'], 'person_id': staff_cand,
        'start': target['start'], 'end': target['end'], 'participation': 'staff', 'overtime': False,
    })
    oracle_new = staffing._new_candidate_findings(evaluate(data, explain_findings=False), evaluate(trial, explain_findings=False))
    assert any(f['code'] == 'ALLOCATION_ORDER' for f in oracle_new)
    assert any(f['code'] == 'ALLOCATION_ORDER' for f in row['findings'])
    assert row['status'] == 'blocked'
    # Best mode must never choose a candidate blocked by ALLOCATION_ORDER.
    assert staffing.check_people(data, target, None, {staff_cand, trainee}, best=True)[0] == []

    # Case B: first_trainee_places=True (OPEN_TRAINEE_PLACE warning + supervised ranking parity).
    data_fp, ctx_fp = _world(days=14)
    fp_def = s.PolicyDefinition.model_validate({
        'severity': 'mandatory',
        'scope': {},
        'rule': {
            'kind': 'catalogue',
            'catalogue_version': 2,
            'id': 'allocation_order',
            'on': True,
            'settings': {},
            'lines': [
                {
                    'id': _uid('fp-1'),
                    'who': {'conditions': [{'field': 'category_ids', 'values': [ctx_fp['rank_trainee']]}]},
                    'where': {'conditions': [{'field': 'service_ids', 'values': [ctx_fp['svc_a']]}]},
                    'numbers': {'session_priority': {'value': 20, 'level': 'high'}},
                    'settings': {'allocation_preference': {'first_trainee_places': True}},
                },
                {
                    'id': _uid('fp-2'),
                    'who': {'conditions': [{'field': 'category_ids', 'values': [ctx_fp['rank_trainee']]}]},
                    'where': {'conditions': [{'field': 'service_ids', 'values': [ctx_fp['svc_b']]}]},
                    'numbers': {'session_priority': {'value': 10, 'level': 'high'}},
                    'settings': {'allocation_preference': {'first_trainee_places': True}},
                },
            ],
        },
    }).model_dump(mode='json')
    data_fp['policies'].append({
        'id': _uid('pol:fp-order'), 'name': 'First trainee places', 'kind': 'catalogue',
        'department_id': ctx_fp['dept'], 'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None, 'definition': fp_def,
    })
    s0, s1 = ctx_fp['supervisors'][0], ctx_fp['supervisors'][1]
    t0 = ctx_fp['trainees'][0]
    _add_shift(data_fp, ctx_fp, 'fp-sup-a', date(2026, 10, 6), 8, 4, kind='sup', service_id=ctx_fp['svc_a'], participants=[s0])
    target_fp = _add_shift(data_fp, ctx_fp, 'fp-sup-b', date(2026, 10, 6), 13, 4, kind='sup', service_id=ctx_fp['svc_b'], participants=[s0, s1])
    _add_shift(data_fp, ctx_fp, 'fp-pad', date(2026, 10, 7), 8, 4, kind='plain', service_id=ctx_fp['svc_a'], participants=[ctx_fp['staff'][0]])
    idx_fp = staffing.people_index(data_fp)
    assert idx_fp['all_rules_partial_safe'] is False
    # Adding trainee to target_fp with 2 supervisors (unpaired trial) triggers OPEN_TRAINEE_PLACE warning
    # matching canonical full-rota compare_findings; best mode skips ambiguous trainee and picks clean staff.
    [row_fp], _ = staffing.check_people(data_fp, target_fp, None, {t0})
    trial_fp = copy.deepcopy(data_fp)
    next(x for x in trial_fp['shifts'] if x['id'] == target_fp['id'])['participants'].append({
        'id': _uid('add-t0'), 'shift_id': target_fp['id'], 'person_id': t0,
        'start': target_fp['start'], 'end': target_fp['end'], 'participation': 'staff', 'overtime': False,
    })
    oracle_fp = compare_findings(evaluate(data_fp, explain_findings=False), evaluate(trial_fp, explain_findings=False),
                                 severities=('error', 'warning'))['new_or_worse_findings']
    assert any(f['code'] == 'OPEN_TRAINEE_PLACE' for f in oracle_fp)
    assert any(f['code'] == 'OPEN_TRAINEE_PLACE' for f in row_fp['findings'])
    best_fp, _ = staffing.check_people(data_fp, target_fp, None, {t0, ctx_fp['staff'][1]}, best=True)
    assert [r['person_id'] for r in best_fp] == [ctx_fp['staff'][1]]


def test_bug4_kept_shift_errors_session_findings_remain_canonical_focus():
    """Bug #4: kept colleague MIN_REST must use canonical workspace focus (no misses, no false positives)."""
    data, ctx = _world(days=14)
    # Scoped min_rest applies to Night duties: a kept supervisor working Night right before target Supervised shift
    # creates MIN_REST attributed to target['id'], whereas working Night right after attributes MIN_REST to the Night shift.
    data['policies'].append(_policy(
        'night-rest', {'kind': 'min_rest', 'hours': 24},
        scope={'assignment_type_id': ctx['type_night']}, dept=ctx['dept'],
    ))
    sup = ctx['supervisors'][0]
    trainee = ctx['trainees'][0]

    # Case A: Night BEFORE target -> MIN_REST attributed to target['id'] -> SESSION_FINDINGS_REMAIN must appear!
    d_before = copy.deepcopy(data)
    _add_shift(d_before, ctx, 'night-prev', date(2026, 10, 5), 20, 10, kind='night', participants=[sup])
    target_a = _add_shift(d_before, ctx, 'sup-target-a', date(2026, 10, 6), 12, 4, kind='sup', participants=[sup])
    _add_shift(d_before, ctx, 'pad-a', date(2026, 10, 10), 8, 4, kind='plain', participants=[ctx['staff'][0]])

    [row_a], _ = staffing.check_people(d_before, target_a, None, {trainee})
    assert row_a['status'] == 'warn'
    assert any(f['code'] == 'SESSION_FINDINGS_REMAIN' for f in row_a['findings'])

    # Case B: Night AFTER target -> canonical focus attributes MIN_REST to night-next, NOT target_b -> ok (no false SESSION_FINDINGS_REMAIN)!
    d_after = copy.deepcopy(data)
    target_b = _add_shift(d_after, ctx, 'sup-target-b', date(2026, 10, 6), 8, 4, kind='sup', participants=[sup])
    _add_shift(d_after, ctx, 'night-next', date(2026, 10, 6), 20, 10, kind='night', participants=[sup])
    _add_shift(d_after, ctx, 'pad-b', date(2026, 10, 10), 8, 4, kind='plain', participants=[ctx['staff'][0]])

    [row_b], _ = staffing.check_people(d_after, target_b, None, {trainee})
    assert row_b['status'] == 'ok'
    assert not any(f['code'] == 'SESSION_FINDINGS_REMAIN' for f in row_b['findings'])


def test_bug5_supervision_plan_keeps_canonical_compare_findings():
    """Bug #5: supervision_plan uses canonical compare_findings (not weakened _new_candidate_findings)."""
    data, ctx = _world(days=21)
    data['policies'].append(_policy(
        'max-hours-wk', {'kind': 'max_hours', 'hours': 6, 'window': 'week'}, dept=ctx['dept'], severity='mandatory',
    ))
    sup = ctx['supervisors'][0]
    trainee = ctx['trainees'][0]
    # Trainee already has 4h this week; adding a 4h supervised shift breaches 6h mandatory limit -> blocked!
    _add_shift(data, ctx, 'tr-existing', date(2026, 10, 5), 8, 4, kind='plain', participants=[trainee])
    target = _add_shift(data, ctx, 'sup-target', date(2026, 10, 6), 8, 4, kind='sup', participants=[sup])
    _add_shift(data, ctx, 'pad-3', date(2026, 10, 9), 8, 4, kind='plain', participants=[ctx['staff'][0]])

    [row], _ = staffing.check_people(data, target, None, {trainee})
    assert row['status'] == 'blocked'
    assert any(f['code'] == 'MAX_HOURS' and f['severity'] == 'error' for f in row['findings'])


def test_bug6_existing_candidate_rotation_leave_not_blamed_on_placement():
    """Bug #6: pre-existing ROTATION_LEAVE_* on candidate must never block unrelated placements."""
    data, ctx = _world(days=21)
    rt_id = _uid('rot-type-disallowed')
    data['rotation_types'][rt_id] = {
        'id': rt_id, 'name': 'Strict Rotation', 'leave_policy': 'not_allowed',
        'starts_on': '2020-01-01', 'ends_on': None, 'active': True, 'department_id': ctx['dept'], 'revision': 1,
    }
    sup = ctx['supervisors'][0]
    trainee = ctx['trainees'][0]
    staff_cand = ctx['staff'][0]
    for pid in (trainee, staff_cand):
        data['rotations'].append({
            'id': _uid('rot-' + pid), 'person_id': pid, 'rotation_type_id': rt_id,
            'cohort_id': None, 'service_id': None, 'department_id': ctx['dept'],
            'starts_on': '2026-10-05', 'ends_on': '2026-10-25',
            'department_available': True, 'withdrawn': False, 'revision': 1, 'mentor_id': None,
        })
        leave_row = {
            'id': _uid('rot-lv-' + pid), 'person_id': pid, 'department_id': ctx['dept'],
            'start': '2026-10-15T00:00:00+00:00', 'end': '2026-10-16T00:00:00+00:00',
            'kind': 'approved_leave', 'leave_type': '', 'leave_type_id': None,
            'manual_type_override': False, 'counts_as_unavailable': True, 'retracted': False,
        }
        data['availability'].append(leave_row)
        data['rotation_leave_availability'].append(leave_row)

    target_plain = _add_shift(data, ctx, 'plain-t', date(2026, 10, 6), 8, 4, kind='plain', participants=[])
    target_sup = _add_shift(data, ctx, 'sup-t', date(2026, 10, 7), 8, 4, kind='sup', participants=[sup])
    _add_shift(data, ctx, 'pad-3', date(2026, 10, 10), 8, 4, kind='plain', participants=[ctx['staff'][1]])

    [row_plain], _ = staffing.check_people(data, target_plain, None, {staff_cand})
    assert row_plain['status'] == 'ok'
    assert not any(f['code'].startswith('ROTATION_LEAVE') for f in row_plain['findings'])

    [row_sup], _ = staffing.check_people(data, target_sup, None, {trainee})
    assert row_sup['status'] == 'ok'
    assert not any(f['code'].startswith('ROTATION_LEAVE') for f in row_sup['findings'])


def test_bug7_unchanged_filtering_suppresses_preexisting_overlaps_and_duty_runs():
    """Bug #7: existing TIME_OVERLAP and duty-run findings elsewhere must never be reported as new."""
    data, ctx = _world(days=21)
    data['policies'].append(_policy(
        'consec-run', {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [ctx['type_plain']], 'maximum': 1},
        dept=ctx['dept'],
    ))
    cand = ctx['staff'][0]
    # Pre-existing overlap on Oct 5 + pre-existing consecutive duty run on Oct 5-6, unrelated to target on Oct 12.
    _add_shift(data, ctx, 'ov-1', date(2026, 10, 5), 8, 4, kind='plain', participants=[cand])
    _add_shift(data, ctx, 'ov-2', date(2026, 10, 5), 9, 4, kind='plain', participants=[cand])
    _add_shift(data, ctx, 'run-2', date(2026, 10, 6), 8, 4, kind='plain', participants=[cand])
    target = _add_shift(data, ctx, 'clean-target', date(2026, 10, 12), 8, 4, kind='plain', participants=[])

    [row], _ = staffing.check_people(data, target, None, {cand})
    assert row['status'] == 'ok'
    assert row['findings'] == []


def test_bug8_stored_validation_with_leave_classification_matches_unstored():
    """Bug #8: stored validation (explain_findings=True with leave_classification) must match unstored checks 100%."""
    data, ctx = _world(days=14)
    sup = ctx['supervisors'][0]
    trainee = ctx['trainees'][0]
    staff_cand = ctx['staff'][0]
    # Kept supervisor has approved leave overlapping target -> explain_findings=True adds leave_classification detail.
    data['availability'].append({
        'id': _uid('sup-leave'), 'person_id': sup, 'department_id': ctx['dept'],
        'start': '2026-10-06T00:00:00+00:00', 'end': '2026-10-07T00:00:00+00:00',
        'kind': 'approved_leave', 'counts_as_unavailable': True, 'retracted': False,
    })
    target = _add_shift(data, ctx, 'sup-t', date(2026, 10, 6), 8, 4, kind='sup', participants=[sup])
    _add_shift(data, ctx, 'pad-2', date(2026, 10, 7), 8, 4, kind='plain', participants=[staff_cand])
    _add_shift(data, ctx, 'pad-3', date(2026, 10, 8), 8, 4, kind='plain', participants=[ctx['staff'][1]])

    stored = evaluate(copy.deepcopy(data), explain_findings=True, session_parts=True)
    unavail = [f for f in finding_observations(stored) if f['code'] == 'UNAVAILABLE']
    assert unavail and 'classification' in (unavail[0].get('detail') or {})

    # Verify _candidate_finding_key parity between explained and unexplained UNAVAILABLE observations.
    unexplained = evaluate(copy.deepcopy(data), explain_findings=False)
    unavail_plain = [f for f in finding_observations(unexplained) if f['code'] == 'UNAVAILABLE']
    assert staffing._candidate_finding_key(unavail[0]) == staffing._candidate_finding_key(unavail_plain[0])

    # Verify check_people produces identical rows with and without _reusable_validation.
    with_stored = {**copy.deepcopy(data), '_reusable_validation': stored}
    rows_no_stored, _ = staffing.check_people(copy.deepcopy(data), target, None, {trainee, staff_cand})
    rows_stored, _ = staffing.check_people(with_stored, target, None, {trainee, staff_cand})
    assert rows_stored == rows_no_stored


def test_bug9_cheap_exclusion_preserves_counting_rule_findings():
    """Bug #9: non-best check_people must never stop at MIN_REST when mandatory counting rules are active."""
    data, ctx = _world(days=14)
    data['policies'].append(_policy('min-rest', {'kind': 'min_rest', 'hours': 12}, dept=ctx['dept']))
    data['policies'].append(_policy('max-duties-day', {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, dept=ctx['dept']))
    cand = ctx['staff'][0]
    # Candidate worked 08:00-12:00 today; target is 14:00-18:00 today -> breaches BOTH MIN_REST and MAX_DUTIES!
    _add_shift(data, ctx, 'am', date(2026, 10, 6), 8, 4, kind='plain', participants=[cand])
    target = _add_shift(data, ctx, 'pm', date(2026, 10, 6), 14, 4, kind='plain', participants=[])
    _add_shift(data, ctx, 'pad-3', date(2026, 10, 8), 8, 4, kind='plain', participants=[ctx['staff'][1]])

    [row], _ = staffing.check_people(data, target, None, {cand}, best=False)
    codes = {f['code'] for f in row['findings']}
    assert row['status'] == 'blocked'
    assert {'MIN_REST', 'MAX_DUTIES'} <= codes


def test_outgoing_removal_preserves_newly_adjacent_min_rest_pair():
    """Replacing middle shift B between A and C where gap(A, C) < min_rest must still report outgoing MIN_REST."""
    data, ctx = _world(days=14)
    data['policies'].append(_policy('min-rest-120', {'kind': 'min_rest', 'hours': 120}, dept=ctx['dept']))
    outgoing = ctx['staff'][0]
    cand = ctx['staff'][1]
    _add_shift(data, ctx, 'shift-a', date(2026, 10, 5), 8, 4, kind='plain', participants=[outgoing])
    target_b = _add_shift(data, ctx, 'shift-b', date(2026, 10, 6), 8, 4, kind='plain', participants=[outgoing])
    _add_shift(data, ctx, 'shift-c', date(2026, 10, 8), 8, 4, kind='plain', participants=[outgoing])

    seat_b = target_b['participants'][0]
    [row], _ = staffing.check_people(data, target_b, seat_b, {cand}, best=False)
    assert row['status'] == 'blocked'
    assert any(f['code'] == 'MIN_REST' and f.get('person_id') == outgoing for f in row['findings'])
    assert staffing.check_people(data, target_b, seat_b, {cand}, best=True)[0] == []


def test_recurring_blocking_event_monthly_quota_and_midnight_crossing():
    """Verify recurring blocking events, monthly quotas, and overnight midnight crossings match canonical validation."""
    data, ctx = _world(days=42)
    data['quota_context'] = {
        'complete': True,
        'start': '2026-09-30T00:00:00+00:00',
        'end': '2026-12-02T00:00:00+00:00',
        'publications': [],
    }
    # 1. Monthly block quota (Oct 1 - Nov 1, maximum 1 duty).
    data['policies'].append(_policy(
        'monthly-quota-oct',
        {
            'kind': 'block_quota',
            'starts_on': '2026-10-01',
            'ends_on': '2026-11-01',
            'comparison': 'maximum',
            'metric': 'duties',
            'amount': 1,
        },
        dept=ctx['dept'],
    ))
    # 2. Max 1 consecutive weekend (Fri 22:00 -> Sat 06:00 crosses midnight into Saturday!).
    data['policies'].append(_policy(
        'consec-wk-midnight',
        {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2},
        dept=ctx['dept'],
    ))
    quota_person = ctx['staff'][0]
    event_person = ctx['staff'][1]
    midnight_person = ctx['staff'][2]
    free_person = ctx['staff'][3]

    # Recurring blocking event projected onto Oct 16-17 for event_person.
    data['availability'].append({
        'id': _uid('rec-evt-1'), 'person_id': event_person, 'department_id': ctx['dept'],
        'start': '2026-10-16T21:00:00+00:00', 'end': '2026-10-17T07:00:00+00:00',
        'kind': 'recurring_event', 'counts_as_unavailable': True, 'retracted': False,
    })
    # quota_person already has 1 duty in October.
    _add_shift(data, ctx, 'oct-existing', date(2026, 10, 6), 8, 4, kind='plain', participants=[quota_person])
    # midnight_person worked weekend 1 (Sat Oct 10); also give >24 weekday shifts to exercise _scoped_person_duties.
    _add_shift(data, ctx, 'wk1-sat', date(2026, 10, 10), 8, 4, kind='plain', participants=[midnight_person])
    for off in range(18, 42):
        d = date(2026, 10, 5) + timedelta(days=off)
        if d.weekday() < 5:
            _add_shift(data, ctx, f'mp-wd-{off}', d, 8, 4, kind='plain', participants=[midnight_person])
    # Target shift: Friday Oct 16 22:00 -> Saturday Oct 17 06:00 (crosses midnight into Weekend 2!).
    target = _add_shift(data, ctx, 'fri-night-midnight', date(2026, 10, 16), 22, 8, kind='night', participants=[])

    cands = {quota_person, event_person, midnight_person, free_person}
    rows, _ = staffing.check_people(data, target, None, cands, best=False)
    by_p = {r['person_id']: r for r in rows}
    assert by_p[quota_person]['status'] == 'blocked'
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in by_p[quota_person]['findings'])
    assert by_p[event_person]['status'] == 'blocked'
    assert any(f['code'] == 'UNAVAILABLE' for f in by_p[event_person]['findings'])
    assert by_p[midnight_person]['status'] == 'blocked'
    assert any(f['code'] == 'CONSECUTIVE_WEEKENDS' for f in by_p[midnight_person]['findings'])
    assert by_p[free_person]['status'] == 'ok'

    best_rows, _ = staffing.check_people(data, target, None, cands, best=True)
    assert [r['person_id'] for r in best_rows] == [free_person]

    # Stored validation parity on the same midnight-crossing + monthly-quota + recurring-event snapshot.
    stored = evaluate(copy.deepcopy(data), explain_findings=True, session_parts=True)
    rows_stored, _ = staffing.check_people({**copy.deepcopy(data), '_reusable_validation': stored},
                                           target, None, cands, best=False)
    assert rows_stored == rows

    # Mutated snapshot adding a recurring blocking event for free_person must never reuse stale facts.
    mutated = copy.deepcopy(data)
    mutated['availability'].append({
        'id': _uid('rec-evt-2'), 'person_id': free_person, 'department_id': ctx['dept'],
        'start': '2026-10-16T22:00:00+00:00', 'end': '2026-10-17T06:00:00+00:00',
        'kind': 'recurring_event', 'counts_as_unavailable': True, 'retracted': False,
    })
    assert staffing.check_people(mutated, target, None, cands, best=True)[0] == []


# Exact answers recorded directly from unmodified origin/main (commit 11e27db356) across every
# PrimitiveKind rule kind plus an unlisted/unknown rule kind (4 modes each: open, sup, replace, best).
RECORDED_ORIGIN_MAIN_ORACLE = {
    'absence_closure': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'allocation_overtime': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'allocation_preference': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'balance_goal': '{"best":[[3,"warn",true,[["BALANCE_GOAL","w","","",2]]]],"open":[[0,"warn",true,[["BALANCE_GOAL","w","","",3],["BALANCE_GOAL","w","","",2]]],[1,"warn",true,[["BALANCE_GOAL","w","","",3],["BALANCE_GOAL","w","","",2]]],[2,"warn",true,[["BALANCE_GOAL","w","","",3]]],[3,"warn",true,[["BALANCE_GOAL","w","","",2]]],[4,"warn",true,[["BALANCE_GOAL","w","","",3],["BALANCE_GOAL","w","","",2],["BALANCE_GOAL","w","","",4]]],[5,"warn",true,[["BALANCE_GOAL","w","","",3],["BALANCE_GOAL","w","","",2]]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["BALANCE_GOAL","w","","",3],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["BALANCE_GOAL","w","","",2],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"warn",true,[["BALANCE_GOAL","w","","",3],["BALANCE_GOAL","w","","",2],["BALANCE_GOAL","w","","",4]]],[5,"warn",true,[["BALANCE_GOAL","w","","",3],["BALANCE_GOAL","w","","",2]]]]}',
    'block_quota': '{"best":[[3,"ok",true,[]]],"open":[[0,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",0]]],[1,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",1]]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",4]]],[5,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",5]]]],"replace":[[0,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",0]]],[1,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",1]]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",5]]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",4]]],[5,"blocked",false,[["QUOTA_ABOVE_MAXIMUM","e","2026-10-04T23","2026-10-26T00",5]]]]}',
    'days_off_run': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"warn",true,[["DAYS_OFF_SHORT","w","2026-10-06T23","2026-10-09T23",null],["DAYS_OFF_SHORT","w","2026-10-06T23","2026-10-09T23",null]]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"warn",true,[["DAYS_OFF_SHORT","w","2026-10-06T23","2026-10-09T23",null],["DAYS_OFF_SHORT","w","2026-10-06T23","2026-10-09T23",null]]]]}',
    'duty_alternation': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"warn",true,[["DUTY_ALTERNATION_ORDER","w","2026-10-08T23","2026-10-09T23",null]]],[1,"warn",true,[["DUTY_ALTERNATION_ORDER","w","2026-10-08T23","2026-10-09T23",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"warn",true,[["DUTY_ALTERNATION_ORDER","w","2026-10-07T23","2026-10-08T23",null]]]],"sup":[[2,"warn",false,[["DUTY_ALTERNATION_ORDER","w","2026-10-09T23","2026-10-10T23",4],["DUTY_ALTERNATION_ORDER","w","2026-10-16T23","2026-10-17T23",4],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["DUTY_ALTERNATION_ORDER","w","2026-10-09T23","2026-10-10T23",4],["DUTY_ALTERNATION_ORDER","w","2026-10-16T23","2026-10-17T23",4],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"warn",true,[["DUTY_ALTERNATION_ORDER","w","2026-10-08T23","2026-10-09T23",null],["DUTY_ALTERNATION_ORDER","w","2026-10-09T23","2026-10-10T23",null]]],[5,"warn",true,[["DUTY_ALTERNATION_ORDER","w","2026-10-08T23","2026-10-09T23",null]]]]}',
    'forbidden_transition': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["FORBIDDEN_TRANSITION","e","2026-10-08T08","2026-10-09T13",null]]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'handover_overlap': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'made_up_rule': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'max_consecutive_days': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["CONSECUTIVE_DAYS","e","2026-10-07T23","2026-10-09T23",null],["CONSECUTIVE_DAYS","e","2026-10-07T23","2026-10-10T23",null]]],[5,"blocked",false,[["CONSECUTIVE_DAYS","e","2026-10-06T23","2026-10-09T23",null]]]],"replace":[[0,"blocked",false,[["CONSECUTIVE_DAYS","e","2026-10-07T23","2026-10-09T23",null]]],[1,"blocked",false,[["CONSECUTIVE_DAYS","e","2026-10-07T23","2026-10-09T23",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"blocked",false,[["CONSECUTIVE_DAYS","e","2026-10-07T23","2026-10-09T23",null],["CONSECUTIVE_DAYS","e","2026-10-07T23","2026-10-10T23",null]]],[5,"blocked",false,[["CONSECUTIVE_DAYS","e","2026-10-06T23","2026-10-09T23",null]]]]}',
    'max_consecutive_duty_days': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["CONSECUTIVE_DUTY_DAYS","e","2026-10-08T08","2026-10-09T13",null],["CONSECUTIVE_DUTY_DAYS","e","2026-10-09T08","2026-10-10T13",null]]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'max_consecutive_weekends': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'max_duties': '{"best":[[3,"ok",true,[]]],"open":[[0,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]],[1,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]],[5,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]]],"replace":[[0,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]],[1,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]],[5,"blocked",false,[["MAX_DUTIES","e","2026-10-04T23","2026-10-11T23",null]]]]}',
    'max_hours': '{"best":[[3,"ok",true,[]]],"open":[[0,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]],[1,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]],[5,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]]],"replace":[[0,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]],[1,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]],[5,"blocked",false,[["MAX_HOURS","e","2026-10-04T23","2026-10-11T23",null]]]]}',
    'maximum_participants': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"blocked",false,[["SCOPED_PARTICIPANT_LIMIT","e","2026-10-09T14","2026-10-09T19",null],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"blocked",false,[["SCOPED_PARTICIPANT_LIMIT","e","2026-10-09T14","2026-10-09T19",null],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"blocked",false,[["SCOPED_PARTICIPANT_LIMIT","e","2026-10-09T14","2026-10-09T19",null]]],[5,"blocked",false,[["SCOPED_PARTICIPANT_LIMIT","e","2026-10-09T14","2026-10-09T19",null]]]]}',
    'min_rest': '{"best":[[3,"ok",true,[]]],"open":[[0,"blocked",false,[["MIN_REST","e","2026-10-09T13","2026-10-09T14",null]]],[1,"blocked",false,[["MIN_REST","e","2026-10-09T13","2026-10-09T14",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["MIN_REST","e","2026-10-08T13","2026-10-09T08",null]]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"blocked",false,[["MIN_REST","e","2026-10-08T04","2026-10-08T08",null]]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"blocked",false,[["MIN_REST","e","2026-10-09T19","2026-10-10T08",null]]],[5,"ok",true,[]]]}',
    'minimum_cover': '{"best":[[3,"ok",false,[]]],"open":[[0,"ok",false,[]],[1,"ok",false,[]],[2,"ok",false,[]],[3,"ok",false,[]],[4,"ok",false,[]],[5,"ok",false,[]]],"replace":[[0,"ok",false,[]],[1,"ok",false,[]],[2,"ok",false,[]],[3,"ok",false,[]],[5,"ok",false,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'rest_after_duty_run': '{"best":[[3,"ok",true,[]]],"open":[[0,"blocked",false,[["REST_AFTER_DUTY_RUN","e","2026-10-09T08","2026-10-09T19",null]]],[1,"blocked",false,[["REST_AFTER_DUTY_RUN","e","2026-10-09T08","2026-10-09T19",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"blocked",false,[["REST_AFTER_DUTY_RUN","e","2026-10-08T08","2026-10-09T19",null]]],[1,"blocked",false,[["REST_AFTER_DUTY_RUN","e","2026-10-08T08","2026-10-09T19",null]]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"blocked",false,[["REST_AFTER_DUTY_RUN","e","2026-10-08T08","2026-10-10T13",null]]],[5,"ok",true,[]]]}',
    'restriction': '{"best":[],"open":[[0,"blocked",false,[["RESTRICTION","e","2026-10-09T08","2026-10-09T13",null]]],[1,"blocked",false,[["RESTRICTION","e","2026-10-09T08","2026-10-09T13",null]]],[2,"blocked",false,[["RESTRICTION","e","2026-10-09T08","2026-10-09T13",null]]],[3,"blocked",false,[["RESTRICTION","e","2026-10-09T08","2026-10-09T13",null]]],[4,"blocked",false,[["RESTRICTION","e","2026-10-09T08","2026-10-09T13",null]]],[5,"blocked",false,[["RESTRICTION","e","2026-10-09T08","2026-10-09T13",null]]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"blocked",false,[["RESTRICTION","e","2026-10-09T14","2026-10-09T19",2]]],[3,"blocked",false,[["RESTRICTION","e","2026-10-09T14","2026-10-09T19",3]]],[4,"blocked",false,[["RESTRICTION","e","2026-10-09T14","2026-10-09T19",null]]],[5,"blocked",false,[["RESTRICTION","e","2026-10-09T14","2026-10-09T19",null]]]]}',
    'run_length': '{"best":[[4,"ok",true,[]]],"open":[[0,"warn",true,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",null]]],[1,"warn",true,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",null]]],[2,"warn",true,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",null]]],[3,"warn",true,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",null]]],[4,"ok",true,[]],[5,"warn",true,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",null]]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"warn",true,[["RUN_TOO_SHORT","w","2026-10-07T23","2026-10-08T23",null]]],[3,"warn",true,[["RUN_TOO_SHORT","w","2026-10-07T23","2026-10-08T23",null]]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",2],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",3],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"warn",true,[["RUN_TOO_SHORT","w","2026-10-08T23","2026-10-09T23",null]]]]}',
    'shift_succession': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"warn",true,[["SHIFT_SUCCESSION","w","2026-10-06T23","2026-10-08T23",null],["SHIFT_SUCCESSION","w","2026-10-06T23","2026-10-08T23",null]]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'spread_evenly': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"blocked",false,[["SUPERVISION_LEVEL","e","2026-10-09T14","2026-10-09T19",null],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"blocked",false,[["SUPERVISION_LEVEL","e","2026-10-09T14","2026-10-09T19",null],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'staffing_combinations': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'supervision_continuity': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'supervision_limit': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'team_lead_requirement': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'together_apart': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"ok",true,[]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["WORK_APART","w","2026-10-08T23","2026-10-09T23",2],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'travel_buffer': '{"best":[[3,"ok",true,[]]],"open":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[4,"blocked",false,[["TRAVEL_BUFFER","e","2026-10-08T13","2026-10-09T08",null]]],[5,"ok",true,[]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"ok",true,[]]]}',
    'weekend_shape': '{"best":[[4,"ok",true,[]]],"open":[[0,"warn",true,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",null]]],[1,"warn",true,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",null]]],[2,"warn",true,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",null]]],[3,"warn",true,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",null]]],[4,"ok",true,[]],[5,"warn",true,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",null]]]],"replace":[[0,"ok",true,[]],[1,"ok",true,[]],[2,"ok",true,[]],[3,"ok",true,[]],[5,"ok",true,[]]],"sup":[[2,"warn",false,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",2],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[3,"warn",false,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",3],["SUPERVISOR_CHOICE_REQUIRED","w","","",null]]],[4,"ok",true,[]],[5,"warn",true,[["WEEKEND_SPLIT","w","2026-10-08T23","2026-10-10T23",null]]]]}',
}


def _oracle_uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'base-oracle:' + name))


def _build_base_oracle_world():
    dept = _oracle_uid('dept')
    org = _oracle_uid('org')
    ws = _oracle_uid('ws')
    room_a, room_b = _oracle_uid('room-a'), _oracle_uid('room-b')
    room_type = _oracle_uid('room-type')
    svc_a, svc_b = _oracle_uid('svc-a'), _oracle_uid('svc-b')
    rank_staff, rank_trainee = _oracle_uid('rank-staff'), _oracle_uid('rank-trainee')
    cap_sup = _oracle_uid('cap-sup')
    type_plain, type_sup, type_night = _oracle_uid('type-plain'), _oracle_uid('type-sup'), _oracle_uid('type-night')

    plain_def = s.TypeDefinition(requirements=[{'minimum': 1, 'maximum': 3}]).model_dump(mode='json')
    night_def = s.TypeDefinition(requirements=[{'minimum': 1, 'maximum': 3}]).model_dump(mode='json')
    sup_def = s.TypeDefinition(
        requirements=[{'minimum': 1, 'maximum': 4}],
        supervision={
            'trainee_category_ids': [rank_trainee],
            'capability_id': cap_sup,
            'trainees_per_supervisor': 2,
            'require_pairing': True,
        },
    ).model_dump(mode='json')

    people_ids = [_oracle_uid(f'p-{i:02}') for i in range(6)]
    supervisors, trainees, staff = people_ids[:2], people_ids[2:4], people_ids[4:]
    start_date, end_date = date(2026, 10, 5), date(2026, 10, 26)
    data = {
        'organisation': {'id': org, 'timezone': 'Europe/London', 'week_start': 0},
        'department': {'id': dept},
        'workspace': {
            'id': ws, 'department_id': dept, 'status': 'draft',
            'starts_on': start_date.isoformat(), 'ends_on': end_date.isoformat(),
            'content_revision': 1, 'rule_adjustments': [], 'target_overrides': [],
        },
        'quota_context': {
            'complete': True,
            'start': '2026-09-30T00:00:00+00:00',
            'end': '2026-11-05T00:00:00+00:00',
            'publications': [],
        },
        'people': {pid: {'id': pid, 'display_name': f'Oracle Person {i:02}', 'active': True, 'tags': []}
                   for i, pid in enumerate(people_ids)},
        'categories': {
            rank_staff: {'id': rank_staff, 'active': True, 'starts_on': '2020-01-01'},
            rank_trainee: {'id': rank_trainee, 'active': True, 'starts_on': '2020-01-01'},
        },
        'services': {
            svc_a: {'id': svc_a, 'name': 'Clinic A', 'active': True, 'mode': 'physical'},
            svc_b: {'id': svc_b, 'name': 'Clinic B', 'active': True, 'mode': 'physical'},
        },
        'locations': {
            room_a: {'id': room_a, 'name': 'Room A', 'parent_id': None, 'location_type_id': room_type, 'capacity': 100},
            room_b: {'id': room_b, 'name': 'Room B', 'parent_id': None, 'location_type_id': room_type, 'capacity': 100},
        },
        'location_types': {room_type: {'id': room_type, 'active': True}},
        'closures': [],
        'types': {
            type_plain: {'id': type_plain, 'department_id': dept, 'name': 'Day', 'active': True,
                         'starts_on': '2020-01-01', 'revision': 1, 'definition': plain_def},
            type_night: {'id': type_night, 'department_id': dept, 'name': 'Night', 'active': True,
                         'starts_on': '2020-01-01', 'revision': 1, 'definition': night_def},
            type_sup: {'id': type_sup, 'department_id': dept, 'name': 'Supervised', 'active': True,
                       'starts_on': '2020-01-01', 'revision': 1, 'definition': sup_def},
        },
        'capabilities': {cap_sup: {'id': cap_sup, 'name': 'Supervisor', 'active': True, 'starts_on': '2020-01-01'}},
        'programmes': {}, 'rotation_types': {}, 'cohorts': {},
        'memberships': [{'id': _oracle_uid('mem-' + pid), 'person_id': pid, 'department_id': dept,
                         'category_id': rank_trainee if pid in trainees else rank_staff, 'starts_on': '2020-01-01'}
                        for pid in people_ids],
        'eligibilities': [{'id': _oracle_uid('elig-' + pid + sid), 'person_id': pid, 'service_id': sid,
                           'starts_on': '2020-01-01', 'active': True}
                          for pid in people_ids for sid in (svc_a, svc_b)],
        'grants': [{'id': _oracle_uid('grant-' + pid), 'person_id': pid, 'department_id': dept,
                    'capability_id': cap_sup, 'service_id': None, 'starts_on': '2020-01-01'}
                   for pid in supervisors],
        'availability': [], 'rotation_leave_availability': [], 'rotations': [],
        'programme_memberships': [], 'exceptions': [], 'policies': [], 'shifts': [], 'focus_ids': [],
        'fingerprint': _oracle_uid('oracle-fp').replace('-', '') * 2,
    }

    def add(name, day_off, start_hr, hours, kind='plain', svc=svc_a, loc=room_a, parts=()):
        tid = {'plain': type_plain, 'night': type_night, 'sup': type_sup}[kind]
        typ = data['types'][tid]
        d = start_date + timedelta(days=day_off)
        st = f'{d.isoformat()}T{start_hr:02}:00:00+00:00'
        ed_d = d + timedelta(days=(start_hr + hours) // 24)
        ed = f'{ed_d.isoformat()}T{(start_hr + hours) % 24:02}:00:00+00:00'
        sid = _oracle_uid('sh:' + name)
        row = {
            'id': sid, 'workspace_id': ws, 'start': st, 'end': ed, 'cancelled': False, 'closed': False,
            'locked': False, 'assignment_type_id': tid, 'type_revision': 1, 'attributes': {},
            'location_id': loc, 'service_ids': [svc],
            'type_snapshot': {'id': tid, 'name': typ['name'], 'definition': copy.deepcopy(typ['definition'])},
            'participants': [{
                'id': _oracle_uid(f'seat:{name}:{idx}:{pid}'), 'shift_id': sid, 'person_id': pid,
                'start': st, 'end': ed, 'participation': 'staff', 'overtime': False,
                'supervisor_person_id': None, 'fixed': False, 'team_lead': False, 'segments': [],
            } for idx, pid in enumerate(parts)],
        }
        data['shifts'].append(row)
        data['focus_ids'].append(sid)
        return row

    add('d0', 0, 8, 5, 'plain', svc_a, room_a, [staff[0]])
    add('d1', 1, 8, 5, 'plain', svc_a, room_b, [staff[0]])
    add('d2', 2, 20, 8, 'night', svc_a, room_a, [staff[1]])
    occ_shift = add('d3-occ', 3, 8, 5, 'plain', svc_a, room_a, [staff[0]])
    open_shift = add('d4-open', 4, 8, 5, 'plain', svc_b, room_b, [])
    sup_shift = add('d4-sup', 4, 14, 5, 'sup', svc_a, room_a, [supervisors[0], supervisors[1]])
    add('wk1', 5, 8, 5, 'plain', svc_a, room_a, [staff[0]])
    add('wk2', 12, 8, 5, 'plain', svc_a, room_a, [staff[0]])
    return data, {
        'dept': dept, 'room_a': room_a, 'room_b': room_b, 'svc_a': svc_a, 'svc_b': svc_b,
        'rank_staff': rank_staff, 'rank_trainee': rank_trainee,
        'type_plain': type_plain, 'type_night': type_night, 'type_sup': type_sup,
        'people': people_ids, 'open_id': open_shift['id'], 'sup_id': sup_shift['id'], 'occ_id': occ_shift['id'],
    }


def test_recorded_origin_main_oracle_across_all_rule_kinds():
    """Req (d): every PrimitiveKind rule kind plus an unknown kind matches recorded origin/main answers bit-for-bit."""
    base_data, ctx = _build_base_oracle_world()
    p = ctx['people']
    samples = {
        'restriction': ({'kind': 'restriction', 'weekdays': [4]}, 'mandatory'),
        'max_hours': ({'kind': 'max_hours', 'hours': 6, 'window': 'week'}, 'mandatory'),
        'max_duties': ({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, 'mandatory'),
        'min_rest': ({'kind': 'min_rest', 'hours': 24}, 'mandatory'),
        'handover_overlap': ({'kind': 'handover_overlap', 'service_id': ctx['svc_a'], 'from_type_id': ctx['type_plain'],
                              'from_start': '08:00', 'to_type_id': ctx['type_night'], 'to_start': '12:00', 'minutes': 60}, 'mandatory'),
        'forbidden_transition': ({'kind': 'forbidden_transition', 'from_type_ids': [ctx['type_plain']],
                                  'to_type_ids': [ctx['type_plain']]}, 'mandatory'),
        'max_consecutive_days': ({'kind': 'max_consecutive_days', 'maximum': 1}, 'mandatory'),
        'max_consecutive_duty_days': ({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [ctx['type_plain']],
                                       'maximum': 1}, 'mandatory'),
        'rest_after_duty_run': ({'kind': 'rest_after_duty_run', 'assignment_type_ids': [ctx['type_plain']],
                                 'run_days': 1, 'hours': 48}, 'mandatory'),
        'max_consecutive_weekends': ({'kind': 'max_consecutive_weekends', 'maximum': 1}, 'mandatory'),
        'travel_buffer': ({'kind': 'travel_buffer', 'from_location_id': ctx['room_a'],
                           'to_location_id': ctx['room_b'], 'minutes': 1440}, 'mandatory'),
        'block_quota': ({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
                         'starts_on': '2026-10-05', 'ends_on': '2026-10-26'}, 'mandatory'),
        'minimum_cover': ({'kind': 'minimum_cover', 'minimum': 2}, 'mandatory'),
        'maximum_participants': ({'kind': 'maximum_participants', 'maximum': 1}, 'mandatory'),
        'supervision_limit': ({'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1,
                               'trainee_category_ids': [ctx['rank_trainee']]}, 'mandatory'),
        'spread_evenly': ({'kind': 'spread_evenly', 'within': 'session'}, 'mandatory'),
        'supervision_continuity': ({'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 14}, 'advisory'),
        'team_lead_requirement': ({'kind': 'team_lead_requirement', 'minimum': 1}, 'mandatory'),
        'absence_closure': ({'kind': 'absence_closure'}, 'advisory'),
        'allocation_preference': ({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 10}, 'advisory'),
        'allocation_overtime': ({'kind': 'allocation_overtime'}, 'advisory'),
        'run_length': ({'kind': 'run_length', 'minimum': 2, 'maximum': 3}, 'advisory'),
        'days_off_run': ({'kind': 'days_off_run', 'minimum': 2}, 'advisory'),
        'weekend_shape': ({'kind': 'weekend_shape'}, 'advisory'),
        'shift_succession': ({'kind': 'shift_succession', 'mode': 'avoid', 'from_type_ids': [ctx['type_night']],
                              'to_type_ids': [ctx['type_plain']]}, 'advisory'),
        'together_apart': ({'kind': 'together_apart', 'mode': 'apart', 'person_ids': p[:3]}, 'advisory'),
        'duty_alternation': ({'kind': 'duty_alternation'}, 'advisory'),
        'balance_goal': ({'kind': 'balance_goal', 'metric': 'duties', 'period': 'rota'}, 'advisory'),
        'staffing_combinations': ({'kind': 'catalogue', 'catalogue_version': 2, 'id': 'people_per_session', 'on': True,
                                   'settings': {}, 'lines': [{'id': _oracle_uid('sc-1'),
                                       'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'apply': {'value': None, 'level': 'high'}},
                                       'settings': {'staffing_combinations': {
                                           'groups': [{'conditions': [{'field': 'category_ids', 'values': [ctx['rank_trainee']]}]}],
                                           'combinations': [[1]]}}}]}, 'mandatory'),
    }
    assert set(samples) == set(get_args(s.PrimitiveKind))
    pid_to_idx = {pid: i for i, pid in enumerate(p)}
    cands = set(p)
    for kind in [*sorted(samples), 'made_up_rule']:
        data = copy.deepcopy(base_data)
        if kind == 'made_up_rule':
            defn = s.PolicyDefinition.model_validate({'rule': {'kind': 'max_hours', 'hours': 6, 'window': 'week'},
                                                      'severity': 'mandatory'}).model_dump(mode='json')
            defn['rule'] = {'kind': 'made_up_rule'}
            pol = {'id': _oracle_uid('pol:' + kind), 'name': kind, 'kind': kind, 'department_id': ctx['dept'],
                   'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': defn}
        else:
            rule, sev = samples[kind]
            defn = s.PolicyDefinition.model_validate({'rule': rule, 'severity': sev}).model_dump(mode='json')
            pol = {'id': _oracle_uid('pol:' + kind), 'name': kind, 'kind': rule['kind'], 'department_id': ctx['dept'],
                   'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': defn}
        data['policies'].append(pol)
        expected = json.loads(RECORDED_ORIGIN_MAIN_ORACLE[kind])
        actual = {}
        for tag, sid, rep, best in (
            ('open', ctx['open_id'], False, False),
            ('sup', ctx['sup_id'], False, False),
            ('replace', ctx['occ_id'], True, False),
            ('best', ctx['open_id'], False, True),
        ):
            snap = copy.deepcopy(data)
            sh = next(x for x in snap['shifts'] if x['id'] == sid)
            seat = sh['participants'][0] if rep else None
            rows, _ = staffing.check_people(snap, sh, seat, cands, best=best)
            actual[tag] = [
                [pid_to_idx[r['person_id']], r['status'], r['fills'],
                 [[f['code'], f['severity'][0], (f.get('start') or '')[:13], (f.get('end') or '')[:13],
                   pid_to_idx.get(f.get('person_id'))] for f in r['findings']]]
                for r in rows
            ]
        assert actual == expected, f'Mismatch against recorded origin/main oracle for kind={kind}'


def test_p0_1_multi_person_quota_no_cache_leakage():
    """P0-1: 'At most 3 h in October' on an open 5 h session must block ALL 14 candidates (zero _quota_cache leakage)."""
    data, ctx = _world(n_people=14, days=28)
    data['quota_context'] = {
        'complete': True,
        'start': '2026-09-30T00:00:00+00:00',
        'end': '2026-11-05T00:00:00+00:00',
        'publications': [],
    }
    data['policies'].append(_policy(
        'max-3h-oct',
        {'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum',
         'amount': 3, 'starts_on': '2026-10-01', 'ends_on': '2026-10-31'},
        dept=ctx['dept'],
    ))
    target = _add_shift(data, ctx, 'open-5h-1', date(2026, 10, 6), 8, 5, kind='plain', participants=[])
    _add_shift(data, ctx, 'open-5h-2', date(2026, 10, 7), 8, 5, kind='plain', participants=[])
    _add_shift(data, ctx, 'open-5h-3', date(2026, 10, 8), 8, 5, kind='plain', participants=[])

    cands = set(ctx['people'])
    rows, _ = staffing.check_people(copy.deepcopy(data), target, None, cands, best=False)
    assert len(rows) == 14
    assert all(r['status'] == 'blocked' for r in rows)
    assert all([f['code'] for f in r['findings']] == ['QUOTA_ABOVE_MAXIMUM'] for r in rows)
    assert staffing.check_people(copy.deepcopy(data), target, None, cands, best=True)[0] == []

    stored = evaluate(copy.deepcopy(data), explain_findings=True, session_parts=True)
    rows_stored, _ = staffing.check_people({**copy.deepcopy(data), '_reusable_validation': stored},
                                           target, None, cands, best=False)
    assert rows_stored == rows


def test_p0_2_and_p0_3_replace_outgoing_consecutive_days_and_min_rest():
    """P0-2 & P0-3: Replace must report outgoing CONSECUTIVE_DAYS (split run) and MIN_REST (exposed overlap)."""
    # P0-2: 5 consecutive days with max_consecutive_days=2; replacing day 2 creates a new 3-day run for outgoing.
    data_days, ctx_d = _world(days=14)
    data_days['policies'].append(_policy('max-2-days', {'kind': 'max_consecutive_days', 'maximum': 2}, dept=ctx_d['dept']))
    outgoing_d, cand_d = ctx_d['staff'][0], ctx_d['staff'][1]
    shifts_d = [_add_shift(data_days, ctx_d, f'run-{i}', date(2026, 10, 5 + i), 9, 5, participants=[outgoing_d]) for i in range(5)]
    target_d = shifts_d[1]
    [row_d], _ = staffing.check_people(data_days, target_d, target_d['participants'][0], {cand_d}, best=False)
    assert row_d['status'] == 'blocked'
    assert any(f['code'] == 'CONSECUTIVE_DAYS' and f.get('person_id') == outgoing_d for f in row_d['findings'])
    assert staffing.check_people(data_days, target_d, target_d['participants'][0], {cand_d}, best=True)[0] == []

    # P0-3: Long 15 h seat covering two short duties (08-10 and 15-18) with min_rest=11; replacing it exposes a 5 h gap.
    data_rest, ctx_r = _world(days=14)
    data_rest['policies'].append(_policy('min-rest-11', {'kind': 'min_rest', 'hours': 11}, dept=ctx_r['dept']))
    outgoing_r, cand_r = ctx_r['staff'][0], ctx_r['staff'][1]
    long_sh = _add_shift(data_rest, ctx_r, 'long-15h', date(2026, 10, 6), 6, 15, participants=[outgoing_r])
    _add_shift(data_rest, ctx_r, 'short-am', date(2026, 10, 6), 8, 2, participants=[outgoing_r])
    _add_shift(data_rest, ctx_r, 'short-pm', date(2026, 10, 6), 15, 3, participants=[outgoing_r])
    _add_shift(data_rest, ctx_r, 'pad-4', date(2026, 10, 14), 9, 3, participants=[])
    [row_r], _ = staffing.check_people(data_rest, long_sh, long_sh['participants'][0], {cand_r}, best=False)
    assert row_r['status'] == 'blocked'
    assert any(f['code'] == 'MIN_REST' and f.get('person_id') == outgoing_r for f in row_r['findings'])
    assert staffing.check_people(data_rest, long_sh, long_sh['participants'][0], {cand_r}, best=True)[0] == []


def test_p0_4_exclude_fixed_schedule_quota_takes_full_canonical_path(monkeypatch):
    """P0-4: block_quota with exclude_fixed_schedule must fall back to the full canonical path and match base."""
    data, ctx = _world(days=42)
    data['quota_context'] = {
        'complete': True,
        'start': '2026-09-30T00:00:00+00:00',
        'end': '2026-11-30T00:00:00+00:00',
        'publications': [],
    }
    data['policies'].append(_policy(
        'fixed-sched-quota',
        {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 2,
         'starts_on': '2026-10-05', 'ends_on': '2026-11-16', 'exclude_fixed_schedule': True},
        dept=ctx['dept'],
    ))
    person_b = ctx['staff'][0]
    fx = _add_shift(data, ctx, 'fx-far', date(2026, 10, 5), 9, 5, participants=[person_b])
    fx['series_snapshot'] = {'definition': {'default_person_ids': [person_b], 'usual_assignees_fixed': True}}
    _add_shift(data, ctx, 'own-2', date(2026, 10, 10), 9, 5, participants=[person_b])
    target = _add_shift(data, ctx, 'target', date(2026, 10, 22), 10, 5, participants=[])
    _add_shift(data, ctx, 'pad-4', date(2026, 11, 4), 9, 5, participants=[])

    index = staffing.people_index(data)
    assert index['has_exclude_fixed_schedule_quota'] is True
    assert index['all_rules_partial_safe'] is False

    partial_session_person_calls = 0
    real_eval = staffing.evaluate

    def spy(view, *args, **kwargs):
        nonlocal partial_session_person_calls
        p = view.get('_partial') or {}
        if 'include_resources' in p and p.get('people'):
            partial_session_person_calls += 1
        return real_eval(view, *args, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', spy)
    [row], _ = staffing.check_people(copy.deepcopy(data), target, None, {person_b}, best=False)
    assert partial_session_person_calls == 0
    # Matches canonical unmodified origin/main (focus_ids=[target, own-2] does not include fx-far).
    assert row['status'] == 'blocked'
    assert [f['code'] for f in row['findings']] == ['QUOTA_ABOVE_MAXIMUM']
    assert staffing.check_people(copy.deepcopy(data), target, None, {person_b}, best=True)[0] == []


def test_req_a_unlisted_rule_kind_falls_back_to_full_canonical_path(monkeypatch):
    """Req (a): any rule kind not on the explicit allow-list (including future/unknown kinds) takes the full path."""
    real_eval = staffing.evaluate
    for shaped_as_max_hours in (False, True):
        data, ctx = _world(days=14)
        defn = s.PolicyDefinition.model_validate({'rule': {'kind': 'max_hours', 'hours': 6, 'window': 'week'},
                                                  'severity': 'mandatory'}).model_dump(mode='json')
        defn['rule'] = ({**defn['rule'], 'kind': 'made_up_rule'} if shaped_as_max_hours
                        else {'kind': 'made_up_rule'})
        data['policies'].append({
            'id': _uid(f'unknown-{shaped_as_max_hours}'), 'name': 'Unknown future rule', 'kind': 'made_up_rule',
            'department_id': ctx['dept'], 'status': 'active', 'active': True, 'revision': 1,
            'starts_on': '2020-01-01', 'ends_on': None, 'definition': defn,
        })
        target = _add_shift(data, ctx, 'open-1', date(2026, 10, 6), 8, 5, participants=[])
        _add_shift(data, ctx, 'pad-2', date(2026, 10, 7), 8, 5, participants=[ctx['staff'][0]])
        _add_shift(data, ctx, 'pad-3', date(2026, 10, 8), 8, 5, participants=[ctx['staff'][1]])
        sup_target = _add_shift(data, ctx, 'sup-4', date(2026, 10, 9), 8, 5, kind='sup', participants=[ctx['supervisors'][0]])

        index = staffing.people_index(data)
        assert index['all_rules_partial_safe'] is False

        partial_hits = 0

        def spy(view, *args, **kwargs):
            nonlocal partial_hits
            p = view.get('_partial') or {}
            if 'include_resources' in p and p.get('people'):
                partial_hits += 1
            return real_eval(view, *args, **kwargs)

        monkeypatch.setattr(staffing, 'evaluate', spy)
        staffing.check_people(copy.deepcopy(data), target, None, {ctx['staff'][2]})
        staffing.check_people(copy.deepcopy(data), sup_target, None, {ctx['trainees'][0]})
        assert partial_hits == 0


def test_req_b_exact_reason_order_truncation_and_fills_parity():
    """Req (b): exact reason order under >12 truncation on supervised Replace and exact `fills` in session_safety=False."""
    # Case A: session_safety=False (score mode) must still compute exact `fills` from coverage (not True when open places remain).
    data_f, ctx_f = _world(days=14)
    # Require minimum 2 people on target shift; adding 1 person leaves 1 open place -> fills MUST be False.
    two_min_def = s.TypeDefinition(requirements=[{'minimum': 2, 'maximum': 4}]).model_dump(mode='json')
    data_f['types'][ctx_f['type_plain']]['definition'] = two_min_def
    target_f = _add_shift(data_f, ctx_f, 'need-2', date(2026, 10, 6), 8, 5, participants=[])
    _add_shift(data_f, ctx_f, 'pad-2', date(2026, 10, 7), 8, 5, participants=[ctx_f['staff'][0]])
    _add_shift(data_f, ctx_f, 'pad-3', date(2026, 10, 8), 8, 5, participants=[ctx_f['staff'][1]])
    [row_score], _ = staffing.check_people(data_f, target_f, None, {ctx_f['staff'][2]}, session_safety=False)
    assert row_score['status'] == 'ok'
    assert row_score['fills'] is False

    # Case B: Supervised Replace where candidate has >12 rolling MAX_HOURS + MIN_REST findings AND outgoing
    # has an earlier-committed MIN_REST finding -> verify exact policy-major/commitments-minor order & 12-reason clip.
    data_o, ctx_o = _world(days=28)
    data_o['policies'].append(_policy('max-h-roll-7', {'kind': 'max_hours', 'hours': 4, 'window': 'rolling', 'window_days': 7}, dept=ctx_o['dept']))
    data_o['policies'].append(_policy('max-h-roll-14', {'kind': 'max_hours', 'hours': 4, 'window': 'rolling', 'window_days': 14}, dept=ctx_o['dept']))
    data_o['policies'].append(_policy('min-rest-24', {'kind': 'min_rest', 'hours': 24}, dept=ctx_o['dept']))
    sup = ctx_o['supervisors'][0]
    outgoing = ctx_o['staff'][0]
    trainee = ctx_o['trainees'][0]
    # Outgoing appears first in live shifts (day 0) and has an overlapping long seat on target day exposing MIN_REST.
    _add_shift(data_o, ctx_o, 'out-first', date(2026, 10, 5), 8, 4, participants=[outgoing])
    _add_shift(data_o, ctx_o, 'out-short-am', date(2026, 10, 15), 8, 2, participants=[outgoing])
    _add_shift(data_o, ctx_o, 'out-short-pm', date(2026, 10, 15), 14, 2, participants=[outgoing])
    # Trainee has many shifts across days 6..14 to trigger >12 rolling MAX_HOURS findings + MIN_REST on target.
    for d_off in range(1, 10):
        _add_shift(data_o, ctx_o, f'tr-d{d_off}', date(2026, 10, 5 + d_off), 8, 4, participants=[trainee])
    target_sup = _add_shift(data_o, ctx_o, 'sup-replace', date(2026, 10, 15), 6, 14, kind='sup', participants=[sup, outgoing])

    [row_o], _ = staffing.check_people(copy.deepcopy(data_o), target_sup, target_sup['participants'][1], {trainee})
    # Compute independent canonical full-rota compare_findings order.
    before_full = evaluate(copy.deepcopy(data_o), explain_findings=False)
    after_data = copy.deepcopy(data_o)
    t_sh = next(x for x in after_data['shifts'] if x['id'] == target_sup['id'])
    t_sh['participants'][1] = {**t_sh['participants'][1], 'id': 'cand-tr', 'person_id': trainee, 'supervisor_person_id': sup}
    after_full = evaluate(after_data, explain_findings=False)
    expected_new = compare_findings(before_full, after_full, severities=('error', 'warning'))['new_or_worse_findings']
    assert len(expected_new) > 12
    assert len(row_o['findings']) == 12
    assert [(f['code'], f['severity'], f['start'], f['end']) for f in row_o['findings']] == [
        (f['code'], f['severity'], f['start'], f['end']) for f in expected_new[:12]
    ]


def test_req_c_monkeypatched_evaluate_and_supervision_plan_honored(monkeypatch):
    """Req (c): monkeypatched staffing.supervision_plan and staffing.evaluate must never be silently bypassed."""
    data, ctx = _world(days=14)
    target = _add_shift(data, ctx, 'plain-1', date(2026, 10, 6), 8, 5, participants=[])
    _add_shift(data, ctx, 'pad-2', date(2026, 10, 7), 8, 5, participants=[ctx['staff'][0]])
    _add_shift(data, ctx, 'pad-3', date(2026, 10, 8), 8, 5, participants=[ctx['staff'][1]])

    # 1. Monkeypatched supervision_plan must be called even on a plain (unsupervised) shift.
    plan_calls = []
    real_plan = staffing.supervision_plan

    def spy_plan(index, shift, kept, candidate, info, **kwargs):
        plan_calls.append(candidate['person_id'])
        return real_plan(index, shift, kept, candidate, info, **kwargs)

    monkeypatch.setattr(staffing, 'supervision_plan', spy_plan)
    cands = {ctx['staff'][2], ctx['staff'][3]}
    staffing.check_people(copy.deepcopy(data), target, None, cands)
    assert set(plan_calls) == cands

    # 2. Monkeypatched evaluate must still be called for quota_only baseline even when no quota rules exist.
    quota_eval_calls = []
    real_eval = staffing.evaluate

    def spy_eval(view, *args, **kwargs):
        if kwargs.get('quota_only'):
            quota_eval_calls.append(len(view['shifts']))
        return real_eval(view, *args, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', spy_eval)
    staffing.check_people(copy.deepcopy(data), target, None, cands)
    assert quota_eval_calls and quota_eval_calls[0] == len(data['shifts'])


def test_r3_reduced_view_inherits_every_snapshot_key_and_isolates_caches(monkeypatch):
    """Arch (a) + (b): every reduced view inherits all base keys (missing-key trap) and never writes into full_data caches."""
    data, ctx = _world(n_people=10, days=21)
    data['_future_sentinel_key'] = {'sentinel': 'must-propagate'}
    data['policies'].append(_policy(
        'ordered-cover',
        {
            'kind': 'minimum_cover',
            'minimum': 1,
            'selection_order': [
                {'conditions': [{'field': 'category_ids', 'values': [ctx['rank_staff']]}]},
                {'conditions': [{'field': 'category_ids', 'values': [ctx['rank_trainee']]}]},
            ],
        },
        dept=ctx['dept'],
    ))
    data['policies'].append(_policy(
        'rest-11', {'kind': 'min_rest', 'hours': 11}, dept=ctx['dept'],
    ))
    data['policies'].append(_policy(
        'max-d-2', {'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, dept=ctx['dept'],
    ))
    sup_shift = _add_shift(data, ctx, 'sup-t', date(2026, 10, 8), 8, 4, kind='sup',
                           participants=[ctx['supervisors'][0]])
    plain_shift = _add_shift(data, ctx, 'plain-t', date(2026, 10, 9), 8, 4, kind='plain',
                             participants=[ctx['staff'][0]])
    _add_shift(data, ctx, 'other-1', date(2026, 10, 12), 8, 4, kind='plain', participants=[ctx['trainees'][0]])
    _add_shift(data, ctx, 'other-2', date(2026, 10, 14), 8, 4, kind='plain', participants=[ctx['staff'][1]])

    view_builds = 0
    missing_reads = []
    real_builder = staffing._build_reduced_view

    class _TrappedReducedView(dict):
        def __init__(self, inner, base_keys):
            super().__init__(inner)
            self._base_keys = base_keys

        def _check(self, key):
            if key in self._base_keys and not super().__contains__(key):
                missing_reads.append(key)

        def __getitem__(self, key):
            self._check(key)
            return super().__getitem__(key)

        def get(self, key, default=None):
            self._check(key)
            return super().get(key, default)

        def __contains__(self, key):
            self._check(key)
            return super().__contains__(key)

    def trapped_builder(index, base_data, *args, **kwargs):
        nonlocal view_builds
        view_builds += 1
        view = real_builder(index, base_data, *args, **kwargs)
        assert view.get('_future_sentinel_key') == {'sentinel': 'must-propagate'}
        assert view.get('_staffing_selection_source') is index['fast']
        # Every mutable *_cache dict on base_data must be a distinct object in view (never aliased).
        for k, v in base_data.items():
            if k.endswith('_cache') and k != '_series_state_cache' and isinstance(v, dict):
                assert view[k] is not v, f'reduced view aliased shared cache {k!r}'
        view['_trapped_base_keys'] = frozenset(base_data.keys())
        return _TrappedReducedView(view, frozenset(base_data.keys()))

    monkeypatch.setattr(staffing, '_build_reduced_view', trapped_builder)

    idx = staffing.people_index(copy.deepcopy(data))
    all_people = set(data['people'])
    staffing.check_people(idx['fast'], sup_shift, None, all_people, index=idx)
    staffing.check_people(idx['fast'], plain_shift, plain_shift['participants'][0], all_people, index=idx)

    assert view_builds > 0, 'reduced view builder must have been exercised'
    assert missing_reads == [], f'evaluate() read keys omitted by reduced view: {missing_reads}'
    # Verify directly around EVERY reduced-view evaluate() call that ZERO keys are missing when evaluate()
    # reads the unpacked payload AND ZERO caches on full_data are mutated by reduced-view evaluations.
    data_plain_iso = copy.deepcopy(data)
    data_plain_iso['policies'] = [p for p in data_plain_iso['policies'] if p['name'] != 'ordered-cover']
    idx2 = staffing.people_index(data_plain_iso)
    sh2 = next(s for s in idx2['live'] if s['id'] == plain_shift['id'])
    eval_checked = 0
    real_eval = staffing.evaluate

    def spy_eval_iso(view, *args, **kwargs):
        nonlocal eval_checked
        base_keys = view.get('_trapped_base_keys')
        if base_keys is not None:
            eval_checked += 1
            wrapped = _TrappedReducedView(view, base_keys)
            before_iso = {k: repr(idx2['fast'][k]) for k, v in idx2['fast'].items()
                          if k.endswith('_cache') and k != '_series_state_cache' and isinstance(v, dict)}
            res = real_eval(wrapped, *args, **kwargs)
            for k, prev in before_iso.items():
                assert repr(idx2['fast'][k]) == prev, f'reduced-view evaluate() mutated full_data cache {k!r}'
            return res
        return real_eval(view, *args, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', spy_eval_iso)
    staffing.check_people(idx2['fast'], sh2, sh2['participants'][0], all_people, index=idx2)
    assert eval_checked > 0, 'spy must have observed reduced-view evaluate() calls'
    assert missing_reads == [], f'evaluate() read keys omitted by reduced view: {missing_reads}'


def test_r3_p0_1_supervised_selection_order_and_cache_isolation():
    """P0-1: rank restriction + minimum_cover selection_order on supervised duty must be order-independent and match canonical."""
    data, ctx = _world(n_people=10, days=21)
    # Restrict staff rank on Thursdays (2026-10-08 is Thursday, weekday 3).
    data['policies'].append(_policy(
        'thu-rank-restriction',
        {'kind': 'restriction'},
        {'category_id': ctx['rank_staff'], 'weekdays': [3]},
        dept=ctx['dept'],
    ))
    data['policies'].append(_policy(
        'ordered-sup-cover',
        {
            'kind': 'minimum_cover',
            'minimum': 1,
            'selection_order': [
                {'conditions': [{'field': 'category_ids', 'values': [ctx['rank_staff']]}]},
                {'conditions': [{'field': 'category_ids', 'values': [ctx['rank_trainee']]}]},
            ],
        },
        {'assignment_type_id': ctx['type_sup']},
        dept=ctx['dept'],
    ))
    target = _add_shift(data, ctx, 'thu-sup', date(2026, 10, 8), 8, 4, kind='sup', participants=[])
    _add_shift(data, ctx, 'pad-1', date(2026, 10, 12), 8, 4, kind='plain', participants=[])
    _add_shift(data, ctx, 'pad-2', date(2026, 10, 14), 8, 4, kind='plain', participants=[])
    _add_shift(data, ctx, 'pad-3', date(2026, 10, 16), 8, 4, kind='plain', participants=[])

    all_people = set(data['people'])
    # Canonical reference: disable partial paths on a fresh index.
    ref_data = copy.deepcopy(data)
    ref_idx = staffing.people_index(ref_data)
    ref_idx['all_rules_partial_safe'] = False
    ref_rows, _ = staffing.check_people(ref_idx['fast'], target, None, all_people, index=ref_idx)
    ref_by_pid = {r['person_id']: (r['status'], r['fills'], r['findings']) for r in ref_rows}

    # Check both original name order (trainees checked before/after staff) and reversed name order.
    for rename_trainees_first in (False, True):
        cand_data = copy.deepcopy(data)
        if rename_trainees_first:
            for i, tid in enumerate(ctx['trainees']):
                cand_data['people'][tid]['display_name'] = f'AAA Trainee {i}'
        fast_rows, _ = staffing.check_people(cand_data, target, None, all_people)
        fast_by_pid = {r['person_id']: (r['status'], r['fills'], r['findings']) for r in fast_rows}
        assert fast_by_pid == ref_by_pid
        for pid in ctx['staff']:
            assert fast_by_pid[pid][0] == 'blocked'
            assert [f['code'] for f in fast_by_pid[pid][2]] == ['RESTRICTION']


def test_r3_p0_2_supervised_operating_calendar_closure_not_dropped():
    """P0-2: closed operating calendar (with no resource_pools) must set has_resources=True and keep person_id=None findings."""
    data, ctx = _world(n_people=8, days=21)
    cal_id = _uid('cal-closed-thu')
    # Open Mon-Wed & Fri only; closed Thursday (weekday 3 -> 2026-10-08).
    data['operating_calendars'] = {
        cal_id: {
            'id': cal_id,
            'name': 'Clinic Hours',
            'active': True,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'definition': {
                'timezone': 'Europe/London',
                'week': [
                    {'weekday': wd, 'windows': ([] if wd == 3 else [{'start_time': '07:00', 'end_time': '19:00'}])}
                    for wd in range(7)
                ],
                'overrides': [],
                'date_set_rules': [],
            },
        }
    }
    data['locations'][ctx['room']]['calendar_id'] = cal_id
    data['resource_pools'] = {}  # Explicitly NO resource pools — only operating_calendars!

    target = _add_shift(data, ctx, 'sup-closed', date(2026, 10, 8), 8, 4, kind='sup',
                        participants=[ctx['supervisors'][0]])
    _add_shift(data, ctx, 'pad-a', date(2026, 10, 12), 8, 4, kind='plain', participants=[])
    _add_shift(data, ctx, 'pad-b', date(2026, 10, 14), 8, 4, kind='plain', participants=[])

    idx = staffing.people_index(copy.deepcopy(data))
    assert idx['has_resources'] is True

    ref_data = copy.deepcopy(data)
    ref_idx = staffing.people_index(ref_data)
    ref_idx['all_rules_partial_safe'] = False
    cands = set(data['people']) - {ctx['supervisors'][0]}
    ref_rows, _ = staffing.check_people(ref_idx['fast'], target, None, cands, index=ref_idx)
    fast_rows, _ = staffing.check_people(copy.deepcopy(data), target, None, cands)

    assert fast_rows == ref_rows
    # Trainees must see SESSION_FINDINGS_REMAIN because CALENDAR_CLOSED remains on the shift.
    for tid in ctx['trainees']:
        row = next(r for r in fast_rows if r['person_id'] == tid)
        assert any(f['code'] == 'SESSION_FINDINGS_REMAIN' for f in row['findings'])


def test_r3_p0_3_supervised_replace_with_outgoing_in_overlapping_duty():
    """P0-3: supervised Replace where an outgoing person also sits on an overlapping duty must match canonical full path."""
    data, ctx = _world(n_people=8, days=21)
    data['policies'].append(_policy('min-rest-11', {'kind': 'min_rest', 'hours': 11}, dept=ctx['dept']))
    sup_a, sup_b = ctx['supervisors'][0], ctx['supervisors'][1]
    tr_a, tr_b = ctx['trainees'][0], ctx['trainees'][1]

    # Target supervised shift on Oct 8 08:00-12:00 with sup_a + tr_a; ALSO an overlapping shift on Oct 8 09:00-13:00
    # where outgoing tr_a (and in a second case sup_a) is double-booked!
    target = _add_shift(data, ctx, 'sup-main', date(2026, 10, 8), 8, 4, kind='sup', participants=[sup_a, tr_a])
    _add_shift(data, ctx, 'overlap-tr', date(2026, 10, 8), 9, 4, kind='plain', participants=[tr_a])
    _add_shift(data, ctx, 'overlap-sup', date(2026, 10, 8), 9, 4, kind='plain', participants=[sup_a])
    _add_shift(data, ctx, 'pad-1', date(2026, 10, 12), 8, 4, kind='plain', participants=[sup_b])
    _add_shift(data, ctx, 'pad-2', date(2026, 10, 14), 8, 4, kind='plain', participants=[tr_b])

    all_people = set(data['people'])
    for seat_idx in (0, 1):  # 0 = leaving supervisor, 1 = leaving trainee
        seat = target['participants'][seat_idx]
        ref_data = copy.deepcopy(data)
        ref_idx = staffing.people_index(ref_data)
        ref_idx['all_rules_partial_safe'] = False
        ref_rows, _ = staffing.check_people(ref_idx['fast'], target, seat, all_people, index=ref_idx)
        fast_rows, _ = staffing.check_people(copy.deepcopy(data), target, seat, all_people)
        assert fast_rows == ref_rows
        ref_best, _ = staffing.check_people(ref_idx['fast'], target, seat, all_people, best=True, index=ref_idx)
        fast_best, _ = staffing.check_people(copy.deepcopy(data), target, seat, all_people, best=True)
        assert fast_best == ref_best


def test_r3_p0_4_boundaries_include_all_policies_clocks_and_dates():
    """P0-4: reduced views must include boundary dates and clocks from ALL policies, even personal policies of others."""
    data, ctx = _world(n_people=8, days=21)
    unrelated_person = ctx['staff'][-1]
    # Personal policy naming an unrelated person with a mid-shift clock (10:00-14:00) and mid-week date (2026-10-08).
    p_other = _policy(
        'unrelated-clock-pol',
        {'kind': 'min_rest', 'hours': 11},
        {'person_ids': [unrelated_person], 'weekdays': [3], 'start_time': '10:00', 'end_time': '14:00'},
        dept=ctx['dept'],
    )
    p_other['starts_on'] = '2026-10-08'
    data['policies'].append(p_other)
    data['policies'].append(_policy(
        'cover-1', {'kind': 'minimum_cover', 'minimum': 1}, dept=ctx['dept'],
    ))

    sup_shift = _add_shift(data, ctx, 'sup-clk', date(2026, 10, 8), 8, 4, kind='sup',
                           participants=[ctx['supervisors'][0]])
    plain_shift = _add_shift(data, ctx, 'plain-clk', date(2026, 10, 8), 8, 4, kind='plain', participants=[])
    _add_shift(data, ctx, 'pad-1', date(2026, 10, 12), 8, 4, kind='plain', participants=[])

    idx = staffing.people_index(copy.deepcopy(data))
    # Build reduced views for both plain and supervised trials excluding `unrelated_person`.
    view = staffing._build_reduced_view(
        idx, idx['fast'], [plain_shift], {ctx['staff'][0]},
        include_kept_policies=True, trial_people={ctx['staff'][0]},
    )
    from zoneinfo import ZoneInfo
    b_dates, b_clocks = view['_trial_boundary_inputs']
    assert ((3,), '10:00', '14:00') in b_clocks
    london = ZoneInfo('Europe/London')
    assert any(dt.astimezone(london).date().isoformat() == '2026-10-08' for dt in b_dates)

    # Full end-to-end parity on both plain and supervised duties.
    for sh in (plain_shift, sup_shift):
        ref_data = copy.deepcopy(data)
        ref_idx = staffing.people_index(ref_data)
        ref_idx['all_rules_partial_safe'] = False
        cands = {ctx['staff'][0], ctx['trainees'][0]}
        assert staffing.check_people(copy.deepcopy(data), sh, None, cands) == staffing.check_people(
            ref_idx['fast'], sh, None, cands, index=ref_idx
        )


def test_r3_p1_checked_out_index_never_mutates_kept_people_index():
    """P1: checking out a shallow copy of people_index (as #4003 does) must never mutate the kept index or snapshot."""
    data, ctx = _world(n_people=8, days=28)
    data['policies'].append(_policy('min-rest-11', {'kind': 'min_rest', 'hours': 11}, dept=ctx['dept']))
    data['policies'].append(_policy(
        'wknd-1', {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2},
        dept=ctx['dept'],
    ))
    sh_sup = _add_shift(data, ctx, 'sup-w', date(2026, 10, 10), 8, 5, kind='sup',
                        participants=[ctx['supervisors'][0]])
    sh_plain = _add_shift(data, ctx, 'plain-w', date(2026, 10, 17), 8, 5, kind='plain', participants=[])
    _add_shift(data, ctx, 'plain-w2', date(2026, 10, 24), 8, 5, kind='plain', participants=[ctx['staff'][0]])

    kept = staffing.people_index(copy.deepcopy(data))
    before_index = {k: repr(v) for k, v in kept.items() if k != 'fast'}
    before_fast = {k: repr(v) for k, v in kept['fast'].items()}

    def _checkout(base_index):
        fast = dict(base_index['fast'])
        for k, v in fast.items():
            if k.endswith('_cache') and k != '_series_state_cache' and isinstance(v, dict):
                fast[k] = {}
        return {**base_index, 'fast': fast, 'loads': {}, 'dates': {}}

    all_people = set(data['people'])
    for best in (False, True):
        for sh in (sh_sup, sh_plain):
            ix = _checkout(kept)
            target = next(x for x in ix['live'] if x['id'] == sh['id'])
            staffing.check_people(ix['fast'], target, None, all_people, index=ix, best=best)

    changed_index = [k for k in before_index if repr(kept[k]) != before_index[k]]
    changed_fast = [k for k in before_fast if repr(kept['fast'][k]) != before_fast[k]]
    new_keys = sorted(set(kept) - set(before_index) - {'fast'})
    assert changed_index == []
    assert changed_fast == []
    assert new_keys == []


def test_resolver_views_share_clocks_but_never_the_callers_membership_answers():
    """A resolver's clocks pass to every trial; the caller's membership intersections pass to none."""
    clocks, membership, other = {('clocks',): ()}, {('membership',): ()}, {('other',): ()}
    source = {'_resolver_clock_cache': clocks, '_scope_interval_cache': membership, '_scope_matches_cache': other}
    # Callers spread the result over the snapshot, so a missing key would hand on the caller's own dict.
    trial = {**source, **staffing._isolate_snapshot_caches(source)}
    assert trial['_resolver_clock_cache'] is clocks
    assert trial['_scope_interval_cache'] == {} and trial['_scope_matches_cache'] == {}
    assert source['_scope_interval_cache'] is membership and membership == {('membership',): ()}

    data, ctx = _world(n_people=6, days=14)
    shift = _add_shift(data, ctx, 'plain-r', date(2026, 10, 8), 8, 4, kind='plain', participants=[])
    person = ctx['staff'][0]
    for resolver in (True, False):
        index = staffing.people_index({**data, **({'_resolver_clock_cache': clocks} if resolver else {})})
        base = {**index['fast'], '_scope_interval_cache': membership}
        for trial_people in ({person}, None):
            view = staffing._build_reduced_view(index, base, [shift], {person}, trial_people=trial_people)
            assert view.get('_scope_interval_cache') is not membership
            assert ('_scope_interval_cache' in view) is not resolver
            assert view.get('_resolver_clock_cache') is (clocks if resolver else None)
        assert base['_scope_interval_cache'] is membership


def test_r3_60_seed_shuffled_fast_path_matches_canonical_full_path():
    """Arch (c): 60 fixed random seeds with mixed rules and shuffled people orders must match canonical full path 100%."""
    for seed in range(60):
        rng = random.Random(1000 + seed)
        data, ctx = _world(n_people=8, days=21)
        all_pids = list(data['people'])
        staff = ctx['staff']
        sups = ctx['supervisors']
        trs = ctx['trainees']
        room_b = _uid(f'room-b-{seed}')
        room_a_rec = data['locations'][ctx['room']]
        data['locations'][room_b] = {**room_a_rec, 'id': room_b, 'name': 'Suite 2'}

        # Pick 3-5 random rules from diverse kinds per seed.
        rule_pool = [
            lambda i: _policy(f'rest-{i}', {'kind': 'min_rest', 'hours': rng.choice([8, 11, 16])}, dept=ctx['dept']),
            lambda i: _policy(f'travel-{i}', {'kind': 'travel_buffer', 'minutes': rng.choice([30, 60]),
                                              'from_location_id': ctx['room'], 'to_location_id': room_b},
                              dept=ctx['dept']),
            lambda i: _policy(f'maxh-{i}', {'kind': 'max_hours', 'hours': rng.choice([8, 12, 16]),
                                            'window': rng.choice(['day', 'week'])},
                              dept=ctx['dept'], severity=rng.choice(['mandatory', 'advisory'])),
            lambda i: _policy(f'maxd-{i}', {'kind': 'max_duties', 'maximum': rng.choice([1, 2, 3]),
                                            'window': rng.choice(['day', 'week'])},
                              dept=ctx['dept'], severity=rng.choice(['mandatory', 'advisory'])),
            lambda i: _policy(f'days-{i}', {'kind': 'max_consecutive_days', 'maximum': rng.choice([1, 2])},
                              dept=ctx['dept'], severity=rng.choice(['mandatory', 'advisory'])),
            lambda i: _policy(f'wknd-{i}', {'kind': 'max_consecutive_weekends', 'maximum': 1,
                                            'weekend_start': 5, 'weekend_days': 2}, dept=ctx['dept']),
            lambda i: _policy(f'trans-{i}', {'kind': 'forbidden_transition',
                                             'from_type_ids': [ctx['type_night']],
                                             'to_type_ids': [ctx['type_plain']]}, dept=ctx['dept']),
            lambda i: _policy(f'restr-{i}', {'kind': 'restriction'},
                              {'person_ids': [rng.choice(all_pids)], 'weekdays': [rng.randint(0, 6)]},
                              dept=ctx['dept']),
            lambda i: _policy(f'maxp-{i}', {'kind': 'maximum_participants', 'maximum': rng.choice([1, 2, 3])},
                              dept=ctx['dept']),
            lambda i: _policy(f'cov-{i}', {'kind': 'minimum_cover', 'minimum': 1,
                                           **({'selection_order': [
                                               {'conditions': [{'field': 'category_ids', 'values': [ctx['rank_staff']]}]},
                                               {'conditions': [{'field': 'category_ids', 'values': [ctx['rank_trainee']]}]},
                                           ]} if rng.random() < 0.5 else {})},
                              dept=ctx['dept']),
            lambda i: _policy(f'quota-{i}', {'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum',
                                             'amount': rng.choice([4, 8, 12]), 'starts_on': '2026-10-05',
                                             'ends_on': '2026-10-26',
                                             **({'exclude_fixed_schedule': True} if rng.random() < 0.2 else {})},
                              dept=ctx['dept'], severity=rng.choice(['mandatory', 'advisory'])),
            lambda i: _policy(f'pref-{i}', {'kind': 'allocation_preference', 'priority': 5},
                              {'person_ids': [rng.choice(all_pids)]}, dept=ctx['dept'], severity='advisory'),
            lambda i: _policy(f'suplim-{i}', {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1,
                                              'trainee_category_ids': [ctx['rank_trainee']]}, dept=ctx['dept']),
        ]
        chosen = rng.sample(rule_pool, rng.randint(3, 5))
        for i, mk in enumerate(chosen):
            data['policies'].append(mk(i))

        # Occasionally attach an operating calendar (closed on one weekday) to test P0-2 in random mixes.
        if seed % 6 == 0:
            cal_id = _uid(f'cal-s{seed}')
            closed_wd = rng.randint(0, 6)
            data['operating_calendars'] = {
                cal_id: {
                    'id': cal_id, 'name': f'Cal {seed}', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
                    'definition': {
                        'timezone': 'Europe/London',
                        'week': [{'weekday': wd, 'windows': ([] if wd == closed_wd else [{'start_time': '06:00', 'end_time': '22:00'}])}
                                 for wd in range(7)],
                        'overrides': [], 'date_set_rules': [],
                    },
                }
            }
            data['locations'][ctx['room']]['calendar_id'] = cal_id

        # Populate 5-7 shifts across days 0..14 including both plain and supervised duties.
        shifts = []
        base_day = date(2026, 10, 5)
        for s_idx in range(rng.randint(5, 7)):
            day_off = rng.randint(0, 12)
            hr = rng.choice([8, 9, 13, 18])
            kind = rng.choice(['plain', 'sup', 'night'])
            n_part = rng.choice([0, 1, 2])
            parts = rng.sample(all_pids, n_part)
            sh = _add_shift(data, ctx, f's{seed}-{s_idx}', base_day + timedelta(days=day_off), hr, 4,
                            kind=kind, participants=parts)
            shifts.append(sh)
        # Ensure at least one plain shift and one supervised shift with a supervisor.
        plain_target = _add_shift(data, ctx, f's{seed}-plain-t', base_day + timedelta(days=rng.randint(2, 10)),
                                  8, 4, kind='plain', participants=[rng.choice(staff)])
        sup_target = _add_shift(data, ctx, f's{seed}-sup-t', base_day + timedelta(days=rng.randint(2, 10)),
                                8, 4, kind='sup', participants=[sups[0], trs[0]])

        # Add occasional unavailability or external commitment.
        if seed % 3 == 0:
            up = rng.choice(all_pids)
            ud = base_day + timedelta(days=rng.randint(0, 12))
            data['availability'].append({
                'id': _uid(f'av-{seed}'), 'person_id': up,
                'kind': rng.choice(['unavailable', 'external_commitment']),
                'start': f'{ud.isoformat()}T08:00:00+01:00',
                'end': f'{ud.isoformat()}T12:00:00+01:00',
                'counts_as_unavailable': True, 'retracted': False,
            })

        # Compare fast path vs canonical full path across plain add, plain replace, sup add, sup replace, and best=True,
        # AND across 2 shuffled display-name orderings to catch any cross-candidate cache contamination!
        cases = [
            ('plain-add', plain_target, None, False),
            ('plain-replace', plain_target, plain_target['participants'][0], False),
            ('sup-add', sup_target, None, False),
            ('sup-replace', sup_target, sup_target['participants'][1], False),
            ('best-replace', sup_target if seed % 2 else plain_target,
             (sup_target['participants'][1] if seed % 2 else plain_target['participants'][0]), True),
        ]
        def _norm_findings(findings):
            out = []
            for f in findings:
                row = dict(f)
                if isinstance(row.get('detail'), dict) and isinstance(row['detail'].get('overlap'), dict):
                    row['detail'] = {**row['detail'], 'overlap': {k: v for k, v in row['detail']['overlap'].items()
                                                                  if k != 'person_name'}}
                out.append(row)
            return out

        cands = set(all_pids)
        for label, target, seat, best in cases:
            unshuffled_norm = None
            for shuffle_idx in range(2):
                cand_data = copy.deepcopy(data)
                if shuffle_idx == 1:
                    perm = list(all_pids)
                    rng.shuffle(perm)
                    for rank_i, pid in enumerate(perm):
                        cand_data['people'][pid]['display_name'] = f'Shuffled {rank_i:02} {pid[:4]}'
                # Canonical reference on fresh index with partial shortcuts disabled (same display names).
                ref_data = copy.deepcopy(cand_data)
                ref_idx = staffing.people_index(ref_data)
                ref_idx['all_rules_partial_safe'] = False
                ref_rows, _ = staffing.check_people(ref_idx['fast'], target, seat, cands, best=best, index=ref_idx)
                fast_rows, _ = staffing.check_people(cand_data, target, seat, cands, best=best)
                assert [(r['person_id'], r['status'], r['fills'], r['findings']) for r in fast_rows] == [
                    (r['person_id'], r['status'], r['fills'], r['findings']) for r in ref_rows
                ], f'seed={seed} case={label} shuffle={shuffle_idx} differed from canonical full path'
                cur_norm = {
                    r['person_id']: (r['status'], r['fills'], _norm_findings(r['findings']))
                    for r in fast_rows
                }
                if unshuffled_norm is None:
                    unshuffled_norm = cur_norm
                else:
                    assert cur_norm == unshuffled_norm, (
                        f'seed={seed} case={label} results depended on candidate evaluation order'
                    )
