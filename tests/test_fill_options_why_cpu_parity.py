"""Exact parity, call-count regression, and cache-invalidation tests for fill-options and planner/why CPU optimizations."""
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services import staffing
from packages.contracts import schemas as s
from packages.domain import candidate_evidence, fairness, ranked_turns


def _actor(h, role='coordinator'):
    return Actor(
        identity_id=h.seed['identities'][role],
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        roles={role},
        display_name=role.title(),
        person_id=None,
        session_id='test-cpu-parity',
    )


def _strip_volatile(payload):
    if isinstance(payload, dict):
        return {k: _strip_volatile(v) for k, v in payload.items() if k != 'evaluated_at'}
    if isinstance(payload, list):
        return [_strip_volatile(item) for item in payload]
    return payload


def _seed_multi_clinic_draft(h):
    """Build a synthetic multi-clinic draft exercising closure policies, balance goals, shape rules,
    supervision, advisory/mandatory restrictions, leave, and unrelated clinic policy load."""
    srv_a = h.seed['services'][0]
    srv_other = h.configure('services', {'name': 'Synthetic Clinic C', 'starts_on': '2020-01-01'})['record']['id']
    loc_a = h.seed['locations'][0]
    loc_b = h.seed['locations'][1]

    supervised_type = h.configure('assignment_types', {
        'name': 'Synthetic supervised training',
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
    plain_type = h.configure('assignment_types', {
        'name': 'Synthetic plain clinic',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]},
    })['record']['id']
    other_type = h.configure('assignment_types', {
        'name': 'Synthetic other clinic',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]},
    })['record']['id']

    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        base_cat = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0]))
        extra = [m.Person(organisation_id=dept.organisation_id, display_name=f'Parity Staff {i:02d}')
                 for i in range(18)]
        db.add_all(extra)
        db.flush()
        db.add_all(m.Membership(person_id=p.id, category_id=base_cat, department_id=dept.id,
                                starts_on=date(2020, 1, 1)) for p in extra)
        people = list(h.seed['people']) + [p.id for p in extra]
        existing_elig = set(db.execute(select(m.Eligibility.person_id, m.Eligibility.service_id).where(
            m.Eligibility.department_id == dept.id, m.Eligibility.withdrawn.is_(False))))
        # First 8 people are eligible for srv_a; remaining 13 are ineligible for srv_a (only srv_other).
        eligible_a = people[:8]
        ineligible_a = people[8:]
        db.add_all(m.Eligibility(person_id=p, service_id=srv_a, department_id=dept.id, starts_on=date(2020, 1, 1))
                   for p in eligible_a if (p, srv_a) not in existing_elig)
        db.add_all(m.Eligibility(person_id=p, service_id=srv_other, department_id=dept.id, starts_on=date(2020, 1, 1))
                   for p in ineligible_a if (p, srv_other) not in existing_elig)
        # Supervisors + trainees among eligible_a
        supervisors = eligible_a[:3]
        trainees = eligible_a[3:6]
        db.add_all(m.Membership(person_id=p, category_id=h.seed['trainee_category'], department_id=dept.id,
                                starts_on=date(2020, 1, 1)) for p in trainees)
        db.add_all(m.CapabilityGrant(person_id=p, capability_id=h.seed['supervisor_capability'],
                                     department_id=dept.id, granted_by=h.seed['identities']['admin'],
                                     evidence='Synthetic supervisor', starts_on=date(2020, 1, 1))
                   for p in supervisors)
        # Leave on target day for one eligible and one ineligible candidate
        leave_start = datetime(2027, 5, 5, 8, 0, tzinfo=UTC)
        leave_end = datetime(2027, 5, 5, 16, 0, tzinfo=UTC)
        db.add(m.Availability(person_id=eligible_a[6], department_id=dept.id, kind='approved_leave',
                              start=leave_start, end=leave_end, private_reason='',
                              recorded_by=h.seed['identities']['coordinator']))
        db.add(m.Availability(person_id=ineligible_a[0], department_id=dept.id, kind='approved_leave',
                              start=leave_start, end=leave_end, private_reason='',
                              recorded_by=h.seed['identities']['coordinator']))
        org = db.get(m.Organisation, dept.organisation_id)
        org.input_revision += 1
        org.availability_revision += 1

    # Rules covering closures, additive balance goals, shapes, safety, restrictions, and unrelated clinic rules
    h.policy({'kind': 'absence_closure', 'exclude_from_workload_targets': True}, severity='advisory')
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share',
              'share_by': 'available_days', 'period': 'rota'}, severity='advisory')
    h.policy({'kind': 'min_rest', 'hours': 11}, severity='mandatory')
    h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, severity='mandatory')
    h.policy({'kind': 'max_consecutive_days', 'maximum': 4}, severity='mandatory')
    h.policy({'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session',
              'mode': 'levelled', 'maximum_gap': 1}, {'service_id': srv_a}, severity='advisory')
    h.policy({'kind': 'duty_alternation', 'alternation_unit': 'day'}, {'service_id': srv_other}, severity='advisory')
    h.policy({'kind': 'slot_fairness', 'avoid_consecutive_weeks': True}, {'service_id': srv_other}, severity='advisory')
    h.policy({'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 28},
             {'service_id': srv_a}, severity='advisory')
    # Historical stored advisory restriction on an ineligible candidate: must stay mandatory (Hard Invariant #1)
    h.stored_advisory_safety({'kind': 'restriction'}, {'person_id': ineligible_a[1]})
    # Mandatory restriction on an ineligible candidate
    h.policy({'kind': 'restriction'}, {'person_id': ineligible_a[2]}, severity='mandatory')
    # Advisory preference on an ineligible candidate
    h.policy({'kind': 'allocation_preference', 'priority': -10},
             {'person_id': ineligible_a[4]}, severity='advisory')

    first = date(2027, 5, 1)
    w = h.workspace('CPU parity draft', first.isoformat(), (first + timedelta(days=14)).isoformat())
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, dept.organisation_id)
        coord = h.seed['identities']['coordinator']
        approver = h.seed['identities']['approver']
        # Bulk-add unrelated clinic policies + handover_overlap (simulating multi-clinic policy scale)
        extra_policies = [
            ('Unrelated handover', 'handover_overlap', {
                'rule': {'kind': 'handover_overlap', 'service_id': srv_other, 'from_type_id': other_type,
                         'from_start': '08:00', 'from_days_before': 0, 'to_type_id': other_type,
                         'to_start': '12:00', 'minutes': 15},
                'scope': {'location_id': loc_b}, 'severity': 'mandatory', 'exception_allowed': False,
            }),
        ]
        for i in range(15):
            extra_policies.append((f'Unrelated cover {i}', 'minimum_cover', {
                'rule': {'kind': 'minimum_cover', 'minimum': 1},
                'scope': {'service_id': srv_other, 'assignment_type_id': other_type},
                'severity': 'mandatory', 'exception_allowed': False,
            }))
            extra_policies.append((f'Unrelated cap {i}', 'maximum_participants', {
                'rule': {'kind': 'maximum_participants', 'maximum': 2},
                'scope': {'service_id': srv_other, 'assignment_type_id': other_type},
                'severity': 'mandatory', 'exception_allowed': False,
            }))
            extra_policies.append((f'Unrelated workload {i}', 'max_duties', {
                'rule': {'kind': 'max_duties', 'maximum': 2, 'window': 'week'},
                'scope': {'service_id': srv_other},
                'severity': 'mandatory', 'exception_allowed': False,
            }))
        db.add_all(
            m.Policy(
                id=str(uuid4()), department_id=dept.id, name=name, kind=kind,
                definition=defn, status='active', owner='Synthetic policy owner',
                source='Constructed synthetic fixture', created_by=coord, approved_by=approver,
                starts_on=date(2020, 1, 1),
            )
            for name, kind, defn in extra_policies
        )
        org.input_revision += 1
        sup_typ = db.get(m.AssignmentType, supervised_type)
        plain_typ = db.get(m.AssignmentType, plain_type)
        other_typ = db.get(m.AssignmentType, other_type)
        sup_snap = record(sup_typ)
        plain_snap = record(plain_typ)
        other_snap = record(other_typ)

        target_plain_id = target_sup_id = target_replace_id = target_replace_asgn = None
        for d in range(10):
            on = first + timedelta(days=d)
            s_start = datetime(on.year, on.month, on.day, 8, 0, tzinfo=UTC)
            s_end = datetime(on.year, on.month, on.day, 12, 0, tzinfo=UTC)
            p_shift = m.Shift(
                id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                type_revision=plain_typ.revision, type_snapshot=plain_snap,
                location_id=loc_a, start=s_start, end=s_end, attributes={},
            )
            db.add(p_shift)
            db.flush()
            db.add(m.ShiftService(shift_id=p_shift.id, service_id=srv_a))
            if on == date(2027, 5, 5):
                target_plain_id = p_shift.id
            elif on == date(2027, 5, 6):
                target_replace_id = p_shift.id
                a_rep = m.Assignment(shift_id=p_shift.id, person_id=eligible_a[0],
                                     start=s_start, end=s_end, participation='staff')
                db.add(a_rep)
                db.flush()
                target_replace_asgn = a_rep.id
            elif d % 2 == 0:
                db.add(m.Assignment(shift_id=p_shift.id, person_id=eligible_a[d % 4],
                                    start=s_start, end=s_end, participation='staff'))

            sup_shift = m.Shift(
                id=str(uuid4()), workspace_id=w['id'], assignment_type_id=sup_typ.id,
                type_revision=sup_typ.revision, type_snapshot=sup_snap,
                location_id=loc_b, start=s_start, end=s_end, attributes={},
            )
            db.add(sup_shift)
            db.flush()
            db.add(m.ShiftService(shift_id=sup_shift.id, service_id=srv_a))
            if on == date(2027, 5, 5):
                target_sup_id = sup_shift.id
                db.add(m.Assignment(shift_id=sup_shift.id, person_id=supervisors[0],
                                    start=s_start, end=s_end, participation='supervisor'))

            # One unrelated clinic shift with an ineligible person having an existing duty
            o_shift = m.Shift(
                id=str(uuid4()), workspace_id=w['id'], assignment_type_id=other_typ.id,
                type_revision=other_typ.revision, type_snapshot=other_snap,
                location_id=loc_b, start=s_start + timedelta(hours=5), end=s_end + timedelta(hours=5),
                attributes={},
            )
            db.add(o_shift)
            db.flush()
            db.add(m.ShiftService(shift_id=o_shift.id, service_id=srv_other))
            if on == date(2027, 5, 5):
                db.add(m.Assignment(shift_id=o_shift.id, person_id=ineligible_a[3],
                                    start=o_shift.start, end=o_shift.end, participation='staff'))

        ws_row = db.get(m.Workspace, w['id'])
        ws_row.revision += 1
        ws_row.content_revision += 1

    ws_latest = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    return ws_latest, target_plain_id, target_sup_id, target_replace_id, target_replace_asgn, eligible_a, ineligible_a


