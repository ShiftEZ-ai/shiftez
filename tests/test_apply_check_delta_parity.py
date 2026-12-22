"""PR B (Refs #1227, #3996): Apply finished complete-check deltas in place with
server-attested input parity, exhaustive field-by-field parity against
GET /api/workspaces/{id}?view=schedule across every ordinary edit kind, strict
#3996/#4146 safety edge cases, and the open-next-editor (checkBusy) bonus flow."""
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from tests.test_be18_command_latency import worker_up
from tests.test_client_app_fragments import cut, node


def _run_edit_delta(client_modules, expr, payload):
    uri = json.dumps((client_modules / 'edit_delta.js').as_uri())
    return node(f"""
const m = await import({uri});
const input = {json.dumps(payload)};
console.log(JSON.stringify(({expr})(m, input)));
""")


def _schedule_read(h, workspace_id, role='coordinator'):
    return h.get(role, f'/api/workspaces/{workspace_id}?view=schedule')


def _assert_schedule_parity(h, workspace_id, patched, fresh):
    """Assert exhaustive field-by-field parity between the delta-patched client
    WorkspaceData and a fresh GET /api/workspaces/{id}?view=schedule."""
    # `health` is attached by edit/check deltas for list/footer summaries (schedule detail omits it on non-amendments).
    assert set(patched.keys()) - {'health'} == set(fresh.keys()) - {'health'}
    for key in sorted(set(fresh.keys()) - {'health'}):
        assert patched[key] == fresh[key], f'mismatch on top-level field {key!r}'
    # Also verify the attached health summary agrees with the live Fix list and workspace list row.
    assert patched['health']['fresh'] is True
    fix_list = h.get('coordinator', f'/api/workspaces/{workspace_id}/fix-list')
    assert patched['health']['summary']['fix_list']['summary']['must'] == fix_list['summary']['must']
    assert patched['health']['summary']['fix_list']['summary']['could'] == fix_list['summary']['could']
    assert datetime.fromisoformat(patched['health']['summary']['fix_list']['summary']['checked_at']) == (
        datetime.fromisoformat(fresh['workspace']['validation']['evaluated_at'])
    )


