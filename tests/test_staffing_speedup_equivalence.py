"""Strict equivalence, work-budget, and cache-isolation tests for Lane C (Suggested Staff & Supervisors)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import gc
from hashlib import sha256
import json
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import make_engine, transaction
from apps.api.errors import Problem
from apps.api.serialization import record
from apps.api.services import staffing, supervisor_options
from apps.api.services.leave_disclosure import disclose_leave
from apps.api.snapshots import workspace_content
from apps.worker.main import process_one
from packages.contracts import schemas as s


def _actor(h, role='coordinator'):
    return Actor(
        identity_id=h.seed['identities'][role],
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        roles={role},
        display_name=role.title(),
        person_id=None,
        session_id='test-lane-c',
    )


def _seed_rich_draft(h, *, n_extra=18, n_days=45, with_quotas=False, with_limits=False):
    """Build a synthetic multi-week draft with supervised & plain sessions, overrides, limits, and rules."""
    supervised = h.configure('assignment_types', {
        'name': 'Lane C supervised clinic',
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': 1, 'maximum': 4}],
            'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 1,
                'require_pairing': True,
            },
        },
    })['record']['id']
    plain = h.configure('assignment_types', {
        'name': 'Lane C plain clinic',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]},
    })['record']['id']
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        base_cat = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0]))
        extra = [m.Person(organisation_id=dept.organisation_id, display_name=f'LaneC Staff {i:02d}')
                 for i in range(n_extra)]
        db.add_all(extra)
        db.flush()
        db.add_all(m.Membership(person_id=p.id, category_id=base_cat, department_id=dept.id,
                                starts_on=date(2020, 1, 1)) for p in extra)
        people = list(h.seed['people']) + [p.id for p in extra]
        existing_elig = set(db.execute(select(m.Eligibility.person_id, m.Eligibility.service_id).where(
            m.Eligibility.department_id == dept.id, m.Eligibility.withdrawn.is_(False))))
        db.add_all(m.Eligibility(person_id=p, service_id=v, department_id=dept.id, starts_on=date(2020, 1, 1))
                   for p in people for v in h.seed['services'][:2] if (p, v) not in existing_elig)
        supervisors = people[:6]
        trainees = people[6:]
        db.add_all(m.Membership(person_id=p, category_id=h.seed['trainee_category'], department_id=dept.id,
                                starts_on=date(2020, 1, 1)) for p in trainees)
        db.add_all(m.CapabilityGrant(person_id=p, capability_id=h.seed['supervisor_capability'],
                                     department_id=dept.id, granted_by=h.seed['identities']['admin'],
                                     evidence='Synthetic supervisor grant', starts_on=date(2020, 1, 1))
                   for p in supervisors)
        # Add leave for one trainee and one supervisor on target day
        target_day = date(2027, 4, 15)
        leave_start = datetime(target_day.year, target_day.month, target_day.day, 8, 0, tzinfo=timezone.utc)
        leave_end = datetime(target_day.year, target_day.month, target_day.day, 16, 0, tzinfo=timezone.utc)
        db.add(m.Availability(person_id=trainees[-1], department_id=dept.id, kind='approved_leave',
                              start=leave_start, end=leave_end, private_reason='',
                              recorded_by=h.seed['identities']['coordinator']))
        db.add(m.Availability(person_id=supervisors[-1], department_id=dept.id, kind='approved_leave',
                              start=leave_start, end=leave_end, private_reason='',
                              recorded_by=h.seed['identities']['coordinator']))
        org = db.get(m.Organisation, dept.organisation_id)
        org.input_revision += 1
        org.availability_revision += 1

    h.policy({'kind': 'min_rest', 'hours': 11}, severity='mandatory')
    h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, severity='mandatory')
    h.policy({'kind': 'max_hours', 'hours': 24, 'window': 'week'}, severity='mandatory')
    h.policy({'kind': 'max_consecutive_days', 'maximum': 3}, severity='mandatory')
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, severity='advisory')
    if with_quotas:
        h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 3,
                  'starts_on': '2027-04-01', 'ends_on': '2027-05-15'}, severity='mandatory')
    if with_limits:
        # Restrict supervisor[1] to 0 trainees of trainee_category via capacity supervision_limit
        h.policy({'kind': 'supervision_limit', 'mode': 'capacity',
                  'trainee_category_ids': [h.seed['trainee_category']], 'maximum': 0},
                 {'person_id': supervisors[1]}, severity='mandatory')

    first = date(2027, 4, 1)
    w = h.workspace('Lane C equivalence draft', first.isoformat(), (first + timedelta(days=n_days)).isoformat())
    with transaction(h.app.state.engine, write=True) as db:
        sup_typ = db.get(m.AssignmentType, supervised)
        plain_typ = db.get(m.AssignmentType, plain)
        sup_snap = record(sup_typ)
        plain_snap = record(plain_typ)
        target_sup_id = None
        target_plain_id = None
        target_sup_seat_id = None
        for d in range(n_days):
            on = first + timedelta(days=d)
            # Morning supervised shift
            s_start = datetime(on.year, on.month, on.day, 8, 0, tzinfo=timezone.utc)
            s_end = datetime(on.year, on.month, on.day, 12, 0, tzinfo=timezone.utc)
            sup_shift = m.Shift(
                id=str(uuid4()), workspace_id=w['id'], assignment_type_id=sup_typ.id, type_revision=sup_typ.revision,
                type_snapshot=sup_snap, location_id=h.seed['locations'][0], start=s_start, end=s_end, attributes={},
            )
            db.add(sup_shift)
            db.flush()
            db.add(m.ShiftService(shift_id=sup_shift.id, service_id=h.seed['services'][0]))
            if on == date(2027, 4, 15):
                # Target supervised shift: sup[0] already full (1 trainee), sup[1] and sup[2] free
                target_sup_id = sup_shift.id
                a_sup0 = m.Assignment(shift_id=sup_shift.id, person_id=supervisors[0], start=s_start, end=s_end,
                                      participation='supervisor')
                a_sup1 = m.Assignment(shift_id=sup_shift.id, person_id=supervisors[1], start=s_start, end=s_end,
                                      participation='supervisor')
                a_sup2 = m.Assignment(shift_id=sup_shift.id, person_id=supervisors[2], start=s_start, end=s_end,
                                      participation='supervisor')
                a_tr0 = m.Assignment(shift_id=sup_shift.id, person_id=trainees[0], start=s_start, end=s_end,
                                     participation='trainee', supervisor_person_id=supervisors[0])
                db.add_all([a_sup0, a_sup1, a_sup2, a_tr0])
                db.flush()
                target_sup_seat_id = a_tr0.id
            else:
                # Populate duties across the whole 45-day span to exercise week/rest/consecutive/distant windows
                sup_p = supervisors[d % len(supervisors)]
                tr_p = trainees[d % len(trainees)]
                db.add(m.Assignment(shift_id=sup_shift.id, person_id=sup_p, start=s_start, end=s_end,
                                    participation='supervisor'))
                db.add(m.Assignment(shift_id=sup_shift.id, person_id=tr_p, start=s_start, end=s_end,
                                    participation='trainee', supervisor_person_id=sup_p))
            # Afternoon plain shift on select days
            if d % 2 == 0 or on == date(2027, 4, 15):
                p_start = datetime(on.year, on.month, on.day, 14, 0, tzinfo=timezone.utc)
                p_end = datetime(on.year, on.month, on.day, 18, 0, tzinfo=timezone.utc)
                p_shift = m.Shift(
                    id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                    type_revision=plain_typ.revision, type_snapshot=plain_snap,
                    location_id=h.seed['locations'][1], start=p_start, end=p_end, attributes={},
                )
                db.add(p_shift)
                db.flush()
                db.add(m.ShiftService(shift_id=p_shift.id, service_id=h.seed['services'][1]))
                if on == date(2027, 4, 15):
                    target_plain_id = p_shift.id
                    db.add(m.Assignment(shift_id=p_shift.id, person_id=supervisors[0], start=p_start, end=p_end,
                                        participation='staff'))
                else:
                    # Give trainees[1] a late shift the evening before target_day to trigger MIN_REST
                    if on == date(2027, 4, 14):
                        late_start = datetime(2027, 4, 14, 20, 0, tzinfo=timezone.utc)
                        late_end = datetime(2027, 4, 14, 23, 30, tzinfo=timezone.utc)
                        p_shift.start, p_shift.end = late_start, late_end
                        db.add(m.Assignment(shift_id=p_shift.id, person_id=trainees[1], start=late_start, end=late_end,
                                            participation='staff'))
                    else:
                        db.add(m.Assignment(shift_id=p_shift.id, person_id=trainees[(d + 3) % len(trainees)],
                                            start=p_start, end=p_end, participation='staff'))
    w = h.refresh_draft_baseline(h.detail(w)['workspace'])
    w = h.lifecycle(w, 'validate')['workspace']
    return w, target_sup_id, target_plain_id, target_sup_seat_id, supervisors, trainees


def _normalize_candidate(row):
    """Strip nondeterministic keys if any while preserving order, status, reasons, overrides, supervision, and counts."""
    return {
        'person_id': row['person_id'],
        'display_name': row['display_name'],
        'status': row['status'],
        'fills': row['fills'],
        'override_allowed': row.get('override_allowed'),
        'reason_short': row.get('reason_short'),
        'week_hours': row['week_hours'],
        'rota_hours': row['rota_hours'],
        'rest_before_hours': row['rest_before_hours'],
        'rest_after_hours': row['rest_after_hours'],
        'can_lead': row['can_lead'],
        'lead_failures': row.get('lead_failures'),
        'supervision': row.get('supervision'),
        'findings': row['findings'],
    }


@pytest.mark.parametrize('with_quotas,with_limits', [
    (False, False),
    (True, False),
    (False, True),
])
def test_fill_options_warm_cache_and_person_id_match_uncached_reference(h, monkeypatch, with_quotas, with_limits):
    """Prove exact 0-diff equivalence between warm _STAFFING_INDEX_CACHE / single-person person_id
    and cold uncached fill_options across supervised, plain, replacement, quota, supervision-limit,
    allocation-order, consecutive-weekend, external-work, rotation, and overlap drafts (with and
    without stored checks)."""
    w, sup_shift_id, plain_shift_id, sup_seat_id, supervisors, trainees = _seed_rich_draft(
        h, n_extra=8, n_days=20, with_quotas=with_quotas, with_limits=with_limits)
    # Add rules that stress windowing and cross-session interactions: consecutive weekends,
    # allocation order (session_priority), external commitment, and external rotation.
    h.policy({'kind': 'max_consecutive_weekends', 'maximum': 1}, severity='mandatory')
    h.policy({'kind': 'max_consecutive_weekends', 'maximum': 1}, severity='advisory')
    with transaction(h.app.state.engine, write=True) as db:
        dept_id = h.seed['department_id']
        org = db.get(m.Organisation, h.seed['organisation_id'])
        target_day = date(2027, 4, 15)
        db.add(m.Availability(
            person_id=trainees[2], department_id=dept_id, kind='external_commitment',
            start=datetime(target_day.year, target_day.month, target_day.day, 13, 0, tzinfo=timezone.utc),
            end=datetime(target_day.year, target_day.month, target_day.day, 15, 0, tzinfo=timezone.utc),
            private_reason='', recorded_by=h.seed['identities']['coordinator'],
        ))
        prog = m.Programme(department_id=dept_id, name='Lane C Programme', starts_on=date(2020, 1, 1), active=True)
        db.add(prog)
        db.flush()
        cohort = m.Cohort(department_id=dept_id, programme_id=prog.id, name='Lane C Cohort',
                          starts_on=date(2027, 1, 1), ends_on=date(2027, 12, 31))
        db.add(cohort)
        db.flush()
        db.add(m.Rotation(
            person_id=trainees[3], department_id=dept_id, cohort_id=cohort.id,
            service_id=h.seed['services'][0],
            starts_on=date(2027, 4, 14), ends_on=date(2027, 4, 16),
            department_available=False,
        ))
        # Catalogue allocation_order rule with mandatory session_priority across the two clinics
        order_lines = [
            {'id': str(uuid4()), 'where': {'conditions': [{'field': 'service_ids', 'values': [h.seed['services'][i]]}]},
             'numbers': {'session_priority': {'value': 20 - 10 * i, 'level': 'mandatory'}}}
            for i in range(2)
        ]
        order_def = s.PolicyDefinition.model_validate({
            'rule': {'kind': 'catalogue', 'catalogue_version': 2, 'id': 'allocation_order',
                     'on': True, 'settings': {}, 'lines': order_lines},
            'scope': {}, 'severity': 'mandatory',
        }).model_dump(mode='json')
        db.add(m.Policy(
            name='Synthetic allocation order', kind='catalogue', definition=order_def,
            status='active', owner='Synthetic', source='Synthetic',
            created_by=h.seed['identities']['coordinator'], approved_by=h.seed['identities']['approver'],
            starts_on=date(2020, 1, 1), department_id=dept_id,
        ))
        org.input_revision += 1
        org.availability_revision += 1
    w = h.refresh_draft_baseline(h.detail(w)['workspace'])
    actor = _actor(h)

    def run_pair(workspace_dict, shift_id, replace_assignment_id=None, supervisor_person_id=None):
        inp = s.FillOptionsInput(
            workspace_id=workspace_dict['id'], shift_id=shift_id, expected_revision=workspace_dict['revision'],
            replace_assignment_id=replace_assignment_id, supervisor_person_id=supervisor_person_id,
        )
        # Warm cache first, then read from warm cache
        with transaction(h.app.state.engine) as db:
            staffing.fill_options(db, actor, inp)
            warm_res = staffing.fill_options(db, actor, inp)

        # Cold uncached reference: bypass _STAFFING_INDEX_CACHE completely
        with monkeypatch.context() as mp:
            mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_staffing_index_key', lambda *a, **kw: (None, None))
            with transaction(h.app.state.engine) as db:
                cold_res = staffing.fill_options(db, actor, inp)
        assert [r['person_id'] for r in warm_res['candidates']] == [r['person_id'] for r in cold_res['candidates']]
        for warm_row, cold_row in zip(warm_res['candidates'], cold_res['candidates'], strict=True):
            assert _normalize_candidate(warm_row) == _normalize_candidate(cold_row)
        return warm_res

    # Compare both WITHOUT a current stored check (fresh after baseline refresh) and WITH a stored check
    sup_res_nostored = run_pair(w, sup_shift_id)
    run_pair(w, plain_shift_id)
    w = h.lifecycle(w, 'validate')['workspace']
    sup_res = run_pair(w, sup_shift_id)
    assert [_normalize_candidate(r) for r in sup_res['candidates']] == [
        _normalize_candidate(r) for r in sup_res_nostored['candidates']]
    run_pair(w, sup_shift_id, replace_assignment_id=sup_seat_id)
    run_pair(w, sup_shift_id, supervisor_person_id=supervisors[2])
    run_pair(w, plain_shift_id)

    # Single-person FillOptionsInput matches the full list entry verbatim across multiple candidates
    for pick_pid in (trainees[1], trainees[2], trainees[3], supervisors[3]):
        with transaction(h.app.state.engine) as db:
            one_res = staffing.fill_options(db, actor, s.FillOptionsInput(
                workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
                person_id=pick_pid,
            ))
        assert len(one_res['candidates']) == 1
        expected_row = next(r for r in sup_res['candidates'] if r['person_id'] == pick_pid)
        assert _normalize_candidate(one_res['candidates'][0]) == _normalize_candidate(expected_row)

    # Unknown person_id returns 404
    with transaction(h.app.state.engine) as db:
        with pytest.raises(Problem) as exc:
            staffing.fill_options(db, actor, s.FillOptionsInput(
                workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
                person_id=str(uuid4()),
            ))
        assert exc.value.status == 404


def test_supervisor_options_fast_path_matches_canonical_slow_path(h, monkeypatch):
    """Prove supervisor_options fast path (cached context + choices_only + pool_cache)
    produces identical eligible_ids and per-interval decisions to the uncached canonical path."""
    w, sup_shift_id, _, _, supervisors, trainees = _seed_rich_draft(h, n_extra=8, n_days=20, with_limits=True)
    actor = _actor(h)
    detail = h.detail(w)
    shift = next(r for r in detail['shifts'] if r['id'] == sup_shift_id)
    participants = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in shift['participants']]
    inp = s.SupervisorOptionsInput(
        workspace_id=w['id'], expected_revision=w['revision'], shift_id=sup_shift_id,
        trainee_person_id=trainees[0],
        shift=s.ShiftInput(
            assignment_type_id=shift['assignment_type_id'], location_id=shift['location_id'],
            service_ids=shift['service_ids'], start=shift['start'], end=shift['end'],
            attributes=shift['attributes'], participants=participants,
        ),
    )
    # Warm cache via fill_options first
    with transaction(h.app.state.engine) as db:
        staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
        ))
        prep_fast = supervisor_options.editor_proposal(db, actor, inp)
        res_fast = supervisor_options.evaluate_options(db, actor, inp, prepared=prep_fast)

    # Canonical slow path: disable cached_supervisor_context, choices_only, and pool_cache
    orig_plan = supervisor_options.supervision_plan
    with monkeypatch.context() as mp:
        mp.setattr(supervisor_options, 'cached_supervisor_context', lambda *a, **kw: None)
        mp.setattr(supervisor_options, 'supervision_plan',
                   lambda *a, **kw: orig_plan(*a, **{**kw, 'choices_only': False}))
        with transaction(h.app.state.engine) as db:
            prep_slow = supervisor_options.editor_proposal(db, actor, inp)
            res_slow = supervisor_options.evaluate_options(db, actor, inp, prepared=prep_slow)

    assert res_fast == res_slow
    # supervisor[1] has capacity 0 limit, so only supervisor[0] and supervisor[2] are eligible
    assert supervisors[1] not in res_fast['eligible_ids']
    assert set(res_fast['eligible_ids']) == {supervisors[0], supervisors[2]}


def test_lane_c_work_and_call_count_budgets(h, monkeypatch):
    """Lock in PR #4003 work reductions with deterministic call counts (not wall time)."""
    w, sup_shift_id, plain_shift_id, _, supervisors, trainees = _seed_rich_draft(h, n_extra=12, n_days=20)
    actor = _actor(h)

    # 1. Warm cache on shift #1
    with transaction(h.app.state.engine) as db:
        staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
        ))

    # 2. Consecutive clicks on shift #2 and #3: 0 domain_snapshot rebuilds and 0 people_index rebuilds
    snap_calls = 0
    idx_calls = 0
    eval_calls = []
    real_snap = staffing.domain_snapshot
    real_idx = staffing.people_index
    real_eval = staffing.evaluate

    def count_snap(*a, **kw):
        nonlocal snap_calls
        snap_calls += 1
        return real_snap(*a, **kw)

    def count_idx(*a, **kw):
        nonlocal idx_calls
        idx_calls += 1
        return real_idx(*a, **kw)

    def count_eval(data, *a, **kw):
        eval_calls.append({
            'baseline': data.get('_staffing_baseline'),
            'partial': bool(data.get('_partial')),
        })
        return real_eval(data, *a, **kw)

    monkeypatch.setattr(staffing, 'domain_snapshot', count_snap)
    monkeypatch.setattr(staffing, 'people_index', count_idx)
    monkeypatch.setattr(staffing, 'evaluate', count_eval)

    with transaction(h.app.state.engine) as db:
        res_plain = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
        ))
    assert snap_calls == 0
    assert idx_calls == 0
    assert len(res_plain['candidates']) >= 10

    # 3. Supervised click (warm): still 0 domain_snapshot and 0 people_index rebuilds
    eval_calls.clear()
    with transaction(h.app.state.engine) as db:
        res_sup = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
        ))
    full_sup_evals = len(eval_calls)
    assert snap_calls == 0
    assert idx_calls == 0
    assert len(res_sup['candidates']) >= 10

    # 4. Single-person fill_options (supervisorPick): evaluates 1 candidate instead of 20+ (0 snapshots/indexes)
    eval_calls.clear()
    with transaction(h.app.state.engine) as db:
        one = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
            person_id=trainees[3],
        ))
    assert len(one['candidates']) == 1
    assert snap_calls == 0
    assert idx_calls == 0
    assert len(eval_calls) < full_sup_evals

    # 5. Supervisor options: at most 1 workspace_content read, 0 snapshots/indexes, and no supervision_baseline trial
    wc_calls = 0
    real_wc = supervisor_options.workspace_content

    def count_wc(*a, **kw):
        nonlocal wc_calls
        wc_calls += 1
        return real_wc(*a, **kw)

    monkeypatch.setattr(supervisor_options, 'workspace_content', count_wc)
    eval_calls.clear()
    detail = h.detail(w)
    shift = next(r for r in detail['shifts'] if r['id'] == sup_shift_id)
    participants = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in shift['participants']]
    sup_inp = s.SupervisorOptionsInput(
        workspace_id=w['id'], expected_revision=w['revision'], shift_id=sup_shift_id,
        trainee_person_id=trainees[0],
        shift=s.ShiftInput(
            assignment_type_id=shift['assignment_type_id'], location_id=shift['location_id'],
            service_ids=shift['service_ids'], start=shift['start'], end=shift['end'],
            attributes=shift['attributes'], participants=participants,
        ),
    )
    with transaction(h.app.state.engine) as db:
        prep = supervisor_options.editor_proposal(db, actor, sup_inp)
        ev = supervisor_options.evaluate_options(db, actor, sup_inp, prepared=prep)
    assert wc_calls == 1
    assert snap_calls == 0
    assert idx_calls == 0
    assert sum(1 for c in eval_calls if c['baseline'] == 'supervision_baseline') == 0
    assert len(ev['eligible_ids']) >= 2