def test_fill_options_shift_scoped_parity_with_closures_shapes_and_balance_goals(h, monkeypatch):
    """Optimized fill_options (closure-aware incremental balance goals, shift-scoped policy views,
    single-pass, reduced supervision_plan, and pure-ineligible fast path) must produce 100% exact
    JSON parity with the unfiltered reference while bounding evaluate/evaluate_goals/ranked_turns calls."""
    ws, plain_id, sup_id, replace_id, replace_asgn, eligible_a, ineligible_a = _seed_multi_clinic_draft(h)
    actor = _actor(h)
    staffing._STAFFING_INDEX_CACHE.clear()

    # Warm bundle on one shift
    with transaction(h.app.state.engine, write=False) as db:
        staffing.fill_options(db, actor, s.FillOptionsInput(
            workspace_id=ws['id'], expected_revision=ws['revision'], shift_id=replace_id))

    cases = [
        ('plain', s.FillOptionsInput(workspace_id=ws['id'], expected_revision=ws['revision'], shift_id=plain_id)),
        ('supervised', s.FillOptionsInput(workspace_id=ws['id'], expected_revision=ws['revision'], shift_id=sup_id)),
        ('replace', s.FillOptionsInput(workspace_id=ws['id'], expected_revision=ws['revision'],
                                       shift_id=replace_id, replace_assignment_id=replace_asgn)),
    ]

    orig_eval = staffing.evaluate
    orig_goals = fairness.evaluate_goals
    orig_ranked = ranked_turns.asks_for_ranked_turns

    def _wrap(fn, bucket, key):
        def _inner(*a, **kw):
            bucket[key] += 1
            return fn(*a, **kw)
        return _inner

    for label, inp in cases:
        counts = {'eval': 0, 'goals': 0, 'ranked': 0}

        with monkeypatch.context() as mp:
            mp.setattr(staffing, 'evaluate', _wrap(orig_eval, counts, 'eval'))
            mp.setattr(fairness, 'evaluate_goals', _wrap(orig_goals, counts, 'goals'))
            mp.setattr(ranked_turns, 'asks_for_ranked_turns', _wrap(orig_ranked, counts, 'ranked'))
            with transaction(h.app.state.engine, write=False) as db:
                fast_res = _strip_volatile(staffing.fill_options(db, actor, inp))

        # Reference: disable shift policy scoping, incremental balance goals, and staffing bundle cache.
        ref_counts = {'eval': 0, 'goals': 0, 'ranked': 0}

        with monkeypatch.context() as mp:
            mp.setattr(staffing, 'evaluate', _wrap(orig_eval, ref_counts, 'eval'))
            mp.setattr(fairness, 'evaluate_goals', _wrap(orig_goals, ref_counts, 'goals'))
            mp.setattr(ranked_turns, 'asks_for_ranked_turns', _wrap(orig_ranked, ref_counts, 'ranked'))
            mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
            mp.setattr(staffing, '_staffing_index_key', lambda *a, **kw: (None, None))
            mp.setattr(staffing, '_shift_policy_scope', lambda *a, **kw: None)
            mp.setattr(staffing, '_prepare_incremental_balance_goals', lambda *a, **kw: None)
            with transaction(h.app.state.engine, write=False) as db:
                ref_res = _strip_volatile(staffing.fill_options(db, actor, inp))

        assert fast_res == ref_res, f'Parity mismatch on {label}'
        # Closure-aware incremental balance goals eliminate all evaluate_goals calls on warm fill_options.
        assert counts['goals'] == 0 and ref_counts['goals'] > 0, (
            f'{label}: expected 0 fast goals vs >0 ref goals, got fast={counts} ref={ref_counts}'
        )
        # Identity-bound ranked-turns flag keeps asks_for_ranked_turns far below full policy scans.
        assert counts['ranked'] * 3 < ref_counts['ranked'], (
            f'{label}: expected much smaller asks_for_ranked_turns count vs ref, got fast={counts} ref={ref_counts}'
        )
        # Pure-ineligible fast path + single-pass cut evaluate calls well below the unoptimized path.
        assert counts['eval'] < ref_counts['eval'], (
            f'{label}: expected fewer evaluate calls than reference, got fast={counts} ref={ref_counts}'
        )
        if label != 'supervised':
            assert counts['eval'] <= len(fast_res['candidates']), f'{label}: too many evaluate calls: {counts}'
        # Stored advisory restriction on ineligible_a[1] must remain mandatory (Hard Invariant #1, no silent drop).
        adv_row = next(r for r in fast_res['candidates'] if r['person_id'] == ineligible_a[1])
        assert any(f['code'] == 'RESTRICTION' and f['severity'] == 'error' for f in adv_row['findings'])


