"""A worker that is stopped in an orderly way hands its jobs over at once, and no late write of it counts (issue 4562)."""
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import object_session

from apps.api import models as m
from apps.api.db import DatabaseCommitUnconfirmed, retry_write, transaction
from apps.api.services import hand_over
from apps.api.services.generation_resume import attempts_left
from apps.worker import main as worker, orderly_stop
from apps.worker.orderly_stop import OrderlyStop
from packages.domain import cp_sat
from packages.domain.solver_control import Cancelled
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from tests.test_autoschedule_budget_worker import generation_job

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
NO_HURRY = float('inf')  # each write has a limit of its own
STATE = {'key': 'synthetic-key', 'model': 'data', 'prepared': 'kept', 'hint': [1]}


@pytest.fixture
def two(h, monkeypatch):
    """`two('old')` and `two('new')` make this process act as that worker."""
    def act_as(name):
        monkeypatch.setattr(worker, 'WORKER_ID', name)
        return h.app.state.engine
    act_as('old')
    return act_as


def columns(h, job_id):
    with transaction(h.app.state.engine) as db:
        return dict(db.execute(select(m.Job.__table__).where(m.Job.id == job_id)).mappings().one())


def soon(seconds=5):
    return time.monotonic() + seconds


def give_up(engine, claim):
    worker.hand_over_job(engine, claim['id'], claim['attempt'], organisation_id=claim['organisation_id'], deadline=soon())


@BOTH
def test_the_next_worker_takes_the_run_at_once_and_it_costs_no_try(h, two):
    job_id = generation_job(h)
    claim = worker.claim_pending(two('old'))
    assert worker.claim_pending(two('new')) is None  # it lives: nobody takes it
    assert retry_write(two('old'), lambda db: worker.heartbeat_job(db, claim, {
        'stage': 'checking', 'phase_timings': {'request_preparation_seconds': 2, 'preparation_seconds': 1},
        'search_elapsed_seconds': 7}))
    give_up(two('old'), claim)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id'], row['error_code']) == ('running', 1, None, None)
    taken = worker.claim_pending(two('new'))
    assert (taken['id'], taken['attempt']) == (job_id, 2)  # the number rises: it tells the late writes from the living ones
    row = columns(h, job_id)
    [entry] = row['read_metadata']['attempt_history']
    assert (entry['attempt'], entry['status'], entry['worker_id'], entry['error_code']) == (1, 'handed_over', 'old', None)
    assert row['worker_id'] == 'new' and row['error_code'] is None
    from apps.api.services.job_usage import job_usage, measurement_row
    receipt = job_usage(measurement_row(SimpleNamespace(**row)))
    assert (receipt.retry_count, receipt.preparation_seconds, receipt.search_seconds) == (0, 3, 7)


@BOTH
def test_many_orderly_stops_leave_the_run_all_its_tries_and_a_lost_worker_still_costs_one(h, two):
    """More stops than the list of attempts keeps."""
    job_id = generation_job(h)
    engine = two('old')
    for number in range(1, worker.MAX_ATTEMPT_HISTORY + 4):
        claim = worker.claim_pending(engine)
        assert claim['attempt'] == number
        assert not claim['retry']
        give_up(engine, claim)
    ends = []
    for _ in range(4):
        claim = worker.claim_pending(engine)
        if claim is None:
            break
        assert claim['retry'] == bool(ends)
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            ends.append(attempts_left(row))
            row.heartbeat_at = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 1)
    assert ends == [2, 1, 0]
    row = columns(h, job_id)
    assert (row['status'], row['error_code'], row['attempts']) == ('failed', 'WORKER_ATTEMPTS_USED', number + 3)


def test_linked_scheduling_counts_its_own_tries_the_same_way(h, two):
    """Its tries are counted from the start of the step at hand."""
    engine = two('old')
    with transaction(engine) as db:
        run = db.get(m.Job, generation_job(h))
        fields = {key: getattr(run, key) for key in ('department_id', 'workspace_id', 'requested_by', 'input_fingerprint')}
    with transaction(engine, write=True) as db:
        sequence = m.Job(**fields, kind=worker.generation_sequence.KIND, input_snapshot={'steps': []}, status='queued', attempts=4,
                         result={'step_index': 0, 'step_job_id': 'synthetic', 'attempt_base': 4})
        db.add(sequence)
        db.flush()
        job_id = sequence.id

    def lose(how):
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            row.status, row.attempts, row.worker_id, row.heartbeat_at = 'running', row.attempts + 1, 'old', m.now()
            attempt = row.attempts
        if how == 'stopped':
            worker.hand_over_job(engine, job_id, attempt, organisation_id=h.seed['organisation_id'], deadline=soon())
        retry_write(engine, lambda db: worker.recover_job(db, db.get(m.Job, job_id)))
        row = columns(h, job_id)
        return row['status'], row['read_metadata']['attempt_history'][-1]['status']

    assert [lose('stopped') for _ in range(4)] == [('queued', 'handed_over')] * 4
    assert [lose('killed') for _ in range(3)] == [('queued', 'lease_expired')] * 2 + [('failed', 'failed')]
    assert columns(h, job_id)['attempts'] == 11


