"""Area 8: Opt-in configurable absence closure policy, structured closure provenance,
policy-gated automatic closure with full pre-publication reversibility, and configurable
workload-target exclusion for closed sessions.
"""
import json
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.contracts.rule_catalogue import V2_CATALOGUE_BY_ID
from packages.domain import fairness as domain_fairness
from packages.domain.recurrence import automatic_closure_candidates
from packages.domain.schedule_export import presence_rows
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.conftest import TEST_ZONE
from tests.test_closure_proposal import PRIVATE, REASON, away_all_week, changes, series
from tests.test_event_calendar import event_row
from tests.test_series_reconciliation import materialise


def _zero_min_type(h):
    """Create a synthetic duty type with minimum=0 so mandatory staffing does not block auto-closure."""
    return h.configure('assignment_types', {
        'name': 'Synthetic optional clinic ' + str(uuid.uuid4())[:6],
        'starts_on': '2020-01-01',
        'definition': {
            'allowed_location_type_ids': [h.seed['location_type']],
            'allowed_category_ids': [h.seed['category']],
            'requirements': [{'from_minute': 0, 'minimum': 0}],
        },
    })['record']['id']


def _series_with_type(h, name, weekday, people, service, *, type_id=None, start='08:00', end='12:00', **flags):
    from tests.test_series_overlap_api import reviewed
    return reviewed(h, s.SeriesInput(
        name=name,
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        assignment_type_id=type_id or h.seed['type'],
        location_id=h.seed['locations'][0],
        definition={
            'timezone': TEST_ZONE,
            'anchor': '2026-10-04',
            'days': [{'weekday': weekday, 'start_time': start, 'end_time': end}],
            'service_ids': [h.seed['services'][service]],
            'default_person_ids': people,
            'usual_assignees_fixed': True,
            **flags,
        },
    ).model_dump(mode='json'))


def _absence_policy(h, *, scope=None, starts_on='2020-01-01', ends_on=None, **rule_fields):
    rule = {'kind': 'absence_closure', **rule_fields}
    proposal = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic closure policy ' + str(uuid.uuid4())[:6],
        'owner': 'Test policy owner',
        'source': 'Synthetic absence closure policy fixture',
        'starts_on': starts_on,
        'ends_on': ends_on,
        'definition': {'rule': rule, 'scope': scope or {}, 'severity': 'mandatory'},
    })['record']
    return h.command('approver', 'policy.activate', {'reason': 'Activate synthetic closure policy'},
                     proposal['id'], proposal['revision'])['record']


def test_absence_closure_schema_and_v2_catalogue_authoring(h):
    # Contradictory settings (auto_close=True with allow_closure=False) are rejected.
    with pytest.raises(ValidationError, match='Automatic closure cannot be enabled'):
        s.AbsenceClosurePolicy(kind='absence_closure', allow_closure=False, auto_close=True)

    defaults = s.AbsenceClosurePolicy(kind='absence_closure')
    assert (defaults.allow_closure, defaults.auto_close,
            defaults.exclude_from_workload_targets, defaults.block_when_mandatory_cover_affected,
            defaults.mandatory_cover_block_scope) == (True, False, True, True, 'external_only')

    entry = V2_CATALOGUE_BY_ID['absence_closure']
    assert entry['authorable'] is True
    assert set(entry['line_settings']['absence_closure']) == {
        'allow_closure', 'auto_close', 'exclude_from_workload_targets', 'block_when_mandatory_cover_affected',
        'mandatory_cover_block_scope'
    }

    # Propose and activate via the v2 rule catalogue endpoint (scoped by where + effective dates).
    line_id = str(uuid.uuid4())
    proposed = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'absence_closure',
        'catalogue_version': 2,
        'on': True,
        'settings': {},
        'lines': [{
            'id': line_id,
            'where': {'match': 'all', 'conditions': [
                {'field': 'service_ids', 'op': 'any', 'values': [h.seed['services'][0]]},
            ]},
            'weekdays': [0],
            'starts_on': '2026-10-01',
            'ends_on': '2026-11-01',
            'numbers': {'apply': {'value': None, 'level': 'mandatory'}},
            'settings': {'absence_closure': {
                'allow_closure': True,
                'auto_close': True,
                'exclude_from_workload_targets': False,
                'block_when_mandatory_cover_affected': True,
            }},
        }],
        'reason': 'Configure opt-in absence closure policy for clinic 0',
    })['record']
    activated = h.command('approver', 'policy.activate', {'reason': 'Approve closure policy'},
                          proposed['id'], proposed['revision'])['record']
    assert activated['status'] == 'active'
    assert activated['definition']['rule']['id'] == 'absence_closure'