def test_planner_why_warm_validation_and_base_score_cache_parity_and_invalidation(h, monkeypatch):
    """Warm prepare_why/why reuses validated check and base_score without re-running _current_validation,
    matches cold uncached JSON exactly, and invalidates immediately if workspace.validation changes."""
    ws, plain_id, sup_id, replace_id, _, _, _ = _seed_multi_clinic_draft(h)
    actor = _actor(h)
    staffing._WHY_SOURCE_CACHE.clear()
    staffing._WHY_RESULT_CACHE.clear()

    # Cold request warms _WHY_SOURCE_CACHE (including validation_cache, base_index, and base_score_cache)
    warm_inp = s.WhyInput(workspace_id=ws['id'], expected_revision=ws['revision'], shift_ids=[replace_id])
    with transaction(h.app.state.engine, write=False) as db:
        src, opts = staffing.prepare_why(db, actor, warm_inp)
    staffing.why(src, opts, warm_inp)

    # Warm request on a FRESH shift (misses _WHY_RESULT_CACHE, hits validation_cache + base_score_cache)
    fresh_inp = s.WhyInput(workspace_id=ws['id'], expected_revision=ws['revision'], shift_ids=[plain_id])
    cv_calls = []
    orig_cv = staffing._current_validation

    def counted_cv(*a, **kw):
        cv_calls.append(1)
        return orig_cv(*a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_current_validation', counted_cv)
        with transaction(h.app.state.engine, write=False) as db:
            src_warm, opts_warm = staffing.prepare_why(db, actor, fresh_inp)
        warm_res = _strip_volatile(staffing.why(src_warm, opts_warm, fresh_inp))

    assert cv_calls == [], f'Warm prepare_why re-ran _current_validation ({len(cv_calls)}x)'

    # Cold uncached reference must match 100% exactly
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_WHY_SOURCE_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_WHY_RESULT_CACHE', staffing.OrderedDict())
        with transaction(h.app.state.engine, write=False) as db:
            src_cold, opts_cold = staffing.prepare_why(db, actor, fresh_inp)
        cold_res = _strip_volatile(staffing.why(src_cold, opts_cold, fresh_inp))

    assert warm_res == cold_res

    # Mutating workspace.validation in DB without changing workspace.revision MUST invalidate validation_cache
    with transaction(h.app.state.engine, write=True) as db:
        ws_row = db.get(m.Workspace, ws['id'])
        ws_row.validation = {**ws_row.validation, 'evaluated_at': '2099-01-01T00:00:00+00:00'}

    cv_after = []
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_current_validation', lambda *a, **kw: (cv_after.append(1), orig_cv(*a, **kw))[1])
        with transaction(h.app.state.engine, write=False) as db:
            src_inv, opts_inv = staffing.prepare_why(db, actor, fresh_inp)
        inv_res = _strip_volatile(staffing.why(src_inv, opts_inv, fresh_inp))

    assert len(cv_after) == 1, 'Expected validation_cache invalidation when workspace.validation changed'
    assert inv_res == cold_res


def test_candidate_evidence_new_candidate_findings_scheduled_fast_path_preserves_maximum_participants():
    """The scheduled-insensitive fast path in new_candidate_findings skips unchanged coverage gaps
    while never suppressing worsening MAXIMUM_PARTICIPANTS, SUPERVISOR_CAPACITY, or deeper gaps."""
    gap_before = {
        'code': 'SCOPED_COVERAGE_GAP', 'severity': 'error', 'rule_id': 'r1', 'shift_id': 's1',
        'person_id': None, 'start': '2027-05-05T08:00:00+00:00', 'end': '2027-05-05T12:00:00+00:00',
        'detail': {'required': 1, 'available': 0, 'scheduled': 0},
    }
    gap_after_same = {**gap_before, 'detail': {'required': 1, 'available': 0, 'scheduled': 1}}
    assert candidate_evidence.new_candidate_findings(
        {'findings': [gap_before], '_plain_findings': True},
        {'findings': [gap_after_same], '_plain_findings': True},
    ) == []

    gap_after_worse = {**gap_before, 'detail': {'required': 2, 'available': 0, 'scheduled': 1}}
    assert len(candidate_evidence.new_candidate_findings(
        {'findings': [gap_before], '_plain_findings': True},
        {'findings': [gap_after_worse], '_plain_findings': True},
    )) == 1

    cap_before = {
        'code': 'MAXIMUM_PARTICIPANTS', 'severity': 'error', 'rule_id': 'r2', 'shift_id': 's1',
        'person_id': None, 'start': '2027-05-05T08:00:00+00:00', 'end': '2027-05-05T12:00:00+00:00',
        'detail': {'maximum': 2, 'scheduled': 2},
    }
    cap_after_worse = {**cap_before, 'detail': {'maximum': 2, 'scheduled': 3}}
    assert len(candidate_evidence.new_candidate_findings(
        {'findings': [cap_before], '_plain_findings': True},
        {'findings': [cap_after_worse], '_plain_findings': True},
    )) == 1


def test_ranked_goals_reuses_snapshot_flag_without_mutating_snapshot(monkeypatch):
    """ranked_goals honors `_has_ranked_turns` bound by list identity and never mutates caller data."""
    policies = [{'status': 'active', 'active': True, 'definition': {'rule': {'kind': 'min_rest', 'hours': 11}}}]
    data = {'policies': policies, '_has_ranked_turns': (policies, False)}
    before_keys = set(data.keys())

    called = []
    orig = ranked_turns.asks_for_ranked_turns
    monkeypatch.setattr(ranked_turns, 'asks_for_ranked_turns', lambda p: (called.append(p), orig(p))[1])

    assert ranked_turns.ranked_goals(data) == []
    assert called == []
    assert set(data.keys()) == before_keys

    # Replacing `policies` with a different list invalidates the identity-bound flag immediately.
    other_policies = list(policies)
    data2 = {'policies': other_policies, '_has_ranked_turns': (policies, False)}
    assert ranked_turns.ranked_goals(data2) == []
    assert len(called) == 1


def _fill_fast_vs_ref(h, monkeypatch, actor, inp):
    """Run fill_options with shift-scoped fast paths enabled vs disabled (unfiltered reference)."""
    staffing._STAFFING_INDEX_CACHE.clear()
    with transaction(h.app.state.engine, write=False) as db:
        fast_res = _strip_volatile(staffing.fill_options(db, actor, inp))
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_STAFFING_INDEX_CACHE', staffing.OrderedDict())
        mp.setattr(staffing, '_staffing_index_key', lambda *a, **kw: (None, None))
        mp.setattr(staffing, '_shift_policy_scope', lambda *a, **kw: None)
        mp.setattr(staffing, '_prepare_incremental_balance_goals', lambda *a, **kw: None)
        with transaction(h.app.state.engine, write=False) as db:
            ref_res = _strip_volatile(staffing.fill_options(db, actor, inp))
    return fast_res, ref_res


def _check_people_fast_vs_ref(monkeypatch, source, shift, replaced, candidates, **kwargs):
    """Run check_people with shift-scoped fast paths enabled vs disabled (unfiltered reference)."""
    fast_rows, _ = staffing.check_people(source, shift, replaced, candidates, **kwargs)
    with monkeypatch.context() as mp:
        mp.setattr(staffing, '_shift_policy_scope', lambda *a, **kw: None)
        mp.setattr(staffing, '_prepare_incremental_balance_goals', lambda *a, **kw: None)
        ref_rows, _ = staffing.check_people(source, shift, replaced, candidates, **kwargs)
    return fast_rows, ref_rows


def test_fast_ineligible_preserves_mandatory_min_rest_with_external_commitment(h, monkeypatch):
    """P0-1 regression: unqualified candidate with mine==[] and a nearby external_commitment must
    still receive mandatory MIN_REST alongside NOT_ELIGIBLE (Hard Invariant #1)."""
    ws, plain_id, _, _, _, _, ineligible_a = _seed_multi_clinic_draft(h)
    ext_pid = ineligible_a[5]
    # Shift plain_id is 2027-05-05 08:00-12:00 UTC; place external_commitment ending 3h earlier.
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        db.add(m.Availability(
            person_id=ext_pid, department_id=dept.id, kind='external_commitment',
            start=datetime(2027, 5, 5, 1, 0, tzinfo=UTC),
            end=datetime(2027, 5, 5, 5, 0, tzinfo=UTC),
            private_reason='', recorded_by=h.seed['identities']['coordinator'],
        ))
        org = db.get(m.Organisation, dept.organisation_id)
        org.input_revision += 1
        org.availability_revision += 1

    inp = s.FillOptionsInput(workspace_id=ws['id'], expected_revision=ws['revision'], shift_id=plain_id)
    fast_res, ref_res = _fill_fast_vs_ref(h, monkeypatch, _actor(h), inp)
    assert fast_res == ref_res

    cand = next(r for r in fast_res['candidates'] if r['person_id'] == ext_pid)
    codes = {(f['code'], f['severity']) for f in cand['findings']}
    assert ('ELIGIBILITY_MISSING', 'error') in codes
    assert ('MIN_REST', 'error') in codes


def test_concurrent_team_lead_requirement_parity_over_max_preexisting_and_supervision(h, monkeypatch):
    """P0-2 regression: mandatory team_lead_requirement(count_scope='concurrent_duties') keeps
    overlapping peer shifts across over-max handover, pre-existing LEAD_GAP, and supervision_plan."""
    srv_a = h.seed['services'][0]
    srv_other = h.configure('services', {'name': 'Synthetic Clinic ConcOther', 'starts_on': '2020-01-01'})['record']['id']
    loc_a = h.seed['locations'][0]
    loc_b = h.seed['locations'][1]

    plain_type = h.configure('assignment_types', {
        'name': 'Synthetic concurrent plain',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]},
    })['record']['id']
    sup_type = h.configure('assignment_types', {
        'name': 'Synthetic concurrent supervised',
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

    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        base_cat = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0]))
        extra = [m.Person(organisation_id=dept.organisation_id, display_name=f'Conc Staff {i:02d}') for i in range(6)]
        db.add_all(extra)
        db.flush()
        db.add_all(m.Membership(person_id=p.id, category_id=base_cat, department_id=dept.id,
                                starts_on=date(2020, 1, 1)) for p in extra)
        people = list(h.seed['people']) + [p.id for p in extra]
        existing_elig = set(db.execute(select(m.Eligibility.person_id, m.Eligibility.service_id).where(
            m.Eligibility.department_id == dept.id, m.Eligibility.withdrawn.is_(False))))
        db.add_all(m.Eligibility(person_id=p, service_id=srv_a, department_id=dept.id, starts_on=date(2020, 1, 1))
                   for p in people if (p, srv_a) not in existing_elig)
        sup_pid, trainee_pid = people[0], people[1]
        lead_peer_pid, cand_lead_pid, healthy_pid = people[2], people[3], people[4]
        db.add(m.CapabilityGrant(person_id=sup_pid, capability_id=h.seed['supervisor_capability'],
                                 department_id=dept.id, granted_by=h.seed['identities']['admin'],
                                 evidence='Synthetic supervisor', starts_on=date(2020, 1, 1)))
        db.add(m.Membership(person_id=trainee_pid, category_id=h.seed['trainee_category'],
                            department_id=dept.id, starts_on=date(2020, 1, 1)))
        org = db.get(m.Organisation, dept.organisation_id)
        org.input_revision += 1

    # Unrelated shape rule on srv_other forces cross_session_covered_rules=True while shift-local scope runs.
    h.policy({'kind': 'duty_alternation', 'alternation_unit': 'day'}, {'service_id': srv_other}, severity='advisory')
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        org = db.get(m.Organisation, dept.organisation_id)
        db.add(m.Policy(
            id=str(uuid4()), department_id=dept.id, name='Concurrent team lead requirement',
            kind='team_lead_requirement', status='active', owner='Synthetic policy owner',
            source='Constructed synthetic fixture',
            created_by=h.seed['identities']['coordinator'], approved_by=h.seed['identities']['approver'],
            starts_on=date(2020, 1, 1),
            definition={
                'rule': {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1,
                         'continuity': 'continuous', 'count_scope': 'concurrent_duties'},
                'scope': {'service_id': srv_a},
                'severity': 'mandatory',
                'exception_allowed': False,
            },
        ))
        org.input_revision += 1

    first = date(2027, 6, 1)
    w = h.workspace('Concurrent lead parity', first.isoformat(), (first + timedelta(days=7)).isoformat())
    with transaction(h.app.state.engine, write=True) as db:
        plain_typ = db.get(m.AssignmentType, plain_type)
        sup_typ = db.get(m.AssignmentType, sup_type)
        plain_snap, sup_snap = record(plain_typ), record(sup_typ)

        # Day 1: over-max concurrent lead on handover (s_conc has lead_peer_pid as lead; s1 hands over team_lead=True)
        d1_s, d1_e = datetime(2027, 6, 2, 8, 0, tzinfo=UTC), datetime(2027, 6, 2, 12, 0, tzinfo=UTC)
        s1_over = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                          type_revision=plain_typ.revision, type_snapshot=plain_snap,
                          location_id=loc_a, start=d1_s, end=d1_e, attributes={})
        s1_conc = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                          type_revision=plain_typ.revision, type_snapshot=plain_snap,
                          location_id=loc_b, start=d1_s, end=d1_e, attributes={})
        # Day 2: pre-existing concurrent LEAD_GAP (neither shift has a lead yet)
        d2_s, d2_e = datetime(2027, 6, 3, 8, 0, tzinfo=UTC), datetime(2027, 6, 3, 12, 0, tzinfo=UTC)
        s2_gap = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                         type_revision=plain_typ.revision, type_snapshot=plain_snap,
                         location_id=loc_a, start=d2_s, end=d2_e, attributes={})
        s2_peer = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                          type_revision=plain_typ.revision, type_snapshot=plain_snap,
                          location_id=loc_b, start=d2_s, end=d2_e, attributes={})
        # Day 3: supervised s3_sup with supervisor, overlapping s3_conc that ALREADY satisfies concurrent lead
        d3_s, d3_e = datetime(2027, 6, 4, 8, 0, tzinfo=UTC), datetime(2027, 6, 4, 12, 0, tzinfo=UTC)
        s3_sup = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=sup_typ.id,
                         type_revision=sup_typ.revision, type_snapshot=sup_snap,
                         location_id=loc_a, start=d3_s, end=d3_e, attributes={})
        s3_conc = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                          type_revision=plain_typ.revision, type_snapshot=plain_snap,
                          location_id=loc_b, start=d3_s, end=d3_e, attributes={})

        db.add_all([s1_over, s1_conc, s2_gap, s2_peer, s3_sup, s3_conc])
        db.flush()
        for sh in (s1_over, s1_conc, s2_gap, s2_peer, s3_sup, s3_conc):
            db.add(m.ShiftService(shift_id=sh.id, service_id=srv_a))
        db.add(m.Assignment(shift_id=s1_conc.id, person_id=lead_peer_pid, start=d1_s, end=d1_e,
                            participation='staff', team_lead=True))
        db.add(m.Assignment(shift_id=s3_sup.id, person_id=sup_pid, start=d3_s, end=d3_e,
                            participation='supervisor'))
        db.add(m.Assignment(shift_id=s3_conc.id, person_id=lead_peer_pid, start=d3_s, end=d3_e,
                            participation='staff', team_lead=True))
        ws_row = db.get(m.Workspace, w['id'])
        ws_row.revision += 1
        ws_row.content_revision += 1
        ids = (s1_over.id, s2_gap.id, s3_sup.id)

    ws_latest = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    actor = _actor(h)
    s1_over_id, s2_gap_id, s3_sup_id = ids

    # (a) Published handover with holds={'team_lead': True}: must block on over-max concurrent LEAD_GAP
    with transaction(h.app.state.engine, write=False) as db:
        ws_db = db.get(m.Workspace, ws_latest['id'])
        source, shift_over, _, _ = staffing._fill_options_scope(
            db, ws_db, s.FillOptionsInput(workspace_id=ws_latest['id'],
                                          expected_revision=ws_latest['revision'], shift_id=s1_over_id))
    fast_over, ref_over = _check_people_fast_vs_ref(
        monkeypatch, source, shift_over, None, [cand_lead_pid],
        own_role=True, holds={'team_lead': True, 'trainee_ids': []},
    )
    assert fast_over == ref_over
    assert fast_over[0]['status'] == 'blocked'
    assert fast_over[0]['fills'] is False
    assert any(f['code'] == 'LEAD_GAP' and f['severity'] == 'error'
               and 'more team leads than allowed' in f['message']
               for f in fast_over[0]['findings'])

    # (b) Pre-existing concurrent LEAD_GAP: healthy non-lead candidate must stay ok, not falsely blocked
    inp_gap = s.FillOptionsInput(workspace_id=ws_latest['id'], expected_revision=ws_latest['revision'], shift_id=s2_gap_id)
    fast_gap, ref_gap = _fill_fast_vs_ref(h, monkeypatch, actor, inp_gap)
    assert fast_gap == ref_gap
    row_gap = next(r for r in fast_gap['candidates'] if r['person_id'] == healthy_pid)
    assert row_gap['status'] == 'ok' and row_gap['fills'] is True and row_gap['findings'] == []

    # (c) Supervised shift where overlapping s3_conc satisfies concurrent lead: trainee must be ok, fills=True
    inp_sup = s.FillOptionsInput(workspace_id=ws_latest['id'], expected_revision=ws_latest['revision'], shift_id=s3_sup_id)
    fast_sup, ref_sup = _fill_fast_vs_ref(h, monkeypatch, actor, inp_sup)
    assert fast_sup == ref_sup
    row_sup = next(r for r in fast_sup['candidates'] if r['person_id'] == trainee_pid)
    assert row_sup['status'] == 'ok' and row_sup['fills'] is True


