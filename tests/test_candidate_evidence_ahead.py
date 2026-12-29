"""The candidate rows of a finished run are stored once, in short writes ahead of the result that refers to them."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading
from threading import Event, get_ident
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from apps.api import db as database, models as m
from apps.api.db import retry_write, transaction
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, job_result_projection
from apps.worker import generation_evidence
from apps.worker import main as worker
from packages.contracts.schemas import job_stop
from packages.domain import cp_sat, solver_rules
from packages.domain.input_manifest import digest, digest_rows
from tests.test_autoschedule_budget_worker import (_budget_sqlite_pool, _finishing_run, _worker_pg_pool,  # noqa: F401
                                                   _worker_sqlite_pool, budget_h, expire, h, pg)

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def stored_rows(engine, job_id):
    row = m.JobCandidateEvidence
    with transaction(engine) as db:
        return list(db.execute(select(row.ordinal, row.payload).where(row.job_id == job_id).order_by(row.ordinal)))


def on_second_portion(monkeypatch, act):
    """One row each, and `act` in place of the second write."""
    persist, portions = worker.persist_evidence_portion, []

    def portion(*args, **kwargs):
        portions.append(kwargs['start'])
        return act() if len(portions) == 2 else persist(*args, **kwargs)

    monkeypatch.setattr(generation_evidence, 'PORTION', 1)
    monkeypatch.setattr(worker, 'persist_evidence_portion', portion)
    return portions


def assert_delivered(h, job_id, evidence, *, attempts=1):  # noqa: F811
    engine = h.app.state.engine
    assert len(evidence) > 1
    assert stored_rows(engine, job_id) == list(enumerate(evidence))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None and row.attempts == attempts
        assert 'candidate_evidence' not in row.result
        reference = row.result[CANDIDATE_EVIDENCE_REF]
        assert reference['count'] == len(evidence) and reference['digest'] == digest(evidence)
        expected = job_result_projection('generation', {**row.result, 'candidate_evidence': evidence})
        assert row.result_summary['evidence'] == expected['evidence']
    page = h.get('coordinator', f'/api/jobs/{job_id}/evidence')
    assert page['total'] == len(evidence) and page['candidates'] == evidence[:len(page['candidates'])] != []


def test_the_digest_of_rows_is_the_digest_of_their_list():
    for rows in ([], [{'b': 1, 'a': 'line\n"\u2603"'}], [{'x': [1, None]}, {'y': 2.5}, {}]):
        assert digest_rows(rows) == digest(rows)


@BOTH
def test_the_rows_are_written_once_ahead_of_the_result(budget_h, monkeypatch):  # noqa: F811
    h, writes = budget_h, []  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    insert, persist = generation_evidence._insert_evidence, worker.persist_generation_candidate

    def written(connection, batches):
        writes.append('rows')
        return insert(connection, batches)

    def candidate(engine, claim, result, **kwargs):
        writes.append('result')
        assert 'candidate_evidence' not in result
        return persist(engine, claim, result, **kwargs)

    monkeypatch.setattr(generation_evidence, '_insert_evidence', written)
    monkeypatch.setattr(worker, 'persist_generation_candidate', candidate)
    assert worker.process_one(h.app.state.engine)
    assert writes == ['rows', 'result']
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


@BOTH
def test_a_worker_killed_between_two_portions_leaves_nothing_to_read(budget_h, monkeypatch, caplog):  # noqa: F811
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)

    def killed():
        raise SystemExit('The worker was killed')

    with monkeypatch.context() as patch:
        on_second_portion(patch, killed)
        with pytest.raises(SystemExit):
            worker.process_one(engine)
    assert len(stored_rows(engine, job_id)) == 1
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and CANDIDATE_EVIDENCE_REF not in (row.result or {})
    page = h.get('coordinator', f'/api/jobs/{job_id}/evidence')
    assert page['total'] == 0 and page['candidates'] == []
    retry_write(engine, lambda db: expire(db, job_id))
    results.clear()
    assert worker.process_one(engine)
    assert dropped_advances(caplog) == []  # the next attempt removes the leftovers before it writes its own rows
    assert_delivered(h, job_id, results[0]['candidate_evidence'], attempts=2)


@BOTH
def test_a_worker_killed_after_its_result_is_stored_loses_neither_rows_nor_counts(budget_h, monkeypatch):  # noqa: F811
    """Whoever takes up the lost run completes it from the stored result, which holds only the reference to its rows."""
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    persist = worker.persist_generation_candidate

    def killed(*args, **kwargs):
        assert persist(*args, **kwargs)
        raise SystemExit('The worker was killed')

    with monkeypatch.context() as patch:
        patch.setattr(worker, 'persist_generation_candidate', killed)
        with pytest.raises(SystemExit):
            worker.process_one(engine)
    retry_write(engine, lambda db: expire(db, job_id))
    assert worker.claim_pending(engine) is None  # completed without another search
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


@BOTH
@pytest.mark.parametrize('stored, left', [('reference', 'lost'), ('reference', 'requeued and lost'), ('portions', 'lost'),
                                          ('portions', 'queued'), ('portions', 'requeued and queued')])
def test_a_worker_of_the_build_before_refuses_a_run_whose_rows_are_stored_ahead(budget_h, monkeypatch, caplog, stored, left):  # noqa: F811
    """It would solve again and meet the rows, or remove those a stored result refers to. So it must not begin (#4257)."""
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, _ = _finishing_run(h, monkeypatch)
    persist = worker.persist_generation_candidate

    def killed(*args, **kwargs):
        if stored == 'reference':
            assert persist(*args, **kwargs)
        raise SystemExit('The worker was killed')

    with monkeypatch.context() as patch:
        if stored == 'portions':
            on_second_portion(patch, killed)
        patch.setattr(worker, 'persist_generation_candidate', killed)
        with pytest.raises(SystemExit):
            worker.process_one(engine)
    assert stored_rows(engine, job_id)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and (CANDIDATE_EVIDENCE_REF in (row.result or {})) is (stored == 'reference')
        if 'requeued' in left:  # the second phase of a run continued on its own row
            row.attempts = 2
            row.search_control = {**(row.search_control or {}), 'attempts_before_requeue': 1, 'requeued_at': m.now().isoformat()}
        if 'queued' in left.split():
            row.status, row.worker_id, row.started_at, row.heartbeat_at = 'queued', None, None, None
        else:
            expire(db, job_id)

    caplog.clear()
    with monkeypatch.context() as before:
        before.setattr(solver_rules, 'COMPILER_VERSION', 'cp-sat-74')
        before.setattr(cp_sat, 'generate', lambda *args, **kwargs: pytest.fail('It solved a run it must refuse'))
        assert worker.process_one(engine) is ('queued' in left.split())  # a lost one is refused before it is claimed
    assert not [record for record in caplog.records if record.getMessage() == 'generation_finish_failed']
    assert stored_rows(engine, job_id) == []
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert (row.status, row.error_code) == ('failed', 'STALE_SCHEDULER') and not row.result
    page = h.get('coordinator', f'/api/jobs/{job_id}/evidence')
    assert page['total'] == 0 and page['candidates'] == []
    recovery = h.get('coordinator', f'/api/jobs/{job_id}')['job']['recovery']
    assert recovery['action'] == 'run_again' and recovery['message'] == job_stop('generation', 'STALE_SCHEDULER')['message']


@BOTH
def test_a_run_cancelled_between_two_portions_keeps_no_rows(budget_h, monkeypatch):  # noqa: F811
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, _ = _finishing_run(h, monkeypatch)
    persist = worker.persist_evidence_portion

    def cancelled():
        assert len(stored_rows(engine, job_id)) == 1
        h.command('coordinator', 'job.cancel', {'reason': 'Synthetic cancel'}, job_id)
        return persist(engine, {'id': job_id, 'attempt': 1, 'kind': 'generation'}, [], [], start=1, deadline=None)

    portions = on_second_portion(monkeypatch, cancelled)
    assert worker.process_one(engine)
    assert portions == [0, 1, 0]  # the lost ownership ends the advance, and then the finish
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'cancelled'
    assert stored_rows(engine, job_id) == []


@BOTH
@pytest.mark.parametrize('portion', [1, 2])
def test_a_row_busy_for_the_whole_advance_takes_no_time_from_the_result(budget_h, monkeypatch, caplog, portion):  # noqa: F811
    """Another session keeps the run's row until one portion has hit its limit. The result is stored before any is tried again."""
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    persist, store = worker.persist_evidence_portion, worker.persist_generation_candidate
    portions, stored, ahead = [], [], []

    def busy(*args, deadline, **kwargs):
        portions.append(deadline - monotonic())
        if len(portions) != portion:
            return persist(*args, deadline=deadline, **kwargs)
        with transaction(engine, write=True, serialize=False) as db:  # on SQLite it holds the one writer
            db.execute(select(m.Job.id).where(m.Job.id == job_id).with_for_update())
            return persist(*args, deadline=deadline, **kwargs)

    def result_stored(*args, **kwargs):
        stored.append(kwargs['deadline'] - monotonic())
        ahead.append(len(portions))
        return store(*args, **kwargs)

    monkeypatch.setattr(generation_evidence, 'PORTION', 1)
    monkeypatch.setattr(worker, 'persist_evidence_portion', busy)
    monkeypatch.setattr(worker, 'persist_generation_candidate', result_stored)
    assert worker.process_one(engine)
    rows = len(results[0]['candidate_evidence'])
    assert portion < rows and len(portions) == portion + rows  # the finish goes through all of them once
    assert ahead == [portion]
    assert dropped_advances(caplog) == [(job_id, portion - 1, 'DatabaseWriteTimeout')]
    assert max(portions) <= worker.EVIDENCE_PORTION_SECONDS < stored[0] / 10
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


def dropped_advances(caplog):
    return [(record.job_id, record.portions_written, record.error_code) for record in caplog.records
            if record.getMessage() == 'generation_evidence_not_stored_ahead']


def test_a_slow_advance_ends_at_its_own_limit(budget_h, monkeypatch, caplog):  # noqa: F811
    """Each portion succeeds, but all of them together take too long: the result does not wait for the rest."""
    h = budget_h  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    persist, portions, offset = worker.persist_evidence_portion, [], [0]
    clock = SimpleNamespace(monotonic=lambda: monotonic() + offset[0], sleep=sleep)

    def slow(*args, **kwargs):
        stored = persist(*args, **kwargs)
        portions.append(stored)
        offset[0] += worker.EVIDENCE_SECONDS
        return stored

    monkeypatch.setattr(generation_evidence, 'PORTION', 1)
    monkeypatch.setattr(worker, 'time', clock)
    monkeypatch.setattr(database, 'time', clock)
    monkeypatch.setattr(worker, 'persist_evidence_portion', slow)
    assert worker.process_one(h.app.state.engine)
    assert dropped_advances(caplog) == [(job_id, 1, 'DatabaseWriteTimeout')]
    # The finish keeps the stored one and writes the others.
    assert portions == [True, False] + [True] * (len(results[0]['candidate_evidence']) - 1)
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


def test_an_error_in_the_advance_never_fails_the_finished_run(budget_h, monkeypatch, caplog):  # noqa: F811
    h = budget_h  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)

    def broken():
        raise OperationalError('INSERT', None, Exception('Synthetic failure'))

    assert on_second_portion(monkeypatch, broken) == [] and worker.process_one(h.app.state.engine)
    assert dropped_advances(caplog) == [(job_id, 1, 'OperationalError')]
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


