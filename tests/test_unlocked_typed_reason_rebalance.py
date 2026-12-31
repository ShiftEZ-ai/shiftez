"""An unlocked booking with a typed reason that stays as booked counts in Auto-schedule
(CP-SAT and basic scheduler) exactly as in validation, in both Fill gaps and Rebalance."""
import copy
import uuid

import pytest

from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain.cp_sat import generate as cp_generate
from packages.domain.generation import generate as basic_generate
from packages.domain.validation import evaluate, finding_observations

from .test_rule_no_effect import line, rule


def _uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'unlocked-typed-reason-5344-' + name))


def _make_snapshot(
    shifts_spec,
    *,
    extra_people=0,
    extra_services=0,
    extra_locations=0,
    extra_cats=0,
    caps=(),
    supervision=None,
    extra_types=0,
):
    org_id, dept_id, ws_id = _uid('org'), _uid('dept'), _uid('ws')
    loc_type_id = _uid('loctype')
    cats = [_uid(f'cat-{i}') for i in range(1 + extra_cats)]
    svcs = [_uid(f'svc-{i}') for i in range(1 + extra_services)]
    locs = [_uid(f'loc-{i}') for i in range(1 + extra_locations)]
    pids = [_uid(f'person-{i}') for i in range(1 + extra_people)]
    cap_ids = {name: _uid(f'cap-{name}') for name in caps}
    type_ids = [_uid(f'type-{i}') for i in range(1 + extra_types)]

    types = {}
    for i, tid in enumerate(type_ids):
        type_dict = {'requirements': [{'minimum': 1, 'maximum': 3}]}
        if supervision and i == 0:
            type_dict['supervision'] = supervision
        type_def = TypeDefinition.model_validate(type_dict).model_dump(mode='json')
        types[tid] = {
            'id': tid, 'department_id': dept_id, 'name': f'Clinic {i}', 'revision': 1,
            'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': type_def,
        }

    shifts = []
    for n, spec in enumerate(shifts_spec):
        day = spec['day']
        h0, h1 = spec.get('hours', (8, 12))
        m0, m1 = spec.get('mins', (0, 0))
        end_day = spec.get('end_day', day)
        times = {
            'start': f'2026-10-{day:02}T{h0:02}:{m0:02}:00+02:00',
            'end': f'2026-10-{end_day:02}T{h1:02}:{m1:02}:00+02:00',
        }
        sid = _uid(f'session-{n}')
        tid = type_ids[spec.get('type_idx', 0)]
        t_rec = copy.deepcopy(types[tid])
        if 'min_req' in spec:
            t_rec['definition']['requirements'][0]['minimum'] = spec['min_req']
        if 'max_req' in spec:
            t_rec['definition']['requirements'][0]['maximum'] = spec['max_req']
        participants = []
        for b in spec.get('booked', ()):
            p = {
                'id': _uid(f'bk-{n}-{b["pid"]}'), 'shift_id': sid, 'person_id': b['pid'],
                'participation': b.get('participation', 'staff'),
                'overtime': b.get('overtime', False),
                'team_lead': b.get('team_lead', False),
                'revision': 1, **times,
            }
            for key in ('override_reason', 'supervisor_person_id'):
                if key in b:
                    p[key] = b[key]
            participants.append(p)
        shifts.append({
            'id': sid, 'workspace_id': ws_id, 'department_id': dept_id,
            'assignment_type_id': tid, 'type_revision': 1, 'type_snapshot': t_rec,
            'service_ids': [svcs[spec.get('svc', 0)]],
            'location_id': locs[spec.get('loc', 0)],
            'locked': spec.get('locked', False), 'cancelled': False, 'closed': False,
            'participants': participants, 'attributes': {}, **times,
        })

    data = {
        'fingerprint': _uid('fp'),
        'organisation': {'id': org_id, 'timezone': 'Europe/Berlin', 'week_start': 0},
        'workspace': {
            'id': ws_id, 'department_id': dept_id,
            'starts_on': '2026-10-04', 'ends_on': '2026-10-25', 'status': 'draft',
        },
        'focus_ids': [s['id'] for s in shifts],
        'people': {p: {'id': p, 'display_name': f'Person {i}', 'active': True} for i, p in enumerate(pids)},
        'memberships': [
            {'id': _uid(f'mem-{i}'), 'person_id': p, 'department_id': dept_id,
             'category_id': cats[min(i, len(cats) - 1)], 'active': True,
             'starts_on': '2020-01-01', 'ends_on': None}
            for i, p in enumerate(pids)
        ],
        'categories': {
            c: {'id': c, 'department_id': dept_id, 'name': f'Cat {i}',
                'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
            for i, c in enumerate(cats)
        },
        'capabilities': {
            cid: {'id': cid, 'department_id': dept_id, 'name': name,
                  'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
            for name, cid in cap_ids.items()
        },
        'grants': [],
        'eligibilities': [
            {'id': _uid(f'el-{i}-{j}'), 'person_id': p, 'department_id': dept_id,
             'service_id': s, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
            for i, p in enumerate(pids) for j, s in enumerate(svcs)
        ],
        'programmes': {}, 'programme_memberships': [],
        'services': {
            s: {'id': s, 'department_id': dept_id, 'name': f'Clinic {j}',
                'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
            for j, s in enumerate(svcs)
        },
        'locations': {
            loc: {'id': loc, 'department_id': dept_id, 'name': f'Room {j}', 'parent_id': None,
                  'location_type_id': loc_type_id, 'capacity': 10, 'active': True,
                  'starts_on': '2020-01-01', 'ends_on': None}
            for j, loc in enumerate(locs)
        },
        'location_types': {
            loc_type_id: {'id': loc_type_id, 'department_id': dept_id, 'name': 'Room',
                          'level': 'room', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        },
        'closures': [], 'holidays': [], 'opening_hours': [], 'resource_pools': {},
        'location_closures': [], 'resources': {}, 'resource_bookings': [], 'calendar_closures': [],
        'types': types, 'shifts': shifts, 'policies': [], 'availability': [], 'rotations': [],
        'exceptions': [], 'recurring_series': [], 'wishes': [], 'attachments': [],
        'tags': {}, 'tag_assignments': [], 'quota_overrides': [],
        'quota_context': {
            'complete': True, 'start': '2026-10-01T00:00:00+02:00',
            'end': '2026-11-01T00:00:00+02:00', 'publications': [],
        },
    }
    return data, pids, svcs, locs, type_ids, cats, cap_ids


def _add_policy(data, rule_def, *, name='p', scope=None, exception_allowed=False, severity='mandatory'):
    defn = PolicyDefinition.model_validate({
        'rule': rule_def, 'scope': scope or {}, 'severity': severity,
        'exception_allowed': exception_allowed,
    }).model_dump(mode='json')
    row = {
        'id': _uid(f'{name}-{len(data["policies"])}'), 'name': name,
        'department_id': data['workspace']['department_id'], 'revision': 1,
        'status': 'active', 'active': True, 'kind': rule_def['kind'],
        'starts_on': '2020-01-01', 'ends_on': None, 'definition': defn,
    }
    data['policies'].append(row)
    return row


def _hand_errors(data, pid):
    hand = copy.deepcopy(data)
    for shift in hand['shifts']:
        if not shift['participants']:
            shift['participants'].append({
                'id': _uid('hand-' + shift['id']), 'shift_id': shift['id'], 'person_id': pid,
                'participation': 'staff', 'overtime': False, 'team_lead': False,
                'revision': 1, 'start': shift['start'], 'end': shift['end'],
            })
    return [f['code'] for f in finding_observations(evaluate(hand)) if f['severity'] == 'error']


def _run_cp(data, mode):
    payload = copy.deepcopy(data)
    payload['generation_options'] = {'mode': mode}
    frozen = copy.deepcopy(payload)
    result = cp_generate(payload, time_budget_seconds=10, workers=1, deterministic=True)
    assert payload == frozen
    return result


def _run_basic(data, mode):
    payload = copy.deepcopy(data)
    payload['generation_options'] = {'mode': mode}
    frozen = copy.deepcopy(payload)
    result = basic_generate(payload, time_budget_seconds=10)
    assert payload == frozen
    return result


FORM1_CASES = [
    ('max_duties', [{'day': 5, 'booked': True}, {'day': 6}],
     {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, '2026-10-11'),
    ('max_hours', [{'day': 5, 'booked': True}, {'day': 6}],
     {'kind': 'max_hours', 'hours': 4, 'window': 'week'}, '2026-10-11'),
    ('max_consecutive_days', [{'day': 5, 'booked': True}, {'day': 6}],
     {'kind': 'max_consecutive_days', 'maximum': 1}, '2026-10-11'),
    ('max_consecutive_days_overtime_ext', [{'day': 5, 'booked': True}, {'day': 6}, {'day': 7}],
     {'kind': 'max_consecutive_days', 'maximum': 2, 'overtime_extension_days': 1}, '2026-10-11'),
    ('max_consecutive_weekends', [{'day': 9, 'booked': True}, {'day': 16}],
     {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 4, 'weekend_days': 2}, '2026-10-18'),
    ('block_quota_duties', [{'day': 5, 'booked': True}, {'day': 6}],
     {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
      'comparison': 'maximum', 'metric': 'duties', 'amount': 1}, '2026-10-11'),
    ('block_quota_hours', [{'day': 5, 'booked': True}, {'day': 6}],
     {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
      'comparison': 'maximum', 'metric': 'scheduled_hours', 'amount': 4}, '2026-10-11'),
    ('block_quota_weekends', [{'day': 9, 'booked': True}, {'day': 16}],
     {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
      'comparison': 'maximum', 'metric': 'weekends', 'amount': 1,
      'weekend_start': 4, 'weekend_days': 2}, '2026-10-18'),
]


@pytest.mark.parametrize('name, shift_days, limit_rule, min_end', FORM1_CASES, ids=[c[0] for c in FORM1_CASES])
@pytest.mark.parametrize('mode', ['fill_gaps', 'rebalance'])
def test_form1_unlocked_reasoned_booking_stays_across_limits(name, shift_days, limit_rule, min_end, mode):
    pid = _uid('person-0')
    specs = [
        {'day': row['day'], 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}] if row.get('booked') else []}
        for row in shift_days
    ]
    data, *_ = _make_snapshot(specs)
    _add_policy(data, limit_rule, name=name, exception_allowed=True)
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': min_end,
        'comparison': 'minimum', 'metric': 'duties', 'amount': len(specs),
    }, name='min_duties')

    assert _hand_errors(data, pid) == []

    cp_res = _run_cp(data, mode)
    assert cp_res['solver_status'] == 'OPTIMAL'
    assert cp_res['status'] == 'candidate_feasible'
    assert cp_res['removals'] == []
    assert len(cp_res['additions']) == len(specs) - 1

    basic_res = _run_basic(data, mode)
    assert basic_res['status'] == 'candidate_feasible'
    assert basic_res['removals'] == []
    assert len(basic_res['additions']) == len(specs) - 1


@pytest.mark.parametrize('exc_allowed', [True, False])
@pytest.mark.parametrize('mode', ['fill_gaps', 'rebalance'])
def test_form1_travel_buffer_respects_exception_allowed(exc_allowed, mode):
    pid = _uid('person-0')
    data, _, _, locs, *_ = _make_snapshot([
        {'day': 5, 'hours': (8, 10), 'loc': 0, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 5, 'hours': (10, 12), 'mins': (15, 0), 'loc': 1},
    ], extra_locations=1)
    _add_policy(data, {
        'kind': 'travel_buffer', 'from_location_id': locs[0], 'to_location_id': locs[1], 'minutes': 30,
    }, name='travel', exception_allowed=exc_allowed)
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min_duties')

    assert (_hand_errors(data, pid) == []) == exc_allowed
    cp_res = _run_cp(data, mode)
    basic_res = _run_basic(data, mode)
    if exc_allowed:
        assert cp_res['solver_status'] == 'OPTIMAL' and cp_res['status'] == 'candidate_feasible'
        assert cp_res['removals'] == []
        assert basic_res['status'] == 'candidate_feasible' and basic_res['removals'] == []
    else:
        assert cp_res['solver_status'] == 'INFEASIBLE'
        assert basic_res['status'] == 'candidate_with_gaps'


@pytest.mark.parametrize('blocker', ['protected_time', 'approved_leave', 'external_rotation'])
@pytest.mark.parametrize('mode', ['fill_gaps', 'rebalance'])
def test_form2_unlocked_reasoned_booking_stays_in_overrideable_unavailability(blocker, mode):
    pid = _uid('person-0')
    data, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
    ])
    if blocker == 'external_rotation':
        data['rotations'].append({
            'id': _uid('ext-rot'), 'person_id': pid, 'department_available': False,
            'starts_on': '2026-10-05', 'ends_on': '2026-10-06',
        })
    else:
        data['availability'].append({
            'id': _uid('avail-' + blocker), 'person_id': pid, 'kind': blocker,
            'start': '2026-10-05T07:00:00+02:00', 'end': '2026-10-05T13:00:00+02:00',
        })
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 1,
    }, name='min1')

    assert _hand_errors(data, pid) == []

    cp_res = _run_cp(data, mode)
    assert cp_res['solver_status'] == 'OPTIMAL'
    assert cp_res['status'] == 'candidate_feasible'
    assert cp_res['removals'] == []
    assert cp_res.get('precheck_issues', []) == []

    basic_res = _run_basic(data, mode)
    assert basic_res['status'] == 'candidate_feasible'
    assert basic_res['removals'] == []