@BOTH
@pytest.mark.parametrize('when', ['before', 'after'], ids=['nobody has taken it', 'another worker has taken it'])
def test_every_late_write_of_the_stopped_worker_is_refused(h, two, when):
    job_id = generation_job(h)
    engine = two('old')
    claim = worker.claim_pending(engine)
    first, settings = dict(claim), replace(h.settings, generation_engine='cp_sat')
    worker.prepare_deferred_generation(engine, claim, settings)
    give_up(engine, claim)
    if when == 'after':
        assert worker.claim_pending(two('new'))['attempt'] == 2
        two('old')
    before = columns(h, job_id)
    result = {'status': 'candidate_feasible', 'additions': [], 'removals': [], 'input_fingerprint': claim['input_fingerprint'],
              'validation': {'valid': True, 'findings': [], 'coverage': []}, 'score_completed': True}
    assert not retry_write(engine, lambda db: worker.heartbeat_job(db, claim, {'stage': 'finding', 'elapsed_seconds': 9}))
    assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim, STATE))
    assert retry_write(engine, lambda db: worker.close_generation_search(db, claim, {'stage': 'finding'}, 0)) is None
    assert not worker.persist_generation_candidate(engine, claim, result, deadline=NO_HURRY)
    assert worker.persist_evidence_portion(engine, claim, [], [], start=0, deadline=NO_HURRY) is None
    assert not worker.persist_generation_terminal(engine, claim, {'status': 'needs_more_time'}, deadline=NO_HURRY)
    assert not retry_write(engine, lambda db: worker.finish_job(db, claim, result, None))
    assert not retry_write(engine, lambda db: worker.finish_job(db, claim, None, 'Cancelled'))
    with pytest.raises(worker.Problem, match='no longer current'):
        worker.prepare_deferred_generation(engine, first, settings)
    worker.hand_over_job(engine, job_id, claim['attempt'], organisation_id=claim['organisation_id'], deadline=soon())  # not even a second hand-over
    assert columns(h, job_id) == before


def lease_over(h, job_id):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job_id).heartbeat_at = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 1)


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_two_workers_that_see_the_run_at_the_same_moment_take_it_once(h, two, monkeypatch):
    job_id = generation_job(h)
    engine = two('old')
    give_up(engine, worker.claim_pending(engine))
    two('new')
    seen, both = worker.lost_jobs, threading.Barrier(2, timeout=20)

    def lost_jobs(*args, **kwargs):
        lost = seen(*args, **kwargs)
        both.wait()
        return lost

    monkeypatch.setattr(worker, 'lost_jobs', lost_jobs)
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda _: worker.claim_pending(engine), range(2)))
    [taken] = [claim for claim in claims if claim]
    assert (taken['id'], taken['attempt']) == (job_id, 2)
    assert [entry['status'] for entry in columns(h, job_id)['read_metadata']['attempt_history']] == ['handed_over']


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_hand_over_that_waits_for_the_worker_taking_the_run_changes_nothing(h, two, monkeypatch):
    """The lease ended just before the stop, and another worker is recovering the run while the old one gives it up."""
    job_id = generation_job(h)
    engine = two('old')
    claim = worker.claim_pending(engine)
    lease_over(h, job_id)
    two('new')
    recover, late = worker.recover_job, threading.Thread(target=give_up, args=(engine, claim))

    def recover_job(db, job):
        recover(db, job)
        db.flush()
        late.start()

        def waits():
            with engine.connect() as other:
                return other.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                                         "AND wait_event_type = 'Lock')"))
        assert reached(waits, 4), 'The hand-over did not wait for the row'

    monkeypatch.setattr(worker, 'recover_job', recover_job)
    taken = worker.claim_pending(engine)
    late.join(20)
    assert not late.is_alive() and (taken['id'], taken['attempt']) == (job_id, 2)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id']) == ('running', 2, 'new')
    assert hand_over.KEY not in row['read_metadata'] and row['error_code'] == 'WORKER_LEASE_EXPIRED'


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_worker_that_comes_during_the_hand_over_takes_the_run_in_its_next_pass(h, two, monkeypatch):
    job_id = generation_job(h)
    engine = two('old')
    claim = worker.claim_pending(engine)
    lease_over(h, job_id)
    signalled, during = worker.live.signal, []

    def before_the_commit(*args, **kwargs):
        monkeypatch.setattr(worker.live, 'signal', signalled)
        during.append(worker.claim_pending(two('new')))
        return signalled(*args, **kwargs)

    monkeypatch.setattr(worker.live, 'signal', before_the_commit)
    give_up(engine, claim)
    assert during == [None] and columns(h, job_id)['worker_id'] is None
    assert worker.claim_pending(two('new'))['attempt'] == 2
    row = columns(h, job_id)
    assert [entry['status'] for entry in row['read_metadata']['attempt_history']] == ['handed_over']
    assert row['error_code'] is None


@BOTH
@pytest.mark.parametrize('end', ['cancelled', 'succeeded'])
def test_a_job_that_has_ended_meanwhile_is_left_alone(h, two, end):
    job_id = generation_job(h)
    engine = two('old')
    claim = worker.claim_pending(engine)
    with transaction(engine, write=True) as db:
        db.get(m.Job, job_id).status = end
    before = columns(h, job_id)
    give_up(engine, claim)
    assert columns(h, job_id) == before