def _supervised_setup(h, *, minimum=1):
    """Seed a draft with a supervised shift (trainee + two supervisors) and a second shift for move/overlap."""
    typ_id = h.configure('assignment_types', {
        'name': 'Synthetic supervised clinic',
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': minimum}],
            'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 1,
                'require_pairing': True,
            },
        },
    })['record']['id']
    trainee = h.seed['people'][2]
    sup1, sup2 = h.seed['people'][0], h.seed['people'][1]
    from datetime import date
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        rank = db.scalar(select(m.Membership.category_id).where(m.Membership.person_id == sup1))
        person = m.Person(organisation_id=department.organisation_id, display_name='Synthetic extra supervisor')
        db.add(person)
        db.flush()
        other_sup = person.id
        since = date(2020, 1, 1)
        db.add(m.Membership(person_id=other_sup, category_id=rank, department_id=department.id, starts_on=since))
        db.add(m.Eligibility(person_id=other_sup, service_id=h.seed['services'][0], department_id=department.id, starts_on=since))
        db.add(m.CapabilityGrant(
            person_id=other_sup, capability_id=h.seed['supervisor_capability'], department_id=department.id,
            granted_by=h.seed['identities']['admin'], evidence='Synthetic grant', starts_on=since,
        ))
    w = h.workspace('Synthetic parity rota', '2026-10-01', '2026-11-01')
    t0s, t0e = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
    t1s, t1e = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    w = h.shift(
        w, typ=typ_id, start=t0s, end=t0e,
        people=[
            {'person_id': sup1, 'participation': 'supervisor', 'start': t0s, 'end': t0e},
            {'person_id': sup2, 'participation': 'supervisor', 'start': t0s, 'end': t0e},
            {'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': sup1, 'start': t0s, 'end': t0e},
        ],
    )['workspace']
    w = h.shift(
        w, typ=typ_id, start=t1s, end=t1e,
        people=[{'person_id': sup1, 'participation': 'supervisor', 'start': t1s, 'end': t1e}],
    )['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    return w, typ_id, trainee, sup1, sup2, other_sup


def _shift_payload(w, shift, **overrides):
    return {
        'workspace_id': w['id'],
        'shift_id': shift['id'],
        'assignment_type_id': shift['assignment_type_id'],
        'location_id': shift['location_id'],
        'service_ids': shift['service_ids'],
        'start': shift['start'],
        'end': shift['end'],
        'attributes': shift.get('attributes', {}),
        'participants': [
            {
                'person_id': p['person_id'],
                'participation': p['participation'],
                'supervisor_person_id': p.get('supervisor_person_id'),
                'start': p['start'],
                'end': p['end'],
                'fixed': bool(p.get('fixed')),
                'overtime': bool(p.get('overtime')),
                'team_lead': bool(p.get('team_lead')),
                'segments': p.get('segments', []),
            }
            for p in shift['participants']
        ],
        **overrides,
    }


def _apply_command_and_check(h, client_modules, held, kind, payload, *, expect_deferred):
    """Run one edit command through real applyEditDelta, settle its worker check,
    and run real applyCheckDelta, returning (after_edit, after_check, fresh)."""
    wid = held['workspace']['id']
    rev = held['workspace']['revision']
    target = wid if kind in ('workspace.undo', 'workspace.redo') else None
    reply = h.command('coordinator', kind, payload, target=target, revision=rev)
    after_edit = _run_edit_delta(
        client_modules,
        '(m, i) => m.applyEditDelta(i.held, i.reply)',
        {'held': held, 'reply': reply},
    )
    assert after_edit is not None, f'applyEditDelta returned null for {kind}'
    if expect_deferred:
        assert after_edit['workspace']['validation']['scope'] == 'command_changes'
        assert after_edit['workspace']['validation_current'] is False
        job_id = reply['delta']['validation_job_id']
        assert job_id
    else:
        assert after_edit['workspace']['validation_current'] is True
        job_id = h.command(
            'coordinator', 'job.create',
            {'workspace_id': wid, 'kind': 'validation'},
            revision=after_edit['workspace']['revision'],
        )['job']['id']
    assert process_one(h.app.state.engine)
    job_status = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert job_status['status'] == 'succeeded'
    assert job_status['delta']['kind'] == 'complete_check'
    assert job_status['delta']['stale'] is False
    assert job_status['delta']['checked_inputs']['matches_queued_inputs'] is True
    after_check = _run_edit_delta(
        client_modules,
        '(m, i) => m.applyCheckDelta(i.held, i.job, false)',
        {'held': after_edit, 'job': job_status},
    )
    assert after_check is not None, f'applyCheckDelta returned null for {kind}'
    fresh = _schedule_read(h, wid)
    _assert_schedule_parity(h, wid, after_check, fresh)
    return after_edit, after_check, fresh


def test_field_by_field_parity_across_every_ordinary_edit_kind(h, client_modules):
    """Exhaustive field-by-field parity between applyEditDelta + applyCheckDelta and
    a fresh GET /api/workspaces/{id}?view=schedule across every ordinary edit kind:
    assign, unassign, supervisor assign/edit, retime, move, lock, unlock, Undo, Redo."""
    w, _, trainee, sup1, sup2, other_sup = _supervised_setup(h, minimum=2)
    worker_up(h)
    held = _schedule_read(h, w['id'])

    def shift_at(idx):
        return held['shifts'][idx]

    # 1. supervisor_edit (switch trainee's named supervisor sup1 -> sup2) [deferred]
    s0 = shift_at(0)
    parts = [
        {**p, 'supervisor_person_id': sup2 if p['person_id'] == trainee else p.get('supervisor_person_id')}
        for p in s0['participants']
    ]
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.update',
        _shift_payload(held['workspace'], s0, participants=[
            {k: p[k] for k in ('person_id', 'participation', 'supervisor_person_id', 'start', 'end', 'fixed', 'overtime', 'team_lead', 'segments') if k in p}
            for p in parts
        ]),
        expect_deferred=True,
    )

    # 2. assign (add other_sup to shift 1) [deferred]
    s1 = shift_at(1)
    p1 = _shift_payload(held['workspace'], s1)
    p1['participants'].append({
        'person_id': other_sup, 'participation': 'supervisor', 'supervisor_person_id': None,
        'start': s1['start'], 'end': s1['end'], 'fixed': False, 'overtime': False, 'team_lead': False, 'segments': [],
    })
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.update', p1, expect_deferred=True,
    )

    # 3. unassign (remove other_sup from shift 1) [deferred]
    s1 = shift_at(1)
    p1 = _shift_payload(held['workspace'], s1)
    p1['participants'] = [p for p in p1['participants'] if p['person_id'] != other_sup]
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.update', p1, expect_deferred=True,
    )

    # 4. supervisor_assign (clear supervisor on trainee then assign sup1 back) [deferred]
    # First unassign trainee then re-assign with named supervisor sup1.
    s0 = shift_at(0)
    p0 = _shift_payload(held['workspace'], s0)
    p0['participants'] = [p for p in p0['participants'] if p['person_id'] != trainee]
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.update', p0, expect_deferred=True,
    )
    s0 = shift_at(0)
    p0 = _shift_payload(held['workspace'], s0)
    p0['participants'].append({
        'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': sup1,
        'start': s0['start'], 'end': s0['end'], 'fixed': False, 'overtime': False, 'team_lead': False, 'segments': [],
    })
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.update', p0, expect_deferred=True,
    )

    # 5. move (draft.move sup2 from shift 0 to shift 1) [deferred]
    s0, s1 = shift_at(0), shift_at(1)
    sup2_assignment = next(p for p in s0['participants'] if p['person_id'] == sup2)
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'draft.move',
        {
            'workspace_id': held['workspace']['id'],
            'assignment_id': sup2_assignment['id'],
            'target_shift_id': s1['id'],
            'reason': 'Synthetic parity move',
        },
        expect_deferred=True,
    )

    # 6. Undo (participant-only undo of draft.move) [deferred]
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'workspace.undo',
        {'reason': 'Synthetic parity undo'},
        expect_deferred=True,
    )
    assert held['can_redo'] is True

    # 7. Redo (participant-only redo of draft.move) [deferred]
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'workspace.redo',
        {'reason': 'Synthetic parity redo'},
        expect_deferred=True,
    )
    assert held['can_redo'] is False

    # 8. retime (change shift 1 start/end) [synchronous check + complete_check delta]
    s1 = shift_at(1)
    p1 = _shift_payload(held['workspace'], s1, start='2026-10-06T09:00:00+02:00', end='2026-10-06T13:00:00+02:00')
    for p in p1['participants']:
        p['start'], p['end'] = '2026-10-06T09:00:00+02:00', '2026-10-06T13:00:00+02:00'
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.update', p1, expect_deferred=False,
    )

    # 9. lock (shift.action lock) [synchronous check + complete_check delta]
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.action',
        {'workspace_id': held['workspace']['id'], 'shift_ids': [shift_at(1)['id']], 'action': 'lock', 'reason': 'Lock'},
        expect_deferred=False,
    )

    # 10. unlock (shift.action unlock) [synchronous check + complete_check delta]
    _, held, _ = _apply_command_and_check(
        h, client_modules, held, 'shift.action',
        {'workspace_id': held['workspace']['id'], 'shift_ids': [shift_at(1)['id']], 'action': 'unlock', 'reason': 'Unlock'},
        expect_deferred=False,
    )


