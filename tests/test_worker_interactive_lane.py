"""The worker's interactive lane answers short read-only jobs beside a running rota check, and only those."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from apps.api import models as m
from apps.api.db import DatabaseWriteDeferred, transaction
from apps.api.settings import Settings
from apps.api.services import planner_tools, planning, staffing
from apps.worker import main as worker
from packages.domain import feasibility
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from tests.clock_support import freeze_clock
from tests.governance_support import identity
from tests.test_open_swaps import payload as open_swap
from tests.test_organisation_isolation import EFFECTIVE, OTHER, second_organisation
from tests.test_staff_swaps import ordered_clock

both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)

WAIT = 60  # upper bound for a blocked thread; every wait ends on an event, never on time
LANE = worker.INTERACTIVE_KINDS


def drain(h):
    """Run the checks a fixture queued, so each test starts with an empty queue."""
    for _ in range(10):
        if not worker.process_one(h.app.state.engine):
            return
    pytest.fail('queue did not drain')


def queue_check(h, workspace):
    workspace = h.detail(workspace)['workspace']
    return h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'validation'},
                     revision=workspace['revision'])['job']


def queue_fill(h, workspace, shift_id):
    workspace = h.detail(workspace)['workspace']
    response = h.client('coordinator').post('/api/planner/fill-options?async_options=true', json={
        'workspace_id': workspace['id'], 'shift_id': shift_id, 'expected_revision': workspace['revision']})
    assert response.status_code == 202, response.text
    return response.json()['job']


def queue_preview(h, workspace, shift_id):
    workspace = h.detail(workspace)['workspace']
    response = h.client('coordinator').post('/api/planner/preview?async_preview=true', json={
        'kind': 'shift.action', 'expected_revision': workspace['revision'],
        'payload': {'workspace_id': workspace['id'], 'shift_ids': [shift_id], 'action': 'cancel',
                    'reason': 'Interactive lane preview'}})
    assert response.status_code == 202, response.text
    return response.json()['job']


def job(h, job_id):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job_id)
        return {'status': row.status, 'error_code': row.error_code, 'attempts': row.attempts, 'result': row.result}


def stored_check(h, workspace_id, job_id):
    with transaction(h.app.state.engine) as db:
        return (json.dumps(db.get(m.Workspace, workspace_id).validation, sort_keys=True),
                json.dumps(db.get(m.Job, job_id).result, sort_keys=True))


@pytest.fixture
def rota(h):
    workspace = h.shift(h.workspace('Interactive lane'), people=[])['workspace']
    drain(h)
    return workspace, h.detail(workspace)['shifts'][0]['id']


@pytest.fixture
def held_check(monkeypatch):
    """Hold a running rota check inside its read until the test releases it."""
    started, release = threading.Event(), threading.Event()
    original = planning.revalidate

    def held(*args, **kwargs):
        started.set()
        assert release.wait(WAIT)
        return original(*args, **kwargs)

    monkeypatch.setattr(planning, 'revalidate', held)
    return started, release


def run_main_in_background(h):
    outcome = []
    thread = threading.Thread(target=lambda: outcome.append(worker.process_one(h.app.state.engine)), daemon=True)
    thread.start()
    return thread, outcome


@both
def test_lane_answers_fill_options_before_a_running_check_ends_and_leaves_the_check_identical(
        h, rota, held_check, monkeypatch):
    workspace, shift_id = rota
    freeze_clock(monkeypatch)  # a stored check names the time it was made
    started, release = held_check
    release.set()
    # Two plain checks: the second is the reference, with the same stored-check history as the third.
    first = queue_check(h, workspace)
    assert worker.process_one(h.app.state.engine) and job(h, first['id'])['status'] == 'succeeded'
    reference = queue_check(h, workspace)
    assert worker.process_one(h.app.state.engine) and job(h, reference['id'])['status'] == 'succeeded'
    reference_validation, reference_result = stored_check(h, workspace['id'], reference['id'])
    revision_after_reference = h.detail(workspace)['workspace']['revision']

    started.clear()
    release.clear()
    check = queue_check(h, workspace)
    thread, outcome = run_main_in_background(h)
    try:
        assert started.wait(WAIT)
        fill = queue_fill(h, workspace, shift_id)  # queued after the check is running
        assert job(h, check['id'])['status'] == 'running'
        assert worker.process_one(h.app.state.engine, kinds=LANE)
        answered = job(h, fill['id'])
        assert answered['status'] == 'succeeded' and answered['result']['candidates']
        assert job(h, check['id'])['status'] == 'running'  # the candidate list arrived first
    finally:
        release.set()
        thread.join(WAIT)
    assert outcome == [True] and job(h, check['id'])['status'] == 'succeeded'
    assert stored_check(h, workspace['id'], check['id']) == (reference_validation, reference_result)
    assert h.detail(workspace)['workspace']['revision'] == revision_after_reference


@both
def test_lane_never_claims_a_kind_outside_its_allowlist(h, rota):
    workspace, _ = rota
    assert 'validation' not in LANE and LANE == frozenset({'fill_options', 'planner_preview'})
    queued = queue_check(h, workspace)
    assert worker.process_one(h.app.state.engine, kinds=LANE) is False
    assert job(h, queued['id'])['status'] == 'queued'
    lost = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 5)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Job).where(m.Job.id == queued['id']).values(
            status='running', attempts=1, started_at=lost, heartbeat_at=lost))
    # Lease recovery of other kinds also stays with the main loop.
    assert worker.process_one(h.app.state.engine, kinds=LANE) is False
    assert job(h, queued['id'])['status'] == 'running'
    assert worker.process_one(h.app.state.engine)
    assert job(h, queued['id'])['status'] == 'succeeded'


@both
def test_lane_and_main_loop_never_claim_the_same_job(h, rota):
    workspace, shift_id = rota
    engine = h.app.state.engine.execution_options(rota_defer_busy_writer=False)
    for _round in range(3):
        queued = queue_fill(h, workspace, shift_id)
        barrier, claims = threading.Barrier(2), {}

        def claim(name, **kwargs):
            barrier.wait(WAIT)
            claims[name] = worker.claim_pending(engine, **kwargs)

        threads = [threading.Thread(target=claim, args=('main',)),
                   threading.Thread(target=claim, args=('lane',), kwargs={'kinds': LANE})]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(WAIT)
        taken = [value['id'] for value in claims.values() if value]
        assert sorted(claims) == ['lane', 'main'] and taken == [queued['id']]
        assert job(h, queued['id'])['attempts'] == 1
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Job).where(m.Job.id == queued['id']).values(status='succeeded', completed_at=m.now()))


@both
def test_lost_lane_job_is_recovered_by_its_lease(h, rota):
    workspace, shift_id = rota
    queued = queue_fill(h, workspace, shift_id)
    claim = worker.claim_pending(h.app.state.engine, kinds=LANE)
    assert claim['id'] == queued['id']
    lost = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 5)
    with transaction(h.app.state.engine, write=True) as db:  # the lane died without a heartbeat
        db.execute(update(m.Job).where(m.Job.id == queued['id']).values(started_at=lost, heartbeat_at=lost))
    assert worker.process_one(h.app.state.engine, kinds=LANE)
    recovered = job(h, queued['id'])
    assert recovered['status'] == 'succeeded' and recovered['attempts'] == 2 and recovered['result']['candidates']


@both
def test_lane_preview_records_only_its_receipt(h):
    workspace = h.shift(h.workspace('Interactive lane preview'))['workspace']
    drain(h)
    before = h.detail(workspace)
    queued = queue_preview(h, workspace, before['shifts'][0]['id'])
    assert worker.process_one(h.app.state.engine, kinds=LANE)
    done = job(h, queued['id'])
    assert done['status'] == 'succeeded' and done['result']['committed'] is False
    assert h.detail(workspace) == before


@both
def test_lane_refuses_a_job_that_writes_rota_data_while_it_runs(h, rota, monkeypatch):
    workspace, shift_id = rota
    before = h.detail(workspace)
    original = staffing.fill_options

    def writes(db, actor, value, **kwargs):
        db.get(m.Workspace, value.workspace_id).name = 'Renamed by a candidate check'
        return original(db, actor, value, **kwargs)

    monkeypatch.setattr(staffing, 'fill_options', writes)
    queued = queue_fill(h, workspace, shift_id)
    assert worker.process_one(h.app.state.engine, kinds=LANE)
    refused = job(h, queued['id'])
    assert refused['status'] == 'failed' and refused['error_code'] == 'INTERACTIVE_WRITE_REFUSED'
    assert h.detail(workspace) == before


@both
def test_lane_refuses_a_kind_that_stores_a_check(h, rota):
    workspace, _ = rota
    queued = queue_check(h, workspace)
    before = stored_check(h, workspace['id'], queued['id'])[0]
    # A lane mistakenly allowed to run checks must not store one.
    assert worker.process_one(h.app.state.engine, kinds=frozenset({'validation'}))
    refused = job(h, queued['id'])
    assert refused['status'] == 'failed' and refused['error_code'] == 'INTERACTIVE_WRITE_REFUSED'
    assert stored_check(h, workspace['id'], queued['id'])[0] == before


@both
def test_lane_refuses_feasibility_before_staging_a_proof(h, rota, monkeypatch):
    workspace, _ = rota
    workspace = h.detail(workspace)['workspace']
    queued = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility'},
                       revision=workspace['revision'])['job']

    def unexpected_check(*args, **kwargs):
        pytest.fail('The interactive lane computed a feasibility proof')

    monkeypatch.setattr('packages.domain.feasibility.check', unexpected_check)
    engine = h.app.state.engine
    assert worker.process_one(engine, kinds=frozenset({'feasibility'}))
    refused = job(h, queued['id'])
    assert refused['status'] == 'failed' and refused['error_code'] == 'INTERACTIVE_WRITE_REFUSED'
    assert refused['result'] is None
    with transaction(engine) as db:
        assert db.scalar(select(m.JobFeasibilityResult.job_id)
                         .where(m.JobFeasibilityResult.job_id == queued['id'])) is None


def test_lane_loop_claims_only_its_kinds_and_waits_for_its_own_wake(monkeypatch):
    stopped, passes, waits = threading.Event(), [], []

    def one_pass(engine, *, settings, kinds, stop):
        passes.append(kinds)
        if len(passes) == 3:
            stopped.set()
        return len(passes) == 1  # work, then idle

    class Wake:
        def wait(self, seconds):
            waits.append(seconds)

        def clear(self):
            pass

    monkeypatch.setattr(worker, 'process_one', one_pass)
    worker.interactive_loop(None, Settings(), stopped, Wake())
    assert passes == [LANE, LANE, LANE]
    assert waits == [Settings().worker_poll_seconds] * 2  # no wait after a pass that worked


def test_check_lane_logs_frames_when_a_pass_fails(monkeypatch, caplog):
    stopped, wake = threading.Event(), threading.Event()
    wake.set()

    def fail(*args, **kwargs):
        stopped.set()
        raise RuntimeError('Synthetic failure details')

    monkeypatch.setattr(worker, 'process_one', fail)
    worker.interactive_loop(None, Settings(), stopped, wake, worker.CHECK_KINDS)
    record, = [item for item in caplog.records if item.getMessage() == 'interactive_pass_failed']
    assert (record.lane, record.error_code) == ('checks', 'RuntimeError')
    assert [(frame['file'], frame['function']) for frame in record.error_frames] == [
        ('apps/worker/main.py', 'interactive_loop')]
    assert 'Synthetic failure details' not in caplog.text
    # caplog.text formats only the message; the structured fields are what the log handler ships.
    assert 'Synthetic failure details' not in json.dumps(record.__dict__, default=str)


@both
def test_lane_claims_fill_options_while_a_generation_runs(h, rota):
    workspace, shift_id = rota
    queued = queue_fill(h, workspace, shift_id)
    with transaction(h.app.state.engine, write=True) as db:  # a main-loop generation is running
        fill = db.get(m.Job, queued['id'])
        generation = m.Job(kind='generation', workspace_id=fill.workspace_id, department_id=fill.department_id,
                           requested_by=fill.requested_by, input_fingerprint=fill.input_fingerprint, input_snapshot={},
                           status='running', started_at=m.now(), heartbeat_at=m.now(), attempts=1,
                           worker_id=worker.WORKER_ID)
        db.add(generation)
        db.flush()
        generation_id = generation.id
    assert worker.process_one(h.app.state.engine, kinds=LANE)
    done = job(h, queued['id'])
    assert done['status'] == 'succeeded' and done['attempts'] == 1 and done['result']['candidates']
    assert job(h, generation_id)['status'] == 'running'


@both
def test_checks_leave_a_slot_for_candidate_jobs_across_workers(h, rota, monkeypatch):
    workspace, shift_id = rota
    other = h.workspace('Second check')
    drain(h)
    engine = h.app.state.engine
    first = queue_check(h, workspace)
    assert worker.claim_pending(engine, kinds=worker.CHECK_KINDS)['id'] == first['id']
    monkeypatch.setattr(worker, 'WORKER_ID', 'second-test-worker')
    second = queue_check(h, other)
    fill = queue_fill(h, workspace, shift_id)

    # Another worker reaches the serialized claim after the first one took the check slot.
    with transaction(engine, write=True) as db:
        assert worker.claim_job(db, kinds=worker.CHECK_KINDS) is None
    assert worker.process_one(engine, kinds=LANE)
    assert job(h, fill['id'])['status'] == 'succeeded'
    assert job(h, second['id'])['status'] == 'queued'

    with transaction(engine, write=True) as db:
        db.get(m.Job, first['id']).status = 'succeeded'
    assert worker.claim_pending(engine, kinds=worker.CHECK_KINDS)['id'] == second['id']


@both
def test_edit_validation_jumps_an_older_background_check_without_extra_capacity(h, rota):
    """An edit check is first in the existing bounded check lane, while the older check remains queued."""
    workspace, _ = rota
    engine = h.app.state.engine
    background = queue_check(h, workspace)
    other = h.workspace('Interactive edit priority')
    with transaction(engine, write=True) as db:
        edit = m.Job(department_id=h.seed['department_id'], workspace_id=other['id'],
                     requested_by=h.seed['identities']['coordinator'], kind='validation',
                     input_fingerprint='e' * 64,
                     input_snapshot={'validation_basis': 'current'},
                     progress={'validation_priority': 'edit'},
                     status='queued')
        db.add(edit)
        db.flush()
        edit_id = edit.id
    claimed = worker.claim_pending(engine, kinds=worker.CHECK_KINDS)
    assert claimed['id'] == edit_id
    assert job(h, background['id'])['status'] == 'queued'


@both
def test_an_aged_background_check_beats_a_fresh_edit_after_thirty_seconds(h, rota):
    """Interactive priority cannot starve a background check past the bounded wait."""
    workspace, _ = rota
    engine = h.app.state.engine
    background = queue_check(h, workspace)
    other = h.workspace('Fresh edit priority')
    with transaction(engine, write=True) as db:
        old = db.get(m.Job, background['id'])
        old.created_at = m.now() - timedelta(seconds=31)
        edit = m.Job(department_id=h.seed['department_id'], workspace_id=other['id'],
                     requested_by=h.seed['identities']['coordinator'], kind='validation',
                     input_fingerprint='e' * 64,
                     input_snapshot={'validation_basis': 'current'},
                     progress={'validation_priority': 'edit'}, status='queued')
        db.add(edit)
        db.flush()
    claimed = worker.claim_pending(engine, kinds=worker.CHECK_KINDS)
    assert claimed['id'] == background['id']


@both
@pytest.mark.parametrize('kind,lane', [('feasibility', 'checks'), ('swap_audience', 'checks'), ('generation', 'main')])
def test_other_job_kinds_are_not_starved_by_continuous_edit_validations(h, monkeypatch, kind, lane):
    """Feasibility, swap audience, and generation jobs share the 30 s starvation bound and rank level with background checks."""
    from uuid import uuid4
    from tests.clock_support import freeze_clock

    clock = [m.now()]
    freeze_clock(monkeypatch, lambda: clock[0])
    engine = h.app.state.engine
    rotas = [h.workspace(f'Starvation {kind} {i}')['id'] for i in range(5)]
    drain(h)

    def make_row(ws_id, row_kind, created_at, progress=None):
        return m.Job(
            department_id=h.seed['department_id'], workspace_id=ws_id,
            requested_by=h.seed['identities']['coordinator'], kind=row_kind,
            input_fingerprint=uuid4().hex * 2,
            input_snapshot={'validation_request_key': uuid4().hex},
            progress=progress, status='queued', created_at=created_at,
        )

    t0 = clock[0]
    with transaction(engine, write=True) as db:
        target = make_row(rotas[4], kind, t0)
        db.add(target)
        db.flush()
        target_id = target.id
        # A newer background validation must not jump an older non-validation job.
        clock[0] += timedelta(milliseconds=10)
        bg = make_row(rotas[0], 'validation', clock[0])
        db.add(bg)
        db.flush()
        bg_id = bg.id
    kinds = worker.CHECK_KINDS if lane == 'checks' else None
    with transaction(engine, write=True) as db:
        first_claim = worker.claim_job(db, kinds=kinds)
        assert first_claim is not None and first_claim['id'] == target_id
        # Reset target back to queued to test sustained edit-priority pressure.
        row = db.get(m.Job, target_id)
        row.status, row.attempts, row.started_at, row.heartbeat_at, row.worker_id, row.progress = (
            'queued', 0, None, None, None, None,
        )
        db.get(m.Job, bg_id).status = 'succeeded'
        for r in rotas[:4]:
            clock[0] += timedelta(milliseconds=10)
            db.add(make_row(r, 'validation', clock[0], {'validation_priority': 'edit'}))

    claimed_at = None
    for step in range(30):
        with transaction(engine, write=True) as db:
            claimed = worker.claim_job(db, kinds=kinds)
        assert claimed is not None
        if claimed['id'] == target_id:
            claimed_at = (step, (clock[0] - worker.aware(claimed['queued_at'])).total_seconds())
            break
        clock[0] += timedelta(seconds=2)
        with transaction(engine, write=True) as db:
            done = db.get(m.Job, claimed['id'])
            done.status, done.completed_at = 'succeeded', clock[0]
            db.add(make_row(done.workspace_id, 'validation', clock[0], {'validation_priority': 'edit'}))
    assert claimed_at is not None and claimed_at[1] <= 32.0


@both
def test_real_planner_edit_commands_queue_edit_priority_without_leaking_progress(h):
    """Real POST /api/commands edits (shift.update, draft.move, Undo, Redo) get edit priority without leaking progress."""
    from uuid import uuid4
    from packages.contracts import schemas as s
    from tests.test_be18_command_latency import worker_up

    engine = h.app.state.engine
    bg_rota = h.workspace('Background queue rota')
    rota = h.workspace('Interactive real command rota')
    p1, p2 = h.seed['people'][:2]
    rota = h.shift(rota, '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00', people=[p1])['workspace']
    rota = h.shift(rota, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    rota = h.lifecycle(rota, 'validate')['workspace']
    worker_up(h)
    drain(h)

    client = h.client('coordinator')

    def post_cmd(body):
        res = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=body)
        assert res.status_code == 200, res.text
        return res.json()

    def queue_background_check():
        reply = post_cmd({'kind': 'job.create', 'expected_revision': bg_rota['revision'], 'payload': {
            'workspace_id': bg_rota['id'], 'kind': 'validation', 'automatic': False,
        }})
        bg_id = reply['job']['id']
        with transaction(engine) as db:
            assert db.get(m.Job, bg_id).progress is None
        return bg_id

    def verify_edit_priority_and_clean_reads(edit_job_id, bg_id):
        with transaction(engine) as db:
            row = db.get(m.Job, edit_job_id)
            assert row.status == 'queued'
            assert row.progress == {'validation_priority': 'edit'}
        for path in (f'/api/jobs/{edit_job_id}/status', f'/api/jobs/{edit_job_id}'):
            body = client.get(path).json()['job']
            assert body['progress'] is None
        listed = client.get('/api/jobs', params={'workspace_id': rota['id']}).json()['jobs']
        match = next(item for item in listed if item['id'] == edit_job_id)
        assert match['progress'] is None
        claimed = worker.claim_pending(engine, kinds=worker.CHECK_KINDS)
        assert claimed is not None and claimed['id'] == edit_job_id
        assert job(h, bg_id)['status'] == 'queued'
        # Clear claimed edit check and background check for the next command.
        with transaction(engine, write=True) as db:
            for jid in (edit_job_id, bg_id):
                row = db.get(m.Job, jid)
                row.status, row.completed_at = 'succeeded', m.now()

    def latest_queued_validation():
        with transaction(engine) as db:
            row = db.scalar(select(m.Job).where(
                m.Job.workspace_id == rota['id'], m.Job.kind == 'validation', m.Job.status == 'queued',
            ).order_by(m.Job.created_at.desc()))
            assert row is not None
            return row.id

    def shift_edit_body(w, shift, participants):
        fields = ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')
        return {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': {
            'workspace_id': w['id'], 'shift_id': shift['id'],
            **{key: shift[key] for key in fields},
            'participants': [{key: row[key] for key in s.ParticipantInput.model_fields if key in row}
                             for row in participants],
        }}

    # 1. Real shift.update (single-session assignment edit) + supersede clears progress on replaced queued row.
    shifts = h.detail(rota)['shifts']
    first_shift = next(row for row in shifts if row['participants'])
    second_shift = next(row for row in shifts if not row['participants'])
    bg_id = queue_background_check()
    rota = post_cmd(shift_edit_body(rota, first_shift, [
        {'person_id': p2, 'start': first_shift['start'], 'end': first_shift['end']},
    ]))['workspace']
    superseded_id = latest_queued_validation()
    # Second real shift.update supersedes the first queued edit validation before claim.
    first_shift = next(row for row in h.detail(rota)['shifts'] if row['id'] == first_shift['id'])
    rota = post_cmd(shift_edit_body(rota, first_shift, [
        {'person_id': p1, 'start': first_shift['start'], 'end': first_shift['end']},
    ]))['workspace']
    with transaction(engine) as db:
        superseded = db.get(m.Job, superseded_id)
        assert (superseded.status, superseded.error_code) == ('failed', 'STALE_INPUTS')
        assert superseded.progress is None
    verify_edit_priority_and_clean_reads(latest_queued_validation(), bg_id)

    # 2. Real draft.move
    detail = h.detail(rota)
    first_shift = next(row for row in detail['shifts'] if row['id'] == first_shift['id'])
    second_shift = next(row for row in detail['shifts'] if row['id'] == second_shift['id'])
    bg_id = queue_background_check()
    rota = post_cmd({'kind': 'draft.move', 'expected_revision': rota['revision'], 'payload': {
        'workspace_id': rota['id'], 'assignment_id': first_shift['participants'][0]['id'],
        'target_shift_id': second_shift['id'], 'reason': 'Move coverage to open session',
    }})['workspace']
    verify_edit_priority_and_clean_reads(latest_queued_validation(), bg_id)

    # 3. Real assignment-only workspace.undo
    bg_id = queue_background_check()
    rota = post_cmd({'kind': 'workspace.undo', 'target_id': rota['id'],
                     'expected_revision': rota['revision'], 'payload': {'reason': 'Undo move'}})['workspace']
    verify_edit_priority_and_clean_reads(latest_queued_validation(), bg_id)

    # 4. Real assignment-only workspace.redo
    bg_id = queue_background_check()
    rota = post_cmd({'kind': 'workspace.redo', 'target_id': rota['id'],
                     'expected_revision': rota['revision'], 'payload': {'reason': 'Redo move'}})['workspace']
    verify_edit_priority_and_clean_reads(latest_queued_validation(), bg_id)


@both
def test_edit_check_alternates_with_aged_backlog_and_other_organisations(h, monkeypatch):
    """Fresh edits make immediate progress behind 100 aged jobs, and edit checks alternate across organisations."""
    from uuid import uuid4
    from tests.clock_support import freeze_clock
    from tests.test_organisation_isolation import second_organisation

    clock = [m.now()]
    freeze_clock(monkeypatch, lambda: clock[0])
    engine = h.app.state.engine
    org_a_rotas = [h.workspace(f'Fair OrgA {i}')['id'] for i in range(4)]
    drain(h)

    with transaction(engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        org_b_dep = db.get(m.Department, other['department_id'])
        org_b_who = next(v for k, v in other['identities'].items() if k.endswith('coordinator'))
        tmpl = db.get(m.Workspace, org_a_rotas[0])
        org_b_rotas = []
        for i in range(4):
            ws = m.Workspace(department_id=org_b_dep.id, name=f'Fair OrgB {i}',
                             starts_on=tmpl.starts_on, ends_on=tmpl.ends_on,
                             created_by=org_b_who, last_edited_by=org_b_who)
            db.add(ws)
            db.flush()
            org_b_rotas.append(ws.id)
        org_b_dep_id = org_b_dep.id
        org_a_org_id = db.get(m.Department, h.seed['department_id']).organisation_id
        org_b_org_id = org_b_dep.organisation_id
        assert org_a_org_id != org_b_org_id

    def make_row(ws_id, kind, created_at, *, progress=None, dep_id=None, who=None):
        return m.Job(
            department_id=dep_id or h.seed['department_id'], workspace_id=ws_id,
            requested_by=who or h.seed['identities']['coordinator'], kind=kind,
            input_fingerprint=uuid4().hex * 2,
            input_snapshot={'validation_request_key': uuid4().hex},
            progress=progress, status='queued', created_at=created_at,
        )

    # (a) 100 aged feasibility jobs from Org B must not stall a fresh Org A edit check; aged and edit alternate 1:1.
    t0 = clock[0]
    with transaction(engine, write=True) as db:
        for i in range(100):
            db.add(make_row(org_b_rotas[0], 'feasibility',
                            t0 - timedelta(seconds=31) + timedelta(milliseconds=i),
                            dep_id=org_b_dep_id, who=org_b_who))
        edit_a = make_row(org_a_rotas[0], 'validation', t0, progress={'validation_priority': 'edit'})
        db.add(edit_a)
        db.flush()
        edit_a_id = edit_a.id

    seen_kinds = []
    for _ in range(4):
        with transaction(engine, write=True) as db:
            c = worker.claim_job(db, kinds=worker.CHECK_KINDS)
        assert c is not None
        seen_kinds.append((c['kind'], c['id']))
        clock[0] += timedelta(seconds=2)
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, c['id'])
            row.status, row.completed_at = 'succeeded', clock[0]
            if c['id'] == edit_a_id:
                db.add(make_row(org_a_rotas[1], 'validation', clock[0], progress={'validation_priority': 'edit'}))
    assert seen_kinds[0][0] == 'feasibility'
    assert seen_kinds[1] == ('validation', edit_a_id)
    assert seen_kinds[2][0] == 'feasibility'
    assert seen_kinds[3][0] == 'validation'

    # Clear remaining feasibility rows before testing cross-org edit alternation.
    with transaction(engine, write=True) as db:
        for row in db.scalars(select(m.Job).where(m.Job.status == 'queued')):
            row.status, row.completed_at = 'succeeded', clock[0]

    # (b) Within edit checks, never claim the same organisation twice in a row while another organisation waits
    # (even if Org A's edit checks are older or aged).
    t1 = clock[0]
    with transaction(engine, write=True) as db:
        for i in range(3):
            db.add(make_row(org_a_rotas[i], 'validation', t1 - timedelta(seconds=35 - i),
                            progress={'validation_priority': 'edit'}))
        for i in range(3):
            db.add(make_row(org_b_rotas[i], 'validation', t1 + timedelta(milliseconds=i),
                            progress={'validation_priority': 'edit'}, dep_id=org_b_dep_id, who=org_b_who))

    claimed_orgs = []
    for _ in range(6):
        with transaction(engine, write=True) as db:
            c = worker.claim_job(db, kinds=worker.CHECK_KINDS)
            assert c is not None and c['kind'] == 'validation'
            org_id = db.get(m.Department, c['department_id']).organisation_id
            claimed_orgs.append(org_id)
            row = db.get(m.Job, c['id'])
            row.status, row.completed_at = 'succeeded', clock[0]
    assert claimed_orgs.count(org_a_org_id) == 3 and claimed_orgs.count(org_b_org_id) == 3
    assert all(claimed_orgs[i] != claimed_orgs[i + 1] for i in range(len(claimed_orgs) - 1)), claimed_orgs


@both
def test_heavy_jobs_prefer_a_waiting_organisation_after_each_turn(h):
    """A heavy queue gives another organisation its turn before returning to an older backlog row."""
    from uuid import uuid4
    from tests.test_organisation_isolation import second_organisation

    engine = h.app.state.engine
    org_a_workspace = h.workspace('Heavy fairness Org A')
    drain(h)

    with transaction(engine) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        org_b_department = db.get(m.Department, other['department_id'])
        org_b_coordinator = next(value for key, value in other['identities'].items() if key.endswith('coordinator'))
        template = db.get(m.Workspace, org_a_workspace['id'])
        org_b_workspace = m.Workspace(
            department_id=org_b_department.id, name='Heavy fairness Org B',
            starts_on=template.starts_on, ends_on=template.ends_on,
            created_by=org_b_coordinator, last_edited_by=org_b_coordinator,
        )
        db.add(org_b_workspace)
        db.flush()
        org_b_department_id, org_b_workspace_id = org_b_department.id, org_b_workspace.id

    def heavy_job(workspace_id, department_id, requester, created_at):
        return m.Job(
            department_id=department_id, workspace_id=workspace_id, requested_by=requester,
            kind='catalogue_proof', input_fingerprint=uuid4().hex * 2,
            input_snapshot={'validation_request_key': uuid4().hex}, status='queued', created_at=created_at,
        )

    first_id = None
    with transaction(engine) as db:
        first = heavy_job(org_a_workspace['id'], h.seed['department_id'], h.seed['identities']['coordinator'], m.now())
        db.add(first)
        db.flush()
        first_id = first.id
        claimed = worker.claim_job(db)
        assert claimed is not None and claimed['id'] == first_id
        first.status, first.completed_at = 'succeeded', m.now()

    with transaction(engine) as db:
        older_a = heavy_job(org_a_workspace['id'], h.seed['department_id'], h.seed['identities']['coordinator'],
                            m.now() - timedelta(seconds=10))
        newer_b = heavy_job(org_b_workspace_id, org_b_department_id, org_b_coordinator, m.now())
        db.add_all([older_a, newer_b])
        db.flush()
        claimed = worker.claim_job(db)
        assert claimed is not None and claimed['id'] == newer_b.id


@both
def test_unmarked_and_recovered_aged_checks_of_last_edit_org_are_not_starved(h, monkeypatch):
    """SQL NULL progress on an aged/recovered check of the last edit's org must still evaluate as rank 0, never ~NULL."""
    from uuid import uuid4
    from sqlalchemy.dialects import postgresql, sqlite
    from tests.clock_support import freeze_clock
    from tests.test_organisation_isolation import second_organisation

    clock = [m.now()]
    freeze_clock(monkeypatch, lambda: clock[0])
    engine = h.app.state.engine
    org_a_rotas = [h.workspace(f'NullTrap OrgA {i}')['id'] for i in range(4)]
    drain(h)

    with transaction(engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        org_b_dep = db.get(m.Department, other['department_id'])
        org_b_who = next(v for k, v in other['identities'].items() if k.endswith('coordinator'))
        tmpl = db.get(m.Workspace, org_a_rotas[0])
        org_b_rotas = []
        for i in range(3):
            ws = m.Workspace(department_id=org_b_dep.id, name=f'NullTrap OrgB {i}',
                             starts_on=tmpl.starts_on, ends_on=tmpl.ends_on,
                             created_by=org_b_who, last_edited_by=org_b_who)
            db.add(ws)
            db.flush()
            org_b_rotas.append(ws.id)
        org_b_dep_id = org_b_dep.id

    def make_row(ws_id, kind, created_at, *, progress=None, dep_id=None, who=None, attempts=0):
        return m.Job(
            department_id=dep_id or h.seed['department_id'], workspace_id=ws_id,
            requested_by=who or h.seed['identities']['coordinator'], kind=kind,
            input_fingerprint=uuid4().hex * 2,
            input_snapshot={'validation_request_key': uuid4().hex},
            progress=progress, status='queued', created_at=created_at, attempts=attempts,
        )

    # First claim an edit check from Org A so last_edit_org == Org A (exercising the ~same_org_edit SQL branch).
    with transaction(engine, write=True) as db:
        seed_edit = make_row(org_a_rotas[0], 'validation', clock[0], progress={'validation_priority': 'edit'})
        db.add(seed_edit)
    with transaction(engine, write=True) as db:
        first = worker.claim_job(db, kinds=worker.CHECK_KINDS)
        assert first is not None
        row = db.get(m.Job, first['id'])
        row.status, row.completed_at = 'succeeded', clock[0]

    # Queue: (1) an unmarked aged background validation of Org A (progress=None),
    # (2) a recovered aged validation of Org A (progress={'stage': 'checking'}, attempts=1),
    # (3) fresh edit checks from Org B and Org A, plus newer aged jobs from Org B.
    t0 = clock[0]
    with transaction(engine, write=True) as db:
        bg_a = make_row(org_a_rotas[1], 'validation', t0 - timedelta(seconds=60), progress=None)
        rec_a = make_row(org_a_rotas[2], 'validation', t0 - timedelta(seconds=55),
                         progress={'stage': 'checking', 'elapsed_seconds': 0}, attempts=1)
        aged_b = make_row(org_b_rotas[0], 'feasibility', t0 - timedelta(seconds=40),
                          dep_id=org_b_dep_id, who=org_b_who)
        edit_b = make_row(org_b_rotas[1], 'validation', t0, progress={'validation_priority': 'edit'},
                          dep_id=org_b_dep_id, who=org_b_who)
        edit_a = make_row(org_a_rotas[3], 'validation', t0 + timedelta(milliseconds=1),
                          progress={'validation_priority': 'edit'})
        db.add_all([bg_a, rec_a, aged_b, edit_b, edit_a])
        db.flush()
        bg_a_id, rec_a_id, edit_b_id = bg_a.id, rec_a.id, edit_b.id

    # Claim order must NOT demote bg_a or rec_a behind edit_b/aged_b:
    # pass 0: bg_a (oldest aged job, rank 0 despite progress=None and org == last_edit_org!)
    # pass 1: edit_b (alternates to other org's edit check)
    # pass 2: rec_a (next oldest aged job, rank 0 despite missing validation_priority key!)
    claimed_ids = []
    for _ in range(3):
        with transaction(engine, write=True) as db:
            c = worker.claim_job(db, kinds=worker.CHECK_KINDS)
            assert c is not None
            claimed_ids.append(c['id'])
            row = db.get(m.Job, c['id'])
            row.status, row.completed_at = 'succeeded', clock[0]
    assert claimed_ids == [bg_a_id, edit_b_id, rec_a_id]

    # Verify the compiled SQL wraps both the JSON mark and org subquery in COALESCE on both SQLite and PostgreSQL.
    from sqlalchemy import and_, func
    mark = func.coalesce(m.Job.progress[worker.VALIDATION_PRIORITY_KEY].as_string(), '')
    org_sq = func.coalesce(
        select(m.Department.organisation_id).where(m.Department.id == m.Job.department_id)
        .correlate(m.Job).scalar_subquery(),
        '',
    )
    expr = ~and_(m.Job.kind == 'validation', mark == 'edit', org_sq == 'org-1')
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        compiled = str(expr.compile(dialect=dialect))
        assert compiled.lower().count('coalesce(') == 2, compiled


@both
def test_generation_apply_and_undo_queue_edit_priority_without_leaking_progress(h):
    """Real POST /api/commands generation.apply and its Undo queue edit-priority validations without leaking progress."""
    from uuid import uuid4
    from tests.test_be18_command_latency import worker_up
    from tests.test_generation_apply_scale import completed_proposal

    engine = h.app.state.engine
    bg_rota = h.workspace('Apply background queue rota')
    rota = h.shift(h.workspace('Apply interactive rota'), people=[])['workspace']
    rota = h.lifecycle(rota, 'validate')['workspace']
    drain(h)
    worker_up(h)

    shift = h.detail(rota)['shifts'][0]
    proposal = completed_proposal(h, rota, [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}])
    client = h.client('coordinator')

    def post_cmd(body):
        res = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=body)
        assert res.status_code == 200, res.text
        return res.json()

    def queue_background_check():
        reply = post_cmd({'kind': 'job.create', 'expected_revision': bg_rota['revision'], 'payload': {
            'workspace_id': bg_rota['id'], 'kind': 'validation', 'automatic': False,
        }})
        return reply['job']['id']

    def assert_edit_claimed_first(bg_id):
        with transaction(engine) as db:
            row = db.scalar(select(m.Job).where(
                m.Job.workspace_id == rota['id'], m.Job.kind == 'validation', m.Job.status == 'queued',
            ).order_by(m.Job.created_at.desc()))
            assert row is not None and row.progress == {'validation_priority': 'edit'}
            edit_id = row.id
        assert client.get(f'/api/jobs/{edit_id}/status').json()['job']['progress'] is None
        claimed = worker.claim_pending(engine, kinds=worker.CHECK_KINDS)
        assert claimed is not None and claimed['id'] == edit_id
        assert job(h, bg_id)['status'] == 'queued'
        with transaction(engine, write=True) as db:
            for jid in (edit_id, bg_id):
                done = db.get(m.Job, jid)
                done.status, done.completed_at = 'succeeded', m.now()

    # 1. Real generation.apply
    rota = h.detail(rota)['workspace']
    bg_id = queue_background_check()
    rota = post_cmd({'kind': 'generation.apply', 'expected_revision': rota['revision'], 'payload': {
        'workspace_id': rota['id'], 'job_id': proposal['id'], 'reason': 'Apply reviewed proposal',
    }})['workspace']
    assert_edit_claimed_first(bg_id)

    # 2. Real Undo of generation.apply
    bg_id = queue_background_check()
    post_cmd({'kind': 'workspace.undo', 'target_id': rota['id'], 'expected_revision': rota['revision'],
              'payload': {'reason': 'Undo applied proposal'}})
    assert_edit_claimed_first(bg_id)