def test_form2_without_reason_or_with_external_commitment_is_not_excused():
    pid = _uid('person-0')
    # Protected time WITHOUT a typed reason -> removed in Rebalance
    no_reason, *_ = _make_snapshot([{'day': 5, 'booked': [{'pid': pid}]}])
    no_reason['availability'].append({
        'id': _uid('pt-no-reason'), 'person_id': pid, 'kind': 'protected_time',
        'start': '2026-10-05T07:00:00+02:00', 'end': '2026-10-05T13:00:00+02:00',
    })
    _add_policy(no_reason, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 1,
    }, name='min1')
    assert _hand_errors(no_reason, pid) != []
    assert _run_cp(no_reason, 'rebalance')['solver_status'] == 'INFEASIBLE'
    basic_no = _run_basic(no_reason, 'rebalance')
    assert basic_no['status'] == 'candidate_with_gaps' and len(basic_no['removals']) == 1

    # external_commitment WITH a typed reason -> NEVER excused
    ext_commit, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
    ])
    ext_commit['availability'].append({
        'id': _uid('ext-commit'), 'person_id': pid, 'kind': 'external_commitment',
        'start': '2026-10-05T07:00:00+02:00', 'end': '2026-10-05T13:00:00+02:00',
    })
    _add_policy(ext_commit, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 1,
    }, name='min1')
    assert _hand_errors(ext_commit, pid) != []
    assert _run_cp(ext_commit, 'rebalance')['solver_status'] == 'INFEASIBLE'
    basic_ext = _run_basic(ext_commit, 'rebalance')
    assert basic_ext['status'] == 'candidate_with_gaps' and len(basic_ext['removals']) == 1


