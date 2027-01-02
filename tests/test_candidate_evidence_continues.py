"""Candidate rows that were not all stored ahead are completed before the finish takes the lock every save needs."""
from contextlib import ExitStack
from dataclasses import replace
from math import ceil
from threading import Semaphore, get_ident
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.exc import OperationalError

from apps.api import db as database, models as m
from apps.api.db import DatabaseCommitUnconfirmed, DatabaseWriteTimeout, retry_write, transaction
from apps.api.serialization import CANDIDATE_EVIDENCE_REF
from apps.api.services import generation_resume
from apps.worker import generation_evidence
from apps.worker import main as worker
from packages.domain import cp_sat
from tests.test_autoschedule_budget_worker import (_budget_sqlite_pool, _finishing_run, _worker_pg_pool,  # noqa: F401
                                                   _worker_sqlite_pool, budget_h, expire, h, pg)
from tests.test_candidate_evidence_ahead import BOTH, assert_delivered, dropped_advances, stored_rows

ROW = m.JobCandidateEvidence


@pytest.fixture
def run(budget_h, monkeypatch):  # noqa: F811
    """A finished run of one row a portion, on a clock the test moves; `written` says which rows were written, and where."""
    job_id, _, results = _finishing_run(budget_h, monkeypatch)
    engine, offset, written, finishes, renewals = budget_h.app.state.engine, [0], [], [], []
    clock = SimpleNamespace(monotonic=lambda: monotonic() + offset[0], sleep=sleep)
    insert, finish, renew = generation_evidence._insert_evidence, worker.finish_job, worker.heartbeat_job
    place = ['ahead']

    def inserted(connection, batches):
        written.extend([place[0]] * len(batches))
        return insert(connection, batches)

    def finished(db, claim, *args, **kwargs):
        place[0] = 'under the lock of all saves'
        finishes.append(place[0])
        try:
            return finish(db, claim, *args, **kwargs)
        finally:
            place[0] = 'ahead'

    def renewed(*args, **kwargs):
        renewals.append(get_ident())
        return renew(*args, **kwargs)

    monkeypatch.setattr(generation_evidence, 'PORTION', 1)
    monkeypatch.setattr(generation_evidence, '_insert_evidence', inserted)
    monkeypatch.setattr(worker, 'finish_job', finished)
    monkeypatch.setattr(worker, 'heartbeat_job', renewed)
    monkeypatch.setattr(worker, 'time', clock)
    monkeypatch.setattr(database, 'time', clock)
    return SimpleNamespace(h=budget_h, engine=engine, job_id=job_id, results=results, offset=offset, clock=clock,
                           written=written, finishes=finishes, renewals=renewals,
                           rows=lambda: results[0]['candidate_evidence'])


def portions_that(monkeypatch, act):
    """Call `act(number, write)` in place of each portion's write, numbered from 1 over the whole run."""
    persist, count = worker.persist_evidence_portion, [0]

    def portion(*args, **kwargs):
        count[0] += 1
        return act(count[0], lambda: persist(*args, **kwargs))

    monkeypatch.setattr(worker, 'persist_evidence_portion', portion)
    return count


def out_of_time(*numbers):
    def act(number, write):
        if number in numbers:
            raise DatabaseWriteTimeout()
        return write()
    return act


@BOTH
def test_an_advance_whose_lease_is_renewed_goes_on_to_its_end(run, monkeypatch, caplog):
    """Its limit bounds the silence between two renewals, not the time all rows take: a large result needs longer."""
    batches, renew, beats = generation_evidence.evidence_batches, worker.heartbeat_job, [Semaphore(0)]

    def slow(*args):
        for batch in batches(*args):
            yield batch
            run.offset[0] += worker.EVIDENCE_SECONDS + 1
            beats[0] = Semaphore(0)
            for _ in range(2):  # the second begins only after the first has ended and prolonged the lease
                assert beats[0].acquire(timeout=30)

    def renewed(*args, **kwargs):
        beats[0].release()
        return renew(*args, **kwargs)

    monkeypatch.setattr(generation_evidence, 'evidence_batches', slow)
    monkeypatch.setattr(worker, 'heartbeat_job', renewed)
    assert worker.process_one(run.engine)
    assert dropped_advances(caplog) == [] and run.written == ['ahead'] * len(run.rows())
    assert_delivered(run.h, run.job_id, run.rows())