def test_allow_closure_false_blocks_manual_cancel_and_marks_proposal_non_closable(h):
    one, two, _ = h.seed['people']
    svc0, svc1 = h.seed['services'][0], h.seed['services'][1]
    deny_policy = _absence_policy(
        h,
        scope={'service_ids': [svc0]},
        starts_on='2026-10-01',
        ends_on='2026-11-01',
        allow_closure=False,
        auto_close=False,
    )
    t_mon = series(h, 'Protected Monday clinic', 0, [one], 0)
    t_tue = series(h, 'Closable Tuesday clinic', 1, [two], 1)
    away_all_week(h, one)
    away_all_week(h, two)
    w = materialise(h, t_mon, h.workspace())
    w = materialise(h, t_tue, w)

    proposal = h.get('coordinator', f"/api/workspaces/{w['id']}/closure-proposal")
    by_day = {row['start'].split('T')[0]: row for row in proposal['sessions']}
    monday, tuesday = by_day['2026-10-05'], by_day['2026-10-06']

    assert monday['closure_allowed'] is False
    assert monday['selected'] is False
    assert monday['auto_close_eligible'] is False
    assert monday['closure_policy_id'] == deny_policy['id']
    assert tuesday['closure_allowed'] is True

    # Manual shift.action cancel on the disallowed session is refused with 409.
    refused = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'],
        'shift_ids': [monday['shift_id']],
        'action': 'cancel',
        'reason': REASON,
    }, revision=w['revision'], status=409)
    assert refused['error']['code'] == 'CLOSURE_DISALLOWED_BY_POLICY'

    # The other clinic (not matched by deny_policy) still closes cleanly.
    closed = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'],
        'shift_ids': [tuesday['shift_id']],
        'action': 'cancel',
        'reason': REASON,
    }, revision=w['revision'])
    shifts = {row['id']: row for row in h.detail(closed['workspace'])['shifts']}
    assert shifts[monday['shift_id']]['cancelled'] is False
    assert shifts[tuesday['shift_id']]['cancelled'] is True