@pytest.mark.parametrize('trouble', ['away', 'away for a moment', 'reply lost'])
def test_a_database_that_is_away_leaves_the_run_to_its_lease(h, two, monkeypatch, caplog, trouble):
    job_id = generation_job(h)
    engine = two('old')
    claim = worker.claim_pending(engine)
    before, tries = columns(h, job_id), []

    def away(engine, operation, **kwargs):
        tries.append(kwargs['deadline'])
        if trouble == 'reply lost':
            raise DatabaseCommitUnconfirmed()
        if trouble == 'away for a moment' and len(tries) > 1:
            return retry_write(engine, operation, **kwargs)
        raise OperationalError('SELECT', None, Exception('Synthetic: no connection'))

    monkeypatch.setattr(worker, 'retry_write', away)
    until = soon(1.2 if trouble == 'away' else 30)  # only 'away' waits for its end; the write itself may be slow here
    worker.hand_over_job(engine, job_id, claim['attempt'], organisation_id=claim['organisation_id'], deadline=until)
    assert set(tries) == {until}
    said = [record.getMessage() for record in caplog.records]
    if trouble == 'away for a moment':
        assert len(tries) == 2 and columns(h, job_id)['worker_id'] is None and 'job_handed_over' in said
        return
    assert (len(tries) == 1) == (trouble == 'reply lost')  # one that may be saved is not repeated
    assert columns(h, job_id) == before and 'job_hand_over_failed' in said
    monkeypatch.setattr(worker, 'retry_write', retry_write)
    assert worker.claim_pending(two('new')) is None


def stopped_in_the_search(h, monkeypatch, solving):
    """One pass of the old worker, stopped by `solving`; returns its stop."""
    engine = h.app.state.engine
    stop = OrderlyStop(lambda job_id, attempt, **given: worker.hand_over_job(engine, job_id, attempt, **given))
    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: solving(stop, **kwargs))
    settings = replace(h.settings, generation_engine='cp_sat')
    worker.process_one(engine, settings=settings, stop=stop)
    stop.wait()
    return stop


def reached(state, seconds=10):
    """Whether `state` comes true in that time, asked again every few hundredths of a second."""
    until, pause = soon(seconds), threading.Event()
    while not state():
        if time.monotonic() >= until:
            return False
        pause.wait(.03)
    return True


@BOTH
def test_the_hand_over_names_the_organisation_of_its_job(h, two, monkeypatch):
    """Like every other write of a claimed job: its transaction is bound before it reads the row."""
    job_id, bound, noted = generation_job(h), [], worker.with_hand_over

    def note(job, *args, **kwargs):
        bound.append((job.id, object_session(job).info.get('rota_organisation_id')))
        return noted(job, *args, **kwargs)

    monkeypatch.setattr(worker, 'with_hand_over', note)

    def solving(stop, *, cancelled, **kwargs):
        stop.ask()
        cancelled_search(cancelled)

    two('old')
    stopped_in_the_search(h, monkeypatch, solving)
    assert bound == [(job_id, h.seed['organisation_id'])] and columns(h, job_id)['worker_id'] is None


def cancelled_search(cancelled):
    assert reached(cancelled), 'The search was not ended'
    raise Cancelled()


@BOTH
def test_the_best_schedule_since_the_last_heartbeat_goes_with_the_run(h, two, monkeypatch):
    job_id = generation_job(h)
    two('old')
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', 60)  # none comes to its aid

    def solving(stop, *, checkpoint, cancelled, **kwargs):
        checkpoint(STATE)
        checkpoint({**STATE, 'hint': [2], 'result': {'status': 'synthetic'}})  # an incumbent: kept for the next heartbeat
        assert columns(h, job_id)['resume_checkpoint']['hint'] == [1]
        stop.ask()
        stop.ask()  # a second signal changes nothing
        cancelled_search(cancelled)

    stop = stopped_in_the_search(h, monkeypatch, solving)
    row = columns(h, job_id)
    assert (row['status'], row['worker_id'], row['error_code'], row['resume_checkpoint']['hint']) == ('running', None, None, [2])
    assert row['read_metadata'][hand_over.KEY]['count'] == 1
    assert worker.process_one(h.app.state.engine, stop=stop) is False  # it takes nothing any more

    def going_on(snapshot, *, resume_state, _recovering_checkpoint, **kwargs):
        assert _recovering_checkpoint and resume_state['checkpoint']['hint'] == [2]
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', going_on)
    assert worker.process_one(two('new'), settings=replace(h.settings, generation_engine='cp_sat'))
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id']) == ('succeeded', 2, 'new')


def test_without_time_for_the_best_schedule_the_run_is_handed_over_with_the_one_before(h, two, monkeypatch):
    job_id = generation_job(h)
    two('old')
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', 60)
    monkeypatch.setattr(orderly_stop, 'SAVE_SECONDS', .2)
    release, encoded = threading.Event(), worker.encoded_job_json

    def solving(stop, *, checkpoint, cancelled, **kwargs):
        checkpoint(STATE)
        checkpoint({**STATE, 'hint': [2], 'result': {'status': 'synthetic'}})

        def slow(dialect, value):
            assert release.wait(10)
            return encoded(dialect, value)

        monkeypatch.setattr(worker, 'encoded_job_json', slow)
        stop.ask()
        stop.wait()
        row = columns(h, job_id)
        assert row['worker_id'] is None and row['resume_checkpoint']['hint'] == [1]
        release.set()  # it is ready now, too late
        cancelled_search(cancelled)

    stopped_in_the_search(h, monkeypatch, solving)
    for thread in [thread for thread in threading.enumerate() if thread.name == 'job-last-save']:
        thread.join(10)
    row = columns(h, job_id)
    assert (row['status'], row['worker_id'], row['resume_checkpoint']['hint']) == ('running', None, [1])


