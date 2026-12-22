"""Strict equivalence, work-budget, and cache-isolation tests for Lane C (Suggested Staff & Supervisors)."""
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.serialization import record
from apps.api.services import staffing, supervisor_options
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


def _force_canonical_slow_index(source):
    """Build a fresh people_index with every Wave 2 fast path disabled (canonical whole-rota reference)."""
    idx = staffing.people_index(source)
    idx['has_cross_session_rules'] = True
    idx['has_shape_rules'] = True
    idx['has_mandatory_spread'] = True
    idx['stored_findings_by_person'] = None
    idx['stored_shift_person_errors'] = None
    idx['fast'].pop('_reusable_validation', None)
    idx['fast']['_assignment_presence_cache'] = {}
    return idx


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
def test_fill_options_fast_path_matches_canonical_slow_path(h, monkeypatch, with_quotas, with_limits):
    """Prove exact equivalence between fast Lane C path and canonical slow path across supervised, plain,
    replacement, quota, and supervision-limit drafts."""
    w, sup_shift_id, plain_shift_id, sup_seat_id, supervisors, trainees = _seed_rich_draft(
        h, with_quotas=with_quotas, with_limits=with_limits)
    actor = _actor(h)

    def run_pair(shift_id, replace_assignment_id=None, supervisor_person_id=None):
        inp = s.FillOptionsInput(
            workspace_id=w['id'], shift_id=shift_id, expected_revision=w['revision'],
            replace_assignment_id=replace_assignment_id, supervisor_person_id=supervisor_person_id,
        )
        with transaction(h.app.state.engine) as db:
            fast_res = staffing.fill_options(db, actor, inp)

        # Run canonical slow path by forcing _checkout_staffing_index to return a slow-mode index
        # and bypassing _STAFFING_INDEX_CACHE.
        with monkeypatch.context() as mp:
            mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_checkout_staffing_index',
                       lambda base_index, **kw: _force_canonical_slow_index(base_index['fast']))
            with transaction(h.app.state.engine) as db:
                slow_res = staffing.fill_options(db, actor, inp)
        assert [r['person_id'] for r in fast_res['candidates']] == [r['person_id'] for r in slow_res['candidates']]
        for fast_row, slow_row in zip(fast_res['candidates'], slow_res['candidates'], strict=True):
            assert _normalize_candidate(fast_row) == _normalize_candidate(slow_row)
        return fast_res

    sup_res = run_pair(sup_shift_id)
    run_pair(sup_shift_id, replace_assignment_id=sup_seat_id)
    run_pair(sup_shift_id, supervisor_person_id=supervisors[2])
    run_pair(plain_shift_id)

    # Single-person FillOptionsInput matches the full list entry verbatim
    pick_pid = trainees[2]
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
    """Prove supervisor_options fast path (cached context + choices_only + fast pairing + pool_cache)
    produces identical eligible_ids and per-interval decisions to the canonical slow path."""
    w, sup_shift_id, _, _, supervisors, trainees = _seed_rich_draft(h, with_limits=True)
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

    # Canonical slow path: disable cached_supervisor_context and force slow people_index
    with monkeypatch.context() as mp:
        mp.setattr(supervisor_options, 'cached_supervisor_context', lambda *a, **kw: None)
        mp.setattr(supervisor_options, 'people_index', _force_canonical_slow_index)
        with transaction(h.app.state.engine) as db:
            prep_slow = supervisor_options.editor_proposal(db, actor, inp)
            res_slow = supervisor_options.evaluate_options(db, actor, inp, prepared=prep_slow)

    assert res_fast == res_slow
    # supervisor[1] has capacity 0 limit, so only supervisor[0] and supervisor[2] are eligible
    assert supervisors[1] not in res_fast['eligible_ids']
    assert set(res_fast['eligible_ids']) == {supervisors[0], supervisors[2]}


def test_lane_c_work_and_call_count_budgets(h, monkeypatch):
    """Lock in the 10-100x work reduction with deterministic call counts (not wall time)."""
    w, sup_shift_id, plain_shift_id, _, supervisors, trainees = _seed_rich_draft(h, n_extra=24)
    actor = _actor(h)

    # 1. Warm cache on shift #1
    with transaction(h.app.state.engine) as db:
        staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
        ))

    # 2. Consecutive click on shift #2: 0 domain_snapshot rebuilds, 0 people_index rebuilds, 0 person_baseline evaluates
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
            'n_shifts': len(data.get('shifts', ())),
        })
        return real_eval(data, *a, **kw)

    monkeypatch.setattr(staffing, 'domain_snapshot', count_snap)
    monkeypatch.setattr(staffing, '_DEFAULT_DOMAIN_SNAPSHOT', count_snap)
    monkeypatch.setattr(staffing, 'people_index', count_idx)
    monkeypatch.setattr(staffing, 'evaluate', count_eval)
    monkeypatch.setattr(staffing, '_DEFAULT_EVALUATE', count_eval)

    with transaction(h.app.state.engine) as db:
        res_plain = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=plain_shift_id, expected_revision=w['revision'],
        ))
    assert snap_calls == 0
    assert idx_calls == 0
    assert sum(1 for c in eval_calls if c['baseline'] == 'person_baseline') == 0
    # At most 1 session baseline + 1 partial evaluate per candidate (no 2-pass double evaluate!)
    assert len(eval_calls) <= 1 + len(res_plain['candidates'])

    # 3. Supervised click (warm): 0 pairing_only evaluates, 0 person_baseline evaluates, <= 1 evaluate per candidate
    eval_calls.clear()
    with transaction(h.app.state.engine) as db:
        res_sup = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
        ))
    assert snap_calls == 0
    assert idx_calls == 0
    assert sum(1 for c in eval_calls if c['baseline'] == 'person_baseline') == 0
    assert len(eval_calls) <= 2 + len(res_sup['candidates'])

    # 4. Single-person fill_options (supervisorPick): <= 2 evaluate calls total regardless of department size
    eval_calls.clear()
    with transaction(h.app.state.engine) as db:
        one = staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=w['id'], shift_id=sup_shift_id, expected_revision=w['revision'],
            person_id=trainees[3],
        ))
    assert len(one['candidates']) == 1
    assert snap_calls == 0
    assert idx_calls == 0
    assert len(eval_calls) <= 2

    # 5. Supervisor options: at most 1 workspace_content read across editor_proposal + evaluate_options, 0 evaluates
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
    assert len(eval_calls) == 0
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
        why_res_keys = [k for k in staffing._WHY_RESULT_CACHE if k[2] == w['id']]
    assert why_src_keys
    assert all(k[1] == actor.organisation_id and k[2] == actor.department_id for k in why_src_keys)
    assert why_res_keys
    assert all(k[0] == actor.organisation_id and k[1] == actor.department_id for k in why_res_keys)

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