@both
def test_running_check_detects_a_newer_same_rota_edit(h, rota):
    """The running validation's live revision probe notices a newer save before its finish writer."""
    workspace, _ = rota
    engine = h.app.state.engine
    queued = queue_check(h, workspace)
    claim = worker.claim_pending(engine, kinds=worker.CHECK_KINDS)
    assert claim['id'] == queued['id']
    with transaction(engine, write=True) as db:
        row = db.get(m.Workspace, workspace['id'])
        row.content_revision += 1
    assert worker.validation_source_changed(engine, claim)


@both
def test_full_slots_skip_claim_writer_on_each_lane(h, rota, caplog):
    workspace, _ = rota
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        common = {'workspace_id': workspace['id'], 'department_id': h.seed['department_id'],
                  'requested_by': h.seed['identities']['coordinator'], 'input_snapshot': {},
                  'input_fingerprint': 'a' * 64}
        now = m.now()
        db.add_all(m.Job(kind=kind, status='running', attempts=1, started_at=now, heartbeat_at=now,
                         worker_id=worker.WORKER_ID, **common) for kind in ('generation', 'validation', 'fill_options'))
        queued = [m.Job(kind=kind, **common) for kind in ('merge_preview', 'feasibility', 'planner_preview')]
        db.add_all(queued)
        db.flush()
        ids = {row.id for row in queued}

    caplog.clear()
    with caplog.at_level('INFO', logger='rota.db'):
        for kinds in (None, worker.CHECK_KINDS, LANE):
            assert worker.claim_pending(engine, kinds=kinds) is None
    assert not any(record.message in {'write_attempt_started', 'write_lock_acquired'} for record in caplog.records)
    with transaction(engine) as db:
        rows = db.scalars(select(m.Job).where(m.Job.id.in_(ids))).all()
        assert len(rows) == 3
        assert all((row.status, row.attempts, row.worker_id) == ('queued', 0, None) for row in rows)