def test_persisted_closure_source_absences_for_availability_rotation_event_and_reopen_undo_redo(h):
    one, two, three = h.seed['people']
    # 1. Availability (recorded leave with private_reason that must never leak).
    leave = h.command('coordinator', 'availability.record', {
        'person_id': one, 'kind': 'recorded_leave',
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00',
        'leave_type': 'Annual leave', 'private_reason': PRIVATE,
    })['record']
    # 2. External away rotation for person two.
    from tests.test_alpha_calendar import programme
    prog, _, cohort = programme(h)
    h.configure('programme_memberships', {
        'person_id': two, 'programme_id': prog['id'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01',
    }, role='admin')
    rot = h.configure('rotations', {
        'person_id': two,
        'cohort_id': cohort['id'],
        'service_id': h.seed['services'][0],
        'department_available': False,
        'starts_on': '2026-10-04',
        'ends_on': '2026-10-11',
    }, role='coordinator')['record']
    rot_id = rot['id']
    # 3. Blocking protected-time training event for person three (uses event_row helper).
    evt = event_row(h, settings={'blocks_duties': True, 'attendance': 'expected'},
                    start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00')
    # event_row targets people[0] by default; check which person it targets:
    t_mon = series(h, 'Leave Monday', 0, [one], 0)
    t_tue = series(h, 'Rotation Tuesday', 1, [two], 0)
    t_wed = series(h, 'Event Wednesday', 2, [one], 0)
    w = materialise(h, t_mon, h.workspace())
    w = materialise(h, t_tue, w)
    # Create Wednesday event on a date outside person one's leave? Actually person one is on leave Oct 4-11;
    # let's test event source_kind on person three cleanly by putting event on person three or removing leave on Wed.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Availability, leave['id']).end = aware('2026-10-06T00:00:00+02:00')
    w = materialise(h, t_wed, w)

    proposal = h.get('coordinator', f"/api/workspaces/{w['id']}/closure-proposal")
    by_day = {row['start'].split('T')[0]: row for row in proposal['sessions']}
    assert set(by_day) == {'2026-10-05', '2026-10-06', '2026-10-07'}
    assert PRIVATE not in json.dumps(proposal)

    mon_id = by_day['2026-10-05']['shift_id']
    tue_id = by_day['2026-10-06']['shift_id']
    wed_id = by_day['2026-10-07']['shift_id']

    # Apply manual closure via shift.action cancel.
    applied = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'],
        'shift_ids': [mon_id, tue_id, wed_id],
        'action': 'cancel',
        'reason': REASON,
    }, revision=h.detail(w)['workspace']['revision'])
    w = applied['workspace']

    # Verify structured closure_source_absences persisted on Shift rows and exposed on workspace detail.
    shifts = {row['id']: row for row in h.detail(w)['shifts']}
    mon_sources = shifts[mon_id]['closure_source_absences']
    tue_sources = shifts[tue_id]['closure_source_absences']
    wed_sources = shifts[wed_id]['closure_source_absences']

    assert len(mon_sources) == 1
    assert mon_sources[0]['person_id'] == one
    assert mon_sources[0]['source_kind'] == 'availability'
    assert mon_sources[0]['source_id'] == leave['id']
    assert mon_sources[0]['codes'] == ['UNAVAILABLE']
    assert mon_sources[0]['starts_at'] and mon_sources[0]['ends_at']

    assert len(tue_sources) == 1
    assert tue_sources[0]['person_id'] == two
    assert tue_sources[0]['source_kind'] == 'rotation'
    assert tue_sources[0]['source_id'] == rot_id
    assert tue_sources[0]['codes'] == ['EXTERNAL_ROTATION']

    assert len(wed_sources) == 1
    assert wed_sources[0]['person_id'] == one
    assert wed_sources[0]['source_kind'] == 'event'
    assert wed_sources[0]['source_id'] == evt['id']
    assert wed_sources[0]['codes'] == ['TRAINING']
    assert PRIVATE not in json.dumps(shifts)

    # Verify AuditEvent detail recorded structured closure_provenance.
    with transaction(h.app.state.engine) as db:
        audit = db.scalars(
            select(m.AuditEvent)
            .where(m.AuditEvent.action == 'shift.action', m.AuditEvent.department_id == h.seed['department_id'])
            .order_by(m.AuditEvent.seq.desc())
        ).first()
        assert audit is not None
        assert set(audit.detail['closure_provenance']) == {mon_id, tue_id, wed_id}

    # Reopen Monday: clears closure provenance cleanly.
    reopened = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'],
        'shift_ids': [mon_id],
        'action': 'reopen',
        'reason': 'Reopen Monday session for cover',
    }, revision=w['revision'])['workspace']
    mon_after_reopen = {row['id']: row for row in h.detail(reopened)['shifts']}[mon_id]
    assert mon_after_reopen['cancelled'] is False
    assert mon_after_reopen['cancellation_reason'] is None
    assert mon_after_reopen['closure_source_absences'] is None
    assert mon_after_reopen['closure_policy_id'] is None
    assert mon_after_reopen['auto_closed'] is False

    # Undo the reopen: restores cancelled state AND closure_source_absences!
    undone = h.command('coordinator', 'workspace.undo', {
        'reason': 'Undo reopen of Monday',
    }, target=reopened['id'], revision=reopened['revision'])['workspace']
    mon_after_undo = {row['id']: row for row in h.detail(undone)['shifts']}[mon_id]
    assert mon_after_undo['cancelled'] is True
    assert mon_after_undo['closure_source_absences'] == mon_sources

    # Redo the reopen: clears them again cleanly.
    redone = h.command('coordinator', 'workspace.redo', {
        'reason': 'Redo reopen of Monday',
    }, target=undone['id'], revision=undone['revision'])['workspace']
    mon_after_redo = {row['id']: row for row in h.detail(redone)['shifts']}[mon_id]
    assert mon_after_redo['cancelled'] is False
    assert mon_after_redo['closure_source_absences'] is None