def test_the_end_of_the_search_is_never_stored_as_the_result(h, two, monkeypatch):
    """The hand-over is still being written when the search ends and the pass wants to store its failure."""
    job_id, engine = generation_job(h), two('old')
    over = threading.Event()
    stop = OrderlyStop(lambda *args, **kwargs: over.wait(10))
    drop = stop.drop

    def pass_is_over(held):
        assert not held.handed.is_set()
        over.set()
        drop(held)

    monkeypatch.setattr(stop, 'drop', pass_is_over)

    def solving(snapshot, *, cancelled, **kwargs):
        stop.ask()
        cancelled_search(cancelled)

    monkeypatch.setattr(cp_sat, 'generate', solving)
    before = columns(h, job_id)['attempts']
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'), stop=stop)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id'], row['error_code']) == ('running', before + 1, 'old', None)


def test_a_run_that_is_still_being_prepared_is_handed_over(h, two, monkeypatch):
    """The preparation holds the row of the job throughout: it ends before its next statement."""
    job_id, engine = generation_job(h), two('old')
    stop = OrderlyStop(lambda job_id, attempt, **given: worker.hand_over_job(engine, job_id, attempt, **given))
    bind = worker.bind_organisation
    asked = []

    def prepared(db, organisation_id):
        bind(db, organisation_id)
        if threading.current_thread() is threading.main_thread() and not asked:
            asked.append(True)
            stop.ask()

    monkeypatch.setattr(worker, 'bind_organisation', prepared)
    monkeypatch.setattr(cp_sat, 'generate', lambda *args, **kwargs: pytest.fail('The run was not to start'))
    worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'), stop=stop)
    stop.wait()
    assert asked and columns(h, job_id)['worker_id'] is None


def test_a_job_claimed_at_the_very_moment_of_the_stop_is_handed_over_too():
    done = []
    stop = OrderlyStop(lambda job_id, attempt, **_: done.append((job_id, attempt)))
    stop.ask()
    held = stop.hold('late', 3)
    stop.wait()
    assert held.leaving.is_set() and held.stopped.is_set() and done == [('late', 3)]


@pytest.mark.parametrize('status, attempts, says', [
    ('running', 1, 1), ('queued', 1, 1), ('running', 2, 1), ('running', 3, None)])
def test_the_page_is_told_until_the_attempt_after_the_next(h, two, status, attempts, says):
    job_id = generation_job(h)
    engine = two('old')
    give_up(engine, worker.claim_pending(engine))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.status, row.attempts = status, attempts
        row.revision += 1
    job = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert job['handed_over'] == says
    if status == 'running':
        assert job['last_attempt'] is False


@BOTH
@pytest.mark.parametrize('entry', [None, 'x', [], {}, {'attempt': '1'}, {'attempt': 1, 'count': 9, 'base': 0, 'worker_id': 'old',
                                                                      'at': '2026-10-01T00:00:00Z'}])
def test_a_damaged_entry_only_costs_a_try(h, two, entry):
    job_id = generation_job(h)
    engine = two('old')
    give_up(engine, worker.claim_pending(engine))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.read_metadata = {**row.read_metadata, hand_over.KEY: entry}
        row.revision += 1
    assert h.get('coordinator', f'/api/jobs/{job_id}/status')['job']['handed_over'] is None
    assert worker.claim_pending(two('new'))['attempt'] == 2
    with transaction(engine) as db:
        assert attempts_left(db.get(m.Job, job_id)) == 1
    assert columns(h, job_id)['error_code'] == 'WORKER_LEASE_EXPIRED'


WORKER = """
import os, sys, threading
from packages.domain.time import pin_clock
name, mode, now = sys.argv[1:]
sys.argv[1:] = []
pin_clock(now)
from packages.domain import cp_sat
from packages.domain.solver_control import Cancelled
def held(*args, progress, cancelled, **kwargs):
    progress({'stage': 'finding', 'elapsed_seconds': 1})
    if mode == 'deaf':
        endless()
    pause = threading.Event()
    while not cancelled():
        pause.wait(.05)
    raise Cancelled()
def endless():
    '''Inside the native solver, where Python runs no signal handler: 14 people, 13 places, and no short cut allowed.'''
    from ortools.sat.python import cp_model
    model = cp_model.CpModel()
    sits = [[model.new_bool_var('') for _ in range(13)] for _ in range(14)]
    for person in sits:
        model.add_bool_or(person)
    for place in zip(*sits):
        for one in range(14):
            for other in range(one):
                model.add_bool_or(place[one].negated(), place[other].negated())
    solver = cp_model.CpSolver()
    solver.parameters.num_workers, solver.parameters.linearization_level = 1, 0
    solver.parameters.cp_model_presolve, solver.parameters.symmetry_level = False, 0
    solver.parameters.max_time_in_seconds = 60
    solver.solve(model)
if mode != 'free':
    cp_sat.generate = held
from apps.worker import main, orderly_stop
orderly_stop.END_SECONDS = 4 if mode == 'deaf' else orderly_stop.END_SECONDS
if mode == 'away':
    orderly_stop.HAND_OVER_SECONDS = 2
main.main()
"""


