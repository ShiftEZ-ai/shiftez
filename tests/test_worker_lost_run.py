"""A run whose worker was lost (issue 4259): what each status answer tells the page about it, what the next claim then does
with the run, the advice of one given up after its last attempt, and the worker's own log line."""
import json
import logging
from datetime import timedelta

import pytest
from sqlalchemy import event

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.api.services.generation_resume import attempts_left
from apps.worker import main as worker
from packages.contracts import schemas as s
from packages.domain import solver_rules
from packages.domain.worker_contract import JOB_LEASE_SECONDS, JOB_MAX_ATTEMPTS
from .test_autoschedule_budget_worker import expire, generation_job
from .test_client_autoschedule_live import node

BACKENDS = ['h', pytest.param('pg', marks=pytest.mark.postgres)]


def status(h, job_id, reader='coordinator'):
    return h.get(reader, f'/api/jobs/{job_id}/status?events=true')['job']


def lose(h, job_id):
    """Its worker reports no more and the lease has run out; the next claim decides what becomes of the run."""
    retry_write(h.app.state.engine, lambda db: expire(db, job_id))
    return retry_write(h.app.state.engine, worker.claim_job)


@pytest.mark.parametrize('backend', BACKENDS)
def test_a_status_answer_carries_both_signs_of_the_worker_that_holds_the_run(request, backend):
    h = request.getfixturevalue(backend)
    job_id, engine = generation_job(h), h.app.state.engine
    waiting = status(h, job_id)
    assert not {'worker_seen_at', 'last_attempt'} & waiting.keys()
    claim = retry_write(engine, worker.claim_job)
    with transaction(engine, write=True) as db:  # another worker is well: it says nothing about this run
        db.add(m.WorkerHeartbeat(worker_id='another-worker', started_at=m.now(), last_seen_at=m.now()))
    first = status(h, job_id)
    assert first['worker_seen_at'] is None and first['last_attempt'] is False
    worker._beat.pop(engine, None)
    worker.heartbeat(engine)
    beside = status(h, job_id)
    assert beside['worker_seen_at'] and beside['heartbeat_at'] == first['heartbeat_at']
    assert retry_write(engine, lambda db: worker.heartbeat_job(db, claim, {'stage': 'preparing'}))
    beating = status(h, job_id)
    assert beating['heartbeat_at'] != first['heartbeat_at'] and beating['worker_seen_at'] == beside['worker_seen_at']
    assert 'worker_id' not in beating


@pytest.mark.parametrize('backend', BACKENDS)
def test_the_page_knows_the_last_attempt_and_the_next_claim_gives_the_run_up(request, backend):
    """Three attempts: twice the run is taken up again, then it is given up, with advice that names no cause."""
    h = request.getfixturevalue(backend)
    job_id, engine = generation_job(h), h.app.state.engine
    retry_write(engine, worker.claim_job)
    for attempt in range(1, JOB_MAX_ATTEMPTS):
        told = status(h, job_id)
        assert (told['attempts'], told['last_attempt']) == (attempt, False)
        assert lose(h, job_id)['id'] == job_id
    assert status(h, job_id)['last_attempt'] is True
    assert lose(h, job_id) is None
    lost = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    assert (lost['status'], lost['error_code'], lost['attempts']) == ('failed', 'WORKER_ATTEMPTS_USED', JOB_MAX_ATTEMPTS)
    said = lost['recovery']
    assert (said['action'], said['message']) == ('do_first', s.job_stop('generation', 'WORKER_ATTEMPTS_USED')['message'])
    assert 'shorter period or fewer people' in said['message'] and 'more memory' in said['message']
    assert 'because' not in said['message'] and 'ran out' not in said['message']  # why is not stored, so it is not claimed


@pytest.mark.parametrize('why,code', [('scheduler', 'STALE_SCHEDULER'), ('access', 'ACCESS_REVOKED'), ('rota', 'STALE_INPUTS'),
                                      ('time', 'WORKER_LEASE_EXPIRED')])