@BOTH
def test_a_result_whose_rows_are_stored_but_not_its_early_save_keeps_their_counts(budget_h, monkeypatch):  # noqa: F811
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    monkeypatch.setattr(worker, 'persist_generation_candidate', lambda *args, **kwargs: False)
    assert worker.process_one(engine)
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_renewal_that_meets_a_slow_portion_lets_every_save_through(budget_h, monkeypatch, caplog):  # noqa: F811
    """The portion holds the run's row. A renewal that waited for it in the database would already hold the lock of all saves."""
    h, engine, owner = budget_h, budget_h.app.state.engine, get_ident()  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    store, renew = generation_evidence.store_evidence_portion, worker.heartbeat_job
    writing, waits, saved = Event(), Event(), []
    at_once = engine.execution_options(rota_defer_busy_writer=True)  # refused if anyone holds the lock of all saves

    class WaitingLock:
        """Tells while the renewal has to wait for it."""
        def __init__(self):
            self.lock = threading.Lock()
            self.acquire, self.release = self.lock.acquire, self.lock.release

        def __enter__(self):
            if self.acquire(blocking=False):
                return
            if get_ident() != owner:
                waits.set()
            self.acquire()
            if get_ident() != owner:
                waits.clear()

        def __exit__(self, *_):
            self.release()

    def renewal(*args, **kwargs):
        if writing.is_set() and get_ident() != owner:
            waits.set()  # in the database, with the shared lock
        return renew(*args, **kwargs)

    def slow(*args, start, **kwargs):
        written = store(*args, start=start, **kwargs)
        if not start:
            writing.set()
            assert waits.wait(30)
            with ThreadPoolExecutor(1) as pool:
                saved.append(pool.submit(retry_write, at_once, lambda db: db.scalar(select(m.Job.status).where(
                    m.Job.id == job_id))).result())
        return written

    monkeypatch.setattr(worker, 'threading', SimpleNamespace(Lock=WaitingLock, Event=Event, Thread=threading.Thread))
    monkeypatch.setattr(worker, 'heartbeat_job', renewal)
    monkeypatch.setattr(generation_evidence, 'store_evidence_portion', slow)
    assert worker.process_one(engine)
    assert dropped_advances(caplog) == [] and saved == ['running']  # not refused by a lock that is held
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_stage_candidate_does_not_convoy_a_save_when_renewal_is_due(budget_h, monkeypatch):  # noqa: F811
    """A renewal waits on the run row without first holding the advisory lock used by planner saves."""
    h, engine, owner = budget_h, budget_h.app.state.engine, get_ident()  # noqa: F811
    job_id, _, _ = _finishing_run(h, monkeypatch)
    with transaction(engine) as db:
        workspace_id = db.scalar(select(m.Job.workspace_id).where(m.Job.id == job_id))
    staged, renewal_started, save_finished = Event(), Event(), Event()
    at_once = engine.execution_options(rota_defer_busy_writer=True)
    store = worker.store_generation_candidate
    renew = worker.heartbeat_job

    def stage(job, *args, **kwargs):
        store(job, *args, **kwargs)
        staged.set()
        assert renewal_started.wait(30)
        with ThreadPoolExecutor(1) as pool:
            saved = pool.submit(retry_write, at_once, lambda db: db.execute(update(m.Workspace).where(
                m.Workspace.id == workspace_id).values(revision=m.Workspace.revision)).rowcount).result(timeout=2)
        assert saved == 1
        save_finished.set()

    def renewal(*args, **kwargs):
        if staged.is_set() and get_ident() != owner:
            renewal_started.set()
        return renew(*args, **kwargs)

    monkeypatch.setattr(worker, 'store_generation_candidate', stage)
    monkeypatch.setattr(worker, 'heartbeat_job', renewal)
    assert worker.process_one(engine)
    assert save_finished.is_set()
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'succeeded'