def test_staffing_cache_tenant_isolation_access_revocation_and_invalidation(h):
    """Prove StaffingIndexCache isolates organisations/departments, refuses revoked access, and
    invalidates immediately on content, availability, and policy/input changes."""
    w, _, plain_shift_id, _, supervisors, trainees = _seed_rich_draft(h, n_extra=12, n_days=20)
    actor = _actor(h)

    # Warm cache and pick three currently non-blocked candidates
    with transaction(h.app.state.engine) as db:
        all_first = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
        ))
    avail_pids = [c['person_id'] for c in all_first['candidates'] if c['status'] != 'blocked']
    assert len(avail_pids) >= 3, avail_pids
    probe_pid, probe_pid_2, probe_pid_3 = avail_pids[:3]
    with transaction(h.app.state.engine) as db:
        first = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
            person_id=probe_pid,
        ))
    assert first['candidates'][0]['status'] != 'blocked'
    # Every StaffingIndexCache key explicitly carries engine_ref, organisation_id, and department_id
    with staffing._STAFFING_INDEX_LOCK:
        matching_keys = [k for k in staffing._STAFFING_INDEX_CACHE if k[3] == w['id']]
    assert matching_keys
    assert all(k[1] == actor.organisation_id and k[2] == actor.department_id for k in matching_keys)

    # Also warm Why caches and verify their keys carry engine_ref, organisation_id, and department_id
    why_inp = s.WhyInput(workspace_id=w['id'], expected_revision=w['revision'], shift_ids=[plain_shift_id])
    with transaction(h.app.state.engine) as db:
        why_source, why_defaults = staffing.prepare_why(db, actor, why_inp)
    staffing.why(why_source, why_defaults, why_inp)
    with staffing._WHY_CACHE_LOCK:
        why_src_keys = [k for k in staffing._WHY_SOURCE_CACHE if k[3] == w['id']]
        why_res_keys = [k for k in staffing._WHY_RESULT_CACHE if k[3] == w['id']]
    root_eng = staffing._unwrap_engine(h.app.state.engine)
    assert why_src_keys
    assert all(k[0]() is root_eng and k[1] == actor.organisation_id and k[2] == actor.department_id
               for k in why_src_keys)
    assert why_res_keys
    assert all(k[0]() is root_eng and k[1] == actor.organisation_id and k[2] == actor.department_id
               for k in why_res_keys)

    # 1. Cross-organisation / cross-department actor MUST be refused and never read org A's cache
    other_org_actor = Actor(
        identity_id=actor.identity_id,
        organisation_id=str(uuid4()),
        department_id=str(uuid4()),
        roles={'coordinator'},
        display_name='Other Org',
        person_id=None,
        session_id='other-org',
    )
    with transaction(h.app.state.engine) as db:
        with pytest.raises(Problem) as exc:
            staffing.fill_options(db, other_org_actor, s.FillOptionsInput(
                workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
            ))
        assert exc.value.status == 404
        with pytest.raises(Problem) as exc:
            staffing.prepare_why(db, other_org_actor, why_inp)
        assert exc.value.status == 404

    # 2. Loss of role/access (non-coordinator reader) MUST be refused immediately
    staff_actor = _actor(h, role='staff')
    with transaction(h.app.state.engine) as db:
        with pytest.raises(Problem) as exc:
            staffing.fill_options(db, staff_actor, s.FillOptionsInput(
                workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
            ))
        assert exc.value.status == 403
        with pytest.raises(Problem) as exc:
            staffing.prepare_why(db, staff_actor, why_inp)
        assert exc.value.status == 403

    # 3. Availability change invalidates cache immediately
    with transaction(h.app.state.engine, write=True) as db:
        shift_row = db.get(m.Shift, plain_shift_id)
        db.add(m.Availability(person_id=probe_pid, department_id=actor.department_id,
                              kind='approved_leave', start=shift_row.start, end=shift_row.end,
                              private_reason='', recorded_by=actor.identity_id))
        db.get(m.Organisation, actor.organisation_id).availability_revision += 1
    with transaction(h.app.state.engine) as db:
        after_leave = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
            person_id=probe_pid,
        ))
    assert after_leave['candidates'][0]['status'] == 'blocked'
    assert any(f['code'] == 'UNAVAILABLE' for f in after_leave['candidates'][0]['findings'])

    # 4. Policy/input change invalidates cache immediately
    with transaction(h.app.state.engine) as db:
        before_pol = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
            person_id=probe_pid_2,
        ))
    assert before_pol['candidates'][0]['status'] != 'blocked'
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, {'person_id': probe_pid_2}, severity='mandatory')
    with transaction(h.app.state.engine) as db:
        after_pol = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
            person_id=probe_pid_2,
        ))
    assert after_pol['candidates'][0]['status'] == 'blocked'
    assert any(f['code'] == 'MAX_DUTIES' for f in after_pol['candidates'][0]['findings'])

    # 5. Content change (adding a participant to the shift) invalidates cache immediately
    detail = h.detail(w)
    shift = next(r for r in detail['shifts'] if r['id'] == plain_shift_id)
    participants = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in shift['participants']]
    participants.append({'person_id': probe_pid_3, 'start': shift['start'], 'end': shift['end'],
                         'participation': 'staff', 'overtime': False})
    updated = h.command('coordinator', 'shift.update', {
        'workspace_id': w['id'], 'shift_id': plain_shift_id,
        'assignment_type_id': shift['assignment_type_id'], 'location_id': shift['location_id'],
        'service_ids': shift['service_ids'], 'start': shift['start'], 'end': shift['end'],
        'attributes': shift['attributes'], 'participants': participants,
    }, revision=w['revision'])['workspace']
    with transaction(h.app.state.engine) as db:
        after_edit = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=updated['revision'],
        ))
    assert probe_pid_3 not in {c['person_id'] for c in after_edit['candidates']}


def _structural_digest(obj):
    """Deterministic deep digest of any nested cache entry (dicts, lists, tuples, sets, datetimes, PersonRowsIndex)."""
    def normalize(value):
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if isinstance(value, dict):
            return [[normalize(k), normalize(v)] for k, v in sorted(value.items(), key=lambda kv: repr(kv[0]))]
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        if isinstance(value, (set, frozenset)):
            return sorted((normalize(item) for item in value), key=repr)
        return repr(value)

    encoded = json.dumps(normalize(obj), sort_keys=True, separators=(',', ':')).encode()
    return sha256(encoded).hexdigest()


