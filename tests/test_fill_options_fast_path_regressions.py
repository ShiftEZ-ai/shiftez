"""Regression tests for the verified fill_options & Replace ranking fast paths.

Covers every one of the 9 Verdict #2 equivalence bugs plus stored-vs-unstored parity
and outgoing newly-adjacent MIN_REST pairs against independent canonical validation.
"""
import copy
from datetime import date, timedelta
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
    assert index['has_cross_session_rules'] is True
    assert index['has_trainee_place_rules'] is True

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
    assert idx_fp['has_trainee_place_rules'] is True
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