def test_resource_capacity_overlap_parity_plain_and_supervision(h, monkeypatch):
    """P0-2 regression: overlapping shifts exceeding location capacity=1 must keep peer shifts so
    baseline/trial stay symmetric on plain shifts and supervision_plan surfaces SESSION_FINDINGS_REMAIN."""
    srv_a = h.seed['services'][0]
    srv_other = h.configure('services', {'name': 'Synthetic Clinic CapOther', 'starts_on': '2020-01-01'})['record']['id']
    with transaction(h.app.state.engine, write=False) as db:
        loc_type_id = db.get(m.Location, h.seed['locations'][0]).location_type_id
    tight_loc = h.configure('locations', {
        'name': 'Synthetic Single-Room Cap1', 'location_type_id': loc_type_id,
        'capacity': 1, 'starts_on': '2020-01-01',
    })['record']['id']

    plain_type = h.configure('assignment_types', {
        'name': 'Synthetic cap plain',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]},
    })['record']['id']
    sup_type = h.configure('assignment_types', {
        'name': 'Synthetic cap supervised',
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

    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        base_cat = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0]))
        extra = [m.Person(organisation_id=dept.organisation_id, display_name=f'Cap Staff {i:02d}') for i in range(4)]
        db.add_all(extra)
        db.flush()
        db.add_all(m.Membership(person_id=p.id, category_id=base_cat, department_id=dept.id,
                                starts_on=date(2020, 1, 1)) for p in extra)
        people = list(h.seed['people']) + [p.id for p in extra]
        existing_elig = set(db.execute(select(m.Eligibility.person_id, m.Eligibility.service_id).where(
            m.Eligibility.department_id == dept.id, m.Eligibility.withdrawn.is_(False))))
        db.add_all(m.Eligibility(person_id=p, service_id=srv_a, department_id=dept.id, starts_on=date(2020, 1, 1))
                   for p in people if (p, srv_a) not in existing_elig)
        sup_pid, trainee_pid, healthy_pid = people[0], people[1], people[2]
        db.add(m.CapabilityGrant(person_id=sup_pid, capability_id=h.seed['supervisor_capability'],
                                 department_id=dept.id, granted_by=h.seed['identities']['admin'],
                                 evidence='Synthetic supervisor', starts_on=date(2020, 1, 1)))
        db.add(m.Membership(person_id=trainee_pid, category_id=h.seed['trainee_category'],
                            department_id=dept.id, starts_on=date(2020, 1, 1)))
        org = db.get(m.Organisation, dept.organisation_id)
        org.input_revision += 1

    h.policy({'kind': 'duty_alternation', 'alternation_unit': 'day'}, {'service_id': srv_other}, severity='advisory')

    first = date(2027, 7, 1)
    w = h.workspace('Resource capacity parity', first.isoformat(), (first + timedelta(days=7)).isoformat())
    with transaction(h.app.state.engine, write=True) as db:
        plain_typ = db.get(m.AssignmentType, plain_type)
        sup_typ = db.get(m.AssignmentType, sup_type)
        plain_snap, sup_snap = record(plain_typ), record(sup_typ)

        # Day 1: two overlapping plain shifts at capacity=1 location
        d1_s, d1_e = datetime(2027, 7, 2, 8, 0, tzinfo=UTC), datetime(2027, 7, 2, 12, 0, tzinfo=UTC)
        p1 = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                     type_revision=plain_typ.revision, type_snapshot=plain_snap,
                     location_id=tight_loc, start=d1_s, end=d1_e, attributes={})
        p2 = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                     type_revision=plain_typ.revision, type_snapshot=plain_snap,
                     location_id=tight_loc, start=d1_s, end=d1_e, attributes={})
        # Day 2: overlapping supervised shift + peer shift at capacity=1 location
        d2_s, d2_e = datetime(2027, 7, 3, 8, 0, tzinfo=UTC), datetime(2027, 7, 3, 12, 0, tzinfo=UTC)
        s1 = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=sup_typ.id,
                     type_revision=sup_typ.revision, type_snapshot=sup_snap,
                     location_id=tight_loc, start=d2_s, end=d2_e, attributes={})
        s2 = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                     type_revision=plain_typ.revision, type_snapshot=plain_snap,
                     location_id=tight_loc, start=d2_s, end=d2_e, attributes={})
        db.add_all([p1, p2, s1, s2])
        db.flush()
        for sh in (p1, p2, s1, s2):
            db.add(m.ShiftService(shift_id=sh.id, service_id=srv_a))
        db.add(m.Assignment(shift_id=s1.id, person_id=sup_pid, start=d2_s, end=d2_e, participation='supervisor'))
        ws_row = db.get(m.Workspace, w['id'])
        ws_row.revision += 1
        ws_row.content_revision += 1
        p1_id, s1_id = p1.id, s1.id

    ws_latest = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    actor = _actor(h)

    # (a) Plain shift: pre-existing RESOURCE_CAPACITY must NOT cause a false blocker on healthy candidate
    fast_p, ref_p = _fill_fast_vs_ref(h, monkeypatch, actor, s.FillOptionsInput(
        workspace_id=ws_latest['id'], expected_revision=ws_latest['revision'], shift_id=p1_id))
    assert fast_p == ref_p
    row_p = next(r for r in fast_p['candidates'] if r['person_id'] == healthy_pid)
    assert row_p['status'] == 'ok' and row_p['fills'] is True and row_p['findings'] == []

    # (b) Supervised shift: remaining RESOURCE_CAPACITY must produce status=warn, fills=False, SESSION_FINDINGS_REMAIN
    fast_s, ref_s = _fill_fast_vs_ref(h, monkeypatch, actor, s.FillOptionsInput(
        workspace_id=ws_latest['id'], expected_revision=ws_latest['revision'], shift_id=s1_id))
    assert fast_s == ref_s
    row_s = next(r for r in fast_s['candidates'] if r['person_id'] == trainee_pid)
    assert row_s['status'] == 'warn' and row_s['fills'] is False
    assert any(f['code'] == 'SESSION_FINDINGS_REMAIN' for f in row_s['findings'])