def test_changed_form_and_other_work_never_inherit_typed_reason():
    pid = _uid('person-0')

    # 1. Second and third open duties: reason on Mon does not excuse Tue + Wed over max 1.
    three, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 6},
        {'day': 7},
    ])
    _add_policy(three, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, name='max1', exception_allowed=True)
    _add_policy(three, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 3,
    }, name='min3')
    assert _hand_errors(three, pid) != []
    assert _run_cp(three, 'rebalance')['solver_status'] == 'INFEASIBLE'

    # 2. Promoting team_lead False -> True changes the booking, dropping the reason -> INFEASIBLE.
    lead_promo, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'team_lead': False, 'override_reason': 'Clinician agreed'}]},
        {'day': 6},
    ])
    _add_policy(lead_promo, {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty'}, name='lead')
    _add_policy(lead_promo, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, name='max1', exception_allowed=True)
    _add_policy(lead_promo, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    promo_res = _run_cp(lead_promo, 'rebalance')
    assert promo_res['solver_status'] == 'INFEASIBLE'
    assert promo_res['status'] == 'requirements_conflict'

    # 3. Already booked as team_lead=True stays unchanged -> OPTIMAL.
    lead_same, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'team_lead': True, 'override_reason': 'Clinician agreed'}]},
        {'day': 6},
    ])
    _add_policy(lead_same, {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty'}, name='lead')
    _add_policy(lead_same, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, name='max1', exception_allowed=True)
    _add_policy(lead_same, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    same_res = _run_cp(lead_same, 'rebalance')
    assert same_res['solver_status'] == 'OPTIMAL' and same_res['status'] == 'candidate_feasible'

    # 4. Form 2 (protected_time) with team_lead=False requiring lead cannot promote -> INFEASIBLE.
    pt_promo, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'team_lead': False, 'override_reason': 'Clinician agreed'}]},
    ])
    pt_promo['availability'].append({
        'id': _uid('pt-promo'), 'person_id': pid, 'kind': 'protected_time',
        'start': '2026-10-05T07:00:00+02:00', 'end': '2026-10-05T13:00:00+02:00',
    })
    _add_policy(pt_promo, {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty'}, name='lead')
    pt_promo_res = _run_cp(pt_promo, 'rebalance')
    assert pt_promo_res['solver_status'] == 'INFEASIBLE'
    assert pt_promo_res['status'] == 'requirements_conflict'

    # 5. Form 2 (protected_time) already booked as team_lead=True stays -> OPTIMAL.
    pt_same, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'team_lead': True, 'override_reason': 'Clinician agreed'}]},
    ])
    pt_same['availability'].append({
        'id': _uid('pt-same'), 'person_id': pid, 'kind': 'protected_time',
        'start': '2026-10-05T07:00:00+02:00', 'end': '2026-10-05T13:00:00+02:00',
    })
    _add_policy(pt_same, {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty'}, name='lead')
    pt_same_res = _run_cp(pt_same, 'rebalance')
    assert pt_same_res['solver_status'] == 'OPTIMAL' and pt_same_res['status'] == 'candidate_feasible'


@pytest.mark.parametrize('sup1_absent', [True, False])
def test_supervisor_change_drops_reason_while_same_supervisor_keeps_it(sup1_absent):
    trainee, sup1, sup2 = _uid('person-0'), _uid('person-1'), _uid('person-2')
    cat_trainee = _uid('cat-0')
    cap_sup = _uid('cap-sup')
    data, *_ = _make_snapshot([
        {'day': 5, 'min_req': 2, 'booked': [
            {'pid': trainee, 'participation': 'trainee', 'supervisor_person_id': sup1, 'override_reason': 'Clinician agreed'},
            {'pid': sup2 if sup1_absent else sup1, 'participation': 'supervisor'},
        ]},
        {'day': 6, 'min_req': 2, 'booked': [{'pid': sup2, 'participation': 'supervisor'}]},
    ], extra_people=2, extra_cats=1, caps=('sup',), supervision={
        'capability_id': cap_sup, 'trainee_category_ids': [cat_trainee],
        'trainees_per_supervisor': 2, 'require_pairing': True,
    })
    for sp in (sup1, sup2):
        data['grants'].append({
            'id': _uid('gr-' + sp), 'person_id': sp, 'department_id': data['workspace']['department_id'],
            'service_id': None, 'capability_id': cap_sup, 'active': True, 'revoked': False,
            'starts_on': '2020-01-01', 'ends_on': None,
        })
    if sup1_absent:
        data['availability'].append({
            'id': _uid('lv-sup1'), 'person_id': sup1, 'kind': 'approved_leave',
            'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00',
        })
    _add_policy(data, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, name='max1',
                scope={'person_id': trainee}, exception_allowed=True)
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2', scope={'person_id': trainee})

    res = _run_cp(data, 'rebalance')
    if sup1_absent:
        assert res['solver_status'] == 'INFEASIBLE' and res['status'] == 'requirements_conflict'
    else:
        assert res['solver_status'] == 'OPTIMAL' and res['status'] == 'candidate_feasible'


def test_overtime_change_drops_reason_in_rebalance():
    pid = _uid('person-0')
    data, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'overtime': False, 'override_reason': 'Clinician agreed'}]},
        {'day': 6},
    ])
    _add_policy(data, {'kind': 'allocation_overtime'}, name='ot_offer', severity='advisory')
    # Require 1 overtime duty AND cap total duties (including overtime) at 1 with exceptions allowed.
    # Mon staying regular (with reason) + Tue as overtime -> Mon excused, Tue=1 <= 1 -> OPTIMAL.
    _add_policy(data, {'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'include_overtime': True},
                name='max1', exception_allowed=True)
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2, 'overtime': 'include',
    }, name='min2')
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 1, 'overtime': 'only',
    }, name='min1_ot')
    ok = _run_cp(data, 'rebalance')
    assert ok['solver_status'] == 'OPTIMAL' and ok['status'] == 'candidate_feasible'

    # Now require 2 overtime duties: Mon must change from regular -> overtime, dropping its reason -> INFEASIBLE!
    data['policies'][-1]['definition']['rule']['amount'] = 2
    bad = _run_cp(data, 'rebalance')
    assert bad['solver_status'] == 'INFEASIBLE' and bad['status'] == 'requirements_conflict'


