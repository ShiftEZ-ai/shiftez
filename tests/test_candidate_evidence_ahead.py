"""The candidate rows of a finished run are stored once, in short writes ahead of the result that refers to them."""
from dataclasses import replace
from threading import Event

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import DatabaseWriteTimeout, retry_write, transaction
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, job_result_projection
from apps.worker import generation_evidence
from apps.worker import main as worker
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
        portions.append(kwargs['first'])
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
def test_a_worker_killed_between_two_portions_leaves_nothing_to_read(budget_h, monkeypatch):  # noqa: F811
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
def test_a_run_cancelled_between_two_portions_keeps_no_rows(budget_h, monkeypatch):  # noqa: F811
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, _ = _finishing_run(h, monkeypatch)
    persist = worker.persist_evidence_portion

    def cancelled():
        assert len(stored_rows(engine, job_id)) == 1
        h.command('coordinator', 'job.cancel', {'reason': 'Synthetic cancel'}, job_id)
        return persist(engine, {'id': job_id, 'attempt': 1, 'kind': 'generation'}, [], first=False, deadline=None)

    portions = on_second_portion(monkeypatch, cancelled)
    assert worker.process_one(engine)
    assert portions == [True, False]  # the lost ownership ends it
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'cancelled'
    assert stored_rows(engine, job_id) == []


@BOTH
def test_rows_that_cannot_be_stored_ahead_are_stored_by_the_finish(budget_h, monkeypatch):  # noqa: F811
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    pool_wait = engine.get_execution_options()['rota_write_settings'].db_pool_timeout_seconds
    job_id, _, results = _finishing_run(h, monkeypatch)
    persist, tries = worker.persist_evidence_portion, []
    review, renew, lease = worker.review_allocation_quality, worker.heartbeat_job, worker.JOB_LEASE_SECONDS
    renewals, shortened = [], Event()

    def renewal(*args, **kwargs):
        if worker.JOB_LEASE_SECONDS != lease:
            renewals.append(1)
            if len(renewals) == 2:  # the one before has set the short lease
                shortened.set()
        return renew(*args, **kwargs)

    def short_lease(*args, **kwargs):
        # Only for the moment in which the worker works out until when it tries: the renewals after it are usual ones.
        reviewed = review(*args, **kwargs)
        monkeypatch.setattr(worker, 'JOB_LEASE_SECONDS', pool_wait + 5)
        assert shortened.wait(30)
        return reviewed

    def busy(*args, first, **kwargs):
        monkeypatch.setattr(worker, 'JOB_LEASE_SECONDS', lease)
        if first:
            return persist(*args, first=first, **kwargs)
        tries.append(kwargs['deadline'])
        raise DatabaseWriteTimeout()

    monkeypatch.setattr(worker, 'heartbeat_job', renewal)
    monkeypatch.setattr(worker, 'review_allocation_quality', short_lease)
    monkeypatch.setattr(generation_evidence, 'PORTION', 1)
    monkeypatch.setattr(worker, 'persist_evidence_portion', busy)
    assert worker.process_one(engine)
    assert len(tries) > 1 and len(set(tries)) == 1
    assert_delivered(h, job_id, results[0]['candidate_evidence'])


@BOTH
def test_a_result_whose_rows_are_stored_but_not_its_early_save_keeps_their_counts(budget_h, monkeypatch):  # noqa: F811
    h, engine = budget_h, budget_h.app.state.engine  # noqa: F811
    job_id, _, results = _finishing_run(h, monkeypatch)
    monkeypatch.setattr(worker, 'persist_generation_candidate', lambda *args, **kwargs: False)
    assert worker.process_one(engine)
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

    def portion(engine, claim, batch, **kwargs):
        stored = persist(engine, claim, batch, **kwargs)
        renewed.append(retry_write(impatient, lambda db: worker.heartbeat_job(db, claim, {'stage': 'summarizing'})))
        return stored

    monkeypatch.setattr(worker, 'persist_evidence_portion', portion)
    assert worker.process_one(engine)
    assert renewed == [True] * len(results[0]['candidate_evidence'])
    assert_delivered(h, job_id, results[0]['candidate_evidence'])