def test_opt_in_auto_closure_reconcile_undo_reopen_mandatory_cover_gate_and_draft_only(h):
    one, two, _ = h.seed['people']
    zero_type = _zero_min_type(h)
    svc0, svc1 = h.seed['services'][0], h.seed['services'][1]

    # Without an opt-in absence_closure(auto_close=True) policy, even retired D38 flag closes nothing.
    t_mon = _series_with_type(h, 'Auto-close Monday', 0, [one], 0, type_id=zero_type,
                              close_when_all_usual_unavailable=True)
    t_tue = _series_with_type(h, 'Mandatory cover Tuesday', 1, [two], 1, type_id=zero_type)
    away_all_week(h, one)
    away_all_week(h, two)
    w = materialise(h, t_mon, h.workspace())
    w = materialise(h, t_tue, w)
    assert not any(row['cancelled'] for row in h.detail(w)['shifts'])

    # Add mandatory minimum_cover on svc1 (Tuesday) so block_when_mandatory_cover_affected=True blocks Tuesday.
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope={'service_ids': [svc1]})

    # Activate opt-in absence_closure policy with auto_close=True and block_when_mandatory_cover_affected=True.
    auto_policy = _absence_policy(
        h,
        scope={},
        allow_closure=True,
        auto_close=True,
        exclude_from_workload_targets=True,
        block_when_mandatory_cover_affected=True,
        mandatory_cover_block_scope='all_mandatory',
    )

    before_changes = changes(h, w)
    reconciled = h.command('coordinator', 'workspace.reconcile_closures', {
        'workspace_id': w['id'],
    }, target=w['id'], revision=w['revision'])
    assert reconciled['applied_count'] == 1
    assert changes(h, w) == before_changes + 1

    shifts = {row['start'].split('T')[0]: row for row in h.detail(reconciled['workspace'])['shifts']}
    mon_shift, tue_shift = shifts['2026-10-05'], shifts['2026-10-06']
    assert mon_shift['cancelled'] is True
    assert mon_shift['auto_closed'] is True
    assert mon_shift['closure_policy_id'] == auto_policy['id']
    assert len(mon_shift['closure_source_absences']) == 1
    assert mon_shift['closure_source_absences'][0]['person_id'] == one
    assert mon_shift['closure_source_absences'][0]['source_kind'] == 'availability'
    # Tuesday stayed open because mandatory cover applies!
    assert tue_shift['cancelled'] is False

    # 100% reversible before publication via workspace.undo!
    undone = h.command('coordinator', 'workspace.undo', {
        'reason': 'Reverse automatic closure',
    }, target=w['id'], revision=reconciled['workspace']['revision'])['workspace']
    mon_undone = {row['id']: row for row in h.detail(undone)['shifts']}[mon_shift['id']]
    assert mon_undone['cancelled'] is False
    assert mon_undone['auto_closed'] is False
    assert mon_undone['closure_policy_id'] is None
    assert mon_undone['closure_source_absences'] is None

    # Re-apply via explicit REST endpoint POST /api/workspaces/{id}/reconcile-closures!
    resp = h.client('coordinator').post(
        f"/api/workspaces/{w['id']}/reconcile-closures?expected_revision={undone['revision']}",
        headers={'Idempotency-Key': 'reconcile-' + str(uuid.uuid4())},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body['applied_count'] == 1
    assert body['closed_shift_ids'] == [mon_shift['id']]

    # Also 100% reversible via shift.action reopen!
    reopened = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'],
        'shift_ids': [mon_shift['id']],
        'action': 'reopen',
        'reason': 'Coordinator decided to keep clinic open',
    }, revision=body['workspace']['revision'])['workspace']
    assert {row['id']: row for row in h.detail(reopened)['shifts']}[mon_shift['id']]['cancelled'] is False

    # Locked sessions are NEVER auto-closed.
    locked = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'],
        'shift_ids': [mon_shift['id']],
        'action': 'lock',
        'reason': 'Keep locked',
    }, revision=reopened['revision'])['workspace']
    noop = h.command('coordinator', 'workspace.reconcile_closures', {
        'workspace_id': w['id'],
    }, target=w['id'], revision=locked['revision'])
    assert noop['applied_count'] == 0

    # Published sessions are NEVER auto-closed (draft-only!).
    pub_w = h.workspace('Synthetic published rota', '2026-10-11', '2026-10-18')
    pub_w = h.shift(pub_w, '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00')['workspace']
    pub_w = h.lifecycle(pub_w, 'submit')['workspace']
    pub_w = h.lifecycle(pub_w, 'approve', 'approver')['workspace']
    pub_w = h.lifecycle(pub_w, 'publish')['workspace']
    assert automatic_closure_candidates({**h.snapshot(pub_w), 'workspace': pub_w}) == []
    h.command('coordinator', 'workspace.reconcile_closures', {
        'workspace_id': pub_w['id'],
    }, target=pub_w['id'], revision=pub_w['revision'], status=409)