def test_consecutive_days_and_weekends_removable_stays_and_group_excuse_expiry():
    pid = _uid('person-0')

    # 1. Removing an optional unlocked reasoned duty on Tue breaks Mon-Tue-Wed so Mon + Wed is feasible.
    breakable, *_ = _make_snapshot([
        {'day': 5, 'min_req': 1},
        {'day': 6, 'min_req': 0, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 7, 'min_req': 1},
    ])
    _add_policy(breakable, {'kind': 'max_consecutive_days', 'maximum': 1}, name='consec1', exception_allowed=True)
    _add_policy(breakable, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    res = _run_cp(breakable, 'rebalance')
    assert res['solver_status'] == 'OPTIMAL' and res['status'] == 'candidate_feasible'
    assert len(res['removals']) == 1 and len(res['additions']) == 2

    # 2. A second unexcused duty on Mon ends Mon's day-level excuse for max_consecutive_days.
    same_day, *_ = _make_snapshot([
        {'day': 5, 'hours': (8, 12), 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 5, 'hours': (13, 17)},
        {'day': 6, 'hours': (8, 12)},
    ])
    _add_policy(same_day, {'kind': 'max_consecutive_days', 'maximum': 1}, name='consec1', exception_allowed=True)
    _add_policy(same_day, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 3,
    }, name='min3')
    assert _hand_errors(same_day, pid) != []
    assert _run_cp(same_day, 'rebalance')['solver_status'] == 'INFEASIBLE'

    # 3. A second unexcused duty in week 1 ends week 1's excuse for max_consecutive_weekends.
    same_week, *_ = _make_snapshot([
        {'day': 9, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 10},
        {'day': 16},
    ])
    _add_policy(same_week, {
        'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 4, 'weekend_days': 2,
    }, name='wknd1', exception_allowed=True)
    _add_policy(same_week, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 3,
    }, name='min3')
    assert _hand_errors(same_week, pid) != []
    assert _run_cp(same_week, 'rebalance')['solver_status'] == 'INFEASIBLE'