@pytest.mark.parametrize('backend', BACKENDS)
def test_a_run_that_ends_with_attempts_left_was_never_promised_a_new_one(request, monkeypatch, client_modules, backend, why, code):
    """A release brought another scheduler, the requester lost access, the rota is no longer a draft, or the search time is
    used up with improvements but no saved schedule. Only the next worker looks at that, so the page foretells nothing."""
    h = request.getfixturevalue(backend)
    job_id, engine = generation_job(h), h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    if why == 'scheduler':
        monkeypatch.setattr(solver_rules, 'COMPILER_VERSION', 'cp-sat-of-the-next-release')
    elif why == 'time':
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {
            'key': 'prepared', 'model': 'data', 'hint': [], 'has_solution': False, 'search_elapsed_seconds': 300}))
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        if why == 'access':
            db.get(m.Identity, job.requested_by).disabled = True
        elif why == 'rota':
            db.get(m.Workspace, job.workspace_id).status = 'submitted'
        elif why == 'time':
            job.progress = {**(job.progress or {}), 'improvements_found': 2}
    told = status(h, job_id, 'admin')
    said = node(client_modules, 'run_watch.js', f"console.log(JSON.stringify(m.runSilentWords({json.dumps(told)})));")
    assert said.endswith('If it has stopped, the run is taken up again, or you see here how it ended.')
    assert lose(h, job_id) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert (row.status, row.error_code, row.attempts) == ('failed', code, 1)


def test_a_continued_run_has_all_its_attempts_again():
    row = m.Job(kind='generation', attempts=4, search_control={'attempts_before_requeue': 3, 'requeued_at': 'then'})
    assert attempts_left(row) == JOB_MAX_ATTEMPTS - 1
    assert attempts_left(m.Job(kind='generation', attempts=3)) == 0
    assert attempts_left(m.Job(kind='validation', attempts=1, search_control={'attempts_before_requeue': 1})) == 2


def test_a_healthy_runs_status_answer_costs_no_further_statement(h):
    """The page reads it every 1 to 3 s: the worker's sign comes with the job, the larger columns are not read."""
    job_id, engine = generation_job(h), h.app.state.engine
    retry_write(engine, worker.claim_job)
    status(h, job_id)
    seen = []
    listen = lambda conn, cursor, statement, *rest: seen.append(statement)
    event.listen(engine, 'before_cursor_execute', listen)
    try:
        status(h, job_id)
    finally:
        event.remove(engine, 'before_cursor_execute', listen)
    signs = [q for q in seen if 'worker_heartbeats' in q]
    assert len(signs) == 1 and 'FROM jobs' in signs[0]
    assert not [q for q in seen if 'resume_checkpoint' in q or '_candidate_preparation_key' in q]


def test_the_log_names_the_job_its_stage_and_the_lost_worker(h, caplog):
    job_id, engine = generation_job(h), h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    assert retry_write(engine, lambda db: worker.heartbeat_job(db, claim, {'stage': 'summarizing'}))
    with caplog.at_level(logging.WARNING, logger='rota.worker'):
        assert retry_write(engine, worker.claim_job) is None  # it still reports: nothing is lost, nothing is logged
        assert not [r for r in caplog.records if r.message == 'job_worker_lost']
        lose(h, job_id)
    line, = [r for r in caplog.records if r.message == 'job_worker_lost']
    assert (line.job_id, line.kind, line.stage, line.attempt, line.worker_id) == (
        job_id, 'generation', 'summarizing', 1, worker.WORKER_ID)


def test_a_rota_check_given_up_keeps_its_own_advice(h):
    """A check has no period or people to choose: it is only run again."""
    w, engine = h.workspace(), h.app.state.engine
    job_id = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'}, revision=w['revision'])['job']['id']
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.status, row.attempts, row.worker_id = 'running', JOB_MAX_ATTEMPTS, 'lost'
        row.started_at = row.heartbeat_at = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 1)
    retry_write(engine, worker.claim_job)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert (row.status, row.error_code) == ('failed', 'WORKER_LEASE_EXPIRED')