def test_parity_includes_overlap_cancel_actions_and_leave_disclosure(h, client_modules):
    """Overlap findings carry detail.overlap.cancel_actions and UNAVAILABLE findings carry
    disclosed leave metadata identically in complete_validation_delta and GET ?view=schedule."""
    from tests.test_staff_wishes import department_settings
    h.command('admin', 'department.settings', {**department_settings(h), 'leave_reason_display': 'type'},
              target=h.seed['department_id'], revision=h.get('admin', '/api/me')['organisation']['revision'])
    leave_type_id = h.get('coordinator', '/api/catalogues')['leave_types'][0]['id']
    p1, p2 = h.seed['people'][0], h.seed['people'][1]
    w = h.workspace('Synthetic findings parity', '2026-10-01', '2026-11-01')
    # Create shift 0 with p1 BEFORE recording leave, so p1's leave becomes an UNAVAILABLE finding on the rota.
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                people=[p1])['workspace']
    w = h.shift(w, start='2026-10-05T10:00:00+02:00', end='2026-10-05T14:00:00+02:00',
                people=[p2])['workspace']
    h.command('coordinator', 'availability.record', {
        'person_id': p1, 'kind': 'recorded_leave', 'leave_type_id': leave_type_id,
        'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-06T00:00:00+02:00',
        'private_reason': 'Synthetic private leave note',
    })
    w = h.lifecycle(w, 'validate')['workspace']
    worker_up(h)
    held = _schedule_read(h, w['id'])
    # Edit shift 1 (deferred) to trigger a complete check while shift 0 has UNAVAILABLE leave finding.
    s1 = held['shifts'][1]
    payload = _shift_payload(held['workspace'], s1, participants=[])
    _, patched, fresh = _apply_command_and_check(
        h, client_modules, held, 'shift.update', payload, expect_deferred=True,
    )
    unavail = [f for f in patched['workspace']['validation']['findings'] if f.get('code') == 'UNAVAILABLE']
    assert unavail and all('leave' in f for f in unavail)
    assert patched['workspace']['validation'] == fresh['workspace']['validation']


def test_wishes_present_falls_back_cleanly_to_full_reload(h, client_modules):
    """When open wishes exist on the draft, applyCheckDelta returns null so draft_outcome
    and wish_effects are refreshed via the authoritative read."""
    w = h.shift(h.workspace('Synthetic wish rota', '2026-10-01', '2026-11-01'),
                start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                people=[h.seed['people'][0]])['workspace']
    h.command('coordinator', 'wish.create', {
        'person_id': h.seed['people'][0], 'kind': 'prefer_off',
        'first_day': '2026-10-05', 'last_day': '2026-10-05',
    })
    w = h.lifecycle(w, 'validate')['workspace']
    worker_up(h)
    held = _schedule_read(h, w['id'])
    assert held['wishes'], 'expected open wish on held draft'
    s0 = held['shifts'][0]
    reply = h.command('coordinator', 'shift.update', _shift_payload(held['workspace'], s0, participants=[]),
                      revision=held['workspace']['revision'])
    after_edit = _run_edit_delta(
        client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': reply},
    )
    assert after_edit is not None
    job_id = reply['delta']['validation_job_id']
    assert process_one(h.app.state.engine)
    job_status = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    patched = _run_edit_delta(
        client_modules, '(m, i) => m.applyCheckDelta(i.held, i.job, false)',
        {'held': after_edit, 'job': job_status},
    )
    assert patched is None