@pytest.mark.parametrize('kind_mode, expected', [('max_duties', 'INFEASIBLE'), ('block_quota', 'OPTIMAL')])
@pytest.mark.parametrize('mode', ['fill_gaps', 'rebalance'])
def test_date_changing_limit_matches_validator_for_reasoned_booking(kind_mode, expected, mode):
    pid = _uid('person-0')
    data, *_ = _make_snapshot([
        {'day': 5},
        {'day': 6},
        {'day': 7, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
    ])
    if kind_mode == 'max_duties':
        pol = rule('workload_limit', [
            line('max', 2, settings={'max_duties': {'window': 'week'}}),
            line('max', 1, starts_on='2026-10-07', settings={'max_duties': {'window': 'week'}}),
        ], data['workspace']['department_id'])
    else:
        period_cfg = {'kind': 'block', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
        pol = rule('workload_limit', [
            line('max', 2, measure='duties', period=period_cfg),
            line('max', 1, starts_on='2026-10-07', measure='duties', period=period_cfg),
        ], data['workspace']['department_id'])
    pol['definition']['exception_allowed'] = True
    data['policies'].append(pol)
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 3,
    }, name='min3')

    assert (_hand_errors(data, pid) == []) == (expected == 'OPTIMAL')
    assert _run_cp(data, mode)['solver_status'] == expected