@pytest.mark.postgres
@pytest.mark.parametrize('other_department', [False, True])
def test_short_jobs_finish_while_generation_holds_its_slot(pg, monkeypatch, other_department):
    engine = pg.app.state.engine
    started, released = threading.Event(), threading.Event()

    def held_generation(data, *, progress, cancelled):
        started.set()
        assert released.wait(WAIT)
        return worker.generate(data, cancelled=cancelled)

    with ordered_clock(monkeypatch):
        prefix, seed = '', pg.seed
        catalogue = {'service': seed['services'][0], 'location': seed['locations'][0], 'type': seed['type']}
        if other_department:
            with transaction(engine, write=True) as db:
                seed = second_organisation(db, db.get(m.Identity, pg.seed['identities']['staff']).password_hash)
                category = m.Category(department_id=seed['department_id'], name='Synthetic staff', **EFFECTIVE)
                db.add(category)
                db.flush()
                for person_id in seed['people']:
                    membership = {'department_id': seed['department_id'], 'person_id': person_id,
                                  'starts_on': EFFECTIVE['starts_on']}
                    db.add(m.Membership(category_id=category.id, **membership))
                    db.add(m.Eligibility(service_id=seed['service'], **membership))
            prefix, catalogue = OTHER, seed
        identity(pg, prefix + 'staff_two', ['staff'], seed['people'][1], department=seed['department_id'])
        role = prefix + 'coordinator'
        published = pg.command(role, 'workspace.create', {'name': 'Swap source', 'starts_on': '2026-10-04',
                                                          'ends_on': '2026-10-11'})['workspace']
        duty = {'assignment_type_id': catalogue['type'], 'location_id': catalogue['location'],
                'service_ids': [catalogue['service']], 'start': '2026-10-05T08:00:00+00:00',
                'end': '2026-10-05T12:00:00+00:00'}
        published = pg.command(role, 'shift.create', {**duty, 'workspace_id': published['id'],
            'participants': [{'person_id': seed['people'][0], 'start': duty['start'], 'end': duty['end']}]},
            revision=published['revision'])['workspace']
        for action in ('submit', 'approve', 'publish'):
            reply = pg.command(prefix + 'approver' if action == 'approve' else role, 'workspace.' + action,
                               {'reason': 'Synthetic swap source'}, published['id'], published['revision'])
            published = reply['workspace']
        publication = reply['publication_id']
        source = pg.get(role, '/api/publications/' + publication)['snapshot']
        assignment = source['shifts'][0]['participants'][0]['id']

        generation_rota = pg.shift(pg.workspace('Active generation'), people=[])['workspace']
        if other_department:
            draft = pg.command(role, 'workspace.create', {'name': 'Independent job inputs', 'starts_on': '2026-10-04',
                                                          'ends_on': '2026-10-11'})['workspace']
            draft = pg.command(role, 'shift.create', {**duty, 'workspace_id': draft['id'], 'participants': []},
                               revision=draft['revision'])['workspace']
        else:
            draft = generation_rota
        drain(pg)
        draft = pg.get(role, '/api/workspaces/' + draft['id'])
        workspace, shift_id = draft['workspace'], draft['shifts'][0]['id']
        generation = pg.command('coordinator', 'job.create', {'kind': 'generation',
            'workspace_id': generation_rota['id']}, revision=generation_rota['revision'])['job']

        with ThreadPoolExecutor(max_workers=1) as background:
            solving = background.submit(worker.process_one, engine, scheduler=held_generation)
            try:
                assert started.wait(WAIT)
                fill = pg.client(role).post('/api/planner/fill-options?async_options=true', json={
                    'workspace_id': workspace['id'], 'shift_id': shift_id, 'expected_revision': workspace['revision']})
                assert fill.status_code == 202, fill.text
                checks = [pg.command(role, 'job.create', {'workspace_id': workspace['id'], 'kind': kind},
                                     revision=workspace['revision'])['job'] for kind in ('feasibility', 'validation')]
                offer = pg.command(prefix + 'staff', 'swap.offer', open_swap(publication, assignment, 'give'))['swap']
                assert offer['audience_pending']
                assert worker.process_one(engine, kinds=LANE)
                assert job(pg, fill.json()['job']['id'])['result']['candidates']
                for _ in range(3):
                    assert worker.process_one(engine, kinds=worker.CHECK_KINDS)
                assert all(job(pg, check['id'])['status'] == 'succeeded' for check in checks)
                with transaction(engine) as db:
                    assert db.get(m.JobFeasibilityResult, (checks[0]['id'], 1)) is not None
                    assert db.get(m.Workspace, workspace['id']).validation['findings'] is not None
                    audience = db.scalar(select(m.Job).where(m.Job.kind == 'swap_audience',
                                                            m.Job.department_id == seed['department_id']))
                    assert audience.status == 'succeeded' and audience.result['audience_count'] >= 1
                assert not pg.get(prefix + 'staff', '/api/swaps/' + offer['id'])['swap']['audience_pending']
                assert job(pg, generation['id'])['status'] == 'running'
                usage = pg.get(prefix + 'auditor', '/api/operations')['metrics']['worker_slots']
                assert usage == {'department_interactive_in_use': 0,
                                 'department_long_solve_in_use': int(not other_department),
                                 'interactive_limit': pg.settings.worker_interactive_slots,
                                 'long_solve_limit': pg.settings.worker_long_solve_slots,
                                 'cpu_cap': pg.settings.worker_cpu_cap}
            finally:
                released.set()
            assert solving.result(WAIT) and job(pg, generation['id'])['status'] == 'succeeded'


