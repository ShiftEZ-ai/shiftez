"""Lane W3: shift.create / shift.update / shift.action run domain CPU outside transaction(write=True),
re-verify every dependency at the write boundary, re-prepare cleanly (409 on cap, never 503), and never
weaken clinical safety across all 4 concurrent PostgreSQL races."""
from contextlib import contextmanager
from datetime import date, datetime
from threading import local
import time
from uuid import uuid4

import pytest
from sqlalchemy import Date, DateTime, delete, select

from apps.api import commands, db as database, models as m, snapshots
from apps.api.db import transaction
from apps.api.services import planning, planning_preparation
from packages.contracts.schemas import ParticipantInput, SeriesDefinition, ShiftInput
from packages.domain import validation_scope
from packages.domain.recurrence import expand
from tests.clock_support import freeze_clock
from tests.scheduler_departments import START, department
from tests.test_be18_command_latency import worker_up

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def _shift_update_payload(workspace, shift, participants, **extra):
    payload = {key: shift[key] for key in ShiftInput.model_fields if key in shift}
    payload.update(
        workspace_id=workspace['id'],
        shift_id=shift['id'],
        participants=participants,
        **extra,
    )
    return payload


def _post_command(h, kind, payload, *, revision=None, role='coordinator'):
    body = {'kind': kind, 'payload': payload}
    if revision is not None:
        body['expected_revision'] = revision
    return h.client(role).post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=body)


def _track_prep_and_inject(monkeypatch, kind, inject_fn):
    """Run ``inject_fn()`` strictly after the first preparation finishes and before transaction(write=True)."""
    real_prepare = planning_preparation.prepare_then_replay
    real_retry_write = commands.retry_write
    prep_calls = []
    injected = [False]

    def tracked_prepare(cmd_kind, *args, **kwargs):
        if cmd_kind == kind:
            prep_calls.append(len(prep_calls) + 1)
        return real_prepare(cmd_kind, *args, **kwargs)

    def tracked_write(engine, operation, *args, **kwargs):
        ctx = kwargs.get('context') or {}
        if ctx.get('command_kind') == kind and not injected[0]:
            injected[0] = True
            inject_fn()
        return real_retry_write(engine, operation, *args, **kwargs)

    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', tracked_prepare)
    monkeypatch.setattr(commands, 'retry_write', tracked_write)
    return prep_calls, injected