def test_pre_generation_preparation_auto_closes_eligible_draft_sessions(h):
    one = h.seed['people'][0]
    zero_type = _zero_min_type(h)
    t_mon = _series_with_type(h, 'Pre-gen Monday', 0, [one], 0, type_id=zero_type)
    away_all_week(h, one)
    w = materialise(h, t_mon, h.workspace())
    [shift_before] = h.detail(w)['shifts']
    assert shift_before['cancelled'] is False

    # Activate auto_close=True policy AFTER materialisation, then start generation.
    auto_policy = _absence_policy(
        h,
        allow_closure=True,
        auto_close=True,
        block_when_mandatory_cover_affected=True,
    )
    created = h.command('coordinator', 'job.create', {
        'workspace_id': w['id'],
        'kind': 'generation',
    }, revision=w['revision'])
    assert created['auto_closed_shift_ids'] == [shift_before['id']]
    [shift_after] = h.detail(w)['shifts']
    assert shift_after['cancelled'] is True
    assert shift_after['auto_closed'] is True
    assert shift_after['closure_policy_id'] == auto_policy['id']
    assert shift_after['closure_source_absences'][0]['person_id'] == one

    # Reversible via workspace.undo before publication!
    detail = h.detail(w)['workspace']
    undone = h.command('coordinator', 'workspace.undo', {
        'reason': 'Undo pre-generation auto-closure',
    }, target=w['id'], revision=detail['revision'])['workspace']
    assert h.detail(undone)['shifts'][0]['cancelled'] is False


def test_series_expand_auto_closes_when_opt_in_policy_already_active(h):
    one = h.seed['people'][0]
    zero_type = _zero_min_type(h)
    auto_policy = _absence_policy(
        h,
        allow_closure=True,
        auto_close=True,
        block_when_mandatory_cover_affected=True,
    )
    away_all_week(h, one)
    t_mon = _series_with_type(h, 'Expand auto-close Monday', 0, [one], 0, type_id=zero_type)
    w = materialise(h, t_mon, h.workspace())
    [shift] = h.detail(w)['shifts']
    assert shift['cancelled'] is True
    assert shift['auto_closed'] is True
    assert shift['closure_policy_id'] == auto_policy['id']
    assert shift['closure_source_absences'][0]['person_id'] == one