def test_cache_keys_isolate_engine_organisation_and_department_and_prune_dead_engines(h):
    """Prove all three process-local caches key on engine weakref, organisation_id, and department_id,
    produce distinct keys across engines and tenants, and prune dead engines on write."""
    from tests.test_organisation_isolation import second_organisation
    from apps.api.auth import PASSWORDS
    from tests.conftest import TEST_PASSWORD

    w, _, plain_shift_id, _, _, _ = _seed_rich_draft(h, n_extra=4, n_days=16)
    actor = _actor(h)
    inp = s.FillOptionsInput(workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'])
    why_inp = s.WhyInput(workspace_id=w['id'], expected_revision=w['revision'], shift_ids=[plain_shift_id])

    staffing._STAFFING_INDEX_CACHE.clear()
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    # 1. Populate all 3 caches on engine 1 and confirm OptionEngine (execution_options, as used on PostgreSQL)
    # resolves to the same root engine key rather than creating ephemeral entries.
    with transaction(h.app.state.engine) as db:
        staffing.fill_options(db, actor, inp)
        src1, defs1 = staffing.prepare_why(db, actor, why_inp)
    staffing.why(src1, defs1, why_inp)

    opt_engine = h.app.state.engine.execution_options(stream_results=True)
    with transaction(opt_engine) as db:
        staffing.fill_options(db, actor, inp)
        src_opt, defs_opt = staffing.prepare_why(db, actor, why_inp)
    staffing.why(src_opt, defs_opt, why_inp)
    with staffing._STAFFING_INDEX_LOCK:
        assert len([k for k in staffing._STAFFING_INDEX_CACHE if k[3] == w['id']]) == 1
    with staffing._WHY_CACHE_LOCK:
        assert len([k for k in staffing._WHY_SOURCE_CACHE if k[3] == w['id']]) == 1
        assert len([k for k in staffing._WHY_RESULT_CACHE if k[3] == w['id']]) == 1

    # 2. Create a distinct SQLAlchemy Engine pointing at the same DB URL (same workspace/org/dept/revisions)
    second_engine = make_engine(str(h.app.state.engine.url))
    with transaction(second_engine) as db:
        staffing.fill_options(db, actor, inp)
        src2, defs2 = staffing.prepare_why(db, actor, why_inp)
    staffing.why(src2, defs2, why_inp)

    with staffing._STAFFING_INDEX_LOCK:
        st_keys = [k for k in staffing._STAFFING_INDEX_CACHE if k[3] == w['id']]
    with staffing._WHY_CACHE_LOCK:
        ws_keys = [k for k in staffing._WHY_SOURCE_CACHE if k[3] == w['id']]
        wr_keys = [k for k in staffing._WHY_RESULT_CACHE if k[3] == w['id']]

    # Distinct engines produce 2 distinct keys in EVERY cache
    expected_roots = {staffing._unwrap_engine(h.app.state.engine), staffing._unwrap_engine(second_engine)}
    assert len(st_keys) == 2 and st_keys[0][0] != st_keys[1][0]
    assert len(ws_keys) == 2 and ws_keys[0][0] != ws_keys[1][0]
    assert len(wr_keys) == 2 and wr_keys[0][0] != wr_keys[1][0]
    assert {k[0]() for k in st_keys} == expected_roots
    assert {k[0]() for k in ws_keys} == expected_roots
    assert {k[0]() for k in wr_keys} == expected_roots

    # 3. Disposing second_engine replaces its pool (invalidating its cache keys even while the Engine lives),
    # and collecting second_engine prunes all dead weakrefs on next write in all 3 caches.
    second_engine.dispose()
    gc.collect()
    with staffing._STAFFING_INDEX_LOCK:
        assert any(k[-1]() is None for k in staffing._STAFFING_INDEX_CACHE if k[3] == w['id'])
    with staffing._WHY_CACHE_LOCK:
        assert any(k[-1]() is None for k in staffing._WHY_SOURCE_CACHE if k[3] == w['id'])
        assert any(k[-1]() is None for k in staffing._WHY_RESULT_CACHE if k[3] == w['id'])
    del second_engine, src2, defs2
    gc.collect()

    # Create a second department in Org A AND a second organisation (Org B) on engine 1
    from apps.api.services.contacts import seed as seed_contacts
    from apps.api.services.event_defaults import seed_department
    from apps.api.services.leave_types import seed as seed_leave_types
    from apps.api.services.scoring_defaults import seed as seed_scoring_defaults
    from apps.api.settings import new_department_session_limits

    with transaction(h.app.state.engine, write=True) as db:
        # Second department inside the SAME organisation (proves department_id key separation independently)
        dept2 = m.Department(
            organisation_id=actor.organisation_id, name='Org A second dept (test)',
            **new_department_session_limits(),
        )
        db.add(dept2)
        db.flush()
        seed_department(db, dept2)
        seed_leave_types(db, dept2.id)
        seed_contacts(db, dept2.id)
        seed_scoring_defaults(db, dept2.id)
        eff2 = {'department_id': dept2.id, 'starts_on': date(2020, 1, 1), 'active': True}
        lt2 = m.LocationType(name='Dept2 room type', description='Synthetic', **eff2)
        svc2 = m.Service(name='Dept2 clinic', description='Synthetic', **eff2)
        typ2 = m.AssignmentType(
            name='Dept2 session', description='Synthetic',
            definition=s.TypeDefinition(maximum_duration_minutes=960).model_dump(mode='json'), **eff2,
        )
        db.add_all([lt2, svc2, typ2])
        db.flush()
        loc2 = m.Location(name='Dept2 room', location_type_id=lt2.id, capacity=2, **eff2)
        db.add(loc2)
        db.flush()
        ws_d2 = m.Workspace(
            department_id=dept2.id, name='Org A Dept2 draft',
            starts_on=date(2027, 4, 1), ends_on=date(2027, 4, 10),
            created_by=actor.identity_id, last_edited_by=actor.identity_id,
        )
        db.add(ws_d2)
        db.flush()
        sh_d2 = m.Shift(
            id=str(uuid4()), workspace_id=ws_d2.id, assignment_type_id=typ2.id,
            type_revision=typ2.revision, type_snapshot=record(typ2), location_id=loc2.id,
            start=datetime(2027, 4, 5, 8, 0, tzinfo=timezone.utc),
            end=datetime(2027, 4, 5, 12, 0, tzinfo=timezone.utc), attributes={},
        )
        db.add(sh_d2)
        db.flush()
        db.add(m.ShiftService(shift_id=sh_d2.id, service_id=svc2.id))
        dept2_id, ws_d2_id, ws_d2_rev, sh_d2_id = dept2.id, ws_d2.id, ws_d2.revision, sh_d2.id

        # Second organisation (proves organisation_id key separation independently)
        org_b = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        coord_b_id = org_b['identities']['b_coordinator']
        ws_b = m.Workspace(
            department_id=org_b['department_id'], name='Org B draft',
            starts_on=date(2027, 4, 1), ends_on=date(2027, 4, 10),
            created_by=coord_b_id, last_edited_by=coord_b_id,
        )
        db.add(ws_b)
        db.flush()
        typ_b = db.get(m.AssignmentType, org_b['type'])
        sh_b = m.Shift(
            id=str(uuid4()), workspace_id=ws_b.id, assignment_type_id=typ_b.id,
            type_revision=typ_b.revision, type_snapshot=record(typ_b),
            location_id=org_b['location'],
            start=datetime(2027, 4, 5, 8, 0, tzinfo=timezone.utc),
            end=datetime(2027, 4, 5, 12, 0, tzinfo=timezone.utc),
            attributes={},
        )
        db.add(sh_b)
        db.flush()
        db.add(m.ShiftService(shift_id=sh_b.id, service_id=org_b['service']))
        ws_b_id, ws_b_rev, sh_b_id = ws_b.id, ws_b.revision, sh_b.id

    actor_d2 = Actor(
        identity_id=actor.identity_id, organisation_id=actor.organisation_id,
        department_id=dept2_id, roles={'coordinator'},
        display_name='Org A Dept2 Coord', person_id=None, session_id='org-a-d2',
    )
    actor_b = Actor(
        identity_id=coord_b_id,
        organisation_id=org_b['organisation_id'],
        department_id=org_b['department_id'],
        roles={'coordinator'}, display_name='Org B Coord', person_id=None, session_id='org-b',
    )
    why_inp_d2 = s.WhyInput(workspace_id=ws_d2_id, expected_revision=ws_d2_rev, shift_ids=[sh_d2_id])
    why_inp_b = s.WhyInput(workspace_id=ws_b_id, expected_revision=ws_b_rev, shift_ids=[sh_b_id])
    with transaction(h.app.state.engine) as db:
        staffing.fill_options(db, actor_d2, s.FillOptionsInput(
            workspace_id=ws_d2_id, shift_id=sh_d2_id, expected_revision=ws_d2_rev,
        ))
        src_d2, defs_d2 = staffing.prepare_why(db, actor_d2, why_inp_d2)
        staffing.fill_options(db, actor_b, s.FillOptionsInput(
            workspace_id=ws_b_id, shift_id=sh_b_id, expected_revision=ws_b_rev,
        ))
        src_b, defs_b = staffing.prepare_why(db, actor_b, why_inp_b)
    staffing.why(src_d2, defs_d2, why_inp_d2)
    staffing.why(src_b, defs_b, why_inp_b)

    with staffing._STAFFING_INDEX_LOCK:
        live_st = list(staffing._STAFFING_INDEX_CACHE.keys())
    with staffing._WHY_CACHE_LOCK:
        live_ws = list(staffing._WHY_SOURCE_CACHE.keys())
        live_wr = list(staffing._WHY_RESULT_CACHE.keys())

    # Dead engine pruned from ALL 3 caches; remaining keys separate org A dept 1, org A dept 2, and org B
    assert all(k[0]() is not None for k in live_st)
    assert all(k[0]() is not None for k in live_ws)
    assert all(k[0]() is not None for k in live_wr)
    for keys in (live_st, live_ws, live_wr):
        tenants = {(k[1], k[2]) for k in keys}
        assert (actor.organisation_id, actor.department_id) in tenants
        assert (actor.organisation_id, dept2_id) in tenants
        assert (actor_b.organisation_id, actor_b.department_id) in tenants
        assert len({k[1] for k in keys}) >= 2
        assert len({k[2] for k in keys}) >= 3


def test_warm_cache_preserves_distinct_reader_visibility_and_disclosure(h):
    """Prove two authorised readers with different visibility/disclosure hitting warm caches
    each receive the exact uncached answer (no leave, grant, or fixed-seat authority leak)."""
    from tests.governance_support import identity

    w, sup_shift_id, _, sup_seat_id, supervisors, trainees = _seed_rich_draft(h, n_extra=6, n_days=16)
    coord = _actor(h, role='coordinator')

    # 1. Warm _STAFFING_INDEX_CACHE and verify supervisor_choices disclosure differs between
    # a grants-capable reader (coordinator) and a restricted reader (no catalogue.read / grants).
    detail = h.detail(w)
    sup_shift = next(r for r in detail['shifts'] if r['id'] == sup_shift_id)
    unqualified_person = trainees[2]
    # Propose adding an unqualified person alongside trainee so GRANT_MISSING vs RESTRICTED is tested
    proposed_participants = [
        *sup_shift['participants'],
        {'id': 'proposed-unqual', 'shift_id': sup_shift_id, 'person_id': unqualified_person,
         'start': sup_shift['start'], 'end': sup_shift['end'],
         'participation': 'staff', 'overtime': False, 'fixed': False, 'team_lead': False,
         'supervisor_person_id': None, 'segments': []},
    ]
    proposed_shifts = [
        {**r, 'participants': proposed_participants} if r['id'] == sup_shift_id else r
        for r in detail['shifts']
    ]
    proposed = {'workspace': detail['workspace'], 'shifts': proposed_shifts}
    restricted_reader = Actor(
        identity_id=h.seed['identities']['staff'],
        organisation_id=coord.organisation_id,
        department_id=coord.department_id,
        roles={'staff'}, display_name='No Grants Reader', person_id=None, session_id='restricted',
    )
    # Warm cache with coordinator fill_options
    with transaction(h.app.state.engine) as db:
        staffing.fill_options(db, coord, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
        ))
        ws = db.get(m.Workspace, w['id'])
        warm_coord = supervisor_options.supervisor_choices(
            db, coord, ws, proposed, shift_id=sup_shift_id, trainee_person_id=trainees[0])
        warm_restricted = supervisor_options.supervisor_choices(
            db, restricted_reader, ws, proposed, shift_id=sup_shift_id, trainee_person_id=trainees[0])

    # Compare against cold uncached answers
    staffing._STAFFING_INDEX_CACHE.clear()
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, w['id'])
        cold_coord = supervisor_options.supervisor_choices(
            db, coord, ws, proposed, shift_id=sup_shift_id, trainee_person_id=trainees[0])
        staffing._STAFFING_INDEX_CACHE.clear()
        cold_restricted = supervisor_options.supervisor_choices(
            db, restricted_reader, ws, proposed, shift_id=sup_shift_id, trainee_person_id=trainees[0])

    assert warm_coord == cold_coord
    assert warm_restricted == cold_restricted
    assert warm_coord != warm_restricted
    # Coordinator sees specific non-restricted reasons; restricted reader sees RESTRICTED
    coord_reasons = {r['code'] for d in warm_coord['decisions'] for i in d['intervals'] for r in i['reasons']}
    restr_reasons = {r['code'] for d in warm_restricted['decisions'] for i in d['intervals'] for r in i['reasons']}
    assert 'RESTRICTED' not in coord_reasons and 'RESTRICTED' in restr_reasons

    # 2. Warm _WHY_SOURCE_CACHE + _WHY_RESULT_CACHE and verify leave disclosure never leaks
    # from a team-disclosed reader (coordinator) to an own-only reader via in-place mutation.
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, coord.department_id)
        dept.leave_reason_display = 'type'
        dept.revision += 1
    why_inp = s.WhyInput(workspace_id=w['id'], expected_revision=w['revision'], shift_ids=[sup_shift_id])
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()
    with transaction(h.app.state.engine) as db:
        src, defs = staffing.prepare_why(db, coord, why_inp)
        res_team = staffing.why(src, defs, why_inp)
        warm_team = disclose_leave(db, coord, res_team)
    with transaction(h.app.state.engine) as db:
        src2, defs2 = staffing.prepare_why(db, coord, why_inp)
        res_own = staffing.why(src2, defs2, why_inp)
        warm_own = disclose_leave(db, restricted_reader, res_own, own_only=True)

    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()
    with transaction(h.app.state.engine) as db:
        src_c, defs_c = staffing.prepare_why(db, coord, why_inp)
        cold_team = disclose_leave(db, coord, staffing.why(src_c, defs_c, why_inp))
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()
    with transaction(h.app.state.engine) as db:
        src_c2, defs_c2 = staffing.prepare_why(db, coord, why_inp)
        cold_own = disclose_leave(db, restricted_reader, staffing.why(src_c2, defs_c2, why_inp), own_only=True)

    for res in (warm_team, cold_team, warm_own, cold_own):
        res.pop('evaluated_at', None)
    assert warm_team == cold_team
    assert warm_own == cold_own
    # Team reader got leave details on the absent trainee; own-only reader did NOT
    team_absent = next(r for r in warm_team['sessions'][0]['rows'] if r['person_id'] == trainees[-1])
    own_absent = next(r for r in warm_own['sessions'][0]['rows'] if r['person_id'] == trainees[-1])
    assert any('leave' in f for f in team_absent['findings'])
    assert not any('leave' in f for f in own_absent['findings'])

    # 3. Two coordinators with different fixed-seat authority hitting the SAME warm _STAFFING_INDEX_CACHE
    group_owner_id = identity(h, 'lane-c-group-coord', ['coordinator'])
    current_settings = h.get('admin', '/api/planning-settings')['settings']
    h.command('admin', 'planning.settings', {
        'definition': {'coordinator_identity_ids': [coord.identity_id]},
        'reason': 'Synthetic coordinator authority setup',
    }, revision=current_settings['revision'] if current_settings else None)
    h.command('admin', 'planning_group.create', {
        'definition': {
            'name': 'Lane C SubGroup', 'starts_on': '2020-01-01',
            'membership': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [trainees[0]]}]},
            'owner_identity_ids': [group_owner_id], 'primary_priority': 10,
        },
        'reason': 'Synthetic group for reader test',
    })
    h.command('coordinator', 'workspace.designate', {
        'reason': 'Synthetic integrated draft for authority check',
    }, w['id'], w['revision'])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Assignment, sup_seat_id).fixed = True
        ws_row = db.get(m.Workspace, w['id'])
        ws_row.revision += 1
        ws_row.content_revision += 1
        w_rev = ws_row.revision
    restricted_coord = Actor(
        identity_id=group_owner_id, organisation_id=coord.organisation_id,
        department_id=coord.department_id, roles={'coordinator'},
        display_name='Group Coord', person_id=None, session_id='group-coord',
    )
    rep_inp = s.FillOptionsInput(workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w_rev,
                                 replace_assignment_id=sup_seat_id, person_id=trainees[2])
    with transaction(h.app.state.engine) as db:
        warm_unrestricted = staffing.fill_options(db, coord, rep_inp)
        warm_group_coord = staffing.fill_options(db, restricted_coord, rep_inp)
    staffing._STAFFING_INDEX_CACHE.clear()
    with transaction(h.app.state.engine) as db:
        cold_unrestricted = staffing.fill_options(db, coord, rep_inp)
        staffing._STAFFING_INDEX_CACHE.clear()
        cold_group_coord = staffing.fill_options(db, restricted_coord, rep_inp)
    assert warm_unrestricted['replace_refusal'] == cold_unrestricted['replace_refusal'] is None
    assert warm_group_coord['replace_refusal'] == cold_group_coord['replace_refusal']
    assert warm_group_coord['replace_refusal'] is not None


def test_access_withdrawal_after_warm_cache_blocks_sync_streamed_and_queued_fill_options(h):
    """Prove withdrawing a coordinator's role AFTER caches are warm immediately refuses
    sync, streamed, queued-enqueue, and already-queued worker fill_options (plus Why & supervisor_options)."""
    from tests.governance_support import identity

    w, sup_shift_id, plain_shift_id, _, _, trainees = _seed_rich_draft(h, n_extra=6, n_days=16)
    temp_id = identity(h, 'revokable-coord', ['coordinator'])
    temp_client = h.client('revokable-coord')

    # Warm all caches via revokable-coord
    fill_payload = {'workspace_id': w['id'], 'shift_id': plain_shift_id, 'expected_revision': w['revision']}
    r_sync = temp_client.post('/api/planner/fill-options', json=fill_payload)
    assert r_sync.status_code == 200, r_sync.text
    r_why = temp_client.post('/api/planner/why', json={
        'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_ids': [plain_shift_id],
    })
    assert r_why.status_code == 200, r_why.text

    # Enqueue an async fill_options job BEFORE access is revoked
    r_queue = temp_client.post('/api/planner/fill-options?async_options=true', json={
        **fill_payload, 'person_id': trainees[2],
    })
    assert r_queue.status_code == 202, r_queue.text
    queued_job_id = r_queue.json()['job']['id']

    # Confirm caches are warm
    with staffing._STAFFING_INDEX_LOCK:
        assert any(k[3] == w['id'] for k in staffing._STAFFING_INDEX_CACHE)
    with staffing._WHY_CACHE_LOCK:
        assert any(k[3] == w['id'] for k in staffing._WHY_SOURCE_CACHE)
        assert any(k[3] == w['id'] for k in staffing._WHY_RESULT_CACHE)

    # Withdraw revokable-coord's coordinator role binding in DB
    with transaction(h.app.state.engine, write=True) as db:
        bindings = list(db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == temp_id)))
        assert bindings
        for binding in bindings:
            binding.ends_on = date(2020, 1, 2)

    # 1. Sync HTTP fill-options refused immediately
    assert temp_client.post('/api/planner/fill-options', json=fill_payload).status_code == 403
    # 2. Queued HTTP fill-options refused immediately
    assert temp_client.post('/api/planner/fill-options?async_options=true', json=fill_payload).status_code == 403
    # 3. Streamed fill_options refuses before emitting any provisional page
    revoked_actor = Actor(
        identity_id=temp_id, organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'], roles={'staff'},
        display_name='Revoked', person_id=None, session_id='revoked',
    )
    pages = []
    with transaction(h.app.state.engine) as db:
        with pytest.raises(Problem) as exc:
            staffing.fill_options(db, revoked_actor, s.FillOptionsInput(**fill_payload), progress=pages.append)
        assert exc.value.status == 403
    assert pages == []
    # 4. Already-queued fill_options job is refused at claim time after role revocation (never succeeds from cache)
    assert process_one(h.app.state.engine, kinds={'fill_options'}) is False
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, queued_job_id)
        assert job.status == 'failed' and job.error_code == 'ACCESS_REVOKED' and job.result is None
    # 5. Why & supervisor-options HTTP endpoints refused immediately
    assert temp_client.post('/api/planner/why', json={
        'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_ids': [plain_shift_id],
    }).status_code == 403
    detail = h.detail(w)
    sup_shift = next(r for r in detail['shifts'] if r['id'] == sup_shift_id)
    participants = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in sup_shift['participants']]
    assert temp_client.post('/api/planner/supervisor-options', json={
        'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_id': sup_shift_id,
        'trainee_person_id': trainees[0],
        'shift': {
            'assignment_type_id': sup_shift['assignment_type_id'], 'location_id': sup_shift['location_id'],
            'service_ids': sup_shift['service_ids'], 'start': sup_shift['start'], 'end': sup_shift['end'],
            'attributes': sup_shift['attributes'], 'participants': participants,
        },
    }).status_code == 403