@BOTH
def test_rows_an_advance_left_out_are_added_before_the_finish(run, monkeypatch, caplog):
    """The stored portions stay. The finish, which stops every save, writes no row at all."""
    portions_that(monkeypatch, out_of_time(2))
    assert worker.process_one(run.engine)
    assert dropped_advances(caplog) == [(run.job_id, 1, 'DatabaseWriteTimeout')]
    assert run.written == ['ahead'] * len(run.rows()) and len(run.finishes) == 1
    assert_delivered(run.h, run.job_id, run.rows())


def test_a_short_database_error_before_the_finish_never_fails_the_run(run, monkeypatch):
    """Neither in a portion nor in the renewal between two of them."""
    def act(number, write):
        if number == 1:
            raise DatabaseWriteTimeout()
        if number == 3:
            raise OperationalError('INSERT', None, Exception('Synthetic failure'))
        run.offset[0] += worker.JOB_HEARTBEAT_SECONDS
        return write()

    renew, failed = worker.heartbeat_job, []

    def renewed(*args, **kwargs):
        if get_ident() == owner and not failed:
            failed.append(True)
            raise OperationalError('UPDATE', None, Exception('Synthetic failure'))
        return renew(*args, **kwargs)

    owner = get_ident()
    portions_that(monkeypatch, act)
    monkeypatch.setattr(worker, 'heartbeat_job', renewed)
    monkeypatch.setattr(run.clock, 'sleep', lambda seconds: None)
    assert worker.process_one(run.engine)
    assert failed and run.written == ['ahead'] * len(run.rows()) and len(run.finishes) == 1
    assert_delivered(run.h, run.job_id, run.rows())


@BOTH
def test_a_finish_that_runs_out_of_time_repeats_no_row(run, monkeypatch):
    portions_that(monkeypatch, out_of_time(2))
    finish, tries = worker.finish_job, []

    def late(*args, **kwargs):
        tries.append(finish(*args, **kwargs))
        if len(tries) < 3:
            raise DatabaseWriteTimeout()  # after all its work, which is rolled back
        return tries[-1]

    monkeypatch.setattr(worker, 'finish_job', late)
    monkeypatch.setattr(run.clock, 'sleep', lambda seconds: None)
    assert worker.process_one(run.engine)
    assert len(tries) == 3 and run.written == ['ahead'] * len(run.rows())
    assert_delivered(run.h, run.job_id, run.rows())


SILENT = 90  # seconds without either sign, after which the page says that the scheduler may have stopped (run_watch.ts)


def worker_signs(run, monkeypatch):
    """When this run's own thread has written the worker's sign: the monitor's do not count."""
    signs, touch, owner = [], worker._touch_alive_file, get_ident()

    def touched():  # only after the sign is saved
        if get_ident() == owner:
            signs.append(run.clock.monotonic())
        touch()

    monkeypatch.setattr(worker, '_touch_alive_file', touched)
    return signs


def longest_silence(signs, start, end):
    times = [start, *(sign for sign in signs if start <= sign <= end), end]
    return max(later - earlier for earlier, later in zip(times, times[1:]))


@BOTH
def test_going_through_the_same_portions_again_shows_a_living_worker_but_renews_nothing(run, monkeypatch):
    """Reading back what is stored can take long. The worker lives, and the page may say so; the run makes no progress,
    so its lease still ends."""
    store, passes, signs = worker.persist_evidence_portion, [], worker_signs(run, monkeypatch)

    def slow(*args, start, **kwargs):
        if start == 2:
            raise DatabaseWriteTimeout()
        written = store(*args, start=start, **kwargs)
        if passes:
            run.offset[0] += SILENT * 2 / 3  # two of them take longer than the page waits
        return written

    batches = generation_evidence.evidence_batches

    def begun(*args):
        if finishing:
            passes.append((run.clock.monotonic(), run.renewals.count(get_ident())))
        return batches(*args)

    persist, finishing = worker.persist_generation_candidate, []

    def saved(*args, **kwargs):
        finishing.append(True)
        return persist(*args, **kwargs)

    monkeypatch.setattr(generation_evidence, 'evidence_batches', begun)
    monkeypatch.setattr(worker, 'persist_evidence_portion', slow)
    monkeypatch.setattr(worker, 'persist_generation_candidate', saved)
    monkeypatch.setattr(run.clock, 'sleep', lambda seconds: run.offset.__setitem__(0, run.offset[0] + seconds))
    assert worker.process_one(run.engine)
    assert len(passes) > 3 and run.finishes == []
    assert [renewals for _, renewals in passes[1:]] == [2] * (len(passes) - 1) and run.renewals.count(get_ident()) == 2
    assert passes[-1][0] - passes[1][0] < worker.JOB_LEASE_SECONDS
    assert longest_silence(signs, passes[1][0], passes[-1][0]) < SILENT