@contextmanager
def real_worker(h, tmp_path, mode, job_id):
    """The worker 'old' as a process of its own that is searching; `said()` is its log."""
    from packages.domain.time import now as clock_now
    env = {**os.environ, 'ROTA_SOLVER_WORKERS': '1', 'ROTA_WORKER_ID': 'old', 'ROTA_GENERATION_ENGINE': 'cp_sat',
           'DATABASE_URL': h.settings.database_url}
    path = tmp_path / 'worker.log'

    def said():
        return path.read_text(encoding='utf-8')

    with open(path, 'w', encoding='utf-8') as log:
        process = subprocess.Popen([sys.executable, '-c', WORKER, 'old', mode, clock_now().isoformat()], env=env, stdout=log,
                                   stderr=log, cwd=Path(__file__).resolve().parents[1])
        try:
            def searching():
                return (columns(h, job_id)['progress'] or {}).get('stage') == 'finding'
            assert reached(lambda: searching() or process.poll() is not None, 90) and searching(), said()[-3000:]
            yield process, said
        finally:
            process.kill()
            process.wait(30)


ON_POSIX = pytest.mark.skipif(os.name == 'nt', reason='SIGTERM ends a process at once there')


@ON_POSIX
@pytest.mark.parametrize('mode', ['kind', 'deaf'], ids=['its search ends', 'the solver does not come back'])
def test_a_real_worker_hands_over_on_sigterm_and_ends(h, tmp_path, monkeypatch, mode):
    job_id = generation_job(h)
    with real_worker(h, tmp_path, mode, job_id) as (process, said):
        process.send_signal(signal.SIGTERM)
        process.send_signal(signal.SIGTERM)  # a second one does not cut it short
        code = process.wait(30)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id']) == ('running', 1, None), said()[-3000:]
    assert code == (128 + signal.SIGTERM if mode == 'deaf' else 0)
    monkeypatch.setattr(worker, 'WORKER_ID', 'new')
    assert worker.claim_pending(h.app.state.engine)['attempt'] == 2


@ON_POSIX
@pytest.mark.parametrize('mode', ['kind', 'away'], ids=['in time', 'too late'])
def test_a_second_sigterm_while_the_hand_over_waits_for_the_database(h, two, tmp_path, mode):
    """Too late: the worker ends all the same, and the run waits for its lease as after a crash, which costs one try."""
    job_id = generation_job(h)
    with real_worker(h, tmp_path, mode, job_id) as (process, said):
        busy = sqlite3.connect(h.app.state.engine.url.database, timeout=20, isolation_level=None)
        try:
            busy.execute('BEGIN IMMEDIATE')
            process.send_signal(signal.SIGTERM)
            assert reached(lambda: 'worker_stop_requested' in said()), said()[-3000:]
            process.send_signal(signal.SIGTERM)
            with pytest.raises(subprocess.TimeoutExpired):  # it still tries
                process.wait(1)
            if mode == 'away':
                process.wait(30)
        finally:
            busy.close()
        process.wait(30)
    row, new = columns(h, job_id), two('new')
    if mode == 'kind':
        assert row['worker_id'] is None and 'job_handed_over' in said(), said()[-3000:]
        assert worker.claim_pending(new)['attempt'] == 2 and columns(h, job_id)['error_code'] is None
        return
    assert (row['status'], row['attempts'], row['worker_id']) == ('running', 1, 'old')
    # The database's answer to the last try may come before or after the time is up.
    assert 'job_hand_over_failed' in said() or 'job_hand_over_unfinished' in said(), said()[-3000:]
    assert worker.claim_pending(new) is None
    lease_over(h, job_id)
    assert worker.claim_pending(new)['attempt'] == 2
    assert columns(h, job_id)['error_code'] == 'WORKER_LEASE_EXPIRED'


@ON_POSIX
def test_a_signal_ends_the_sleep_between_two_passes_only_once():
    """The first one ends the sleep; the next ones must not break off the wait for the hand-over that follows."""
    stop, before = OrderlyStop(), signal.getsignal(signal.SIGTERM)
    unlisten = stop.listen(lambda: None)
    try:
        stop.sleeping = True
        with pytest.raises(SystemExit):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        assert stop.asked.is_set()
    finally:
        unlisten()
    assert signal.getsignal(signal.SIGTERM) is before


def main_in_process(monkeypatch, engine, one_pass):
    """The worker's own main() on this database, with these passes; the error that ends it is the one it raises."""
    monkeypatch.setenv('ROTA_ENV', 'test')
    monkeypatch.setenv('ROTA_SOLVER_WORKERS', '1')
    monkeypatch.setattr('sys.argv', ['worker'])
    monkeypatch.setattr(worker, 'configure_logging', lambda: None)
    monkeypatch.setattr(worker, 'make_engine', lambda *args, **kwargs: engine)
    monkeypatch.setattr(worker, 'notification_loop', lambda *args, **kwargs: None)
    monkeypatch.setattr('apps.worker.score_check.run_loop', lambda *args: None)
    monkeypatch.setattr(worker, 'process_one', one_pass)
    with pytest.raises(RuntimeError, match='Synthetic fault of the main lane'):
        worker.main()