def test_cached_entries_remain_immutable_under_all_readers_and_concurrent_threads(h):
    """Hash every serialized cached entry before and after running all readers sequentially
    and across 2 concurrent threads, proving zero shared-state mutation."""
    w, sup_shift_id, plain_shift_id, _, _, trainees = _seed_rich_draft(h, n_extra=8, n_days=16)
    actor = _actor(h)
    detail = h.detail(w)
    sup_shift = next(r for r in detail['shifts'] if r['id'] == sup_shift_id)
    participants = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in sup_shift['participants']]
    sup_inp = s.SupervisorOptionsInput(
        workspace_id=w['id'], expected_revision=w['revision'], shift_id=sup_shift_id,
        trainee_person_id=trainees[0],
        shift=s.ShiftInput(
            assignment_type_id=sup_shift['assignment_type_id'], location_id=sup_shift['location_id'],
            service_ids=sup_shift['service_ids'], start=sup_shift['start'], end=sup_shift['end'],
            attributes=sup_shift['attributes'], participants=participants,
        ),
    )
    fill_sup_inp = s.FillOptionsInput(workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'])
    fill_plain_inp = s.FillOptionsInput(workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'])
    fill_one_inp = s.FillOptionsInput(workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
                                      person_id=trainees[2])
    why_inp = s.WhyInput(workspace_id=w['id'], expected_revision=w['revision'], shift_ids=[sup_shift_id])

    staffing._STAFFING_INDEX_CACHE.clear()
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    # Warm all three caches
    with transaction(h.app.state.engine) as db:
        baseline_fill = staffing.fill_options(db, actor, fill_sup_inp)
        ws_obj = db.get(m.Workspace, w['id'])
        proposed = workspace_content(db, ws_obj)
        baseline_sup = supervisor_options.supervisor_choices(
            db, actor, ws_obj, proposed, shift_id=sup_shift_id, trainee_person_id=trainees[0])
        src, defs = staffing.prepare_why(db, actor, why_inp)
    baseline_why = staffing.why(src, defs, why_inp)

    def snapshot_cache_digests():
        with staffing._STAFFING_INDEX_LOCK:
            st = {repr(k): _structural_digest(v) for k, v in staffing._STAFFING_INDEX_CACHE.items()}
        with staffing._WHY_CACHE_LOCK:
            ws = {repr(k): _structural_digest(v) for k, v in staffing._WHY_SOURCE_CACHE.items()}
            wr = {repr(k): _structural_digest(v) for k, v in staffing._WHY_RESULT_CACHE.items()}
        assert st and ws and wr
        return st, ws, wr

    before_digests = snapshot_cache_digests()

    # 1. Sequential pass across every reader on warm caches (including streamed pages + in-place disclose_leave)
    pages = []
    with transaction(h.app.state.engine) as db:
        staffing.fill_options(db, actor, fill_sup_inp, progress=pages.append)
        staffing.fill_options(db, actor, fill_plain_inp, progress=pages.append)
        staffing.fill_options(db, actor, fill_one_inp)
        prep = supervisor_options.editor_proposal(db, actor, sup_inp)
        supervisor_options.evaluate_options(db, actor, sup_inp, prepared=prep)
        src_r, defs_r = staffing.prepare_why(db, actor, why_inp)
        disclose_leave(db, actor, staffing.why(src_r, defs_r, why_inp))
    assert pages
    assert snapshot_cache_digests() == before_digests

    # 2. Two concurrent threads hitting all warm caches simultaneously
    barrier = Barrier(2)

    def worker(slot):
        barrier.wait(timeout=30)
        local_pages = []
        with transaction(h.app.state.engine) as db:
            f_res = staffing.fill_options(db, actor, fill_sup_inp, progress=local_pages.append)
            staffing.fill_options(db, actor, fill_plain_inp, progress=local_pages.append)
            ws_row = db.get(m.Workspace, w['id'])
            s_res = supervisor_options.supervisor_choices(
                db, actor, ws_row, proposed, shift_id=sup_shift_id, trainee_person_id=trainees[0])
            w_src, w_defs = staffing.prepare_why(db, actor, why_inp)
        w_res = staffing.why(w_src, w_defs, why_inp)
        return f_res, s_res, w_res, bool(local_pages)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, (0, 1)))

    for f_res, s_res, w_res, had_pages in results:
        assert had_pages
        assert [_normalize_candidate(r) for r in f_res['candidates']] == [
            _normalize_candidate(r) for r in baseline_fill['candidates']]
        assert s_res == baseline_sup
        assert {**w_res, 'evaluated_at': None} == {**baseline_why, 'evaluated_at': None}

    assert snapshot_cache_digests() == before_digests


def test_cache_memory_bounds_enforce_entry_and_byte_ceilings():
    """Verify bounded LRU helpers cap entry counts AND byte weights across shift-heavy and people-heavy drafts."""
    cache = staffing.OrderedDict()
    # Entry count cap for small entries
    for i in range(6):
        staffing._lru_set(cache, f'k{i}', {'weight_bytes': 10 * 1024 * 1024}, staffing.STAFFING_INDEX_CACHE_LIMIT,
                          max_weight=staffing.STAFFING_INDEX_CACHE_MAX_BYTES,
                          weight_fn=lambda e: e['weight_bytes'])
    assert len(cache) == staffing.STAFFING_INDEX_CACHE_LIMIT == 4
    assert list(cache.keys()) == ['k2', 'k3', 'k4', 'k5']

    # People-heavy draft (only 500 shifts, 1,500 people + supporting rows) is weighted heavily and capped to <= 2 entries
    people_heavy = {
        'shifts': [{'participants': [{}, {}]} for _ in range(500)],
        'people': {f'p{i}': {} for i in range(1500)},
        'memberships': [{} for _ in range(1500)],
        'eligibilities': [{} for _ in range(3000)],
        'availability': [{} for _ in range(4500)],
    }
    people_heavy_bytes = staffing._estimate_snapshot_bytes(people_heavy, with_index=True)
    assert people_heavy_bytes > 25 * 1024 * 1024
    cache.clear()
    for i in range(4):
        staffing._lru_set(cache, f'ph{i}', {'weight_bytes': people_heavy_bytes}, staffing.STAFFING_INDEX_CACHE_LIMIT,
                          max_weight=staffing.STAFFING_INDEX_CACHE_MAX_BYTES,
                          weight_fn=lambda e: e['weight_bytes'])
    assert len(cache) <= 2
    assert sum(v['weight_bytes'] for v in cache.values()) <= staffing.STAFFING_INDEX_CACHE_MAX_BYTES

    # Large 5,000-shift / 260-person / 2-seat draft fits in the 64 MiB per-cache budget
    target_large = {
        'shifts': [{'participants': [{}, {}]} for _ in range(5000)],
        'people': {f'p{i}': {} for i in range(260)},
        'memberships': [{} for _ in range(260)],
        'eligibilities': [{} for _ in range(520)],
        'availability': [{} for _ in range(780)],
    }
    assert staffing._estimate_snapshot_bytes(target_large, with_index=True) <= staffing.STAFFING_INDEX_CACHE_MAX_BYTES
    assert staffing._estimate_snapshot_bytes(
        {**target_large, 'input_manifest': {'sources': {'shifts': []}}}, with_index=False
    ) <= staffing.WHY_SOURCE_CACHE_MAX_BYTES

    # High-shift / lower-people (5,900s × 100p × 2 seats) is also bounded safely within 64 MiB
    shift_heavy = {
        'shifts': [{'participants': [{}, {}]} for _ in range(5900)],
        'people': {f'p{i}': {} for i in range(100)},
        'memberships': [{} for _ in range(100)],
        'eligibilities': [{} for _ in range(200)],
        'availability': [{} for _ in range(300)],
    }
    shift_heavy_idx_bytes = staffing._estimate_snapshot_bytes(shift_heavy, with_index=True)
    shift_heavy_why_bytes = staffing._estimate_snapshot_bytes(
        {**shift_heavy, 'input_manifest': {'sources': {'shifts': []}}}, with_index=False
    )
    cache.clear()
    for i in range(3):
        staffing._lru_set(cache, f'sh{i}', {'weight_bytes': shift_heavy_idx_bytes},
                          staffing.STAFFING_INDEX_CACHE_LIMIT,
                          max_weight=staffing.STAFFING_INDEX_CACHE_MAX_BYTES,
                          weight_fn=lambda e: e['weight_bytes'])
    assert len(cache) <= 1
    assert shift_heavy_why_bytes > staffing.WHY_SOURCE_CACHE_MAX_BYTES

    # Oversized 5,900-shift / 500-person / 3-seat draft exceeds 64 MiB and is NOT retained
    oversized = {
        'shifts': [{'participants': [{}, {}, {}]} for _ in range(5900)],
        'people': {f'p{i}': {} for i in range(500)},
        'memberships': [{} for _ in range(500)],
        'eligibilities': [{} for _ in range(1000)],
        'availability': [{} for _ in range(1500)],
    }
    oversized_bytes = staffing._estimate_snapshot_bytes(oversized, with_index=True)
    assert oversized_bytes > staffing.STAFFING_INDEX_CACHE_MAX_BYTES
    staffing._lru_set(cache, 'huge', {'weight_bytes': oversized_bytes},
                      staffing.STAFFING_INDEX_CACHE_LIMIT,
                      max_weight=staffing.STAFFING_INDEX_CACHE_MAX_BYTES,
                      weight_fn=lambda e: e['weight_bytes'])
    assert 'huge' not in cache
    assert staffing.WHY_SOURCE_CACHE_LIMIT == 4
    assert staffing.WHY_SOURCE_CACHE_MAX_BYTES == 64 * 1024 * 1024
    assert staffing.WHY_CACHE_LIMIT == 8
    assert staffing.WHY_CACHE_MAX_BYTES == 8 * 1024 * 1024


def test_write_transaction_and_rollback_never_read_or_pollute_caches(h, monkeypatch):
    """Regression test: reading staffing/supervisor/why inside a write transaction must neither
    populate caches (which a rollback + subsequent commit at the same revision would poison)
    nor return stale warm-cache entries that hide uncommitted flushed edits."""
    w, sup_shift_id, plain_shift_id, _, supervisors, trainees = _seed_rich_draft(h, n_extra=8, n_days=16)
    actor = _actor(h)
    detail = h.detail(w)
    plain_shift = next(r for r in detail['shifts'] if r['id'] == plain_shift_id)
    person_a, person_b = trainees[2], trainees[3]
    fill_inp = s.FillOptionsInput(workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'])
    why_inp = s.WhyInput(workspace_id=w['id'], expected_revision=w['revision'], shift_ids=[plain_shift_id])

    class _Rollback(Exception):
        pass

    # 1. Both 'flushed' and 'pending' write transactions that roll back must leave ALL caches empty
    #    and never poison a later commit that reuses the same revision number.
    for mode in ('flushed', 'pending'):
        staffing._STAFFING_INDEX_CACHE.clear()
        staffing._WHY_SOURCE_CACHE.clear()
        staffing._WHY_RESULT_CACHE.clear()

        try:
            with transaction(h.app.state.engine, write=True) as db:
                db.add(m.Availability(
                    person_id=person_a, department_id=h.seed['department_id'], kind='recorded_leave',
                    start=datetime.fromisoformat(plain_shift['start']),
                    end=datetime.fromisoformat(plain_shift['end']),
                    private_reason='', recorded_by=h.seed['identities']['coordinator'],
                ))
                if mode == 'flushed':
                    db.flush()
                in_tx_fill = staffing.fill_options(db, actor, fill_inp)
                in_tx_src, in_tx_defs = staffing.prepare_why(db, actor, why_inp)
                in_tx_why = staffing.why(in_tx_src, in_tx_defs, why_inp)
                assert next(c for c in in_tx_fill['candidates'] if c['person_id'] == person_a)['status'] == 'blocked'
                assert next(r for r in in_tx_why['sessions'][0]['rows']
                            if r['person_id'] == person_a)['group'] == 'unavailable'
                raise _Rollback()
        except _Rollback:
            pass

        with staffing._STAFFING_INDEX_LOCK:
            assert not any(k[3] == w['id'] for k in staffing._STAFFING_INDEX_CACHE), mode
        with staffing._WHY_CACHE_LOCK:
            assert not any(k[3] == w['id'] for k in staffing._WHY_SOURCE_CACHE), mode
            assert not any(k[3] == w['id'] for k in staffing._WHY_RESULT_CACHE), mode

        # Now commit leave for person_b (taking the EXACT revision the rolled-back flush had used)
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.Availability(
                person_id=person_b, department_id=h.seed['department_id'], kind='recorded_leave',
                start=datetime.fromisoformat(plain_shift['start']),
                end=datetime.fromisoformat(plain_shift['end']),
                private_reason='', recorded_by=h.seed['identities']['coordinator'],
            ))

        with transaction(h.app.state.engine) as db:
            after_fill = staffing.fill_options(db, actor, fill_inp)
            after_src, after_defs = staffing.prepare_why(db, actor, why_inp)
        after_why = staffing.why(after_src, after_defs, why_inp)

        row_a = next(c for c in after_fill['candidates'] if c['person_id'] == person_a)
        row_b = next(c for c in after_fill['candidates'] if c['person_id'] == person_b)
        assert row_a['status'] != 'blocked', (mode, 'rolled-back person_a must not stay blocked')
        assert row_b['status'] == 'blocked', (mode, 'committed leave on person_b must NEVER show ok')
        why_a = next(r for r in after_why['sessions'][0]['rows'] if r['person_id'] == person_a)
        why_b = next(r for r in after_why['sessions'][0]['rows'] if r['person_id'] == person_b)
        assert why_a['group'] != 'unavailable', mode
        assert why_b['group'] == 'unavailable', mode

        # 2. Reading inside a write transaction when caches are ALREADY warm must bypass the warm cache
        #    and observe uncommitted flushed edits immediately.
        try:
            with transaction(h.app.state.engine, write=True) as db:
                db.add(m.Availability(
                    person_id=person_a, department_id=h.seed['department_id'], kind='recorded_leave',
                    start=datetime.fromisoformat(plain_shift['start']),
                    end=datetime.fromisoformat(plain_shift['end']),
                    private_reason='', recorded_by=h.seed['identities']['coordinator'],
                ))
                db.flush()
                warm_bypass_fill = staffing.fill_options(db, actor, fill_inp)
                warm_bypass_src, warm_bypass_defs = staffing.prepare_why(db, actor, why_inp)
                warm_bypass_why = staffing.why(warm_bypass_src, warm_bypass_defs, why_inp)
                assert next(c for c in warm_bypass_fill['candidates']
                            if c['person_id'] == person_a)['status'] == 'blocked'
                assert next(r for r in warm_bypass_why['sessions'][0]['rows']
                            if r['person_id'] == person_a)['group'] == 'unavailable'
                raise _Rollback()
        except _Rollback:
            pass

        # Clean up person_b's leave before next mode
        with transaction(h.app.state.engine, write=True) as db:
            for row in db.scalars(select(m.Availability).where(m.Availability.person_id == person_b)):
                db.delete(row)