@both
def test_lane_refuses_a_nested_write_outside_the_preview_savepoint(h, monkeypatch):
    workspace = h.shift(h.workspace('Interactive lane nested write'))['workspace']
    drain(h)
    before = h.detail(workspace)
    queued = queue_preview(h, workspace, before['shifts'][0]['id'])
    original = planner_tools.preview

    def nested_write(db, actor, command):
        with db.begin_nested():  # a savepoint that is not the preview's own, so it would be committed
            db.get(m.Workspace, workspace['id']).name = 'Renamed in a nested write'
            db.flush()
        return original(db, actor, command)

    monkeypatch.setattr(planner_tools, 'preview', nested_write)
    assert worker.process_one(h.app.state.engine, kinds=LANE)
    refused = job(h, queued['id'])
    assert refused['status'] == 'failed' and refused['error_code'] == 'INTERACTIVE_WRITE_REFUSED'
    assert h.detail(workspace) == before


def lane_running():
    return any(thread.name == 'interactive-lane' for thread in threading.enumerate())


def run_main(h, monkeypatch, *, settle, lane=lambda worked: None, main_claims=True, **overrides):
    """Run the full worker main(), lane threads included, on the test database for one completed main pass.

    `main_claims=False` keeps the main loop busy elsewhere (as during a long solve): it starts the lanes and claims
    nothing. Settings overrides reach the worker and its claim admission."""
    settings = replace(h.settings, worker_poll_seconds=1, **overrides)
    engine = h.app.state.engine.execution_options(rota_write_settings=settings) if overrides else h.app.state.engine
    monkeypatch.setattr('sys.argv', ['worker'])
    monkeypatch.setattr(worker, 'configure_logging', lambda: None)
    monkeypatch.setattr(worker.Settings, 'from_env', classmethod(lambda cls: settings))
    monkeypatch.setattr(worker, 'make_engine', lambda *args, **kwargs: engine)
    monkeypatch.setattr('apps.worker.score_check.run_loop', lambda *args: None)
    monkeypatch.setattr(worker, 'notification_loop', lambda *args, **kwargs: None)
    original = worker.process_one

    def one_pass(engine, **kwargs):
        if kwargs.get('kinds') is None and not main_claims:
            kwargs['recovered']()
            settle()
            raise SystemExit('stop')
        worked = original(engine, **kwargs)
        if kwargs.get('kinds') is not None:
            if kwargs['kinds'] == LANE:
                lane(worked)
            return worked
        settle()
        raise SystemExit('stop')

    monkeypatch.setattr(worker, 'process_one', one_pass)
    with pytest.raises(SystemExit, match='stop'):
        worker.main()
    for thread in threading.enumerate():
        if thread.name == 'interactive-lane' or thread.name.startswith('check-lane'):
            thread.join(WAIT)
            assert not thread.is_alive()