@BOTH
def test_an_error_that_ends_the_worker_hands_over_the_job_of_another_lane(h, two, monkeypatch):
    """Nobody has sent a signal here. The lane would otherwise be left with its job, which then waits for its lease."""
    job_id, engine = generation_job(h), two('old')
    working = threading.Event()

    def one_pass(engine, *, stop, kinds=None, recovered=None, **kwargs):
        if kinds is None:
            recovered()  # starts the lanes
            assert working.wait(10)
            raise RuntimeError('Synthetic fault of the main lane')
        claim = worker.claim_pending(engine) if kinds == worker.INTERACTIVE_KINDS else None
        if claim is None:
            return False
        held = stop.hold(claim['id'], claim['attempt'])
        working.set()
        held.stopped.wait(5)
        stop.drop(held)
        return True

    main_in_process(monkeypatch, engine, one_pass)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id']) == ('running', 1, None)
    assert worker.claim_pending(two('new'))['attempt'] == 2 and columns(h, job_id)['error_code'] is None


@BOTH
def test_an_error_while_another_lane_stores_its_result_leaves_the_result(h, two, monkeypatch):
    """The lane's last write is on its way when the main lane fails: the hand-over waits for it and then changes nothing."""
    w = h.workspace()
    job_id = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'},
                       revision=w['revision'])['job']['id']
    engine = two('old')
    storing, stops, real_pass, finish = threading.Event(), [], worker.process_one, worker.finish_job

    def one_pass(engine, *, stop, kinds=None, recovered=None, **kwargs):
        stops.append(stop)
        if kinds is None:
            recovered()
            assert storing.wait(20)
            raise RuntimeError('Synthetic fault of the main lane')
        return real_pass(engine, stop=stop, kinds=kinds, **kwargs)

    def finish_job(db, claim, *args, **kwargs):
        stored = finish(db, claim, *args, **kwargs)
        db.flush()
        storing.set()
        assert stops[0].asked.wait(10)  # the hand-over begins while this is not committed
        return stored

    monkeypatch.setattr(worker, 'finish_job', finish_job)
    main_in_process(monkeypatch, engine, one_pass)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['error_code']) == ('succeeded', 1, None) and row['result']
    assert hand_over.KEY not in row['read_metadata']
    assert worker.claim_pending(two('new')) is None


LOST_DATABASE = """
import sys, threading
from packages.domain.time import pin_clock
mode, now = sys.argv[1:]
sys.argv[1:] = []
pin_clock(now)
from sqlalchemy.exc import SQLAlchemyError
from apps.worker import main, orderly_stop
orderly_stop.HAND_OVER_SECONDS = 2
working = threading.Event()
def away(*args, **kwargs):
    if mode == 'silent':
        threading.Event().wait(120)  # longer than the test waits for this process
    raise SQLAlchemyError('Synthetic: the database refuses')
def one_pass(engine, *, stop, kinds=None, recovered=None, **kwargs):
    if kinds is None:
        recovered()
        assert working.wait(30)
        main.retry_write = away
        raise SQLAlchemyError('Synthetic: the database is lost')
    claim = main.claim_pending(engine) if kinds == main.INTERACTIVE_KINDS else None
    if claim is None:
        return False
    held = stop.hold(claim['id'], claim['attempt'])
    working.set()
    held.stopped.wait(20)
    stop.drop(held)
    return True
main.process_one = one_pass
main.main()
"""


@pytest.mark.parametrize('mode', ['refuses', 'silent'])
def test_a_lost_database_ends_the_worker_and_leaves_the_run_to_its_lease(h, two, mode):
    from packages.domain.time import now as clock_now
    job_id = generation_job(h)
    env = {**os.environ, 'ROTA_SOLVER_WORKERS': '1', 'ROTA_WORKER_ID': 'old', 'DATABASE_URL': h.settings.database_url}
    ended = subprocess.run([sys.executable, '-c', LOST_DATABASE, mode, clock_now().isoformat()], env=env, text=True,
                           capture_output=True, timeout=60, cwd=Path(__file__).resolve().parents[1])
    said = ended.stdout + ended.stderr
    assert ended.returncode == 1 and 'Synthetic: the database is lost' in said, said[-3000:]
    assert 'worker_stop_requested' in said and 'job_handed_over' not in said
    assert ('job_hand_over_failed' in said) == (mode == 'refuses')
    assert said.count('job_hand_over_unfinished') == (mode == 'silent')  # it never answers, and the log says so once
    row, new = columns(h, job_id), two('new')
    assert (row['status'], row['attempts'], row['worker_id']) == ('running', 1, 'old')
    assert worker.claim_pending(new) is None
    lease_over(h, job_id)
    assert worker.claim_pending(new)['attempt'] == 2
    assert columns(h, job_id)['error_code'] == 'WORKER_LEASE_EXPIRED'


@ON_POSIX
def test_a_signal_in_the_moment_the_handler_is_set_is_not_lost(monkeypatch):
    """Python has just taken over SIGTERM when it comes: the worker has to act on it like on any later one."""
    ended, sent, set_handler = threading.Event(), [], signal.signal
    monkeypatch.setattr(orderly_stop, 'END_SECONDS', 0)
    monkeypatch.setattr(orderly_stop, 'os', SimpleNamespace(_exit=lambda code: ended.set()))

    def and_at_once(number, handler):
        previous = set_handler(number, handler)
        if not sent:
            sent.append(number)
            signal.raise_signal(number)
        return previous

    stop, woken = OrderlyStop(), threading.Event()
    monkeypatch.setattr(signal, 'signal', and_at_once)
    unlisten = stop.listen(woken.set)
    try:
        assert ended.wait(5) and sent == [signal.SIGTERM] and stop.asked.is_set() and woken.is_set()
    finally:
        unlisten()