def test_closure_scope_ignores_own_staffing_and_companion_cover_but_keeps_bundled_series_open(h):
    one, two, _ = h.seed['people']
    auto_policy = _absence_policy(h, allow_closure=True, auto_close=True,
                                  block_when_mandatory_cover_affected=True)
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'when_person_ids': [one]},
             scope={'service_ids': [h.seed['services'][0]]})

    solo = _series_with_type(h, 'Solo clinician clinic', 1, [one], 0)
    away_all_week(h, one)
    solo_workspace = materialise(h, solo, h.workspace())
    [solo_shift] = h.detail(solo_workspace)['shifts']
    assert solo_shift['cancelled'] is True
    assert solo_shift['auto_closed'] is True

    bundled = _series_with_type(h, 'Bundled clinician clinic', 0, [one, two], 0)
    w = materialise(h, bundled, h.workspace())
    [open_shift] = h.detail(w)['shifts']
    assert open_shift['cancelled'] is False

    away_all_week(h, two)
    reconciled = h.command('coordinator', 'workspace.reconcile_closures', {
        'workspace_id': w['id'],
    }, target=w['id'], revision=w['revision'])
    [closed_shift] = h.detail(reconciled['workspace'])['shifts']
    assert closed_shift['cancelled'] is True
    assert closed_shift['auto_closed'] is True
    assert closed_shift['closure_policy_id'] == auto_policy['id']
    assert not any(f['code'] == 'RESOURCE_CAPACITY' and f.get('shift_id') == closed_shift['id']
                   for f in reconciled['workspace']['validation']['findings'])


def test_workload_target_exclusion_toggle_in_quotas_and_fairness(h):
    one, two, _ = h.seed['people']
    zero_type = _zero_min_type(h)
    svc0, svc1 = h.seed['services'][0], h.seed['services'][1]

    # Add a duties block_quota and a fair-share duties balance_goal.
    quota_policy = h.policy(
        {'kind': 'block_quota', 'metric': 'duties', 'amount': 2, 'comparison': 'target',
         'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
        scope={'person_ids': [one, two]},
        severity='advisory',
    )
    balance_policy = h.policy(
        {'kind': 'balance_goal', 'metric': 'duties', 'period': 'rota', 'aim': 'equal_share'},
        scope={'person_ids': [one, two]},
        severity='advisory',
    )

    # Create two sessions with person one assigned and close BOTH via shift.action cancel.
    w = h.workspace()
    s1 = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                 people=[one], service=0, typ=zero_type)
    w = s1['workspace']
    s2 = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00',
                 people=[one], service=1, typ=zero_type)
    w = s2['workspace']
    w = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'],
        'shift_ids': [s1['shift_id'], s2['shift_id']],
        'action': 'cancel',
        'reason': REASON,
    }, revision=w['revision'])['workspace']

    # Default (no policy -> exclude_from_workload_targets=True): BOTH closed sessions are excluded!
    snap_default = h.snapshot(w)
    q_default = evaluate(snap_default)['quota_report']
    one_row_default = next(r for r in q_default['rows'] if r['person_id'] == one and r['policy_id'] == quota_policy['id'])
    assert one_row_default['actual'] == 0
    planned_default, _ = domain_fairness.planned(snap_default, next(p for p in snap_default['policies'] if p['id'] == balance_policy['id']))
    assert planned_default.get(one, 0) == 0
    assert domain_fairness.ledger_facts(snap_default) == [
        row for row in domain_fairness.ledger_facts(snap_default) if row[2] == 'available_days'
    ]

    # Configure exclude_from_workload_targets=False ONLY for service 0 (s1).
    _absence_policy(
        h,
        scope={'service_ids': [svc0]},
        allow_closure=True,
        auto_close=False,
        exclude_from_workload_targets=False,
    )
    snap_counted = h.snapshot(w)
    q_counted = evaluate(snap_counted)['quota_report']
    one_row_counted = next(r for r in q_counted['rows'] if r['person_id'] == one and r['policy_id'] == quota_policy['id'])
    # s1 (service 0) IS counted; s2 (service 1) remains excluded!
    assert one_row_counted['actual'] == 1
    planned_counted, _ = domain_fairness.planned(snap_counted, next(p for p in snap_counted['policies'] if p['id'] == balance_policy['id']))
    assert planned_counted.get(one, 0) == 1
    duty_facts = [row for row in domain_fairness.ledger_facts(snap_counted) if row[0] == one and row[2] == 'duties']
    assert sum(row[4] for row in duty_facts) == 1.0