@both
def test_startup_recovery_never_requeues_a_job_the_lane_claimed(h, rota, monkeypatch):
    """main()'s recovering pass treats every running job of this WORKER_ID as lost; the lane may claim only after it."""
    workspace, shift_id = rota
    queued = queue_fill(h, workspace, shift_id)
    lane_claimed, lane_passed, recovering = threading.Event(), threading.Event(), []
    original_claim = worker.claim_pending

    def claim(engine, **kwargs):
        if kwargs.get('recovering_worker') is None:
            claimed = original_claim(engine, **kwargs)
            if kwargs.get('kinds') is not None:
                lane_claimed.set()
            return claimed
        recovering.append(lane_running())
        if len(recovering) == 1:
            raise DatabaseWriteDeferred()  # a busy writer defers the first recovering pass; recovery stays on
        if lane_running():
            assert lane_claimed.wait(WAIT)  # the order that re-queued a live lane job: the lane claims first
        return original_claim(engine, **kwargs)

    monkeypatch.setattr(worker, 'claim_pending', claim)
    run_main(h, monkeypatch, settle=lambda: lane_passed.wait(WAIT), lane=lambda worked: lane_passed.set())
    assert recovering == [False, False]
    done = job(h, queued['id'])
    assert done['status'] == 'succeeded' and done['attempts'] == 1 and done['error_code'] is None