@pytest.mark.parametrize('name, shift_days, limit_rule, min_end', FORM1_CASES, ids=[c[0] for c in FORM1_CASES])
def test_rules_without_exception_allowed_are_never_excused(name, shift_days, limit_rule, min_end):
    pid = _uid('person-0')
    specs = [
        {'day': row['day'], 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}] if row.get('booked') else []}
        for row in shift_days
    ]
    data, *_ = _make_snapshot(specs)
    _add_policy(data, limit_rule, name=name, exception_allowed=False)
    _add_policy(data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': min_end,
        'comparison': 'minimum', 'metric': 'duties', 'amount': len(specs),
    }, name='min_duties')

    assert _hand_errors(data, pid) != []
    assert _run_cp(data, 'rebalance')['solver_status'] == 'INFEASIBLE'
    assert _run_basic(data, 'rebalance')['status'] == 'candidate_with_gaps'


def test_safety_rules_restrictions_and_overlaps_are_never_excused():
    pid = _uid('person-0')

    # 1. min_rest (ALWAYS_MANDATORY_KINDS)
    rest_data, *_ = _make_snapshot([
        {'day': 5, 'hours': (8, 12), 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 5, 'hours': (14, 18)},
    ])
    _add_policy(rest_data, {'kind': 'min_rest', 'hours': 11}, name='min_rest')
    _add_policy(rest_data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    assert _hand_errors(rest_data, pid) != []
    assert _run_cp(rest_data, 'rebalance')['solver_status'] == 'INFEASIBLE'

    # 2. forbidden_transition (ALWAYS_MANDATORY_KINDS)
    trans_data, _, _, _, type_ids, *_ = _make_snapshot([
        {'day': 5, 'type_idx': 0, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 6, 'type_idx': 1},
    ], extra_types=1)
    _add_policy(trans_data, {
        'kind': 'forbidden_transition', 'from_type_ids': [type_ids[0]], 'to_type_ids': [type_ids[1]],
    }, name='forbid_trans')
    _add_policy(trans_data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    assert _hand_errors(trans_data, pid) != []
    assert _run_cp(trans_data, 'rebalance')['solver_status'] == 'INFEASIBLE'

    # 3. max_consecutive_duty_days (ALWAYS_MANDATORY_KINDS)
    run_cap, _, _, _, type_ids, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 6},
    ])
    _add_policy(run_cap, {
        'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [type_ids[0]], 'maximum': 1,
    }, name='duty_run_cap')
    _add_policy(run_cap, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    assert _hand_errors(run_cap, pid) != []
    assert _run_cp(run_cap, 'rebalance')['solver_status'] == 'INFEASIBLE'

    # 4. rest_after_duty_run (ALWAYS_MANDATORY_KINDS)
    run_rest, _, _, _, type_ids, *_ = _make_snapshot([
        {'day': 5, 'hours': (8, 12), 'type_idx': 0, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
        {'day': 6, 'hours': (8, 12), 'type_idx': 1},
    ], extra_types=1)
    _add_policy(run_rest, {
        'kind': 'rest_after_duty_run', 'assignment_type_ids': [type_ids[0]], 'run_days': 1, 'hours': 24,
    }, name='duty_run_rest')
    _add_policy(run_rest, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    assert _hand_errors(run_rest, pid) != []
    assert _run_cp(run_rest, 'rebalance')['solver_status'] == 'INFEASIBLE'

    # 5. Mandatory restriction is NEVER excused
    restr_data, *_ = _make_snapshot([
        {'day': 5, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
    ])
    _add_policy(restr_data, {'kind': 'restriction'}, name='mandatory_restriction')
    _add_policy(restr_data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 1,
    }, name='min1')
    assert _hand_errors(restr_data, pid) != []
    assert _run_cp(restr_data, 'rebalance')['solver_status'] == 'INFEASIBLE'
    basic_restr = _run_basic(restr_data, 'rebalance')
    assert basic_restr['status'] == 'candidate_with_gaps' and len(basic_restr['removals']) == 1

    # 6. Overlapping duties (#5283) are NEVER excused
    overlap_data, *_ = _make_snapshot([
        {'day': 5, 'hours': (8, 12), 'locked': True, 'booked': [{'pid': pid}]},
        {'day': 5, 'hours': (9, 13), 'locked': False, 'booked': [{'pid': pid, 'override_reason': 'Clinician agreed'}]},
    ])
    _add_policy(overlap_data, {
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'comparison': 'minimum', 'metric': 'duties', 'amount': 2,
    }, name='min2')
    assert _hand_errors(overlap_data, pid) != []
    assert _run_cp(overlap_data, 'rebalance')['solver_status'] == 'INFEASIBLE'
    basic_ov = _run_basic(overlap_data, 'rebalance')
    assert basic_ov['status'] == 'candidate_with_gaps' and len(basic_ov['removals']) == 1