def test_every_3996_safety_guard_rejects_and_returns_null(client_modules):
    """Every single #3996 safety guard must reject uncertainty by returning null (forcing full reload)."""
    got = node(f"const m = await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
const baseHeld = () => ({
  partial: false,
  inputs_behind: false,
  workspace: {
    id: 'w1', status: 'draft', archived_at: null, base_publication_id: null,
    revision: 5, content_revision: 3, validation_current: false,
    validation: { scope: 'command_changes', fingerprint: 'old-fp', evaluated_at: '2026-10-05T10:00:00+00:00', findings: [], coverage: [] },
  },
  shifts: [],
  wishes: [],
  current_fingerprint: 'provisional-fp',
  current_input_revision: 10,
  current_availability_revision: 4,
  health: { checked: false },
});
const baseJob = () => ({
  id: 'j1', status: 'succeeded',
  delta: {
    kind: 'complete_check', workspace_id: 'w1', revision: 5, stale: false, partial: false,
    current_fingerprint: 'canon-fp-5', current_input_revision: 10, current_availability_revision: 4,
    checked_inputs: {
      workspace_id: 'w1', revision: 5, content_revision: 3,
      input_revision: 10, availability_revision: 4,
      fingerprint: 'canon-fp-5', matches_queued_inputs: true,
    },
    health: { checked: true, fresh: true, summary: { fix_list: { summary: { must: 0 } } } },
    validation: {
      valid: true, error_count: 0, warning_count: 0, fingerprint: 'canon-fp-5',
      evaluated_at: '2026-10-05T10:00:01+00:00', findings: [], coverage: [],
    },
  },
});

const ok = m.applyCheckDelta(baseHeld(), baseJob(), false);
const cases = {
  ok_applied: !!ok && ok.current_fingerprint === 'canon-fp-5' && ok.workspace.validation_current === true && !ok.workspace.validation.scope,
  partial_held: m.applyCheckDelta({ ...baseHeld(), partial: true }, baseJob(), false),
  empty_fp: m.applyCheckDelta({ ...baseHeld(), current_fingerprint: '' }, baseJob(), false),
  amendment: m.applyCheckDelta({ ...baseHeld(), workspace: { ...baseHeld().workspace, base_publication_id: 'pub-1' } }, baseJob(), false),
  non_draft: m.applyCheckDelta({ ...baseHeld(), workspace: { ...baseHeld().workspace, status: 'submitted' } }, baseJob(), false),
  archived: m.applyCheckDelta({ ...baseHeld(), workspace: { ...baseHeld().workspace, archived_at: '2026-10-05T11:00:00Z' } }, baseJob(), false),
  not_command_changes: m.applyCheckDelta({ ...baseHeld(), workspace: { ...baseHeld().workspace, validation: { ...baseHeld().workspace.validation, scope: 'full' } } }, baseJob(), false),
  inputs_behind: m.applyCheckDelta({ ...baseHeld(), inputs_behind: true }, baseJob(), false),
  inputs_moved: m.applyCheckDelta(baseHeld(), baseJob(), true),
  wishes_present: m.applyCheckDelta({ ...baseHeld(), wishes: [{ id: 'wish-1' }] }, baseJob(), false),
  ws_id_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, workspace_id: 'w2' } }, false),
  verdict_ws_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: { ...baseJob().delta.checked_inputs, workspace_id: 'w2' } } }, false),
  rev_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, revision: 6 } }, false),
  verdict_rev_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: { ...baseJob().delta.checked_inputs, revision: 6 } } }, false),
  content_rev_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: { ...baseJob().delta.checked_inputs, content_revision: 4 } } }, false),
  input_rev_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, current_input_revision: 11 } }, false),
  verdict_input_rev_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: { ...baseJob().delta.checked_inputs, input_revision: 11 } } }, false),
  avail_rev_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, current_availability_revision: 5 } }, false),
  verdict_avail_rev_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: { ...baseJob().delta.checked_inputs, availability_revision: 5 } } }, false),
  missing_verdict: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: null } }, false),
  verdict_false: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: { ...baseJob().delta.checked_inputs, matches_queued_inputs: false } } }, false),
  stale_true: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, stale: true } }, false),
  stale_missing: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, stale: undefined } }, false),
  partial_delta: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, partial: true } }, false),
  fp_mismatch_val: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, current_fingerprint: 'other' } }, false),
  fp_missing_delta: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, current_fingerprint: undefined } }, false),
  fp_verdict_mismatch: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, checked_inputs: { ...baseJob().delta.checked_inputs, fingerprint: 'other' } } }, false),
  older_evaluated_at: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, validation: { ...baseJob().delta.validation, evaluated_at: '2026-10-05T09:59:59+00:00' } } }, false),
  missing_health_summary: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, health: {} } }, false),
  bad_findings: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, validation: { ...baseJob().delta.validation, findings: null } } }, false),
  bad_coverage: m.applyCheckDelta(baseHeld(), { ...baseJob(), delta: { ...baseJob().delta, validation: { ...baseJob().delta.validation, coverage: null } } }, false),
};
console.log(JSON.stringify(cases));
""")
    assert got.pop('ok_applied') is True
    assert all(value is None for value in got.values()), {k: v for k, v in got.items() if v is not None}


def test_4146_edge_withdraw_after_return(h, client_modules):
    """#4146 edge case: withdraw after return (both draft reopen and published-change withdrawal
    raising candidate revision) invalidates earlier check deltas, and a fresh edit + check after
    return preserves return_note in exact field-by-field parity."""
    from tests.test_published_changes import change, issued
    w, _, trainee, sup1, sup2, _ = _supervised_setup(h)
    worker_up(h)
    # 1. Draft: submit -> approver returns -> coordinator edits (deferred check) -> check completes with return_note intact.
    w = h.lifecycle(w, 'submit')['workspace']
    w = h.command('approver', 'workspace.reopen', {'reason': 'Needs supervisor change'},
                  target=w['id'], revision=w['revision'])['workspace']
    assert w['status'] == 'draft' and w['return_note']['reason'] == 'Needs supervisor change'
    w = h.lifecycle(w, 'validate')['workspace']
    held = _schedule_read(h, w['id'])
    s0 = held['shifts'][0]
    p0 = _shift_payload(held['workspace'], s0)
    for p in p0['participants']:
        if p['person_id'] == trainee:
            p['supervisor_person_id'] = sup2
    after_edit, after_check, fresh = _apply_command_and_check(
        h, client_modules, held, 'shift.update', p0, expect_deferred=True,
    )
    assert after_check['workspace']['return_note']['reason'] == 'Needs supervisor change'
    # Submit and withdraw (coordinator reopen): the prior check job must report stale + null verdict.
    sub = h.lifecycle(after_check['workspace'], 'submit')['workspace']
    withdrawn = h.command('coordinator', 'workspace.reopen', {'reason': 'Withdraw after return'},
                          target=sub['id'], revision=sub['revision'])['workspace']
    assert withdrawn['status'] == 'draft'
    jobs = h.get('coordinator', f"/api/jobs?workspace_id={w['id']}")['jobs']
    val_job = next(j for j in jobs if j['kind'] == 'validation' and j['status'] == 'succeeded')
    stale_status = h.get('coordinator', f"/api/jobs/{val_job['id']}/status")['job']
    assert stale_status['delta']['stale'] is True
    assert stale_status['delta']['checked_inputs'] is None
    assert _run_edit_delta(
        client_modules, '(m, i) => m.applyCheckDelta(i.held, i.job, false)',
        {'held': after_edit, 'job': stale_status},
    ) is None

    # 2. Published-change set: submit -> approver returns -> withdraw raises candidate revision (#4146).
    pub, pub_shifts = issued(h)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review cover'},
                     target=pub, revision=change(h, pub, pub_shifts[0])['workspace']['revision'])['workspace']
    returned = h.command('approver', 'workspace.reopen', {'reason': 'Name cover first'},
                         target=sent['id'], revision=sent['revision'])['workspace']
    val_cand = h.command('coordinator', 'job.create', {'workspace_id': returned['id'], 'kind': 'validation'},
                         revision=returned['revision'])['job']['id']
    assert process_one(h.app.state.engine)
    pending = h.get('coordinator', f'/api/publications/{pub}/pending-changes')['workspace']
    h.command('coordinator', 'publication.changes.withdraw', {'reason': 'Withdraw returned change set'},
              target=pub, revision=pending['revision'])
    with transaction(h.app.state.engine) as db:
        cand = db.get(m.Workspace, returned['id'])
        assert cand.revision == returned['revision'] + 1 and cand.archived_at is not None
    cand_status = h.get('coordinator', f'/api/jobs/{val_cand}/status')['job']
    assert cand_status['delta']['stale'] is True
    assert cand_status['delta']['checked_inputs'] is None


def test_4146_edge_name_change_invalidates_check_delta(h, client_modules):
    """#4146: renaming a person moves inputs so a check from before or across the rename
    never applies in place to a draft held from before the rename."""
    w, _, trainee, sup1, sup2, _ = _supervised_setup(h)
    worker_up(h)
    held = _schedule_read(h, w['id'])
    s0 = held['shifts'][0]
    p0 = _shift_payload(held['workspace'], s0)
    for p in p0['participants']:
        if p['person_id'] == trainee:
            p['supervisor_person_id'] = sup2
    reply = h.command('coordinator', 'shift.update', p0, revision=held['workspace']['revision'])
    after_edit = _run_edit_delta(
        client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': reply},
    )
    assert after_edit is not None
    job_id = reply['delta']['validation_job_id']
    person_row = next(r for r in h.get('admin', '/api/catalogues?include=people')['people'] if r['id'] == sup2)
    h.command('admin', 'catalogue.update', {
        'catalogue': 'people',
        'value': {'display_name': 'Synthetic renamed supervisor'},
        'reason': 'Synthetic rename',
    }, target=sup2, revision=person_row['revision'])
    assert process_one(h.app.state.engine)
    status = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert status['delta']['checked_inputs']['matches_queued_inputs'] is False
    assert _run_edit_delta(
        client_modules, '(m, i) => m.applyCheckDelta(i.held, i.job, false)',
        {'held': after_edit, 'job': status},
    ) is None


def test_4146_edge_replaced_rota_superseded_and_effective_until_changes(h, client_modules):
    """#4146 edge cases: when a replaced publication becomes superseded or its effective_until
    is trimmed by a newer publication, pending/finished check deltas for an open draft never
    upgrade in place (stale or matches_queued_inputs=False -> applyCheckDelta returns null)."""
    p1_person = h.seed['people'][0]
    p2_person = h.seed['people'][1]
    # Publish P1 for October 1..Nov 1.
    w1 = h.shift(h.workspace('Synthetic October v1', '2026-10-01', '2026-11-01'),
                 start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                 people=[p1_person])['workspace']
    w1 = h.lifecycle(w1, 'validate')['workspace']
    w1 = h.lifecycle(w1, 'submit')['workspace']
    w1 = h.lifecycle(w1, 'approve', role='approver')['workspace']
    pub1 = h.lifecycle(w1, 'publish')['publication_id']

    # Create replacement draft D starting Oct 15 (replaces P1 from Oct 15) and edit it (deferred check).
    d = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic Replacement Draft', 'starts_on': '2026-10-15', 'ends_on': '2026-11-01',
        'replaces_publication_id': pub1,
    })['workspace']
    d = h.shift(d, start='2026-10-16T08:00:00+02:00', end='2026-10-16T12:00:00+02:00',
                people=[p1_person])['workspace']
    d = h.lifecycle(d, 'validate')['workspace']
    worker_up(h)
    held = _schedule_read(h, d['id'])
    s0 = held['shifts'][0]
    reply = h.command('coordinator', 'shift.update',
                      _shift_payload(held['workspace'], s0, participants=[{
                          'person_id': p2_person, 'participation': 'staff', 'supervisor_person_id': None,
                          'start': s0['start'], 'end': s0['end'], 'fixed': False, 'overtime': False, 'team_lead': False, 'segments': [],
                      }]),
                      revision=held['workspace']['revision'])
    after_edit = _run_edit_delta(
        client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': reply},
    )
    assert after_edit is not None
    job_id = reply['delta']['validation_job_id']

    # Meanwhile, publish another replacement rota P2 starting Oct 20 -> trims P1.effective_until = 2026-10-20!
    w2 = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic Trimming Rota', 'starts_on': '2026-10-20', 'ends_on': '2026-11-01',
        'replaces_publication_id': pub1,
    })['workspace']
    w2 = h.shift(w2, start='2026-10-21T08:00:00+02:00', end='2026-10-21T12:00:00+02:00',
                 people=[p1_person])['workspace']
    w2 = h.lifecycle(w2, 'validate')['workspace']
    w2 = h.lifecycle(w2, 'submit')['workspace']
    w2 = h.lifecycle(w2, 'approve', role='approver')['workspace']
    pub2_res = h.lifecycle(w2, 'publish')
    assert pub2_res['replaced']['effective_until'] == '2026-10-20'

    # Case A: worker finishes AFTER P1.effective_until changed -> matches_queued_inputs is False & input_revision moved.
    assert process_one(h.app.state.engine)
    status_after_trim = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert status_after_trim['status'] == 'succeeded'
    assert status_after_trim['delta']['checked_inputs']['matches_queued_inputs'] is False
    assert status_after_trim['delta']['current_input_revision'] > after_edit['current_input_revision']
    assert _run_edit_delta(
        client_modules, '(m, i) => m.applyCheckDelta(i.held, i.job, false)',
        {'held': after_edit, 'job': status_after_trim},
    ) is None

    # Case B: now supersede P2 via an amendment publication AFTER a fresh check of D succeeded ->
    # P2's workspace moves to status='superseded' with revision += 1 (#4146), and D's check is stale.
    d_fresh = _schedule_read(h, d['id'])
    with transaction(h.app.state.engine) as db:
        p2_rev_before = db.get(m.Workspace, w2['id']).revision
    job2 = h.command('coordinator', 'job.create', {'workspace_id': d['id'], 'kind': 'validation'},
                     revision=d_fresh['workspace']['revision'])['job']['id']
    assert process_one(h.app.state.engine)
    assert h.get('coordinator', f'/api/jobs/{job2}/status')['job']['delta']['stale'] is False
    amend = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic Amendment Superseding P2', 'starts_on': '2026-10-20', 'ends_on': '2026-11-01',
        'base_publication_id': pub2_res['publication_id'],
    })['workspace']
    amend = h.lifecycle(amend, 'validate')['workspace']
    amend = h.lifecycle(amend, 'submit')['workspace']
    amend = h.lifecycle(amend, 'approve', role='approver')['workspace']
    h.lifecycle(amend, 'publish')
    with transaction(h.app.state.engine) as db:
        p2_ws = db.get(m.Workspace, w2['id'])
        assert p2_ws.status == 'superseded' and p2_ws.revision == p2_rev_before + 1
    stale_after_supersede = h.get('coordinator', f'/api/jobs/{job2}/status')['job']
    assert stale_after_supersede['delta']['stale'] is True
    assert stale_after_supersede['delta']['checked_inputs'] is None
    assert _run_edit_delta(
        client_modules, '(m, i) => m.applyCheckDelta(i.held, i.job, false)',
        {'held': d_fresh, 'job': stale_after_supersede},
    ) is None


@pytest.mark.parametrize('when', ['before_save', 'between_save_and_check', 'after_check'])
@pytest.mark.parametrize('kind', ['input', 'availability'])
def test_4146_edge_concurrent_input_or_availability_revision_bump(h, client_modules, when, kind):
    """#4146 & #3996: concurrent input_revision (policy) or availability_revision (leave) bump
    before save, between save and check, or after check ALWAYS forces applyCheckDelta -> null."""
    w, _, trainee, sup1, sup2, _ = _supervised_setup(h)
    worker_up(h)
    held = _schedule_read(h, w['id'])

    def bump():
        if kind == 'input':
            h.policy({'kind': 'min_rest', 'hours': 11})
        else:
            h.command('coordinator', 'availability.record', {
                'person_id': h.seed['people'][0], 'kind': 'actual_absence',
                'start': '2026-10-25T00:00:00+02:00', 'end': '2026-10-26T00:00:00+02:00',
                'private_reason': 'Synthetic concurrent leave',
            })

    if when == 'before_save':
        bump()

    s0 = held['shifts'][0]
    p0 = _shift_payload(held['workspace'], s0)
    for p in p0['participants']:
        if p['person_id'] == trainee:
            p['supervisor_person_id'] = sup2
    reply = h.command('coordinator', 'shift.update', p0, revision=held['workspace']['revision'])
    after_edit = _run_edit_delta(
        client_modules, '(m, i) => m.applyEditDelta(i.held, i.reply)', {'held': held, 'reply': reply},
    )
    assert after_edit is not None
    job_id = reply['delta']['validation_job_id']

    if when == 'between_save_and_check':
        bump()

    assert process_one(h.app.state.engine)

    if when == 'after_check':
        bump()

    job_status = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    patched = _run_edit_delta(
        client_modules, '(m, i) => m.applyCheckDelta(i.held, i.job, false)',
        {'held': after_edit, 'job': job_status},
    )
    assert patched is None
    proof = _run_edit_delta(
        client_modules, '(m, i) => m.checkOfShown(i.held, i.job)',
        {'held': after_edit, 'job': job_status},
    )
    assert proof == 'newer'


def test_open_next_editor_bonus_case_keeps_planner_memo_warm_and_avoids_whole_rota_reads(client_modules):
    """Bonus case (checkBusy() === true when check ends): applying the finished check delta in
    place keeps plannerMemo and scheduleCache warm so neither sayChecked nor closing the editor
    triggers wholeRota(); when inputs moved, it falls back and keeps Submit closed."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    auto_check = cut(source, r'\n(function autoCheck\([^\n]*\{.*?\n\})\n')
    say_checked = cut(source, r'\n(async function sayChecked\([^\n]*\{.*?\n\})\n')
    edit_uri = json.dumps((client_modules / 'edit_delta.js').as_uri())

    got = node(f"const {{applyCheckDelta, checkOfShown}} = await import({edit_uri});" + r"""
const runScenario = async (movedInputs, deltaActivity = 103) => {
  const w = { id: 'w1', revision: 5, content_revision: 3, status: 'draft', archived_at: null, base_publication_id: null,
    validation_current: false, validation: { scope: 'command_changes', fingerprint: 'old', evaluated_at: '2026-10-05T10:00:00Z', findings: [], coverage: [] } };
  const draft = { partial: false, inputs_behind: false, workspace: w, shifts: [], wishes: [],
    current_fingerprint: 'provisional-5', current_input_revision: 10, current_availability_revision: 4,
    health: { checked: false } };
  const scheduleCache = { drafts: new Map([['w1', draft]]) };
  let plannerMemo = { id: 'w1', offset: 0, page: { workspaces: [{ id: 'w1', revision: 5, health: { checked: false } }], total: 1, has_more: false } };
  const draftReadIn = 'month', schedView = 'month';
  let seenActivity = 100;
  let busy = true, forgotSchedule = 0, wholeRotaCalls = 0, redraws = 0, warmOnClose = null;
  let me = { id: 'u1' }, autoCheckKey = '', autoChecking = false, checkExplicit = false,
    checkStarted = 0, checkStop = null, checkCancelled = '', checkUnstarted = '', checkSync = false, checkJob = null,
    checkDueTimer = 0, checkSettleTimer = 0, renderSerial = 1, renderedSerial = 1, redrawOwed = false, refreshFailed = false,
    heldRenderSerial = 0, drawFailure = null, checkLost = '';
  let scheduledShow = null;
  globalThis.window = {
    clearTimeout() {},
    setTimeout(fn) { scheduledShow = fn; return 1; },
  };
  globalThis.document = { querySelector: () => null };
  const drawnDrafts = new Map([[1, draft]]);
  const proofs = [];
  const manualRequests = new Map(), checksEnded = new Set(), checkGone = '', checkTaken = new Set(), checkOwed = new Map(), checkSettled = new Map(),
    fixCache = new Map(), saveCheckClock = { since: () => 0, clear: () => {} },
    serverChecking = () => true, workersKnown = () => true, probeWorkers = () => {}, reprobeWorkers = () => Promise.resolve(),
    ownSavingNow = () => false, keepCheckRow = () => {}, forgetReads = () => {},
    inputsMoved = () => movedInputs,
    forgetWholeRead = () => {}, checkViewDraft = () => 'w1', readAfresh = () => {}, adoptCheckActivity = () => {},
    checkBusy = () => busy, loadNavBadges = () => Promise.resolve(),
    checkStoppable = () => {}, say = () => {}, reportError = () => {}, sessionChanged = () => false, transientRead = () => false,
    stoppedWords = () => ({ lead: '', cause: '' }), checkRefused = () => false, CHECK_AGAIN = 'Check again',
    checkMissedStart = () => false, CHECK_NOT_STARTED = 'not started', CheckJobStopped = class extends Error {},
    checkSettledWords = () => 'checked',
    sayCheckEnded = (_k, _w, _j, proof) => { proofs.push(proof); return true; };
  const forgetSchedule = () => { forgotSchedule++; plannerMemo = null; scheduleCache.drafts.clear(); };
  const wholeRota = async () => { wholeRotaCalls++; return { ...draft, workspace: { ...w, validation_current: true } }; };
  const rotaMeta = async () => ({ workspace: { ...w, validation_current: true } });
  const fixListFor = async (_id, d) => ({ revision: d.workspace.revision, summary: { checking: false, must: 0, since: { cleared: 0 } } });
  const redraw = async () => {
    redraws++;
    const memo = plannerMemo;
    const heldNow = scheduleCache.drafts.get('w1');
    warmOnClose = !!memo && !!heldNow && draftReadIn === schedView;
    if (!warmOnClose) await wholeRota();
    renderSerial++; renderedSerial = renderSerial;
  };
  let resolveCheck;
  const runCheck = () => new Promise(r => { resolveCheck = r; });
""" + auto_check + "\n" + say_checked + r"""
  autoCheck(draft);
  resolveCheck({
    id: 'j-5', workspace_id: 'w1', kind: 'validation', status: 'succeeded',
    delta: {
      kind: 'complete_check', workspace_id: 'w1', revision: 5, stale: false, partial: false,
      current_fingerprint: 'canon-5', current_input_revision: 10, current_availability_revision: 4,
      activity: deltaActivity, activity_delta: 3,
      checked_inputs: {
        workspace_id: 'w1', revision: 5, content_revision: 3,
        input_revision: 10, availability_revision: 4,
        fingerprint: 'canon-5', matches_queued_inputs: true,
      },
      health: { checked: true, fresh: true, summary: { fix_list: { summary: { must: 0 } } } },
      validation: { valid: true, error_count: 0, warning_count: 0, fingerprint: 'canon-5',
        evaluated_at: '2026-10-05T10:00:05Z', findings: [], coverage: [] },
    },
  });
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  const afterSettleWhileBusy = {
    forgotSchedule,
    wholeRotaCalls,
    memoWarm: plannerMemo !== null,
    listRowHealthFresh: plannerMemo?.page?.workspaces?.[0]?.health?.fresh ?? null,
    cachedFp: scheduleCache.drafts.get('w1')?.current_fingerprint ?? null,
    cachedCurrent: scheduleCache.drafts.get('w1')?.workspace?.validation_current ?? null,
    seenActivity,
    proofs: [...proofs],
  };
  // User closes the next session editor -> settle timer runs show() -> redraw(true).
  busy = false;
  scheduledShow();
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
  return { afterSettleWhileBusy, redraws, warmOnClose, wholeRotaCallsAfterClose: wholeRotaCalls };
};
console.log(JSON.stringify({ steady: await runScenario(false, 103), concurrentOther: await runScenario(false, 104), moved: await runScenario(true, 103) }));
""")
    assert got['steady'] == {
        'afterSettleWhileBusy': {
            'forgotSchedule': 0,
            'wholeRotaCalls': 0,
            'memoWarm': True,
            'listRowHealthFresh': True,
            'cachedFp': 'canon-5',
            'cachedCurrent': True,
            'seenActivity': 103,
            'proofs': ['current'],
        },
        'redraws': 1,
        'warmOnClose': True,
        'wholeRotaCallsAfterClose': 0,
    }
    # When another write in the department also moved activity (104 != 100 + 3), seenActivity MUST NOT advance.
    assert got['concurrentOther']['afterSettleWhileBusy']['seenActivity'] == 100
    assert got['moved']['afterSettleWhileBusy']['forgotSchedule'] == 1
    assert got['moved']['afterSettleWhileBusy']['memoWarm'] is False
    assert got['moved']['afterSettleWhileBusy']['seenActivity'] == 100
    assert got['moved']['afterSettleWhileBusy']['proofs'] == ['newer']
    assert got['moved']['warmOnClose'] is False
    assert got['moved']['wholeRotaCallsAfterClose'] >= 1