@BOTH
def test_a_sign_that_cannot_be_written_takes_little_time_from_the_finish(run, monkeypatch):
    """Each attempt uses up its whole time. The next one waits, so time bounds their number, not the many portions."""
    generate, write, owner, attempts, portion = cp_sat.generate, worker.retry_write, get_ident(), [], 1  # second each

    def many_rows(*args, **kwargs):
        result = generate(*args, **kwargs)
        result['candidate_evidence'] = result['candidate_evidence'] * 30
        return result

    def sign_fails(engine, operation, **kwargs):
        if get_ident() == owner and kwargs.get('deadline') is not None and 'context' not in kwargs:  # only the sign has none
            begun = run.clock.monotonic()
            run.offset[0] += kwargs['deadline'] - begun
            attempts.append((begun, run.clock.monotonic()))
            raise DatabaseWriteTimeout()
        return write(engine, operation, **kwargs)

    def act(number, store):
        if number == 1:
            raise DatabaseWriteTimeout()
        written = store()
        run.offset[0] += portion
        return written

    monkeypatch.setattr(cp_sat, 'generate', many_rows)
    monkeypatch.setattr(worker, 'retry_write', sign_fails)
    portions_that(monkeypatch, act)
    assert worker.process_one(run.engine)
    assert len(run.rows()) >= 90 and len(run.finishes) == 1
    pauses = [begun - ended for (_, ended), (begun, _) in zip(attempts, attempts[1:])]
    assert 2 <= len(attempts) <= 1 + len(run.rows()) * portion / 30 + 1
    assert all(30 <= pause < SILENT / 2 for pause in pauses)  # a sign that recovers is still seen in time
    assert_delivered(run.h, run.job_id, run.rows())


def _whole_second_clock_start(now=None):
    """Start a frozen clock on a whole second >= `now` so adding integer budgets never loses a float64 ULP across 2**k."""
    return ceil(monotonic() if now is None else now)


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_finish_that_waits_for_the_lock_of_all_saves_again_and_again_shows_a_living_worker(run, monkeypatch):
    """Each try gives up after its time. The sign needs no shared lock, and the lease is not renewed by waiting."""
    # Only the simulated waits advance time, from a whole second so adding 2 s never loses a float64 ULP across 2**k
    # (which made database._remaining truncate 1999.9999999999432 ms to 1999 ms and stop 1 ms early).
    start = _whole_second_clock_start()
    monkeypatch.setattr(run.clock, 'monotonic', lambda: start + run.offset[0])
    settings = replace(run.h.settings, command_write_budget_ms=2000)
    engine = run.engine.execution_options(rota_write_settings=settings)
    prepare, signs, tries, busy = worker.prepare_generation_finish, worker_signs(run, monkeypatch), [], ExitStack()

    def prepared(*args, **kwargs):
        ready = prepare(*args, **kwargs)
        connection = busy.enter_context(run.engine.connect())
        connection.execute(select(func.pg_advisory_xact_lock(database.WRITE_LOCK_KEY)))
        tries.append(run.clock.monotonic())
        return ready

    def waited(seconds):  # after a try that did not get the lock
        assert run.clock.monotonic() == tries[-1] + settings.command_write_budget_ms / 1000
        run.offset[0] += SILENT * 2 / 3
        tries.append(run.clock.monotonic())
        if len(tries) == 5:
            busy.close()

    monkeypatch.setattr(worker, 'prepare_generation_finish', prepared)
    looks = SimpleNamespace(monotonic=run.clock.monotonic, sleep=lambda seconds: run.offset.__setitem__(0, run.offset[0] + seconds))
    monkeypatch.setattr(database, 'time', looks)  # within a try, each look at the lock takes its own short time
    monkeypatch.setattr(run.clock, 'sleep', waited)
    with busy:
        assert worker.process_one(engine)
    assert len(tries) == 5 and len(run.finishes) == 1 and get_ident() not in run.renewals
    assert longest_silence(signs, tries[0], tries[-1]) < SILENT
    assert_delivered(run.h, run.job_id, run.rows())