def test_quota_widened_recurring_blocking_event_invalidates_warm_cache(h, monkeypatch):
    """When a block_quota widens the snapshot window to include today (so event_local_date is None),
    warm caches MUST still check occurrences_unchanged_since and invalidate when a projected event ends."""
    from .clock_support import freeze_clock
    from .test_events import event, event_type, repeat

    # Draft is in October 2026, clock is in July 2026: event_local_date_for_hint is None,
    # but a Jul..Oct block_quota widens the snapshot event window to cover July 2026!
    now = [datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc)]
    freeze_clock(monkeypatch, lambda: now[0])
    for role in list(h.clients):
        h.clients.pop(role).close()

    w = h.workspace('Quota widened recurring draft', '2026-10-05', '2026-10-19')
    sh = h.shift(w, start='2026-10-10T08:00:00+02:00', end='2026-10-10T12:00:00+02:00', people=[])
    w, shift_id = sh['workspace'], sh['shift_id']
    target_person = h.seed['people'][1]

    blocking_type = event_type(h, blocks_duties=True)
    series = event(
        h, blocking_type,
        start='2026-07-14T09:00:00+02:00', end='2026-07-14T10:00:00+02:00',
        repeat=repeat(anchor='2026-07-14', days=[{'weekday': d, 'start_time': '09:00', 'end_time': '10:00'} for d in range(7)]),
        repeat_until='2026-07-20',
        audience={'person_ids': [target_person]},
    )
    with transaction(h.app.state.engine, write=True) as db:
        for occ in db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.event_id == series['id'])):
            db.delete(occ)

    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 5,
              'starts_on': '2026-07-01', 'ends_on': '2026-10-31'})

    client = h.client('coordinator')
    payload = {'workspace_id': w['id'], 'shift_id': shift_id, 'expected_revision': w['revision']}
    why_payload = {'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_ids': [shift_id]}

    staffing._STAFFING_INDEX_CACHE.clear()
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    # Confirm event_local_date is indeed None for this October workspace on July 15
    with transaction(h.app.state.engine) as db:
        _, event_meta = staffing._staffing_index_key(db, _actor(h), db.get(m.Workspace, w['id']))
        assert event_meta is not None and event_meta[0] is None

    # Before 08:00 UTC (10:00+02:00): cold + warm fill-options and why both succeed and record has_recurring_events=True
    r1 = client.post('/api/planner/fill-options', json=payload)
    r2 = client.post('/api/planner/fill-options', json=payload)
    w1 = client.post('/api/planner/why', json=why_payload)
    w2 = client.post('/api/planner/why', json=why_payload)
    assert r1.status_code == r2.status_code == w1.status_code == w2.status_code == 200
    fp_before = r1.json()['source_fingerprint']
    assert r2.json()['source_fingerprint'] == fp_before
    assert w1.json()['source_fingerprint'] == w2.json()['source_fingerprint'] == fp_before
    with staffing._STAFFING_INDEX_LOCK:
        st_entries = [v for k, v in staffing._STAFFING_INDEX_CACHE.items() if k[3] == w['id']]
    with staffing._WHY_CACHE_LOCK:
        why_entries = [v for k, v in staffing._WHY_SOURCE_CACHE.items() if k[3] == w['id']]
    assert st_entries and all(e['has_recurring_events'] for e in st_entries)
    assert why_entries and all(e['has_recurring_events'] for e in why_entries)

    # Advance clock past July 15 10:00+02:00 (08:00 UTC): projected occurrence ends!
    # Both warm caches MUST invalidate and emit the fresh source_fingerprint matching uncached,
    # AND queued fill-options jobs before/after expiry MUST succeed (never STALE_INPUTS).
    def run_queued_job():
        queued = client.post('/api/planner/fill-options?async_options=true', json=payload)
        assert queued.status_code == 202, queued.text
        jid = queued.json()['job']['id']
        assert process_one(h.app.state.engine, kinds={'fill_options'}) is True
        with transaction(h.app.state.engine) as db:
            job = db.get(m.Job, jid)
            assert job.status == 'succeeded', (job.status, job.error_code)
            return job.result['source_fingerprint']

    assert run_queued_job() == fp_before

    now[0] = datetime(2026, 7, 15, 8, 30, tzinfo=timezone.utc)
    r_after = client.post('/api/planner/fill-options', json=payload)
    w_after = client.post('/api/planner/why', json=why_payload)
    assert r_after.status_code == w_after.status_code == 200
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_WHY_SOURCE_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_WHY_RESULT_CACHE', staffing.OrderedDict())
        r_ref = client.post('/api/planner/fill-options', json=payload)
        w_ref = client.post('/api/planner/why', json=why_payload)
    assert r_ref.status_code == w_ref.status_code == 200
    fp_after = r_ref.json()['source_fingerprint']
    assert r_after.json()['source_fingerprint'] == fp_after != fp_before
    assert w_after.json()['source_fingerprint'] == fp_after != fp_before
    assert run_queued_job() == fp_after
    assert run_queued_job() == fp_after

    # Also cross local midnight (+02:00 midnight = 22:00 UTC: 21:50Z -> 22:10Z) while still inside
    # the quota-widened window: warm cache stays exact with 0 diffs vs uncached.
    now[0] = datetime(2026, 7, 15, 21, 50, tzinfo=timezone.utc)
    for role in list(h.clients):
        h.clients.pop(role).close()
    client = h.client('coordinator')
    for ts in (datetime(2026, 7, 15, 21, 50, tzinfo=timezone.utc),
               datetime(2026, 7, 15, 22, 10, tzinfo=timezone.utc)):
        now[0] = ts
        r_mid = client.post('/api/planner/fill-options', json=payload)
        w_mid = client.post('/api/planner/why', json=why_payload)
        assert r_mid.status_code == w_mid.status_code == 200
        with monkeypatch.context() as mp:
            mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_WHY_SOURCE_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_WHY_RESULT_CACHE', staffing.OrderedDict())
            r_mid_ref = client.post('/api/planner/fill-options', json=payload)
            w_mid_ref = client.post('/api/planner/why', json=why_payload)
        assert r_mid.json()['source_fingerprint'] == r_mid_ref.json()['source_fingerprint']
        assert w_mid.json()['source_fingerprint'] == w_mid_ref.json()['source_fingerprint']


def test_first_recurring_blocker_invalidates_windowless_staffing_and_why(h, monkeypatch):
    from .clock_support import freeze_clock
    from .test_events import event, event_type, repeat
    from .test_planner_why import why

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-03T07:00:00+00:00'))
    person = h.seed['people'][0]
    blocking_type = event_type(h, blocks_duties=True)
    shift = h.shift(h.workspace('First recurring blocker'), people=[])
    workspace, shift_id = shift['workspace'], shift['shift_id']
    payload = {'workspace_id': workspace['id'], 'shift_id': shift_id, 'person_id': person,
               'expected_revision': workspace['revision']}

    def statuses():
        response = h.client('coordinator').post('/api/planner/fill-options', json=payload)
        assert response.status_code == 200, response.text
        [candidate] = response.json()['candidates']
        [row] = why(h, workspace, [shift_id], person_id=person)['sessions'][0]['rows']
        return candidate['status'] == 'blocked', row['group']

    assert statuses() == statuses() == (False, 'free')
    for cache in (staffing._STAFFING_INDEX_CACHE, staffing._WHY_SOURCE_CACHE):
        [entry] = [v for k, v in cache.items() if k[3] == workspace['id']]
        assert entry['event_window'] is None and not entry['has_recurring_events']
    event(h, blocking_type, repeat=repeat(), audience={'person_ids': [person]})
    assert statuses() == statuses() == (True, 'rule')


def test_recurring_blocking_events_warm_cache_and_invalidation(h, monkeypatch):
    """Regression test for PR #4003 recurring-event blocker:
    departments with recurring blocking events must never 500 on warm cache hits,
    must match uncached answers identically across fill-options / supervisor-options / why,
    and must invalidate immediately when a projected occurrence expires or a new recurring event is added."""
    from .clock_support import freeze_clock
    from .test_events import event, event_type, repeat

    # Build a small supervised draft on 2026-10-04..2026-10-10 matching the default event window
    supervised = h.configure('assignment_types', {
        'name': 'Recurring event supervised clinic',
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': 1, 'maximum': 4}],
            'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 2,
                'require_pairing': True,
            },
        },
    })['record']['id']
    trainee, supervisor_a, supervisor_b = h.seed['people'][:3]
    with transaction(h.app.state.engine, write=True) as db:
        dept_id = h.seed['department_id']
        db.add(m.Membership(person_id=trainee, category_id=h.seed['trainee_category'],
                            department_id=dept_id, starts_on=date(2020, 1, 1)))
        for sup_id in (supervisor_a, supervisor_b):
            db.add(m.CapabilityGrant(person_id=sup_id, capability_id=h.seed['supervisor_capability'],
                                     department_id=dept_id, granted_by=h.seed['identities']['admin'],
                                     evidence='Synthetic supervisor grant', starts_on=date(2020, 1, 1)))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    w = h.workspace('Recurring event draft', '2026-10-04', '2026-10-10')
    sun_shift = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00',
                        typ=supervised, people=[
                            {'person_id': supervisor_a, 'start': '2026-10-04T08:00:00+02:00',
                             'end': '2026-10-04T12:00:00+02:00', 'participation': 'supervisor'},
                            {'person_id': trainee, 'start': '2026-10-04T08:00:00+02:00',
                             'end': '2026-10-04T12:00:00+02:00', 'participation': 'trainee',
                             'supervisor_person_id': supervisor_a},
                        ])
    w = sun_shift['workspace']
    mon_shift = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                        typ=supervised, people=[
                            {'person_id': supervisor_a, 'start': '2026-10-05T08:00:00+02:00',
                             'end': '2026-10-05T12:00:00+02:00', 'participation': 'supervisor'},
                            {'person_id': trainee, 'start': '2026-10-05T08:00:00+02:00',
                             'end': '2026-10-05T12:00:00+02:00', 'participation': 'trainee',
                             'supervisor_person_id': supervisor_a},
                        ])
    w = mon_shift['workspace']
    sun_id, mon_id = sun_shift['shift_id'], mon_shift['shift_id']

    # Pin clock BEFORE creating sessions so cookies remain valid across clock jumps
    now = [datetime(2026, 10, 4, 7, 30, tzinfo=timezone.utc)]
    freeze_clock(monkeypatch, lambda: now[0])
    for role in list(h.clients):
        h.clients.pop(role).close()

    # Create a recurring blocking event targeting supervisor_b on Sun 2026-10-04 09:00..10:00+02:00 (= 07:00..08:00 UTC)
    blocking_type = event_type(h, blocks_duties=True)
    series = event(h, blocking_type, repeat=repeat(), repeat_until='2026-10-05',
                   audience={'person_ids': [supervisor_b]})
    with transaction(h.app.state.engine, write=True) as db:
        # Delete the materialised occurrence so live clock-dependent projection runs until 08:00 UTC
        occurrence = db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.event_id == series['id'])).one()
        db.delete(occurrence)

    client = h.client('coordinator')
    detail = h.detail(w)
    sun_row = next(r for r in detail['shifts'] if r['id'] == sun_id)
    mon_row = next(r for r in detail['shifts'] if r['id'] == mon_id)

    def sup_payload(shift_row):
        # Propose supervisor_b also on the session so supervisor-options evaluates supervisor_b's eligibility
        participants = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in shift_row['participants']]
        participants.append({
            'person_id': supervisor_b, 'start': shift_row['start'], 'end': shift_row['end'],
            'participation': 'supervisor', 'overtime': False, 'fixed': False, 'team_lead': False,
            'supervisor_person_id': None, 'segments': [],
        })
        return {
            'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_id': shift_row['id'],
            'trainee_person_id': trainee,
            'shift': {
                'assignment_type_id': shift_row['assignment_type_id'], 'location_id': shift_row['location_id'],
                'service_ids': shift_row['service_ids'], 'start': shift_row['start'], 'end': shift_row['end'],
                'attributes': shift_row['attributes'], 'participants': participants,
            },
        }

    def call_all(shift_row):
        fill_r = client.post('/api/planner/fill-options', json={
            'workspace_id': w['id'], 'shift_id': shift_row['id'], 'expected_revision': w['revision'],
        })
        assert fill_r.status_code == 200, fill_r.text
        sup_r = client.post('/api/planner/supervisor-options', json=sup_payload(shift_row))
        assert sup_r.status_code == 200, sup_r.text
        why_r = client.post('/api/planner/why', json={
            'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_ids': [shift_row['id']],
        })
        assert why_r.status_code == 200, why_r.text
        fill_json = fill_r.json()
        why_json = why_r.json()
        fill_json.pop('evaluated_at', None)
        why_json.pop('evaluated_at', None)
        return fill_json, sup_r.json(), why_json

    def call_uncached(shift_row):
        with monkeypatch.context() as mp:
            mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_WHY_SOURCE_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_WHY_RESULT_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_staffing_index_key', lambda *a, **kw: (None, None))
            return call_all(shift_row)

    staffing._STAFFING_INDEX_CACHE.clear()
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    # 1. Cold (1st) and warm (2nd) requests with recurring blocking event MUST both return 200 and match uncached
    cold_sun = call_all(sun_row)
    warm_sun = call_all(sun_row)
    ref_sun = call_uncached(sun_row)
    assert cold_sun == warm_sun == ref_sun

    # Verify cache entries recorded a valid non-None event_window and flagged has_recurring_events=True
    with staffing._STAFFING_INDEX_LOCK:
        st_entries = [v for k, v in staffing._STAFFING_INDEX_CACHE.items() if k[3] == w['id']]
    with staffing._WHY_CACHE_LOCK:
        why_entries = [v for k, v in staffing._WHY_SOURCE_CACHE.items() if k[3] == w['id']]
    assert st_entries and all(e['has_recurring_events'] and isinstance(e['event_window'], tuple)
                              and len(e['event_window']) == 2 for e in st_entries)
    assert why_entries and all(e['has_recurring_events'] and isinstance(e['event_window'], tuple)
                               and len(e['event_window']) == 2 for e in why_entries)

    # Confirm supervisor_b is blocked by the projected recurring blocking event at 07:30 UTC
    sup_b_fill_before = next(c for c in warm_sun[0]['candidates'] if c['person_id'] == supervisor_b)
    assert sup_b_fill_before['status'] == 'blocked'
    assert supervisor_b not in warm_sun[1]['eligible_ids']

    # 2. Advance clock 1 minute past projected occurrence end on the SAME local date (08:01 UTC):
    # warm caches MUST invalidate via occurrences_unchanged_since and unblock supervisor_b
    now[0] = datetime(2026, 10, 4, 8, 1, tzinfo=timezone.utc)
    after_expiry = call_all(sun_row)
    after_expiry_warm = call_all(sun_row)
    ref_after_expiry = call_uncached(sun_row)
    assert after_expiry == after_expiry_warm == ref_after_expiry
    sup_b_fill_after = next(c for c in after_expiry[0]['candidates'] if c['person_id'] == supervisor_b)
    assert sup_b_fill_after['status'] != 'blocked'
    assert supervisor_b in after_expiry[1]['eligible_ids']

    # 3. Advance clock to the NEXT local date (2026-10-05 07:30 UTC): event_local_date rotates cleanly
    now[0] = datetime(2026, 10, 5, 7, 30, tzinfo=timezone.utc)
    for role in list(h.clients):
        h.clients.pop(role).close()
    client = h.client('coordinator')
    mon_cold = call_all(mon_row)
    mon_warm = call_all(mon_row)
    mon_ref = call_uncached(mon_row)
    assert mon_cold == mon_warm == mon_ref
    assert next(c for c in mon_warm[0]['candidates'] if c['person_id'] == supervisor_b)['status'] != 'blocked'

    # 4. Adding a NEW recurring blocking event on Monday 2026-10-05 invalidates warm caches immediately
    event(h, blocking_type,
          start='2026-10-05T09:00:00+02:00', end='2026-10-05T10:00:00+02:00',
          repeat=repeat(anchor='2026-10-05', days=[{'weekday': 0, 'start_time': '09:00', 'end_time': '10:00'}]),
          repeat_until='2026-10-12', audience={'person_ids': [supervisor_b]})
    mon_after_new = call_all(mon_row)
    mon_after_new_warm = call_all(mon_row)
    mon_after_new_ref = call_uncached(mon_row)
    assert mon_after_new == mon_after_new_warm == mon_after_new_ref
    assert next(c for c in mon_after_new[0]['candidates'] if c['person_id'] == supervisor_b)['status'] == 'blocked'
    assert supervisor_b not in mon_after_new[1]['eligible_ids']