@both
def test_main_runs_the_lane_beside_a_running_check(h, rota, held_check, monkeypatch):
    workspace, shift_id = rota
    _started, release = held_check
    check = queue_check(h, workspace)
    fill = queue_fill(h, workspace, shift_id)
    answered = []

    def lane(worked):
        if worked:
            answered.append((job(h, fill['id']), job(h, check['id'])['status']))
            release.set()

    run_main(h, monkeypatch, settle=lambda: release.wait(WAIT), lane=lane)
    [(done, check_status)] = answered
    assert done['status'] == 'succeeded' and done['attempts'] == 1 and done['result']['candidates']
    assert check_status == 'running'  # the lane answered while the main loop's check was still running
    checked = job(h, check['id'])
    assert checked['status'] == 'succeeded' and checked['attempts'] == 1


@both
def test_main_runs_one_check_lane_per_check_slot_beside_a_long_solve(h, rota, monkeypatch):
    """With three interactive slots, two drafts' rule-effect proofs run side by side while a generation holds the
    long-solve slot, and one interactive slot stays reserved for a candidate job."""
    assert (h.settings.worker_interactive_slots, h.settings.worker_long_solve_slots) == (2, 1)
    first, _ = rota
    second = h.shift(h.workspace('Interactive lane second draft'), people=[])['workspace']
    drain(h)
    proofs = []
    for workspace in (first, second):
        workspace = h.detail(workspace)['workspace']
        proofs.append(h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility'},
                                revision=workspace['revision'])['job'])
    generation = running_job(h, proofs[0]['id'], 'generation', workspace_id=h.workspace('Long solve')['id'])
    both_running, release, usage, lanes = threading.Event(), threading.Event(), [], []
    side_by_side = threading.Barrier(2, action=both_running.set)
    original = feasibility.check

    def held(*args, **kwargs):
        side_by_side.wait(WAIT)  # one check lane alone breaks this barrier
        assert release.wait(WAIT)
        return original(*args, **kwargs)

    def settle():
        assert both_running.wait(WAIT)
        usage.append(h.get('auditor', '/api/operations')['metrics']['worker_slots'])
        lanes.append(sorted(thread.name for thread in threading.enumerate() if thread.name.startswith('check-lane')))
        release.set()

    monkeypatch.setattr(feasibility, 'check', held)
    run_main(h, monkeypatch, settle=settle, main_claims=False, worker_interactive_slots=3)
    # The API reports its own configured limits; the worker here runs with one more interactive slot.
    assert usage == [{'department_interactive_in_use': 2, 'department_long_solve_in_use': 1,
                      'interactive_limit': 2, 'long_solve_limit': 1, 'cpu_cap': h.settings.worker_cpu_cap}]
    assert lanes == [['check-lane-1', 'check-lane-2']]
    for proof in proofs:
        done = job(h, proof['id'])
        assert done['status'] == 'succeeded' and done['attempts'] == 1
    assert job(h, generation)['status'] == 'running'