def test_together_apart_day_level_parity_no_false_work_apart(h, monkeypatch):
    """P0-2 regression: together_apart(level='day') across overlapping shifts must not trigger a
    false WORK_APART warning on an unrelated candidate via can_single_pass."""
    srv_a = h.seed['services'][0]
    loc_a = h.seed['locations'][0]
    loc_b = h.seed['locations'][1]
    plain_type = h.configure('assignment_types', {
        'name': 'Synthetic apart plain',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]},
    })['record']['id']

    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        base_cat = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0]))
        extra = [m.Person(organisation_id=dept.organisation_id, display_name=f'Apart Staff {i:02d}') for i in range(4)]
        db.add_all(extra)
        db.flush()
        db.add_all(m.Membership(person_id=p.id, category_id=base_cat, department_id=dept.id,
                                starts_on=date(2020, 1, 1)) for p in extra)
        people = list(h.seed['people']) + [p.id for p in extra]
        existing_elig = set(db.execute(select(m.Eligibility.person_id, m.Eligibility.service_id).where(
            m.Eligibility.department_id == dept.id, m.Eligibility.withdrawn.is_(False))))
        db.add_all(m.Eligibility(person_id=p, service_id=srv_a, department_id=dept.id, starts_on=date(2020, 1, 1))
                   for p in people if (p, srv_a) not in existing_elig)
        p_a, p_b, p_unrelated = people[0], people[1], people[2]
        org = db.get(m.Organisation, dept.organisation_id)
        org.input_revision += 1

    h.policy({'kind': 'together_apart', 'mode': 'apart', 'level': 'day', 'person_ids': [p_a, p_b]},
             severity='advisory')

    first = date(2027, 8, 1)
    w = h.workspace('Together apart parity', first.isoformat(), (first + timedelta(days=7)).isoformat())
    with transaction(h.app.state.engine, write=True) as db:
        plain_typ = db.get(m.AssignmentType, plain_type)
        plain_snap = record(plain_typ)
        d_s, d_e = datetime(2027, 8, 2, 8, 0, tzinfo=UTC), datetime(2027, 8, 2, 12, 0, tzinfo=UTC)
        s1 = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                     type_revision=plain_typ.revision, type_snapshot=plain_snap,
                     location_id=loc_a, start=d_s, end=d_e, attributes={})
        s2 = m.Shift(id=str(uuid4()), workspace_id=w['id'], assignment_type_id=plain_typ.id,
                     type_revision=plain_typ.revision, type_snapshot=plain_snap,
                     location_id=loc_b, start=d_s, end=d_e, attributes={})
        db.add_all([s1, s2])
        db.flush()
        for sh in (s1, s2):
            db.add(m.ShiftService(shift_id=sh.id, service_id=srv_a))
        db.add(m.Assignment(shift_id=s1.id, person_id=p_a, start=d_s, end=d_e, participation='staff'))
        db.add(m.Assignment(shift_id=s2.id, person_id=p_b, start=d_s, end=d_e, participation='staff'))
        ws_row = db.get(m.Workspace, w['id'])
        ws_row.revision += 1
        ws_row.content_revision += 1
        s1_id = s1.id

    ws_latest = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    fast_res, ref_res = _fill_fast_vs_ref(h, monkeypatch, _actor(h), s.FillOptionsInput(
        workspace_id=ws_latest['id'], expected_revision=ws_latest['revision'], shift_id=s1_id))
    assert fast_res == ref_res
    row = next(r for r in fast_res['candidates'] if r['person_id'] == p_unrelated)
    assert row['status'] == 'ok' and row['findings'] == []