@pytest.mark.parametrize('moment', ['being prepared', 'searching', 'storing the result'])
def test_the_schedule_is_as_good_as_without_the_stop(h, two, monkeypatch, moment):
    """The same rota twice: once in one go, once with the worker stopped and another one going on. Real solver."""
    from apps.api.main import create_app
    from packages.domain.solver_control import SolverControl
    settings = h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(settings, engine=h.app.state.engine)  # the app freezes the scheduler into the run
    h.clients.clear()
    typ = h.configure('assignment_types', {'name': 'Synthetic duty for two', 'starts_on': '2020-01-01',
                                           'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']

    def job(name):
        w = h.workspace(name)
        for day in (5, 6, 7):
            w = h.shift(w, start=f'2026-10-0{day}T08:00:00+02:00', end=f'2026-10-0{day}T12:00:00+02:00', people=[], typ=typ)['workspace']
        return h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                         revision=w['revision'])['job']['id']

    def finish(job_id, **kwargs):
        engine = h.app.state.engine
        for _ in range(4):
            if columns(h, job_id)['status'] not in ('queued', 'running'):
                break
            worker.process_one(engine, settings=settings, **kwargs)
        row = columns(h, job_id)
        result = row['result']
        assert row['status'] == 'succeeded', (row['status'], row['error_code'])
        days = sorted(addition['participant']['start'][:10] for addition in result['additions'])
        return row, (result['status'], result['optimality_proven'], days,
                     {goal['name']: goal['value'] for goal in result['objectives']})

    _, whole = finish(job('In one go'))
    assert whole[0] == 'candidate_feasible' and whole[1] and len(whole[2]) == 6
    job_id, engine = job('With a stop'), two('old')
    stop = OrderlyStop(lambda job_id, attempt, **given: worker.hand_over_job(engine, job_id, attempt, **given))
    place, name = {'being prepared': (worker, 'prepare_deferred_generation'), 'searching': (SolverControl, 'solve'),
                   'storing the result': (worker, 'prepare_generation_finish')}[moment]
    real, calls = getattr(place, name), []

    def stopped_here(*args, **kwargs):
        calls.append(name)
        if len(calls) == (2 if moment == 'searching' else 1):
            stop.ask()
        return real(*args, **kwargs)

    with monkeypatch.context() as at:
        at.setattr(place, name, stopped_here)
        worker.process_one(engine, settings=settings, stop=stop)
        stop.wait()
    row, stored = columns(h, job_id), moment == 'storing the result'
    # What is computed, the stopped worker still stores; any other run goes on with the next worker.
    assert stop.asked.is_set() and row['attempts'] == 1
    assert (row['status'], row['worker_id']) == (('succeeded', 'old') if stored else ('running', None))
    two('new')
    row, stopped = finish(job_id)
    assert stopped == whole and (row['attempts'], row['error_code']) == (1 if stored else 2, None)


@contextmanager
def when_computed(act):
    """`act()` in the moment a job's work has ended and nothing of its result is stored yet.

    A filter, not a handler: a handler holds its lock meanwhile, and the stop, which logs too, would wait for it."""
    def moment(record):
        if record.getMessage() == 'job_computation_finished':
            act()
        return True

    log = logging.getLogger('rota.worker')
    level = log.level
    log.addFilter(moment)
    log.setLevel(logging.INFO)
    try:
        yield
    finally:
        log.removeFilter(moment)
        log.setLevel(level)


def queued_check(h):
    w = h.workspace()
    return h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'},
                     revision=w['revision'])['job']['id']


@BOTH
@pytest.mark.parametrize('kind', ['validation', 'generation'])
def test_a_signal_never_throws_away_a_computed_result(h, two, monkeypatch, kind):
    job_id, engine = generation_job(h) if kind == 'generation' else queued_check(h), two('old')
    monkeypatch.setattr(cp_sat, 'generate', lambda *args, **kwargs: {'status': 'needs_more_time', 'additions': [], 'removals': []})
    stop = OrderlyStop(lambda job_id, attempt, **given: worker.hand_over_job(engine, job_id, attempt, **given))
    with when_computed(stop.ask):
        assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'), stop=stop)
    stop.wait()
    row = columns(h, job_id)
    assert stop.asked.is_set() and row['status'] != 'running' and row['attempts'] == 1 and row['result']
    assert hand_over.KEY not in row['read_metadata'] and worker.claim_pending(two('new')) is None


@BOTH
def test_an_error_of_the_main_lane_never_throws_away_a_computed_check(h, two, monkeypatch):
    job_id, engine = queued_check(h), two('old')
    computed, stops, real_pass = threading.Event(), [], worker.process_one

    def one_pass(engine, *, stop, kinds=None, recovered=None, **kwargs):
        stops.append(stop)
        if kinds is None:
            recovered()
            assert computed.wait(20)
            raise RuntimeError('Synthetic fault of the main lane')
        return real_pass(engine, stop=stop, kinds=kinds, **kwargs)

    def hold_until_the_stop():
        computed.set()
        assert stops[0].asked.wait(10), 'The end of the main lane did not ask for the stop'
        # `ask` holds its lock until it has gone through every job.
        assert stops[0]._lock.acquire(timeout=10), 'The stop did not get through its jobs'
        stops[0]._lock.release()

    with when_computed(hold_until_the_stop):
        main_in_process(monkeypatch, engine, one_pass)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['error_code']) == ('succeeded', 1, None) and row['result']