def test_edit_undo_different_edit_never_collides_on_restored_content_revision(h, monkeypatch):
    """Undo restores workspace.content_revision while workspace.revision strictly rises.
    Prove edit (n+1) -> read -> Undo (n) -> different edit (n+1) -> read never hits stale
    _STAFFING_INDEX_CACHE, _WHY_SOURCE_CACHE, or _WHY_RESULT_CACHE entries."""
    w, sup_shift_id, plain_shift_id, _, supervisors, trainees = _seed_rich_draft(h, n_extra=12, n_days=16)
    client = h.client('coordinator')
    initial_fill = client.post('/api/planner/fill-options', json={
        'workspace_id': w['id'], 'shift_id': plain_shift_id, 'expected_revision': w['revision'],
    })
    assert initial_fill.status_code == 200, initial_fill.text
    ok_people = [c['person_id'] for c in initial_fill.json()['candidates'] if c['status'] == 'ok']
    assert len(ok_people) >= 2
    person_a, person_b = ok_people[0], ok_people[1]

    def shift_row(ws, sid):
        return next(r for r in h.detail(ws)['shifts'] if r['id'] == sid)

    def assign_on_plain(ws, pid):
        sh = shift_row(ws, plain_shift_id)
        kept = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in sh['participants']]
        kept.append({'person_id': pid, 'start': sh['start'], 'end': sh['end'], 'participation': 'staff'})
        return h.command('coordinator', 'shift.update', {
            'workspace_id': ws['id'], 'shift_id': sh['id'],
            'assignment_type_id': sh['assignment_type_id'], 'location_id': sh['location_id'],
            'service_ids': sh['service_ids'], 'start': sh['start'], 'end': sh['end'],
            'attributes': sh['attributes'], 'participants': kept, 'override_reason': 'Synthetic undo test',
        }, sh['id'], ws['revision'])['workspace']

    def read_all(ws):
        sup_sh = shift_row(ws, sup_shift_id)
        parts = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in sup_sh['participants']]
        fill_r = client.post('/api/planner/fill-options', json={
            'workspace_id': ws['id'], 'shift_id': plain_shift_id, 'expected_revision': ws['revision'],
        })
        sup_r = client.post('/api/planner/supervisor-options', json={
            'workspace_id': ws['id'], 'expected_revision': ws['revision'],
            'shift_id': sup_shift_id, 'trainee_person_id': trainees[0],
            'shift': {
                'assignment_type_id': sup_sh['assignment_type_id'], 'location_id': sup_sh['location_id'],
                'service_ids': sup_sh['service_ids'], 'start': sup_sh['start'], 'end': sup_sh['end'],
                'attributes': sup_sh['attributes'], 'participants': parts,
            },
        })
        why_r = client.post('/api/planner/why', json={
            'workspace_id': ws['id'], 'expected_revision': ws['revision'], 'shift_ids': [plain_shift_id],
        })
        assert fill_r.status_code == sup_r.status_code == why_r.status_code == 200
        fj, wj = fill_r.json(), why_r.json()
        fj.pop('evaluated_at', None)
        wj.pop('evaluated_at', None)
        return fj, sup_r.json(), wj

    staffing._STAFFING_INDEX_CACHE.clear()
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    # 1. Edit A (content_revision = n+1) -> read (warms all 3 caches)
    w_a = assign_on_plain(w, person_a)
    res_a = read_all(w_a)
    assert all(c['person_id'] != person_a for c in res_a[0]['candidates'])
    assert any(c['person_id'] == person_b for c in res_a[0]['candidates'])
    assert any(r['person_id'] == person_a and r['group'] == 'assigned' for r in res_a[2]['sessions'][0]['rows'])
    with staffing._STAFFING_INDEX_LOCK:
        st_keys_a = [k for k in staffing._STAFFING_INDEX_CACHE if k[3] == w['id']]
    with staffing._WHY_CACHE_LOCK:
        ws_keys_a = [k for k in staffing._WHY_SOURCE_CACHE if k[3] == w['id']]
        wr_keys_a = [k for k in staffing._WHY_RESULT_CACHE if k[3] == w['id']]
    assert st_keys_a and all(k[4] == w_a['revision'] for k in st_keys_a)
    assert ws_keys_a and all(k[4] == w_a['revision'] for k in ws_keys_a)
    assert wr_keys_a and all(k[4] == w_a['revision'] for k in wr_keys_a)

    # 2. Undo (workspace.revision strictly rises)
    w_undo = h.command('coordinator', 'workspace.undo', {'reason': 'Synthetic undo'}, w['id'], w_a['revision'])['workspace']
    assert w_undo['revision'] > w_a['revision']

    # 3. Different Edit B (assigns person_b with strictly higher workspace.revision)
    w_b = assign_on_plain(w_undo, person_b)
    assert w_b['revision'] > w_undo['revision'] > w_a['revision']

    # 4. Read after Edit B MUST reflect person_b (never stale Edit A cache!) and match uncached reference
    res_b = read_all(w_b)
    res_b_warm = read_all(w_b)
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_WHY_SOURCE_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_WHY_RESULT_CACHE', staffing.OrderedDict())
        res_b_ref = read_all(w_b)
    assert res_b == res_b_warm == res_b_ref
    assert all(c['person_id'] != person_b for c in res_b[0]['candidates'])
    assert any(c['person_id'] == person_a for c in res_b[0]['candidates'])
    assert any(r['person_id'] == person_b and r['group'] == 'assigned' for r in res_b[2]['sessions'][0]['rows'])
    assert not any(r['person_id'] == person_a and r['group'] == 'assigned' for r in res_b[2]['sessions'][0]['rows'])

    # 5. Even when content_revision repeats (as after archive/restore at planning.py:274),
    #    monotonic workspace.revision prevents any cache collision across all 3 caches.
    with transaction(h.app.state.engine, write=True) as db:
        ws_row = db.get(m.Workspace, w['id'])
        ws_row.content_revision = w_a['content_revision']
        ws_row.revision = w_b['revision'] + 1
        w_repeat = {**w_b, 'revision': ws_row.revision, 'content_revision': ws_row.content_revision}
    assert w_repeat['content_revision'] == w_a['content_revision']
    assert w_repeat['revision'] > w_b['revision'] > w_a['revision']
    res_repeat = read_all(w_repeat)
    assert res_repeat[0]['candidates'] == res_b_ref[0]['candidates']
    assert {**res_repeat[1], 'expected_revision': None} == {**res_b_ref[1], 'expected_revision': None}
    assert res_repeat[2]['sessions'] == res_b_ref[2]['sessions']


def test_display_name_rename_and_workspace_revision_bump_invalidate_staffing_cache(h, monkeypatch):
    """Renaming a person via catalogue.update (display_name) and raising workspace.revision
    (e.g. via edit or submit/return) must immediately invalidate _STAFFING_INDEX_CACHE so
    warm fill-options and supervisor-options always return the fresh display_name and workspace_revision."""
    w = h.workspace('Display name & revision draft', '2026-10-05', '2026-10-12')
    supervised = h.configure('assignment_types', {
        'name': 'Display rename supervised clinic',
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': 1, 'maximum': 4}],
            'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 2,
                'require_pairing': True,
            },
        },
    })['record']['id']
    trainee, supervisor_a, supervisor_b = h.seed['people'][:3]
    with transaction(h.app.state.engine, write=True) as db:
        dept_id = h.seed['department_id']
        db.add(m.Membership(person_id=trainee, category_id=h.seed['trainee_category'],
                            department_id=dept_id, starts_on=date(2020, 1, 1)))
        for sup_id in (supervisor_a, supervisor_b):
            db.add(m.CapabilityGrant(person_id=sup_id, capability_id=h.seed['supervisor_capability'],
                                     department_id=dept_id, granted_by=h.seed['identities']['admin'],
                                     evidence='Synthetic supervisor grant', starts_on=date(2020, 1, 1)))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    created = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00',
                      typ=supervised, people=[
                          {'person_id': supervisor_a, 'start': '2026-10-06T08:00:00+02:00',
                           'end': '2026-10-06T12:00:00+02:00', 'participation': 'supervisor'},
                          {'person_id': trainee, 'start': '2026-10-06T08:00:00+02:00',
                           'end': '2026-10-06T12:00:00+02:00', 'participation': 'trainee',
                           'supervisor_person_id': supervisor_a},
                      ])
    w, shift_id = created['workspace'], created['shift_id']
    shift_row = next(r for r in h.detail(w)['shifts'] if r['id'] == shift_id)
    client = h.client('coordinator')

    def sup_body(ws):
        parts = [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in shift_row['participants']]
        parts.append({
            'person_id': supervisor_b, 'start': shift_row['start'], 'end': shift_row['end'],
            'participation': 'supervisor', 'overtime': False, 'fixed': False, 'team_lead': False,
            'supervisor_person_id': None, 'segments': [],
        })
        return {
            'workspace_id': ws['id'], 'expected_revision': ws['revision'], 'shift_id': shift_id,
            'trainee_person_id': trainee,
            'shift': {
                'assignment_type_id': shift_row['assignment_type_id'], 'location_id': shift_row['location_id'],
                'service_ids': shift_row['service_ids'], 'start': shift_row['start'], 'end': shift_row['end'],
                'attributes': shift_row['attributes'], 'participants': parts,
            },
        }

    staffing._STAFFING_INDEX_CACHE.clear()

    # 1. Warm fill-options and supervisor-options on the initial draft
    fill_before = client.post('/api/planner/fill-options', json={
        'workspace_id': w['id'], 'shift_id': shift_id, 'expected_revision': w['revision'],
    })
    sup_before = client.post('/api/planner/supervisor-options', json=sup_body(w))
    assert fill_before.status_code == sup_before.status_code == 200
    old_name = next(c['display_name'] for c in fill_before.json()['candidates'] if c['person_id'] == supervisor_b)
    assert fill_before.json()['workspace_revision'] == w['revision']
    assert sup_before.json()['expected_revision'] == w['revision']

    # 2. Rename supervisor_b via catalogue.update (display_name): warm reads MUST show the new name immediately
    person_row = next(r for r in h.get('admin', '/api/catalogues')['people'] if r['id'] == supervisor_b)
    new_name = 'Renamed Synthetic Supervisor'
    assert new_name != old_name
    h.command('admin', 'catalogue.update', {
        'catalogue': 'people',
        'value': {'display_name': new_name, 'active': True},
        'reason': 'Synthetic display name update',
    }, person_row['id'], person_row['revision'])

    fill_renamed = client.post('/api/planner/fill-options', json={
        'workspace_id': w['id'], 'shift_id': shift_id, 'expected_revision': w['revision'],
    })
    sup_renamed = client.post('/api/planner/supervisor-options', json=sup_body(w))
    assert fill_renamed.status_code == sup_renamed.status_code == 200
    got_name = next(c['display_name'] for c in fill_renamed.json()['candidates'] if c['person_id'] == supervisor_b)
    assert got_name == new_name
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
        fill_renamed_ref = client.post('/api/planner/fill-options', json={
            'workspace_id': w['id'], 'shift_id': shift_id, 'expected_revision': w['revision'],
        })
        sup_renamed_ref = client.post('/api/planner/supervisor-options', json=sup_body(w))
    f_got, f_ref = fill_renamed.json(), fill_renamed_ref.json()
    f_got.pop('evaluated_at', None)
    f_ref.pop('evaluated_at', None)
    assert f_got == f_ref
    assert sup_renamed.json() == sup_renamed_ref.json()

    # 3. Raise workspace.revision via submit -> return (content_revision unchanged while revision rises):
    #    submitted refuses fill-options (409), and returned draft reflects the new workspace_revision.
    submitted = h.lifecycle(w, 'submit')['workspace']
    assert submitted['revision'] > w['revision']
    refused = client.post('/api/planner/fill-options', json={
        'workspace_id': submitted['id'], 'shift_id': shift_id, 'expected_revision': submitted['revision'],
    })
    assert refused.status_code == 409

    returned = h.lifecycle(submitted, 'reopen')['workspace']
    assert returned['revision'] > submitted['revision'] > w['revision']
    fill_after_rev = client.post('/api/planner/fill-options', json={
        'workspace_id': returned['id'], 'shift_id': shift_id, 'expected_revision': returned['revision'],
    })
    sup_after_rev = client.post('/api/planner/supervisor-options', json=sup_body(returned))
    assert fill_after_rev.status_code == sup_after_rev.status_code == 200
    assert fill_after_rev.json()['workspace_revision'] == returned['revision']
    assert sup_after_rev.json()['expected_revision'] == returned['revision']
    assert next(c['display_name'] for c in fill_after_rev.json()['candidates']
                if c['person_id'] == supervisor_b) == new_name


def test_archived_draft_and_withdrawn_change_list_fill_options_return_200_matching_uncached(h, monkeypatch):
    """Archived drafts carry a non-None datetime `archived_at` in `preparation_stamp()['validation_stamp']`.
    Both (a) an ordinary archived draft and (b) an archived draft after `publication.changes.withdraw`
    must return HTTP 200 (never HTTP 500 TypeError) and match uncached answers identically."""
    client = h.client('coordinator')
    staff_a, staff_b = h.seed['people'][0], h.seed['people'][1]

    def call_fill_and_compare(ws_id, shift_id, expected_rev):
        payload = {'workspace_id': ws_id, 'shift_id': shift_id, 'expected_revision': expected_rev}
        cold = client.post('/api/planner/fill-options', json=payload)
        warm = client.post('/api/planner/fill-options', json=payload)
        assert cold.status_code == 200, cold.text
        assert warm.status_code == 200, warm.text
        with monkeypatch.context() as mp:
            mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_staffing_index_key', lambda *a, **kw: (None, None))
            ref = client.post('/api/planner/fill-options', json=payload)
        assert ref.status_code == 200, ref.text
        cold_j, warm_j, ref_j = cold.json(), warm.json(), ref.json()
        for body in (cold_j, warm_j, ref_j):
            body.pop('evaluated_at', None)
        assert cold_j == warm_j == ref_j
        assert warm_j['candidates']

    # (a) Ordinary archived draft
    staffing._STAFFING_INDEX_CACHE.clear()
    arch = h.workspace('Ordinary archived draft', '2026-12-01', '2026-12-08')
    created = h.shift(arch, start='2026-12-03T08:00:00+00:00', end='2026-12-03T12:00:00+00:00', people=[])
    arch, arch_shift_id = created['workspace'], created['shift_id']
    h.command('coordinator', 'workspace.archive', {'reason': 'Discarded synthetic draft'}, arch['id'], arch['revision'])
    with transaction(h.app.state.engine) as db:
        arch_ws = db.get(m.Workspace, arch['id'])
        assert arch_ws.archived_at is not None
        arch_rev = arch_ws.revision
    call_fill_and_compare(arch['id'], arch_shift_id, arch_rev)

    # (b) Published rota -> publication.change -> submit -> reopen -> warm cache -> publication.changes.withdraw
    pub_ws = h.workspace('Issued rota for withdraw', '2026-11-01', '2026-11-08')
    pub_ws = h.shift(pub_ws, start='2026-11-03T08:00:00+00:00', end='2026-11-03T12:00:00+00:00',
                     people=[staff_a])['workspace']
    h.publish(pub_ws)
    with transaction(h.app.state.engine) as db:
        pub_id, snap = db.execute(
            select(m.Publication.id, m.Publication.snapshot).where(m.Publication.workspace_id == pub_ws['id'])
        ).one()
    duty = snap['shifts'][0]
    chg = h.command('coordinator', 'publication.change', {
        'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': duty['participants'][0]['id'],
        'person_id': staff_b, 'reason': 'Synthetic change',
    }, target=pub_id)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review'},
                     target=pub_id, revision=chg['workspace']['revision'])['workspace']
    cand_id = sent['id']
    h.command('approver', 'workspace.reopen', {'reason': 'Returned for editing'},
              target=cand_id, revision=h.detail(cand_id)['workspace']['revision'])
    cand_detail = h.detail(cand_id)
    cand_shift_id = cand_detail['shifts'][0]['id']
    # Warm cache before withdrawal
    call_fill_and_compare(cand_id, cand_shift_id, cand_detail['workspace']['revision'])

    pend = h.get('coordinator', f'/api/publications/{pub_id}/pending-changes')
    h.command('coordinator', 'publication.changes.withdraw', {'reason': 'Taken back'},
              target=pub_id, revision=pend['workspace']['revision'])
    with transaction(h.app.state.engine) as db:
        withdrawn_ws = db.get(m.Workspace, cand_id)
        assert withdrawn_ws.archived_at is not None
        withdrawn_rev = withdrawn_ws.revision
    # Withdrawn (archived) candidate must return HTTP 200 on both cold and warm hits matching uncached
    call_fill_and_compare(cand_id, cand_shift_id, withdrawn_rev)