@pytest.fixture
def writer_takes(monkeypatch):
    """Count the polls that take the database writer to claim."""
    taken = []
    original = worker.retry_write

    def counted(engine, operation, **kwargs):
        taken.append(operation)
        return original(engine, operation, **kwargs)

    monkeypatch.setattr(worker, 'retry_write', counted)
    return taken


def running_job(h, like_id, kind, *, workspace_id=None):
    """A job another worker holds under a live lease."""
    started = m.now()
    with transaction(h.app.state.engine, write=True) as db:
        like = db.get(m.Job, like_id)
        row = m.Job(kind=kind, workspace_id=workspace_id or like.workspace_id, department_id=like.department_id,
                    requested_by=like.requested_by, input_fingerprint=like.input_fingerprint, input_snapshot={},
                    status='running', started_at=started, heartbeat_at=started, attempts=1, worker_id='other-worker')
        db.add(row)
        db.flush()
        return row.id


@both
@pytest.mark.parametrize('blocker', ['validation', 'fill_options'])
def test_lane_poll_skips_the_writer_while_interactive_slots_are_full(h, rota, writer_takes, blocker):
    workspace, shift_id = rota
    queued = queue_fill(h, workspace, shift_id)
    for _ in range(h.settings.worker_interactive_slots):
        running_job(h, queued['id'], blocker)
    running_job(h, queued['id'], 'generation')
    assert worker.claim_pending(h.app.state.engine, kinds=LANE) is None
    assert worker.process_one(h.app.state.engine, kinds=LANE) is False
    assert writer_takes == [] and job(h, queued['id'])['status'] == 'queued'