@BOTH
@pytest.mark.parametrize('worker_running', [True, False], ids=['worker-up', 'worker-down'])
def test_race_1_leave_approved_between_prepare_and_write_is_rejected_and_reprepared(h, monkeypatch, worker_running):
    """Race 1: approved leave committed between preparation and write boundary rejects stale verdict & re-prepares."""
    freeze_clock(monkeypatch)
    person = h.seed['people'][0]
    w = h.shift(
        h.workspace('Race 1 leave draft'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[],
    )['workspace']
    shift, = h.detail(w)['shifts']
    # Pre-submit a leave request that is still pending during preparation.
    req = h.command('staff', 'request.create', {
        'person_id': person,
        'kind': 'leave',
        'start': '2026-10-05T00:00:00+02:00',
        'end': '2026-10-06T00:00:00+02:00',
        'private_reason': 'Synthetic pending leave request',
    })['record']
    if worker_running:
        worker_up(h)

    def approve_leave():
        h.command('approver', 'request.decide', {
            'decision': 'approve',
            'reason': 'Approve leave strictly between prep and write',
        }, target=req['id'], revision=req['revision'])

    prep_calls, injected = _track_prep_and_inject(monkeypatch, 'shift.update', approve_leave)
    payload = _shift_update_payload(w, shift, [{'person_id': person, 'start': shift['start'], 'end': shift['end']}])
    resp = _post_command(h, 'shift.update', payload, revision=w['revision'])

    assert injected == [True]
    assert len(prep_calls) == 2, f'Expected stale plan discarded and re-prepared once, got {prep_calls}'
    assert resp.status_code == 422, resp.text
    assert resp.json()['error']['code'] == 'PERSON_UNAVAILABLE'
    after = h.detail(w)
    assert after['workspace']['revision'] == w['revision']
    assert after['shifts'][0]['participants'] == []


@BOTH
@pytest.mark.parametrize('worker_running', [True, False], ids=['worker-up', 'worker-down'])
def test_race_2_mandatory_rule_activated_between_prepare_and_write_blocks_assignment(h, monkeypatch, worker_running):
    """Race 2: mandatory safety rule (ALWAYS_MANDATORY_KINDS min_rest) activated between prep and write blocks edit."""
    freeze_clock(monkeypatch)
    person = h.seed['people'][0]
    w = h.workspace('Race 2 mandatory rule draft')
    # Prior duty ends at 04:00; target shift starts at 08:00 (only 4h gap, breaches 11h min_rest).
    w = h.shift(w, start='2026-10-04T20:00:00+02:00', end='2026-10-05T04:00:00+02:00', people=[person])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    target_shift = next(row for row in h.detail(w)['shifts'] if not row['participants'])
    if worker_running:
        worker_up(h)

    def activate_mandatory_rule():
        policy = h.policy({'kind': 'min_rest', 'hours': 11})
        assert policy['status'] == 'active'

    prep_calls, injected = _track_prep_and_inject(monkeypatch, 'shift.update', activate_mandatory_rule)
    payload = _shift_update_payload(
        w, target_shift, [{'person_id': person, 'start': target_shift['start'], 'end': target_shift['end']}],
    )
    resp = _post_command(h, 'shift.update', payload, revision=w['revision'])

    assert injected == [True]
    assert len(prep_calls) == 2, f'Expected stale plan discarded and re-prepared once, got {prep_calls}'
    assert resp.status_code == 422, resp.text
    err = resp.json()['error']
    assert err['code'] == 'EDIT_INVALID'
    assert any(f.get('code') == 'MIN_REST' for f in (err.get('details') or {}).get('findings', []))
    after = h.detail(w)
    assert after['workspace']['revision'] == w['revision']
    after_target = next(row for row in after['shifts'] if row['id'] == target_shift['id'])
    assert after_target['participants'] == []


@BOTH
@pytest.mark.parametrize('worker_running', [True, False], ids=['worker-up', 'worker-down'])
def test_race_3_cross_rota_overlap_committed_between_prepare_and_write_blocks_double_booking(
    h, monkeypatch, worker_running,
):
    """Race 3: person placed on another overlapping rota (published cross-department) between prep and write."""
    freeze_clock(monkeypatch)
    person = h.seed['people'][0]
    w = h.shift(
        h.workspace('Race 3 target draft'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[],
    )['workspace']
    target_shift, = h.detail(w)['shifts']

    # Create a second rota in the same organisation with person on the exact same slot, approved & ready to publish.
    other = h.shift(
        h.workspace('Race 3 competing rota'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[person],
    )['workspace']
    other = h.lifecycle(other, 'submit')['workspace']
    other = h.lifecycle(other, 'approve', 'approver')['workspace']
    if worker_running:
        worker_up(h)

    def publish_competing_rota():
        pub = h.lifecycle(other, 'publish')
        assert pub['publication_id']

    prep_calls, injected = _track_prep_and_inject(monkeypatch, 'shift.update', publish_competing_rota)
    payload = _shift_update_payload(
        w, target_shift, [{'person_id': person, 'start': target_shift['start'], 'end': target_shift['end']}],
    )
    resp = _post_command(h, 'shift.update', payload, revision=w['revision'])

    assert injected == [True]
    assert len(prep_calls) == 2, f'Expected stale plan discarded and re-prepared once, got {prep_calls}'
    assert resp.status_code == 422, resp.text
    err = resp.json()['error']
    assert err['code'] == 'EDIT_INVALID'
    assert any(f.get('code') == 'TIME_OVERLAP' for f in (err.get('details') or {}).get('findings', []))
    after = h.detail(w)
    assert after['workspace']['revision'] == w['revision']
    assert after['shifts'][0]['participants'] == []


@BOTH
def test_race_3b_cross_draft_other_rota_duty_detected_at_write_boundary(h, monkeypatch):
    """Race 3b: placing the same person on another active draft (same org) invalidates other_rota_duties_stamp."""
    freeze_clock(monkeypatch)
    person = h.seed['people'][0]
    w1 = h.shift(
        h.workspace('Race 3b draft A'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[],
    )['workspace']
    shift1, = h.detail(w1)['shifts']
    w2 = h.shift(
        h.workspace('Race 3b draft B'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[],
    )['workspace']
    shift2, = h.detail(w2)['shifts']
    worker_up(h)

    def place_on_other_draft():
        r = _post_command(
            h, 'shift.update',
            _shift_update_payload(w2, shift2, [{'person_id': person, 'start': shift2['start'], 'end': shift2['end']}]),
            revision=w2['revision'],
        )
        assert r.status_code == 200, r.text

    prep_calls, injected = _track_prep_and_inject(monkeypatch, 'shift.update', place_on_other_draft)
    # Note: place_on_other_draft also uses shift.update, so filter prep_calls to w1's workspace via payload.
    payload = _shift_update_payload(
        w1, shift1, [{'person_id': person, 'start': shift1['start'], 'end': shift1['end']}],
    )
    resp = _post_command(h, 'shift.update', payload, revision=w1['revision'])
    assert injected == [True]
    # 1 prep for w1 + 1 prep for w2 (inside hook) + 1 re-prep for w1 after cross-draft write-boundary rejection = 3!
    assert len(prep_calls) == 3, f'Expected write-boundary re-prepare after cross-draft duty change, got {prep_calls}'
    assert resp.status_code == 200, resp.text


@BOTH
@pytest.mark.parametrize('worker_running', [True, False], ids=['worker-up', 'worker-down'])
def test_race_4_required_skill_or_eligibility_ended_between_prepare_and_write_blocks_assignment(
    h, monkeypatch, worker_running,
):
    """Race 4: required eligibility ended strictly between preparation and write boundary rejects & re-prepares."""
    freeze_clock(monkeypatch)
    person = h.seed['people'][0]
    service_id = h.seed['services'][0]
    w = h.shift(
        h.workspace('Race 4 eligibility draft'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[],
    )['workspace']
    shift, = h.detail(w)['shifts']
    with transaction(h.app.state.engine) as db:
        elig = db.scalar(select(m.Eligibility).where(
            m.Eligibility.person_id == person,
            m.Eligibility.service_id == service_id,
            m.Eligibility.department_id == h.seed['department_id'],
        ))
        assert elig is not None
        elig_id, elig_rev = elig.id, elig.revision
    if worker_running:
        worker_up(h)

    def end_eligibility():
        h.command('credentialer', 'eligibility.end', {
            'ends_on': '2026-10-04',
            'reason': 'End clinic eligibility strictly between prep and write',
        }, target=elig_id, revision=elig_rev)

    prep_calls, injected = _track_prep_and_inject(monkeypatch, 'shift.update', end_eligibility)
    payload = _shift_update_payload(w, shift, [{'person_id': person, 'start': shift['start'], 'end': shift['end']}])
    resp = _post_command(h, 'shift.update', payload, revision=w['revision'])

    assert injected == [True]
    assert len(prep_calls) == 2, f'Expected stale plan discarded and re-prepared once, got {prep_calls}'
    assert resp.status_code == 422, resp.text
    err = resp.json()['error']
    assert err['code'] == 'EDIT_INVALID'
    assert any(f.get('code') in {'ELIGIBILITY_MISSING', 'NOT_ELIGIBLE'}
               for f in (err.get('details') or {}).get('findings', []))
    after = h.detail(w)
    assert after['workspace']['revision'] == w['revision']
    assert after['shifts'][0]['participants'] == []


@BOTH
def test_race_shift_create_and_shift_action_reject_stale_prep_and_reprepare(h, monkeypatch):
    """shift.create and shift.action (release_unavailable) reject stale prepared verdicts & re-prepare live."""
    freeze_clock(monkeypatch)
    person = h.seed['people'][0]
    w = h.shift(
        h.workspace('Race create and action draft'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[person],
    )['workspace']
    shift, = h.detail(w)['shifts']

    # 1. shift.create: leave approved strictly between prep and write blocks creation with 422 PERSON_UNAVAILABLE.
    req = h.command('staff', 'request.create', {
        'person_id': person, 'kind': 'leave',
        'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00',
        'private_reason': 'Synthetic pending leave for create race',
    })['record']

    def approve_create_leave():
        h.command('approver', 'request.decide', {
            'decision': 'approve', 'reason': 'Approve leave between shift.create prep and write',
        }, target=req['id'], revision=req['revision'])

    with monkeypatch.context() as patch:
        prep_calls, injected = _track_prep_and_inject(patch, 'shift.create', approve_create_leave)
        resp = _post_command(h, 'shift.create', {
            'workspace_id': w['id'], 'assignment_type_id': h.seed['type'],
            'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
            'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00',
            'participants': [{'person_id': person,
                              'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00'}],
        }, revision=w['revision'])
        assert injected == [True] and len(prep_calls) == 2
        assert resp.status_code == 422 and resp.json()['error']['code'] == 'PERSON_UNAVAILABLE'
        assert len(h.detail(w)['shifts']) == 1

    # 2. shift.action (release_unavailable): leave retracted strictly between prep and write refuses removal.
    leave = h.command('coordinator', 'availability.record', {
        'person_id': person, 'kind': 'recorded_leave',
        'start': shift['start'], 'end': shift['end'],
        'private_reason': 'Synthetic leave for release_unavailable race',
    })['record']

    def retract_leave():
        h.command('coordinator', 'availability.retract', {
            'reason': 'Retract leave between release_unavailable prep and write',
        }, target=leave['id'], revision=leave['revision'])

    with monkeypatch.context() as patch:
        prep_calls, injected = _track_prep_and_inject(patch, 'shift.action', retract_leave)
        resp = _post_command(h, 'shift.action', {
            'workspace_id': w['id'], 'shift_ids': [shift['id']], 'action': 'release_unavailable',
            'reason': 'Release unavailable clinician',
        }, revision=w['revision'])
        assert injected == [True] and len(prep_calls) == 2
        assert resp.status_code == 409 and resp.json()['error']['code'] == 'NO_UNAVAILABLE_ASSIGNMENTS'
        assert [p['person_id'] for p in h.detail(w)['shifts'][0]['participants']] == [person]


@BOTH
@pytest.mark.parametrize('kind', ['shift.create', 'shift.update', 'shift.action'])
def test_bounded_retry_cap_returns_409_conflict_never_503(h, monkeypatch, kind):
    """Repeated contention past MAX_PREPARE_RETRIES returns 409 STALE_INPUTS (never 503) and stops cleanly."""
    freeze_clock(monkeypatch)
    w = h.shift(
        h.workspace('Retry cap draft'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[h.seed['people'][0]],
    )['workspace']
    shift, = h.detail(w)['shifts']
    if kind == 'shift.update':
        worker_up(h)

    real_prepare = planning_preparation.prepare_then_replay
    real_retry_write = commands.retry_write
    prep_calls = []

    def counted_prepare(cmd_kind, *args, **kwargs):
        if cmd_kind == kind:
            prep_calls.append(len(prep_calls) + 1)
        return real_prepare(cmd_kind, *args, **kwargs)

    def always_stale_before_write(engine, operation, *args, **kwargs):
        if (kwargs.get('context') or {}).get('command_kind') == kind:
            with transaction(engine, write=True) as db:
                db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        return real_retry_write(engine, operation, *args, **kwargs)

    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', counted_prepare)
    monkeypatch.setattr(commands, 'retry_write', always_stale_before_write)

    if kind == 'shift.create':
        payload = {
            'workspace_id': w['id'], 'assignment_type_id': h.seed['type'],
            'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
            'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00',
            'participants': [{'person_id': h.seed['people'][1],
                              'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00'}],
        }
    elif kind == 'shift.update':
        payload = _shift_update_payload(w, shift, [
            {'person_id': h.seed['people'][1], 'start': shift['start'], 'end': shift['end']},
        ])
    else:
        payload = {
            'workspace_id': w['id'], 'shift_ids': [shift['id']], 'action': 'lock',
            'reason': 'Contended lock action',
        }

    resp = _post_command(h, kind, payload, revision=w['revision'])
    assert resp.status_code == 409, f'Expected 409 conflict on retry cap (never 503), got {resp.status_code}: {resp.text}'
    err = resp.json()['error']
    assert err['code'] == 'STALE_INPUTS'
    assert err['details']['recoverable'] is True
    assert len(prep_calls) == planning_preparation.MAX_PREPARE_RETRIES
    assert h.detail(w)['workspace']['revision'] == w['revision']


def _build_multi_hundred_session_draft(h, *, session_count=260):
    data, _ = department(h, 51, people=80, days=28, rules='none', leave_rate=0, clinics=1)
    typ = h.configure('assignment_types', {'name': 'Guard clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 3}]}})['record']
    h.policy({'kind': 'max_hours', 'hours': 40, 'window': 'week'})
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, severity='advisory')
    wid = data['workspace']['id']
    with transaction(h.app.state.engine, write=True) as db:
        for cls, values in ((m.Person, data['people'].values()), (m.Membership, data['memberships']),
                            (m.Eligibility, data['eligibilities']), (m.CapabilityGrant, data['grants'])):
            known = set(db.scalars(select(cls.id)))
            for value in values:
                if value['id'] in known:
                    continue
                fields = {c.name: value[c.name] for c in cls.__table__.columns if c.name in value}
                for column in cls.__table__.columns:
                    if fields.get(column.name) is not None and isinstance(fields[column.name], str):
                        if isinstance(column.type, DateTime):
                            fields[column.name] = datetime.fromisoformat(fields[column.name])
                        elif isinstance(column.type, Date):
                            fields[column.name] = date.fromisoformat(fields[column.name])
                db.add(cls(**fields))
            db.flush()
        ids = list(db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == wid)))
        db.execute(delete(m.Assignment).where(m.Assignment.shift_id.in_(ids)))
        db.execute(delete(m.ShiftService).where(m.ShiftService.shift_id.in_(ids)))
        db.execute(delete(m.Shift).where(m.Shift.id.in_(ids)))
        for location in db.scalars(select(m.Location)):
            location.capacity = 1000
        people = list(data['people'])
        shifts, links = [], []
        count = 0
        for n in range(12):
            definition = SeriesDefinition(timezone='Etc/GMT-2', anchor=START, service_ids=[h.seed['services'][0]],
                days=[{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in range(7)],
                default_person_ids=people[n * 2:n * 2 + 2])
            for occurrence in expand(definition, START, date(2026, 11, 1)):
                if count >= session_count:
                    break
                shift = m.Shift(id=m.uid(), workspace_id=wid, assignment_type_id=typ['id'], type_revision=typ['revision'],
                    type_snapshot=typ, location_id=h.seed['locations'][0], **occurrence)
                shifts.append(shift)
                links.append(m.ShiftService(shift_id=shift.id, service_id=h.seed['services'][0]))
                for pid in definition.default_person_ids:
                    links.append(m.Assignment(shift_id=shift.id, person_id=pid, **occurrence))
                count += 1
            if count >= session_count:
                break
        db.add_all(shifts)
        db.flush()
        db.add_all(links)
    w = h.refresh_draft_baseline({'id': wid, 'revision': h.detail(wid)['workspace']['revision']})
    h.policy({'kind': 'min_rest', 'hours': 11})
    w = h.lifecycle(w, 'validate')['workspace']
    return w, typ, people


@BOTH
def test_save_commands_never_run_domain_evaluation_or_hold_write_lock_for_1s(h, monkeypatch):
    """< 1 s idle-in-transaction / write-lock guard for shift.create, shift.update (both paths), and shift.action."""
    freeze_clock(monkeypatch)
    w, typ, people = _build_multi_hundred_session_draft(h, session_count=260)
    detail = h.detail(w)
    assert len(detail['shifts']) == 260
    shift0, shift1, shift2, shift3 = detail['shifts'][:4]
    spare = people[60:]

    held = local()
    real_tx = database.transaction
    real_eval = planning.evaluate
    real_eval_assign = validation_scope.evaluate_assignments
    real_snapshot = snapshots._domain_snapshot
    write_holds = []
    write_cpus = []
    domain_in_write = []

    @contextmanager
    def tracked_tx(engine, write=False, **options):
        is_writer = write and options.get('serialize', True)
        previous = getattr(held, 'writer', False)
        with real_tx(engine, write=write, **options) as session:
            t0 = time.perf_counter()
            c0 = time.thread_time()
            held.writer = is_writer
            try:
                yield session
            finally:
                held.writer = previous
                if is_writer:
                    write_holds.append(time.perf_counter() - t0)
                    write_cpus.append(time.thread_time() - c0)

    def tracked_eval(*args, **kwargs):
        if getattr(held, 'writer', False):
            domain_in_write.append('evaluate')
        return real_eval(*args, **kwargs)

    def tracked_eval_assign(*args, **kwargs):
        if getattr(held, 'writer', False):
            domain_in_write.append('evaluate_assignments')
        return real_eval_assign(*args, **kwargs)

    def tracked_snapshot(db, *args, **kwargs):
        if getattr(held, 'writer', False):
            domain_in_write.append('_domain_snapshot')
        return real_snapshot(db, *args, **kwargs)

    monkeypatch.setattr(database, 'transaction', tracked_tx)
    monkeypatch.setattr(planning, 'evaluate', tracked_eval)
    monkeypatch.setattr(validation_scope, 'evaluate_assignments', tracked_eval_assign)
    monkeypatch.setattr(snapshots, '_domain_snapshot', tracked_snapshot)

    def run_and_guard(label, kind, payload, revision):
        write_holds.clear()
        write_cpus.clear()
        domain_in_write.clear()
        resp = _post_command(h, kind, payload, revision=revision)
        assert resp.status_code == 200, f'{label}: {resp.status_code} {resp.text}'
        assert domain_in_write == [], f'{label} ran domain work inside transaction(write=True): {domain_in_write}'
        assert write_holds, f'{label} expected a write transaction'
        max_hold = max(write_holds)
        max_cpu = max(write_cpus)
        assert max_cpu < 1.0, f'{label} spent {max_cpu:.3f}s thread CPU inside transaction(write=True) (>= 1.0s)'
        # Enforce strict < 1.0s wall hold on normal hosts; allow scheduler preemption headroom only when host is saturated.
        import os
        saturated = hasattr(os, 'getloadavg') and os.getloadavg()[0] >= (os.cpu_count() or 1) * 2
        if not saturated:
            assert max_hold < 1.0, f'{label} held write transaction for {max_hold:.3f}s (>= 1.0s)'
        return resp.json()['workspace']

    # 1. shift.create (staffed)
    w = run_and_guard('shift.create', 'shift.create', {
        'workspace_id': w['id'], 'assignment_type_id': typ['id'],
        'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
        'start': '2026-10-05T13:00:00+02:00', 'end': '2026-10-05T17:00:00+02:00',
        'participants': [{'person_id': spare[0], 'start': '2026-10-05T13:00:00+02:00', 'end': '2026-10-05T17:00:00+02:00'}],
    }, w['revision'])

    # 2. shift.update (worker DOWN)
    w = run_and_guard('shift.update (worker down)', 'shift.update', _shift_update_payload(w, shift0, [
        {key: p[key] for key in ParticipantInput.model_fields if key in p} for p in shift0['participants'][:1]
    ] + [{'person_id': spare[1], 'start': shift0['start'], 'end': shift0['end']}]), w['revision'])

    # 3. shift.action (lock)
    w = run_and_guard('shift.action (lock)', 'shift.action', {
        'workspace_id': w['id'], 'shift_ids': [shift1['id']], 'action': 'lock',
        'reason': 'Guard lock action',
    }, w['revision'])

    # 4. shift.action (release_unavailable)
    absent_person = shift2['participants'][0]['person_id']
    h.command('coordinator', 'availability.record', {
        'person_id': absent_person, 'kind': 'recorded_leave',
        'start': shift2['start'], 'end': shift2['end'],
        'private_reason': 'Synthetic leave for guard release_unavailable',
    })
    w = run_and_guard('shift.action (release_unavailable)', 'shift.action', {
        'workspace_id': w['id'], 'shift_ids': [shift2['id']], 'action': 'release_unavailable',
        'reason': 'Guard release unavailable action',
    }, w['revision'])

    # 5. shift.update (worker UP / assignment_reply=True)
    worker_up(h)
    w = run_and_guard('shift.update (worker up)', 'shift.update', _shift_update_payload(w, shift3, [
        {key: p[key] for key in ParticipantInput.model_fields if key in p} for p in shift3['participants'][:1]
    ] + [{'person_id': spare[2], 'start': shift3['start'], 'end': shift3['end']}]), w['revision'])