def test_duty_run_rest_padded_recurring_blocking_event_invalidates_warm_cache(h, monkeypatch):
    """When `rest_after_duty_run` widens the snapshot event window beyond 32 days (up to 40 days),
    a recurring blocking event ending inside that extra padded stretch MUST invalidate warm caches
    and keep queued fill-options jobs succeeding with zero STALE_INPUTS."""
    from .clock_support import freeze_clock
    from .test_events import event, event_type, repeat

    # Draft is Oct 5..26 2026; event is Aug 29..30 2026 (36 days before draft: outside default 32-day
    # SNAPSHOT_WINDOW_PADDING and input_manifest['selection'], INSIDE 40-day rest_after_duty_run padding).
    now = [datetime(2026, 8, 30, 7, 0, tzinfo=timezone.utc)]
    freeze_clock(monkeypatch, lambda: now[0])
    for role in list(h.clients):
        h.clients.pop(role).close()

    w = h.workspace('Duty-run rest padded draft', '2026-10-05', '2026-10-26')
    sh = h.shift(w, start='2026-10-10T08:00:00+02:00', end='2026-10-10T12:00:00+02:00', people=[])
    w, shift_id = sh['workspace'], sh['shift_id']
    target_person = h.seed['people'][1]

    blocking_type = event_type(h, blocks_duties=True)
    series = event(
        h, blocking_type,
        start='2026-08-29T09:00:00+02:00', end='2026-08-29T10:00:00+02:00',
        repeat=repeat(anchor='2026-08-29', days=[{'weekday': d, 'start_time': '09:00', 'end_time': '10:00'} for d in range(7)]),
        repeat_until='2026-09-05',
        audience={'person_ids': [target_person]},
    )
    with transaction(h.app.state.engine, write=True) as db:
        for occ in db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.event_id == series['id'])):
            db.delete(occ)

    # Longest rest_after_duty_run widens context_padding to 40 days before Oct 5 -> Aug 26
    h.policy({'kind': 'rest_after_duty_run', 'assignment_type_ids': [h.seed['type']], 'run_days': 31, 'hours': 168})

    client = h.client('coordinator')
    payload = {'workspace_id': w['id'], 'shift_id': shift_id, 'expected_revision': w['revision']}
    why_payload = {'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_ids': [shift_id]}

    staffing._STAFFING_INDEX_CACHE.clear()
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    # Before 08:00 UTC (10:00+02:00): cold + warm fill-options & why record the 40-day padded event_window
    r1 = client.post('/api/planner/fill-options', json=payload)
    r2 = client.post('/api/planner/fill-options', json=payload)
    w1 = client.post('/api/planner/why', json=why_payload)
    w2 = client.post('/api/planner/why', json=why_payload)
    assert r1.status_code == r2.status_code == w1.status_code == w2.status_code == 200
    fp_before = r1.json()['source_fingerprint']
    assert r2.json()['source_fingerprint'] == w1.json()['source_fingerprint'] == w2.json()['source_fingerprint'] == fp_before
    with staffing._STAFFING_INDEX_LOCK:
        st_entries = [v for k, v in staffing._STAFFING_INDEX_CACHE.items() if k[3] == w['id']]
    with staffing._WHY_CACHE_LOCK:
        why_entries = [v for k, v in staffing._WHY_SOURCE_CACHE.items() if k[3] == w['id']]
    assert st_entries and all(e['has_recurring_events'] and e['event_window'][0] <= '2026-08-29' for e in st_entries)
    assert why_entries and all(e['has_recurring_events'] and e['event_window'][0] <= '2026-08-29' for e in why_entries)

    # Advance clock past Aug 30 10:00+02:00 (08:00 UTC): projected occurrence inside the 40-day padded stretch ends!
    now[0] = datetime(2026, 8, 30, 8, 30, tzinfo=timezone.utc)
    r_after = client.post('/api/planner/fill-options', json=payload)
    w_after = client.post('/api/planner/why', json=why_payload)
    assert r_after.status_code == w_after.status_code == 200
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_WHY_SOURCE_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_WHY_RESULT_CACHE', staffing.OrderedDict())
        r_ref = client.post('/api/planner/fill-options', json=payload)
        w_ref = client.post('/api/planner/why', json=why_payload)
    fp_after = r_ref.json()['source_fingerprint']
    assert r_after.json()['source_fingerprint'] == fp_after != fp_before
    assert w_after.json()['source_fingerprint'] == fp_after != fp_before

    # Queued fill-options job after the padded occurrence ended MUST succeed (never STALE_INPUTS)
    queued = client.post('/api/planner/fill-options?async_options=true', json=payload)
    assert queued.status_code == 202, queued.text
    jid = queued.json()['job']['id']
    assert process_one(h.app.state.engine, kinds={'fill_options'}) is True
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, jid)
        assert job.status == 'succeeded', (job.status, job.error_code)
        assert job.result['source_fingerprint'] == fp_after


def test_prepare_why_cold_select_count_avoids_redundant_shift_and_event_queries(h):
    """Cold `prepare_why` must not add extra shift-aggregate or recurring-event SELECTs beyond `origin/main`."""
    from sqlalchemy import event as sa_event
    from .test_planner_why import why

    w = h.shift(h.workspace('Why cold SQL budget'), people=[h.seed['people'][0]])['workspace']
    shift_id = h.detail(w)['shifts'][0]['id']
    h.client('coordinator')
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    cold_selects = []
    def record_sql(conn, cursor, stmt, params, ctx, executemany):
        if stmt.lstrip().upper().startswith('SELECT'):
            cold_selects.append(' '.join(stmt.split()))

    sa_event.listen(h.app.state.engine, 'before_cursor_execute', record_sql)
    try:
        cold = why(h, w, [shift_id])
    finally:
        sa_event.remove(h.app.state.engine, 'before_cursor_execute', record_sql)

    assert len(cold_selects) <= 32, (len(cold_selects), cold_selects)
    assert not any('count(shifts.id)' in q.lower() for q in cold_selects), cold_selects
    assert sum(1 for q in cold_selects if q.startswith('SELECT events.id FROM events')) <= 1, cold_selects

    warm_selects = []
    def record_warm(conn, cursor, stmt, params, ctx, executemany):
        if stmt.lstrip().upper().startswith('SELECT'):
            warm_selects.append(' '.join(stmt.split()))

    sa_event.listen(h.app.state.engine, 'before_cursor_execute', record_warm)
    try:
        warm = why(h, w, [shift_id])
    finally:
        sa_event.remove(h.app.state.engine, 'before_cursor_execute', record_warm)

    assert len(warm_selects) < len(cold_selects), (len(warm_selects), len(cold_selects))
    assert warm == cold


def test_fill_options_warm_sql_budget_and_balance_quota_parity(h, monkeypatch):
    """Warm fill-options runs <= 4 service SQL, reuses RO caches, and preserves 100% parity with balance_goal + quotas."""
    from sqlalchemy import event as sa_event

    w, sup_shift_id, plain_shift_id, _, supervisors, trainees = _seed_rich_draft(h, n_extra=8, n_days=16)
    h.policy({'kind': 'balance_goal', 'metric': 'hours', 'aim': 'equal_share', 'period': 'rota'}, severity='advisory')
    # Tight maximum quota (1 duty) so some candidates breach the cap while others stay safely below it.
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
              'starts_on': w['starts_on'], 'ends_on': w['ends_on']}, severity='mandatory')
    w = h.refresh_draft_baseline(h.detail(w)['workspace'])
    w = h.lifecycle(w, 'validate')['workspace']
    shifts = h.detail(w)['shifts']
    plain_shifts = [sh for sh in shifts if sh['id'] != sup_shift_id]
    actor = _actor(h)

    def run_fill(sid):
        sqls = []
        def rec(conn, cursor, stmt, params, ctx, executemany):
            sqls.append(' '.join(stmt.split()))
        sa_event.listen(h.app.state.engine, 'before_cursor_execute', rec)
        try:
            with transaction(h.app.state.engine) as db:
                out = staffing.fill_options(db, actor, s.FillOptionsInput(
                    workspace_id=w['id'], expected_revision=w['revision'], shift_id=sid))
        finally:
            sa_event.remove(h.app.state.engine, 'before_cursor_execute', rec)
        out.pop('evaluated_at', None)
        return out, sqls

    staffing._STAFFING_INDEX_CACHE.clear()
    cold_plain, cold_sqls = run_fill(plain_shifts[0]['id'])
    warm_plain, warm_sqls = run_fill(plain_shifts[1]['id'])
    warm_sup, warm_sup_sqls = run_fill(sup_shift_id)
    assert len(warm_sqls) <= 4, (len(warm_sqls), warm_sqls)
    assert len(warm_sup_sqls) <= 4, (len(warm_sup_sqls), warm_sup_sqls)
    assert len(warm_sqls) < len(cold_sqls)

    # 1. Warm cached results must match fresh uncached cold results byte-for-byte (plain & supervised).
    staffing._STAFFING_INDEX_CACHE.clear()
    cold_plain1, _ = run_fill(plain_shifts[1]['id'])
    staffing._STAFFING_INDEX_CACHE.clear()
    cold_sup, _ = run_fill(sup_shift_id)
    assert warm_plain == cold_plain1
    assert warm_sup == cold_sup

    # 2. Compare against unoptimized fallback (no incremental balance goals).
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_prepare_incremental_balance_goals', lambda *a, **k: None)
        staffing._STAFFING_INDEX_CACHE.clear()
        ref_plain0, _ = run_fill(plain_shifts[0]['id'])
        staffing._STAFFING_INDEX_CACHE.clear()
        ref_plain1, _ = run_fill(plain_shifts[1]['id'])
        staffing._STAFFING_INDEX_CACHE.clear()
        ref_sup, _ = run_fill(sup_shift_id)

    assert cold_plain == ref_plain0
    assert warm_plain == ref_plain1
    # Single-pass strict_session_safety emits session checks before quota checks (matching non-balance drafts),
    # while the 2-pass fallback appends session checks after quotas; verify identical candidate verdicts & finding sets.
    assert [c['person_id'] for c in warm_sup['candidates']] == [c['person_id'] for c in ref_sup['candidates']]
    for wc, rc in zip(warm_sup['candidates'], ref_sup['candidates'], strict=True):
        for k in ('status', 'fills', 'override_allowed', 'supervision', 'week_hours', 'rota_hours'):
            assert wc.get(k) == rc.get(k), (wc['person_id'], k, wc.get(k), rc.get(k))
        assert sorted(wc['findings'], key=lambda f: json.dumps(f, sort_keys=True)) == sorted(
            rc['findings'], key=lambda f: json.dumps(f, sort_keys=True))
    # Mandatory block_quota breach must still block candidates who would exceed 1 duty.
    assert any(c['status'] == 'blocked' and any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in c['findings'])
               for c in warm_plain['candidates'])


def test_supervisor_options_warm_sql_budget_and_parity(h):
    """Warm supervisor-options avoids redundant currency/baseline queries and matches uncached output."""
    from sqlalchemy import event as sa_event

    w, sup_shift_id, _, _, _, trainees = _seed_rich_draft(h, n_extra=4, n_days=16)
    sup_shift = next(sh for sh in h.detail(w)['shifts'] if sh['id'] == sup_shift_id)
    actor = _actor(h)
    val = s.SupervisorOptionsInput.model_validate({
        'workspace_id': w['id'], 'expected_revision': w['revision'],
        'shift_id': sup_shift_id, 'trainee_person_id': trainees[0],
        'shift': {
            'assignment_type_id': sup_shift['assignment_type_id'],
            'location_id': sup_shift['location_id'], 'service_ids': sup_shift['service_ids'],
            'start': sup_shift['start'], 'end': sup_shift['end'], 'attributes': sup_shift.get('attributes', {}),
            'participants': [
                {'person_id': p['person_id'], 'start': p['start'], 'end': p['end'],
                 'participation': p['participation'], 'supervisor_person_id': p.get('supervisor_person_id'),
                 'fixed': p.get('fixed', False), 'team_lead': p.get('team_lead', False),
                 'overtime': p.get('overtime', False), 'segments': p.get('segments', [])}
                for p in sup_shift['participants']
            ],
        },
    })

    def run_sup():
        sqls = []
        def rec(conn, cursor, stmt, params, ctx, executemany):
            sqls.append(' '.join(stmt.split()))
        sa_event.listen(h.app.state.engine, 'before_cursor_execute', rec)
        try:
            with transaction(h.app.state.engine) as db:
                return supervisor_options.evaluate_options(db, actor, val), sqls
        finally:
            sa_event.remove(h.app.state.engine, 'before_cursor_execute', rec)

    staffing._STAFFING_INDEX_CACHE.clear()
    cold_res, cold_sqls = run_sup()
    warm_res, warm_sqls = run_sup()
    assert warm_res == cold_res
    assert len(warm_sqls) <= 14, (len(warm_sqls), warm_sqls)
    assert len(warm_sqls) < len(cold_sqls)


def test_candidate_eligible_parity_and_cold_people_index_no_duplicate_active_rules(h, monkeypatch):
    """`candidate_eligible` matches `candidate_evidence['eligible_and_available']` and `people_index` stays single-pass."""
    import copy
    from apps.api.snapshots import domain_snapshot
    from packages.domain import candidate_evidence as ce, conditions as cond

    w, sup_shift_id, plain_shift_id, _, _, _ = _seed_rich_draft(h, n_extra=4, n_days=10)
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, w['id'])
        snap = domain_snapshot(db, ws)
    snap_before = copy.deepcopy(snap)

    calls = [0]
    orig_active = cond.active_rules
    def counted_active(*a, **k):
        calls[0] += 1
        return orig_active(*a, **k)

    with monkeypatch.context() as mp:
        mp.setattr(cond, 'active_rules', counted_active)
        idx = staffing.people_index(snap)
    assert calls[0] <= 1, f'people_index called active_rules {calls[0]} times'
    assert snap == snap_before, 'people_index mutated caller snapshot'

    fast = idx['fast']
    for sh in fast['shifts'][:6]:
        for pid in fast['people']:
            assert ce.candidate_eligible(fast, pid, sh) == ce.candidate_evidence(fast, pid, sh)['eligible_and_available']