@BOTH
def test_a_run_keeps_its_lease_if_no_renewal_gets_in_during_the_whole_advance(budget_h, monkeypatch, caplog):  # noqa: F811
    """Whoever waits for a lock has no right to be next. Even so, the advance ends far within the lease."""
    h, engine, owner = budget_h, budget_h.app.state.engine, get_ident()  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    persist, store, renew = worker.persist_evidence_portion, worker.persist_generation_candidate, worker.heartbeat_job
    batches, alive_sign = generation_evidence.evidence_batches, worker.heartbeat
    writing, waits, over, renewed, offset = Event(), Event(), Event(), Event(), [0]
    clock = SimpleNamespace(monotonic=lambda: monotonic() + offset[0], sleep=sleep)

    def passed_over(*args, **kwargs):
        if writing.is_set() and not over.is_set() and get_ident() != owner:
            waits.set()
            assert over.wait(60)
        return alive_sign(*args, **kwargs)

    def begin(*args):
        writing.set()
        assert waits.wait(30)  # the renewal under way has ended, and from here on none gets to the lock
        return batches(*args)

    def longest(*args, **kwargs):
        stored = persist(*args, **kwargs)
        offset[0] += worker.EVIDENCE_SECONDS + worker.EVIDENCE_PORTION_SECONDS
        return stored

    def renewal(*args, **kwargs):
        alive = renew(*args, **kwargs)
        if over.is_set() and alive:
            renewed.set()
        return alive

    def result_stored(*args, **kwargs):
        over.set()
        assert renewed.wait(30)
        return store(*args, **kwargs)

    monkeypatch.setattr(generation_evidence, 'PORTION', 1)
    monkeypatch.setattr(generation_evidence, 'evidence_batches', begin)
    monkeypatch.setattr(worker, 'heartbeat', passed_over)  # what the renewal does first
    monkeypatch.setattr(worker, 'time', clock)
    monkeypatch.setattr(database, 'time', clock)
    monkeypatch.setattr(worker, 'heartbeat_job', renewal)
    monkeypatch.setattr(worker, 'persist_evidence_portion', longest)
    monkeypatch.setattr(worker, 'persist_generation_candidate', result_stored)
    assert worker.process_one(engine)
    assert dropped_advances(caplog) == [(job_id, 1, 'DatabaseWriteTimeout')]
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_the_lease_is_renewed_between_two_portions(budget_h, monkeypatch):  # noqa: F811
    """An insert locks the run's row until it commits, and a renewal waits for that lock: so no portion keeps it."""
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', 1000)
    monkeypatch.setattr(worker, 'JOB_LEASE_SECONDS', 3000)
    monkeypatch.setattr(generation_evidence, 'PORTION', 1)
    persist, renewed = worker.persist_evidence_portion, []
    impatient = engine.execution_options(rota_write_settings=replace(h.settings, command_lock_timeout_ms=100))

    def portion(engine, claim, *args, **kwargs):
        stored = persist(engine, claim, *args, **kwargs)
        renewed.append(retry_write(impatient, lambda db: worker.heartbeat_job(db, claim, {'stage': 'summarizing'})))
        return stored

    monkeypatch.setattr(worker, 'persist_evidence_portion', portion)
    assert worker.process_one(engine)
    assert renewed == [True] * len(results[0]['candidate_evidence'])
    assert_delivered(h, job_id, results[0]['candidate_evidence'])