def test_distinction_between_closures_coverage_gaps_covered_usual_absences_and_capacity_warnings(h):
    one, two, three = h.seed['people']
    # Make a location with capacity 1 and a duty type requiring min=1, max=1.
    w = h.workspace()
    # 1. Closed recurring session (usual person one away, closed explicitly).
    away_all_week(h, one)
    w = materialise(h, series(h, 'Closed Monday', 0, [one], 0), w)
    closed_id = h.detail(w)['shifts'][0]['id']
    w = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'], 'shift_ids': [closed_id], 'action': 'cancel', 'reason': REASON,
    }, revision=w['revision'])['workspace']

    # 2. Genuine coverage gap (open Tuesday session with nobody assigned).
    gap_res = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[])
    w, gap_id = gap_res['workspace'], gap_res['shift_id']

    # 3. Covered usual absence (Wednesday recurring session: usual person one away, covered by person two).
    w = materialise(h, series(h, 'Covered Wednesday', 2, [one], 0), w)
    wed_shift = next(row for row in h.detail(w)['shifts'] if row['start'].startswith('2026-10-07'))
    w = h.command('coordinator', 'shift.update', {
        'workspace_id': w['id'], 'shift_id': wed_shift['id'],
        'assignment_type_id': wed_shift['assignment_type_id'],
        'location_id': wed_shift['location_id'],
        'service_ids': wed_shift['service_ids'],
        'start': wed_shift['start'], 'end': wed_shift['end'],
        'participants': [{'person_id': two, 'start': wed_shift['start'], 'end': wed_shift['end']}],
    }, revision=w['revision'])['workspace']

    # 4. Booking-capacity / surplus warning (Thursday session with 2 people when type needs 1).
    surplus_res = h.shift(w, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[two, three])
    w, surplus_id = surplus_res['workspace'], surplus_res['shift_id']

    snap = h.snapshot(w)
    val = evaluate(snap)
    findings_by_shift = {}
    for f in val['findings']:
        findings_by_shift.setdefault(f.get('shift_id'), set()).add(f['code'])
    cov_by_shift = {row['shift_id']: row for row in val['coverage']}

    # Closed session: cancelled status, 0 open places, no coverage gap!
    assert cov_by_shift[closed_id]['status'] == 'cancelled'
    assert 'COVERAGE_GAP' not in findings_by_shift.get(closed_id, set())

    # Open unassigned session: genuine COVERAGE_GAP!
    assert cov_by_shift[gap_id]['status'] == 'gap'
    assert 'COVERAGE_GAP' in findings_by_shift[gap_id]

    # Covered usual absence: covered status, no gap, exported as "Covered usual absence"!
    assert cov_by_shift[wed_shift['id']]['status'] == 'covered'
    assert 'COVERAGE_GAP' not in findings_by_shift.get(wed_shift['id'], set())

    # Booking-capacity / surplus warning stays distinct from closures and gaps!
    assert 'SURPLUS_COVER' in findings_by_shift[surplus_id]
    assert 'COVERAGE_GAP' not in findings_by_shift[surplus_id]

    # Schedule export reflects all four cleanly.
    from packages.domain.schedule_export import COLUMNS
    checked = h.lifecycle(w, 'validate')['workspace']['validation']
    detail_shifts = h.detail(w)['shifts']
    people_names = {pid: p['display_name'] for pid, p in snap['people'].items()}
    loc_names = {lid: l['name'] for lid, l in snap['locations'].items()}
    svc_names = {sid: sv['name'] for sid, sv in snap['services'].items()}
    rows = list(presence_rows(detail_shifts, people_names, loc_names, svc_names, TEST_ZONE, validation=checked))
    by_id = {r.cells[COLUMNS.index('Session ID')]: r.cells for r in rows}
    status_col = COLUMNS.index('Status')
    coverage_col = COLUMNS.index('Coverage')
    assert by_id[closed_id][status_col] == 'Cancelled'
    assert by_id[gap_id][status_col] == 'Unassigned'
    assert by_id[wed_shift['id']][coverage_col] == 'Covered usual absence'