@pytest.mark.unit
@pytest.mark.parametrize('reading', [255.066579202, 449.066579202, 511.066579202, 511.0, 1023.066579202])
def test_frozen_finish_clock_stays_exact_across_power_of_two_boundaries(monkeypatch, reading):
    """A fractional monotonic() reading just below 2**k rounds (start + 2.0) - start down by 1 ULP, causing
    database._remaining() to truncate 1999.9999999999432 ms to 1999 ms. Anchoring on a whole second prevents that."""
    budget_s = 2000 / 1000
    # Prove the exact boundary condition that failed in CI on raw fractional readings below 2**k.
    if reading == 511.066579202:
        monkeypatch.setattr(database, 'time', SimpleNamespace(monotonic=lambda: reading))
        assert database._remaining(reading + budget_s) == 1999

    start, offset = _whole_second_clock_start(reading), [0.0]
    assert start >= reading
    monkeypatch.setattr(database, 'time', SimpleNamespace(monotonic=lambda: start + offset[0]))
    for _ in range(4):
        started = start + offset[0]
        deadline = started + budget_s
        remaining_ms = database._remaining(deadline)
        assert remaining_ms == 2000
        offset[0] += min(2, remaining_ms / 1000)
        assert start + offset[0] == started + budget_s
        with pytest.raises(DatabaseWriteTimeout):
            database._remaining(deadline)
        offset[0] += SILENT * 2 / 3