@both
def test_check_lane_poll_skips_the_writer_while_a_catalogue_proof_holds_the_heavy_slot(h, rota, writer_takes):
    workspace, _ = rota
    workspace = h.detail(workspace)['workspace']
    queued = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility'},
                       revision=workspace['revision'])['job']
    running_job(h, queued['id'], 'catalogue_proof')
    assert worker.claim_pending(h.app.state.engine, kinds=worker.CHECK_KINDS) is None
    assert worker.process_one(h.app.state.engine, kinds=worker.CHECK_KINDS) is False
    assert writer_takes == [] and job(h, queued['id'])['status'] == 'queued'


@both
@pytest.mark.parametrize('blocker', ['generation', 'catalogue_proof'])
def test_main_poll_skips_the_writer_while_the_long_solve_slot_is_full(h, rota, writer_takes, blocker):
    workspace, _ = rota
    workspace = h.detail(workspace)['workspace']
    queued = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']
    for index in range(h.settings.worker_long_solve_slots):  # one active generation per rota
        running_job(h, queued['id'], blocker, workspace_id=h.workspace(f'Long solve {index}')['id'])
    assert worker.claim_pending(h.app.state.engine) is None
    assert writer_takes == [] and job(h, queued['id'])['status'] == 'queued'


@both
def test_lane_recovers_its_lost_job_while_slots_are_full_and_claims_it_when_one_frees(h, rota, writer_takes):
    workspace, shift_id = rota
    queued = queue_fill(h, workspace, shift_id)
    assert worker.claim_pending(h.app.state.engine, kinds=LANE)['id'] == queued['id']
    blockers = [running_job(h, queued['id'], 'validation') for _ in range(h.settings.worker_interactive_slots)]
    lost = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 5)
    with transaction(h.app.state.engine, write=True) as db:  # the lane died without a heartbeat
        db.execute(update(m.Job).where(m.Job.id == queued['id']).values(started_at=lost, heartbeat_at=lost))
    writer_takes.clear()
    # Lease recovery never waits on full slots, and the recovered job then waits for its slot.
    assert worker.claim_pending(h.app.state.engine, kinds=LANE) is None
    assert len(writer_takes) == 1
    recovered = job(h, queued['id'])
    assert recovered['status'] == 'queued' and recovered['error_code'] == 'WORKER_LEASE_EXPIRED'
    assert worker.claim_pending(h.app.state.engine, kinds=LANE) is None and len(writer_takes) == 1
    with transaction(h.app.state.engine, write=True) as db:  # one blocker's worker died too
        db.execute(update(m.Job).where(m.Job.id == blockers[0]).values(started_at=lost, heartbeat_at=lost))
    claim = worker.claim_pending(h.app.state.engine, kinds=LANE)
    assert claim['id'] == queued['id'] and len(writer_takes) == 2 and job(h, queued['id'])['attempts'] == 2