def test_supervised_auto_closure_preview_reconcile_and_generation_agree(h):
    from tests.test_apply_keeps_typed_reason import supervised

    _, usual, backup, typ = supervised(h, minimum=1)
    away_all_week(h, usual)
    session = _series_with_type(h, 'Supervised Monday', 0, [usual], 0, type_id=typ,
                                usual_assignees_fixed=False)
    w = materialise(h, session, h.workspace())
    _absence_policy(h, auto_close=True)
    url = f"/api/workspaces/{w['id']}/closure-proposal?starts_on=2026-10-05&ends_on=2026-10-06"
    before = changes(h, w)
    [kept] = h.get('coordinator', url)['sessions']
    assert not kept['auto_close_eligible'] and kept['auto_close_blocker'] == 'alternate_supervisor'
    result = h.command('coordinator', 'workspace.reconcile_closures', {'workspace_id': w['id']},
                       target=w['id'], revision=w['revision'])
    assert result['closed_shift_ids'] == [] and changes(h, w) == before

    away_all_week(h, backup)
    h.policy({'kind': 'minimum_cover', 'minimum': 1},
             scope={'category_ids': [h.seed['trainee_category']], 'service_ids': [h.seed['services'][0]]})
    [ready] = h.get('coordinator', url)['sessions']
    assert ready['auto_close_eligible'] and ready['shift_id'] == kept['shift_id']
    assert changes(h, w) == before
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])
    assert job['auto_closed_shift_ids'] == [ready['shift_id']]
    [closed] = h.detail(w)['shifts']
    assert closed['auto_closed'] and closed['cancelled'] and not closed['participants']


@pytest.mark.parametrize('keep_open', [False, True])
def test_pre_generation_closure_respects_selection_and_never_expands_an_empty_result(h, keep_open):
    usual = h.seed['people'][0]
    typ = _zero_min_type(h)
    away_all_week(h, usual)
    w = h.workspace()
    for weekday in (0, 1):
        w = materialise(h, _series_with_type(h, f'Optional {weekday}', weekday, [usual], 0, type_id=typ), w)
    selected, untouched = h.detail(w)['shifts']
    remaining = h.shift(w, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[], typ=typ)
    w = remaining['workspace']
    _absence_policy(h, auto_close=True)
    ids = [selected['id'], remaining['shift_id']] if keep_open else [selected['id']]
    reply = h.command('coordinator', 'job.create', {
        'workspace_id': w['id'], 'kind': 'generation', 'session_ids': ids,
    }, revision=w['revision'], status=200 if keep_open else 422)
    by_id = {s['id']: s for s in h.detail(w)['shifts']}
    assert by_id[untouched['id']] == untouched
    assert not by_id[remaining['shift_id']]['cancelled']
    with transaction(h.app.state.engine) as db:
        if keep_open:
            assert reply['auto_closed_shift_ids'] == [selected['id']]
            assert by_id[selected['id']]['cancelled']
            snap = db.get(m.Job, reply['job']['id']).input_snapshot
            assert snap['generation_session_ids'] == [remaining['shift_id']]
            assert snap['generation_request']['session_ids'] == snap['generation_session_ids']
        else:
            assert reply['error']['code'] == 'INVALID_SCOPE'
            assert by_id[selected['id']] == selected
            assert db.scalar(select(m.Job.id).where(m.Job.workspace_id == w['id'], m.Job.kind == 'generation')) is None


def test_pre_generation_rechecks_the_population_after_closure(h):
    usual = h.seed['people'][0]
    typ = _zero_min_type(h)
    away_all_week(h, usual)
    w = materialise(h, _series_with_type(h, 'Optional Monday', 0, [usual], 0, type_id=typ), h.workspace())
    _absence_policy(h, auto_close=True)
    before = h.detail(w)['shifts']
    reply = h.command('coordinator', 'job.create', {
        'workspace_id': w['id'], 'kind': 'generation',
        'generation_scope': {'conditions': {'conditions': [{'field': 'person_ids', 'values': [usual]}]}},
    }, revision=w['revision'], status=422)
    assert reply['error']['code'] == 'INVALID_SCOPE'
    assert 'No people match' in reply['error']['message']
    assert h.detail(w)['shifts'] == before