@pytest.fixture
def waiting_finish(run, monkeypatch):
    """One finish try that finds the lock of all saves taken: `until(seconds)` says when it is free again.

    Every look at the lock moves the clock by its real interval. `looks` has the time of each and what the page could see."""
    prepare, looks, busy, free_after = worker.prepare_generation_finish, [], ExitStack(), []

    def prepared(*args, **kwargs):
        ready = prepare(*args, **kwargs)
        connection = busy.enter_context(run.engine.connect())
        connection.execute(select(func.pg_advisory_xact_lock(database.WRITE_LOCK_KEY)))
        look()
        return ready

    def look():
        with transaction(run.engine) as db:
            looks.append((run.clock.monotonic(), db.get(m.WorkerHeartbeat, worker.WORKER_ID).passes,
                          db.get(m.Job, run.job_id).heartbeat_at))

    def between_looks(seconds):
        if not looks or looks[-1][0] - looks[0][0] >= free_after[0]:
            return
        run.offset[0] += seconds
        look()
        if looks[-1][0] - looks[0][0] >= free_after[0]:
            busy.close()

    monkeypatch.setattr(worker, 'prepare_generation_finish', prepared)
    monkeypatch.setattr(run.clock, 'sleep', between_looks)
    engine = run.engine.execution_options(rota_write_wait_callback=worker._touch_alive_file)  # as the real worker's
    with busy:
        yield SimpleNamespace(engine=engine, looks=looks, until=free_after.append)


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_one_long_wait_for_the_lock_of_all_saves_shows_a_living_worker(run, waiting_finish):
    waiting_finish.until(SILENT + 20)
    assert worker.process_one(waiting_finish.engine)
    looks = waiting_finish.looks
    signs = [time for (time, passes, _), (_, before, _) in zip(looks[1:], looks) if passes > before]
    assert longest_silence(signs, looks[0][0], looks[-1][0]) < 30
    assert len({renewed for _, _, renewed in looks}) == 1 and len(run.finishes) == 1  # a single try, and no renewal
    assert_delivered(run.h, run.job_id, run.rows())


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_the_outside_monitor_hears_of_the_worker_between_two_tries_and_never_during_one(run, waiting_finish, monkeypatch):
    """Telling it can take seconds in which nobody asks for the lock. The fresh sign from the wait must not silence it."""
    told, retry_write, tries = [], worker.retry_write, []

    def tried(engine, operation, **kwargs):
        if (kwargs.get('context') or {}).get('job_phase') != 'finish':
            return retry_write(engine, operation, **kwargs)
        begun = run.clock.monotonic()
        try:
            return retry_write(engine, operation, **kwargs)
        finally:
            tries.append((begun, run.clock.monotonic()))

    monkeypatch.setattr(worker, 'retry_write', tried)
    monkeypatch.setattr(worker, 'ping_app_heartbeat', lambda engine: told.append(run.clock.monotonic()))
    budget = run.h.settings.command_write_budget_ms / 1000
    waiting_finish.until(budget * 2.5)
    assert worker.process_one(waiting_finish.engine)
    start, free = waiting_finish.looks[0][0], waiting_finish.looks[-1][0]
    assert len(tries) == 3 and not [time for time in told for begun, ended in tries if begun < time < ended]
    assert longest_silence(told, start, free) < budget + 10
    assert_delivered(run.h, run.job_id, run.rows())


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_sign_that_cannot_be_written_does_not_keep_the_finish_from_a_free_lock(run, waiting_finish, monkeypatch, caplog):
    """Nobody asks for the lock while the sign is tried, so that is short: here its row is really locked."""
    finish, begun, prepare = worker.finish_job, [], worker.prepare_generation_finish
    engine = waiting_finish.engine.execution_options(  # only the sign's own limit ends it, not the one for any row
        rota_write_settings=replace(run.h.settings, command_lock_timeout_ms=30_000))
    waiting_finish.until(12)  # the first sign is due after 10 s, so the lock is free when it has failed
    with run.engine.connect() as other:
        def finished(*args, **kwargs):
            failed = sum(record.getMessage() == 'worker_heartbeat_failed' for record in caplog.records)
            begun.append((run.clock.monotonic(), failed))
            other.rollback()
            return finish(*args, **kwargs)

        def prepared(*args, **kwargs):
            ready = prepare(*args, **kwargs)
            assert other.execute(select(m.WorkerHeartbeat.worker_id).with_for_update()).all()
            return ready

        monkeypatch.setattr(worker, 'finish_job', finished)
        monkeypatch.setattr(worker, 'prepare_generation_finish', prepared)
        assert worker.process_one(engine)
    (start, failed), = begun
    assert failed == 1  # while it waited
    waited = start - waiting_finish.looks[0][0]
    assert waited < 12 + 2 + 2.5  # until the lock is free, one look at it, and one short attempt at the sign
    assert_delivered(run.h, run.job_id, run.rows())