def test_staffing_stamp_meta_session_invalidation_and_write_guards(h):
    """Real-Session regression: `_staffing_stamp_meta` must never serve stale currency across dirty edits,
    flushes, DML, savepoints, rollbacks, transaction ends, or active write transactions."""
    from sqlalchemy import update
    from sqlalchemy.orm import Session
    from apps.api.services.planner_tools import assignment_stamp

    w, _, plain_shift_id, _, _, _ = _seed_rich_draft(h, n_extra=4, n_days=16)
    actor = _actor(h)
    inp = s.FillOptionsInput(workspace_id=w['id'], expected_revision=w['revision'], shift_id=plain_shift_id)

    staffing._STAFFING_INDEX_CACHE.clear()
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, w['id'])
        baseline_stamp = assignment_stamp(db, ws, plain_shift_id)
        assert baseline_stamp is not None

        # Warm fill_options in a clean read transaction populates `_staffing_stamp_meta`.
        res = staffing.fill_options(db, actor, inp)
        assert res['assignment_stamp'] == baseline_stamp
        meta = db.info.get('_staffing_stamp_meta')
        assert meta and (ws.id, ws.revision, ws.content_revision) in meta

        # 1. Unflushed ORM edit (`db.dirty`) must bypass `_staffing_stamp_meta`.
        org = db.get(m.Organisation, actor.organisation_id)
        orig_rev = org.input_revision
        org.input_revision = orig_rev + 1
        assert org in db.dirty
        dirty_stamp = assignment_stamp(db, ws, plain_shift_id)
        assert dirty_stamp != baseline_stamp

        # 2. `before_flush` must evict `_staffing_stamp_meta`.
        db.flush()
        assert '_staffing_stamp_meta' not in db.info
        assert assignment_stamp(db, ws, plain_shift_id) == dirty_stamp
        db.rollback()
        assert '_staffing_stamp_meta' not in db.info

    # 3. Savepoint (`in_nested_transaction`) must ignore `_staffing_stamp_meta`, and savepoint rollback
    # (`after_soft_rollback`) must evict it.
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, w['id'])
        staffing.fill_options(db, actor, inp)
        assert '_staffing_stamp_meta' in db.info
        key = (ws.id, ws.revision, ws.content_revision)
        db.info['_staffing_stamp_meta'][key] = (False, 'stale-baseline', 'stale-token')
        with db.begin_nested() as sp:
            assert assignment_stamp(db, ws, plain_shift_id) == baseline_stamp
            sp.rollback()
        assert '_staffing_stamp_meta' not in db.info

    # 4. Session DML (`do_orm_execute`) must evict `_staffing_stamp_meta` immediately.
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, w['id'])
        staffing.fill_options(db, actor, inp)
        assert '_staffing_stamp_meta' in db.info
        db.execute(
            update(m.Organisation)
            .where(m.Organisation.id == actor.organisation_id)
            .values(input_revision=m.Organisation.input_revision + 1)
        )
        assert '_staffing_stamp_meta' not in db.info
        assert assignment_stamp(db, ws, plain_shift_id) != baseline_stamp
        db.rollback()
        assert '_staffing_stamp_meta' not in db.info

    # 5. Outer transaction commit (`after_transaction_end`) must evict `_staffing_stamp_meta`.
    with Session(h.app.state.engine, expire_on_commit=False) as session:
        staffing.fill_options(session, actor, inp)
        assert '_staffing_stamp_meta' in session.info
        session.commit()
        assert '_staffing_stamp_meta' not in session.info

    # 6. Active `rota_write` transaction must neither populate nor read `_staffing_stamp_meta`.
    with transaction(h.app.state.engine, write=True) as wdb:
        ws = wdb.get(m.Workspace, w['id'])
        res_write = staffing.fill_options(wdb, actor, inp)
        assert res_write['assignment_stamp'] == baseline_stamp
        assert '_staffing_stamp_meta' not in wdb.info
        wdb.info.setdefault('_staffing_stamp_meta', {})[
            ws.id, ws.revision, ws.content_revision
        ] = (False, 'stale-baseline', 'stale-token')
        assert assignment_stamp(wdb, ws, plain_shift_id) == baseline_stamp


def test_single_shift_quota_report_multi_quota_parity(h, monkeypatch):
    """Skipped quota evaluation must preserve ALL applicable quota rows and exact `reason_short` parity."""
    w = h.workspace('Multi-quota report parity', '2027-04-01', '2027-04-30')
    # Two distinct overlapping maximum quotas matching the same shift (duties + reserved_hours).
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 10,
              'starts_on': '2027-04-01', 'ends_on': '2027-04-30'}, severity='mandatory')
    h.policy({'kind': 'block_quota', 'metric': 'reserved_hours', 'comparison': 'maximum', 'amount': 80,
              'starts_on': '2027-04-01', 'ends_on': '2027-04-30'}, severity='mandatory')
    created = h.shift(w, '2027-04-15T08:00:00+00:00', '2027-04-15T12:00:00+00:00', people=[])
    w = h.refresh_draft_baseline(created['workspace'])
    w = h.lifecycle(w, 'validate')['workspace']
    shift_id = created['shifts'][0]['id']
    actor = _actor(h)
    inp = s.FillOptionsInput(workspace_id=w['id'], expected_revision=w['revision'], shift_id=shift_id)

    seen_fast_reports = {}
    orig_reason_short = staffing.candidate_reason_short

    def spy_reason_short(candidate, quota_rows=(), **kw):
        if quota_rows:
            seen_fast_reports[candidate['person_id']] = [
                (r['policy_id'], r['metric'], r['actual'], r['amount']) for r in quota_rows
            ]
        return orig_reason_short(candidate, quota_rows, **kw)

    staffing._STAFFING_INDEX_CACHE.clear()
    with monkeypatch.context() as mp:
        mp.setattr(staffing, 'candidate_reason_short', spy_reason_short)
        with transaction(h.app.state.engine) as db:
            fast_res = staffing.fill_options(db, actor, inp)

    # Full-evaluation reference: disable quota skipping by marking every candidate quota-dirty.
    seen_ref_reports = {}

    def spy_ref_reason_short(candidate, quota_rows=(), **kw):
        if quota_rows:
            seen_ref_reports[candidate['person_id']] = [
                (r['policy_id'], r['metric'], r['actual'], r['amount']) for r in quota_rows
            ]
        return orig_reason_short(candidate, quota_rows, **kw)

    orig_checkout = staffing._checkout_staffing_index

    def force_no_quota_skip(base_index, **kw):
        idx = orig_checkout(base_index, **kw)
        idx['quota_dirty_people'] = set(idx['fast']['people'])
        return idx

    with monkeypatch.context() as mp:
        mp.setattr(staffing, 'candidate_reason_short', spy_ref_reason_short)
        mp.setattr(staffing, '_checkout_staffing_index', force_no_quota_skip)
        with transaction(h.app.state.engine) as db:
            ref_res = staffing.fill_options(db, actor, inp)

    fast_res.pop('evaluated_at', None)
    ref_res.pop('evaluated_at', None)
    assert fast_res == ref_res
    # Every clean candidate evaluated via `_single_shift_quota_report` must retain BOTH quota rows
    # with exact post-assignment actuals (1.0 duty and 4.0 reserved_hours).
    ok_pids = [c['person_id'] for c in fast_res['candidates'] if c['status'] == 'ok' and not c['findings']]
    assert ok_pids
    for pid in ok_pids:
        assert len(seen_fast_reports[pid]) == 2, (pid, seen_fast_reports[pid])
        by_metric = {row[1]: row[2] for row in seen_fast_reports[pid]}
        assert by_metric == {'duties': 1.0, 'reserved_hours': 4.0}
        assert seen_fast_reports[pid] == seen_ref_reports[pid]


def test_quota_skip_with_non_incremental_balance_goals_preserves_baseline_parity(h, monkeypatch):
    """Fallback path with both max block_quota (skip_pid_quota=True) and non-incremental balance_goals
    (weekends + pair_exposure) must preserve pre-existing BALANCE_GOAL / BALANCE_PAIR baselines and
    match full-validator findings, status, fills, and reason_short for fill_options and replace."""
    import copy
    from packages.domain.validation import evaluate, finding_observations

    a, b, c = h.seed['people']
    pair_type = h.configure('assignment_types', {
        'name': 'Fallback parity clinic',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]},
    })['record']['id']

    # Active max block_quota (no quota targets) so candidates with < 5 duties hit skip_pid_quota=True.
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 5,
              'starts_on': '2027-04-01', 'ends_on': '2027-04-30'}, severity='mandatory')
    # Non-incremental balance goals: weekends (emits BALANCE_GOAL) and pair_exposure (emits BALANCE_PAIR).
    weekend_goal = h.policy({'kind': 'balance_goal', 'metric': 'weekends', 'aim': 'equal_share',
                             'period': 'rota'}, severity='advisory')
    pair_goal = h.policy({'kind': 'balance_goal', 'metric': 'pair_exposure', 'aim': 'min_per_pair',
                          'amount': 3, 'period': 'rota',
                          'partners': {'match': 'all', 'conditions': [
                              {'field': 'person_ids', 'op': 'any', 'values': [b, c]}]}},
                         {'person_id': a}, severity='advisory')

    w = h.workspace('Quota skip non-incremental balance parity', '2027-04-01', '2027-04-30')
    # Give `a` 3 distinct weekend duties (Sat Apr 3, Sat Apr 10, Sat Apr 17) while `b`/`c` have 0 weekends,
    # creating a pre-existing BALANCE_GOAL finding on `weekends`, plus partial pair exposure (a with b, a with c)
    # creating a pre-existing BALANCE_PAIR finding on `pair_exposure`.
    w = h.shift(w, '2027-04-03T08:00:00+00:00', '2027-04-03T12:00:00+00:00', typ=pair_type, people=[a])['workspace']
    w = h.shift(w, '2027-04-10T08:00:00+00:00', '2027-04-10T12:00:00+00:00', typ=pair_type, people=[a])['workspace']
    w = h.shift(w, '2027-04-17T08:00:00+00:00', '2027-04-17T12:00:00+00:00', typ=pair_type, people=[a])['workspace']
    pair_ab = h.shift(w, '2027-04-06T08:00:00+00:00', '2027-04-06T12:00:00+00:00', typ=pair_type, people=[a, b])
    w = h.shift(pair_ab['workspace'], '2027-04-07T08:00:00+00:00', '2027-04-07T12:00:00+00:00',
                typ=pair_type, people=[a, c])['workspace']
    # Open weekday shift for fill_options (adding b or c leaves weekends and pair_exposure unchanged).
    open_shift = h.shift(w, '2027-04-13T08:00:00+00:00', '2027-04-13T12:00:00+00:00', typ=pair_type, people=[])
    # Single-person weekday shift held by `b` for replace preview (replacing b with c leaves both goals unchanged).
    replace_shift = h.shift(open_shift['workspace'], '2027-04-14T08:00:00+00:00', '2027-04-14T12:00:00+00:00',
                            typ=pair_type, people=[b])
    w = h.refresh_draft_baseline(replace_shift['workspace'])
    w = h.lifecycle(w, 'validate')['workspace']

    source = h.snapshot(w)
    baseline_eval = evaluate(source)
    baseline_obs = finding_observations(baseline_eval)
    assert any(f['code'] == 'BALANCE_GOAL' and f['rule_id'] == weekend_goal['id'] for f in baseline_obs), baseline_obs
    assert any(f['code'] == 'BALANCE_PAIR' and f['rule_id'] == pair_goal['id'] for f in baseline_obs), baseline_obs

    detail_shifts = {sh['id']: sh for sh in h.detail(w)['shifts']}
    open_sid = open_shift['shifts'][-1]['id']
    replace_sid = replace_shift['shifts'][-1]['id']
    replace_seat_id = detail_shifts[replace_sid]['participants'][0]['id']
    pair_ab_sid = pair_ab['shifts'][-1]['id']
    pair_ab_b_seat_id = next(p['id'] for p in detail_shifts[pair_ab_sid]['participants'] if p['person_id'] == b)

    actor = _actor(h)
    orig_checkout = staffing._checkout_staffing_index

    def force_no_quota_skip(base_index, **kw):
        idx = orig_checkout(base_index, **kw)
        idx['quota_dirty_people'] = set(idx['fast']['people'])
        return idx

    def verify_scenario(shift_id, replace_assignment_id=None):
        inp = s.FillOptionsInput(
            workspace_id=w['id'], expected_revision=w['revision'],
            shift_id=shift_id, replace_assignment_id=replace_assignment_id,
        )
        staffing._STAFFING_INDEX_CACHE.clear()
        with transaction(h.app.state.engine) as db:
            fast_res = staffing.fill_options(db, actor, inp)

        with monkeypatch.context() as mp:
            mp.setattr(staffing, '_checkout_staffing_index', force_no_quota_skip)
            staffing._STAFFING_INDEX_CACHE.clear()
            with transaction(h.app.state.engine) as db:
                ref_res = staffing.fill_options(db, actor, inp)

        fast_res.pop('evaluated_at', None)
        ref_res.pop('evaluated_at', None)
        assert fast_res == ref_res

        # Independently compare every candidate's findings, status, and fills against the full validator.
        for cand in fast_res['candidates']:
            trial = copy.deepcopy(source)
            t_shift = next(sh for sh in trial['shifts'] if sh['id'] == shift_id)
            if replace_assignment_id is not None:
                t_shift['participants'] = [p for p in t_shift['participants'] if p['id'] != replace_assignment_id]
            t_shift['participants'].append({
                **fast_res['slot'], 'person_id': cand['person_id'],
                'id': f"trial-{cand['person_id']}", 'shift_id': shift_id,
            })
            trial_eval = evaluate(trial)
            expected_new = staffing._new_candidate_findings(baseline_eval, trial_eval)
            expected_keys = sorted((f['code'], f['severity'], f.get('rule_id'), f.get('person_id'))
                                   for f in expected_new)
            actual_keys = sorted((f['code'], f['severity'], f.get('rule_id'),
                                  f.get('person_id', cand['person_id']))
                                 for f in cand['findings'])
            assert actual_keys == expected_keys, (cand['person_id'], actual_keys, expected_keys)
            expected_status = staffing.candidate_status(expected_new)
            expected_fills = expected_status != 'blocked' and not any(
                r.get('places_open', 0) > 0 for r in trial_eval['coverage'] if r['shift_id'] == shift_id)
            assert cand['status'] == expected_status
            assert cand['fills'] == expected_fills
        return fast_res

    # 1. Open weekday fill: quota-safe candidates b & c must be 'ok', fills=True, with zero spurious balance findings.
    open_res = verify_scenario(open_sid)
    by_pid = {row['person_id']: row for row in open_res['candidates']}
    for safe_pid in (b, c):
        assert by_pid[safe_pid]['status'] == 'ok', by_pid[safe_pid]
        assert by_pid[safe_pid]['fills'] is True
        assert not any(f['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} for f in by_pid[safe_pid]['findings'])

    # 2. Neutral weekday replacement (replace b with c): quota-safe candidate c must stay 'ok' with no balance findings.
    rep_res = verify_scenario(replace_sid, replace_assignment_id=replace_seat_id)
    rep_by_pid = {row['person_id']: row for row in rep_res['candidates']}
    assert rep_by_pid[c]['status'] == 'ok', rep_by_pid[c]
    assert rep_by_pid[c]['fills'] is True
    assert not any(f['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} for f in rep_by_pid[c]['findings'])

    # 3. Worsening replacement (replace b on [a, b] shift with c): drops (a, b) pair count from 1 -> 0, so
    # BALANCE_PAIR MUST still be reported as a genuine warning while pre-existing BALANCE_GOAL is NOT falsely emitted.
    worsen_res = verify_scenario(pair_ab_sid, replace_assignment_id=pair_ab_b_seat_id)
    worsen_c = next(row for row in worsen_res['candidates'] if row['person_id'] == c)
    assert worsen_c['status'] == 'warn', worsen_c
    assert [f['code'] for f in worsen_c['findings']] == ['BALANCE_PAIR']