@pytest.mark.parametrize('job', ['a search', 'a short job that does not end', 'a result that is never stored', 'a short job that ends'])
def test_how_long_a_stop_waits_for_a_job(monkeypatch, job):
    monkeypatch.setattr(orderly_stop, 'BRIEF_SECONDS', .2)
    monkeypatch.setattr(orderly_stop, 'STORE_SECONDS', .4)
    written, ends = [], job == 'a short job that ends'
    stop = OrderlyStop(lambda job_id, attempt, **_: written.append((job_id, held.leaving.is_set())))
    held = stop.hold('job', 1, brief=job.startswith('a short job'))
    if job == 'a result that is never stored':
        assert held.computed()
    stop.ask()
    assert held.stopped.is_set() == (job == 'a search')  # only a search is broken off at once
    if ends:
        assert held.computed()
        stop.drop(held)
    stop.wait()
    assert written == [('job', not ends)]  # an ended job is only asked about: hand_over_job leaves it alone
    assert held.stopped.is_set() == held.leaving.is_set() == (not ends) and held.computed() == ends


REAL_RUN = """
import logging, sys, threading
from packages.domain.time import pin_clock
moment, now = sys.argv[1:]
sys.argv[1:] = ['--once'] if moment == 'none' else []
pin_clock(now)
from packages.domain.solver_control import SolverControl
from apps.worker import main, orderly_stop
asked, seen = threading.Event(), []
ask, configure = orderly_stop.OrderlyStop.ask, main.configure_logging
def ask_and_say(stop):
    ask(stop)
    asked.set()
orderly_stop.OrderlyStop.ask = ask_and_say
def here(name):
    # The parent reads this line and sends the signal; the work goes on once the stop is asked.
    if name == moment:
        seen.append(name)
        if len(seen) == (2 if name == 'searching' else 1):
            print('MOMENT', flush=True)
            asked.wait(30)
def before(place, function, name):
    real = getattr(place, function)
    def slow(*args, **kwargs):
        here(name)
        return real(*args, **kwargs)
    setattr(place, function, slow)
before(main, 'prepare_deferred_generation', 'preparing')
before(SolverControl, 'solve', 'searching')
def computed(record):
    # A filter, not a handler: it waits in here without the handler's lock, and the stop has something to log meanwhile.
    if record.getMessage() == 'job_computation_finished' and record.kind == 'generation':
        here('storing')
    return True
def configure_logging():
    configure()
    logging.getLogger('rota.worker').addFilter(computed)
main.configure_logging = configure_logging
main.main()
"""


@ON_POSIX
def test_real_workers_give_the_same_schedule_whenever_one_of_them_is_stopped(h, tmp_path):
    """Processes of their own and the real solver. The same rota four times: in one go, and with a SIGTERM to the worker
    while it prepares the run, while it searches, and when it is about to store the result. Another process goes on."""
    from apps.api.main import create_app
    from packages.domain.time import now as clock_now
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)  # the app freezes the scheduler into the run
    h.clients.clear()
    typ = h.configure('assignment_types', {'name': 'Synthetic duty for two', 'starts_on': '2020-01-01',
                                           'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']

    def start(name, moment, path):
        env = {**os.environ, 'ROTA_SOLVER_WORKERS': '1', 'ROTA_WORKER_ID': name, 'ROTA_GENERATION_ENGINE': 'cp_sat',
               'DATABASE_URL': h.settings.database_url}
        with open(path, 'w', encoding='utf-8') as log:
            return subprocess.Popen([sys.executable, '-c', REAL_RUN, moment, clock_now().isoformat()], env=env, stdout=log,
                                    stderr=log, cwd=Path(__file__).resolve().parents[1])

    def run(moment):
        w = h.workspace(moment)
        for day in (5, 6, 7):
            w = h.shift(w, start=f'2026-10-0{day}T08:00:00+02:00', end=f'2026-10-0{day}T12:00:00+02:00', people=[], typ=typ)['workspace']
        job_id = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                           revision=w['revision'])['job']['id']
        path = tmp_path / f'{moment}.log'

        def said():
            return path.read_text(encoding='utf-8')[-3000:]

        if moment != 'none':
            process = start('old', moment, path)
            try:
                assert reached(lambda: 'MOMENT' in path.read_text(encoding='utf-8') or process.poll() is not None, 90), said()
                assert process.poll() is None, said()
                process.send_signal(signal.SIGTERM)
                assert process.wait(30) == 0, said()
            finally:
                process.kill()
                process.wait(30)
            row = columns(h, job_id)
            assert (row['status'], row['worker_id']) == (('succeeded', 'old') if moment == 'storing' else ('running', None)), said()
        for _ in range(3):  # a pass may have other work first
            if columns(h, job_id)['status'] not in ('queued', 'running'):
                break
            assert start('new', 'none', path).wait(90) == 0, said()
        row = columns(h, job_id)
        assert row['status'] == 'succeeded', (moment, row['status'], row['error_code'], said())
        result = row['result']
        return row['attempts'], (result['status'], result['optimality_proven'],
                                 sorted(addition['participant']['start'][:10] for addition in result['additions']),
                                 {goal['name']: goal['value'] for goal in result['objectives']})

    tries, whole = run('none')
    assert tries == 1 and whole[0] == 'candidate_feasible' and whole[1] and len(whole[2]) == 6
    assert {moment: run(moment) for moment in ('preparing', 'searching', 'storing')} == {
        'preparing': (2, whole), 'searching': (2, whole), 'storing': (1, whole)}