@BOTH
def test_a_run_whose_rows_cannot_be_stored_ends_with_its_lease(run, monkeypatch):
    """No progress, no renewal, no finish: the lock of all saves is never taken for rows that do not get in.

    The worker lives on, so the page says nothing else until then; whoever takes the run up completes its saved schedule."""
    store, persist, monitored, starts = worker.persist_evidence_portion, worker.persist_generation_candidate, [], []

    def stuck(*args, start, **kwargs):
        starts.append(start)
        if start:
            run.offset[0] += worker.EVIDENCE_PORTION_SECONDS
            raise DatabaseWriteTimeout()
        run.offset[0] += worker.JOB_HEARTBEAT_SECONDS
        return store(*args, start=start, **kwargs)

    def saved(*args, **kwargs):
        monitored.append(True)
        return persist(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(worker, 'persist_evidence_portion', stuck)
        patch.setattr(worker, 'persist_generation_candidate', saved)
        patch.setattr(run.clock, 'sleep', lambda seconds: run.offset.__setitem__(0, run.offset[0] + seconds))
        assert worker.process_one(run.engine)
    assert monitored and run.finishes == [] and run.written == ['ahead']
    # Each try reads the stored portion again and fails at the next. Only the first time was that reading progress.
    assert starts == [place % 2 for place in range(len(starts))]  # the lease may end after either of them
    assert 4 < len(starts) <= 2 * worker.JOB_LEASE_SECONDS / worker.EVIDENCE_PORTION_SECONDS
    assert run.renewals.count(get_ident()) == 1
    with transaction(run.engine) as db:
        row = db.get(m.Job, run.job_id)
        assert row.status == 'running' and CANDIDATE_EVIDENCE_REF not in row.result
    page = run.h.get('coordinator', f'/api/jobs/{run.job_id}/evidence')
    assert page['total'] == len(run.rows())  # those of the saved schedule itself, never a part of them
    retry_write(run.engine, lambda db: expire(db, run.job_id))
    assert worker.claim_pending(run.engine) is None  # completed without another search
    assert_delivered(run.h, run.job_id, run.rows())


@BOTH
@pytest.mark.parametrize('stored', [0, 2])
def test_each_new_portion_before_the_finish_keeps_the_run_alive(run, monkeypatch, stored):
    """The monitor has ended by then. A run that makes progress prolongs its lease itself, however long it takes: also
    while it only reads back what the advance has stored."""
    kept = []

    def slow(number, write):
        if number == stored + 1:
            raise DatabaseWriteTimeout()
        written = write()
        if number > stored:
            kept.append(not written)
            run.offset[0] += worker.JOB_LEASE_SECONDS * .6
        return written

    portions_that(monkeypatch, slow)
    assert worker.process_one(run.engine)
    assert kept == [True] * stored + [False] * (len(run.rows()) - stored)
    assert run.renewals.count(get_ident()) == len(run.rows())
    assert_delivered(run.h, run.job_id, run.rows())


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_busy_lock_of_all_saves_does_not_silence_a_run_that_adds_rows(run, monkeypatch):
    """The worker renews its lease while the lock of all saves is busy and keeps adding rows."""
    seen, busy = [], ExitStack()

    def signs():
        with transaction(run.engine) as db:
            return (db.get(m.WorkerHeartbeat, worker.WORKER_ID).passes, db.get(m.Job, run.job_id).heartbeat_at)

    def act(number, write):
        if number == 1:
            raise DatabaseWriteTimeout()
        if number == 2:
            connection = busy.enter_context(run.engine.connect())
            connection.execute(select(func.pg_advisory_xact_lock(database.WRITE_LOCK_KEY)))
        seen.append((*signs(), run.renewals.count(get_ident())))
        if number == 4:
            busy.close()
        written = write()
        run.offset[0] += 11  # seconds; the worker's sign is written every 10
        return written

    portions_that(monkeypatch, act)
    with busy:
        assert worker.process_one(run.engine)
    (first, beat, _), (second, same, _), (third, still, renewals) = seen
    assert first < second < third and beat < same < still
    assert run.renewals.count(get_ident()) >= 1
    assert_delivered(run.h, run.job_id, run.rows())


@BOTH
@pytest.mark.parametrize('stored', ['a gap', 'part of a portion', 'another row', 'another place', 'more rows', 'nothing'])
def test_only_what_is_really_stored_is_kept(run, monkeypatch, stored):
    """What is in the database decides, not what this worker or an earlier attempt believes it has written."""
    monkeypatch.setattr(generation_evidence, 'PORTION', 2)
    persist, kept = worker.persist_generation_candidate, []

    def changed(*args, **kwargs):
        rows, mine = run.rows(), ROW.job_id == run.job_id
        assert len(rows) > 2 and len(stored_rows(run.engine, run.job_id)) == 2
        with transaction(run.engine, write=True) as db:
            if stored == 'a gap':  # the first portion is lost, the second is there
                db.execute(delete(ROW).where(mine))
                db.add_all(ROW(job_id=run.job_id, ordinal=ordinal, shift_id=rows[ordinal].get('shift_id'),
                               payload=rows[ordinal]) for ordinal in range(2, min(4, len(rows))))
            elif stored == 'part of a portion':
                db.execute(delete(ROW).where(mine, ROW.ordinal == 0))
            elif stored == 'another row':
                db.execute(update(ROW).where(mine, ROW.ordinal == 1).values(payload={'person_id': 'another attempt'}))
            elif stored == 'another place':
                db.execute(update(ROW).where(mine).values(ordinal=ROW.ordinal + 100))
            elif stored == 'more rows':
                db.add_all(ROW(job_id=run.job_id, ordinal=len(rows) + extra, payload=rows[0]) for extra in (0, 7))
            else:
                db.execute(delete(ROW).where(mine))
        kept.append(len(run.written))
        return persist(*args, **kwargs)

    portions_that(monkeypatch, out_of_time(2))
    monkeypatch.setattr(worker, 'persist_generation_candidate', changed)
    assert worker.process_one(run.engine)
    portions, again = -(-len(run.rows()) // 2), {'a gap': 0, 'more rows': 0}.get(stored, 1)
    assert kept == [1] and run.written == ['ahead'] * (portions + again)
    assert_delivered(run.h, run.job_id, run.rows())


@BOTH
@pytest.mark.parametrize('lost', ['cancelled', 'taken over'])
def test_a_run_lost_while_its_rows_are_added_writes_nothing_more(run, monkeypatch, lost):
    def act(number, write):
        if number == 1:
            raise DatabaseWriteTimeout()
        if number == 3:
            if lost == 'cancelled':
                run.h.command('coordinator', 'job.cancel', {'reason': 'Synthetic cancel'}, run.job_id)
            else:
                with transaction(run.engine, write=True) as db:
                    row = db.get(m.Job, run.job_id)
                    row.attempts, row.worker_id = row.attempts + 1, 'another worker'
        return write()

    count = portions_that(monkeypatch, act)
    assert worker.process_one(run.engine)
    assert count == [3] and run.written == ['ahead'] and run.finishes == []
    with transaction(run.engine) as db:
        assert db.get(m.Job, run.job_id).status == ('cancelled' if lost == 'cancelled' else 'running')
    assert len(stored_rows(run.engine, run.job_id)) == (lost != 'cancelled')


@BOTH
def test_an_unconfirmed_portion_before_the_finish_is_not_repeated(run, monkeypatch):
    def act(number, write):
        if number == 1:
            raise DatabaseWriteTimeout()
        write()
        raise DatabaseCommitUnconfirmed()

    count = portions_that(monkeypatch, act)
    assert worker.process_one(run.engine)
    assert count == [2] and run.finishes == []
    monkeypatch.undo()
    retry_write(run.engine, lambda db: expire(db, run.job_id))
    assert worker.claim_pending(run.engine) is None
    assert_delivered(run.h, run.job_id, run.rows())


@BOTH
def test_no_statement_grows_with_the_rows_of_a_run(run, monkeypatch):
    """Recovery completes a saved schedule under the lock of all saves, and replaces what an advance had stored."""
    persist, removed, copies = worker.persist_generation_candidate, [], []

    def killed(*args, **kwargs):
        assert persist(*args, **kwargs)
        raise SystemExit('The worker was killed')

    with monkeypatch.context() as patch:
        portions_that(patch, out_of_time(3))
        patch.setattr(worker, 'persist_generation_candidate', killed)
        with pytest.raises(SystemExit):
            worker.process_one(run.engine)
    assert len(stored_rows(run.engine, run.job_id)) == 2
    monkeypatch.setattr(generation_resume, 'EVIDENCE_DELETE', 1)

    def executed(_connection, cursor, statement, parameters, _context, many):
        if statement.startswith('DELETE FROM job_candidate_evidence'):
            removed.append(cursor.rowcount)
        elif statement.startswith('INSERT INTO job_candidate_evidence'):
            copies.append(len(parameters) if many else 1)

    if run.engine.dialect.name == 'postgresql':
        copy = generation_evidence._copy_evidence

        def copied(connection, batch):
            copies.append(batch.count('\n'))
            return copy(connection, batch)

        monkeypatch.setattr(generation_evidence, '_copy_evidence', copied)
    retry_write(run.engine, lambda db: expire(db, run.job_id))
    event.listen(run.engine, 'after_cursor_execute', executed)
    try:
        assert worker.claim_pending(run.engine) is None
    finally:
        event.remove(run.engine, 'after_cursor_execute', executed)
    assert removed == [1, 1] and copies == [1] * len(run.rows())
    assert_delivered(run.h, run.job_id, run.rows())
