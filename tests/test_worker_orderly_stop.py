"""A worker that is stopped in an orderly way hands its jobs over at once, and no late write of it counts (issue 4562)."""
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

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
    worker.hand_over_job(engine, claim['id'], claim['attempt'], deadline=soon())


@BOTH
def test_the_next_worker_takes_the_run_at_once_and_it_costs_no_try(h, two):
    job_id = generation_job(h)
    claim = worker.claim_pending(two('old'))
    assert worker.claim_pending(two('new')) is None  # it lives: nobody takes it
    give_up(two('old'), claim)
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id'], row['error_code']) == ('running', 1, None, None)
    taken = worker.claim_pending(two('new'))
    assert (taken['id'], taken['attempt']) == (job_id, 2)  # the number rises: it tells the late writes from the living ones
    row = columns(h, job_id)
    [entry] = row['read_metadata']['attempt_history']
    assert (entry['attempt'], entry['status'], entry['worker_id'], entry['error_code']) == (1, 'handed_over', 'old', None)
    assert row['worker_id'] == 'new' and row['error_code'] is None


@BOTH
def test_many_orderly_stops_leave_the_run_all_its_tries_and_a_lost_worker_still_costs_one(h, two):
    """More stops than the list of attempts keeps."""
    job_id = generation_job(h)
    engine = two('old')
    for number in range(1, worker.MAX_ATTEMPT_HISTORY + 4):
        claim = worker.claim_pending(engine)
        assert claim['attempt'] == number
        give_up(engine, claim)
    ends = []
    for _ in range(4):
        claim = worker.claim_pending(engine)
        if claim is None:
            break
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
            worker.hand_over_job(engine, job_id, attempt, deadline=soon())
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
    worker.hand_over_job(engine, job_id, claim['attempt'], deadline=soon())  # not even a second hand-over
    assert columns(h, job_id) == before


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
    until = soon(1.2)
    worker.hand_over_job(engine, job_id, claim['attempt'], deadline=until)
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
    stop = OrderlyStop(lambda job_id, attempt, deadline: worker.hand_over_job(engine, job_id, attempt, deadline=deadline))
    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: solving(stop, **kwargs))
    settings = replace(h.settings, generation_engine='cp_sat')
    worker.process_one(engine, settings=settings, stop=stop)
    stop.wait()
    return stop


def cancelled_search(cancelled):
    until = soon(10)
    while not cancelled():
        assert time.monotonic() < until, 'The search was not ended'
        time.sleep(.01)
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
    """The write takes its time; the search ends at once and the pass wants to store its failure."""
    job_id, engine = generation_job(h), two('old')
    stop = OrderlyStop(lambda *args, **kwargs: time.sleep(.5))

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
    stop = OrderlyStop(lambda job_id, attempt, deadline: worker.hand_over_job(engine, job_id, attempt, deadline=deadline))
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
    stop = OrderlyStop(lambda job_id, attempt, deadline: done.append((job_id, attempt)))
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
import os, sys, time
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
    while not cancelled():
        time.sleep(.05)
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
main.main()
"""


@pytest.mark.skipif(os.name == 'nt', reason='SIGTERM ends a process at once there')
@pytest.mark.parametrize('mode', ['kind', 'deaf'], ids=['its search ends', 'the solver does not come back'])
def test_a_real_worker_hands_over_on_sigterm_and_ends(h, tmp_path, monkeypatch, mode):
    from packages.domain.time import now as clock_now
    job_id = generation_job(h)
    env = {**os.environ, 'ROTA_SOLVER_WORKERS': '1', 'ROTA_WORKER_ID': 'old', 'ROTA_GENERATION_ENGINE': 'cp_sat',
           'DATABASE_URL': h.settings.database_url}
    with open(tmp_path / 'worker.log', 'w', encoding='utf-8') as log:
        process = subprocess.Popen([sys.executable, '-c', WORKER, 'old', mode, clock_now().isoformat()], env=env, stdout=log,
                                   stderr=log, cwd=Path(__file__).resolve().parents[1])
        said = Path(log.name)
        try:
            until = soon(90)
            stage = None
            while stage != 'finding' and process.poll() is None and time.monotonic() < until:
                time.sleep(.1)
                stage = (columns(h, job_id)['progress'] or {}).get('stage')
            assert stage == 'finding', said.read_text(encoding='utf-8')[-3000:]
            process.send_signal(signal.SIGTERM)
            process.send_signal(signal.SIGTERM)  # a second one does not cut it short
            code = process.wait(30)
        finally:
            process.kill()
            process.wait()
    row = columns(h, job_id)
    assert (row['status'], row['attempts'], row['worker_id']) == ('running', 1, None), said.read_text(encoding='utf-8')[-3000:]
    assert code == (128 + signal.SIGTERM if mode == 'deaf' else 0)
    monkeypatch.setattr(worker, 'WORKER_ID', 'new')
    assert worker.claim_pending(h.app.state.engine)['attempt'] == 2
