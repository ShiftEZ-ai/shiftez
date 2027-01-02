"""A lost job is recovered on its own: one that cannot be costs nobody else their turn (issue 4389)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from apps.api import db as database, models as m
from apps.api.db import DatabaseWriteDeferred, DatabaseWriteTimeout, make_engine, retry_write, transaction
from apps.api.errors import Problem
from apps.api.main import create_app
from apps.worker import main as worker
from packages.domain.time import aware
from tests.test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401

ERRORS = ['out of time', 'statement cancelled', 'unexpected']


@pytest.fixture
def lost(tenants, monkeypatch):  # noqa: F811
    """Two organisations, each with a run whose worker is lost and whose result is saved, and a third run that waits."""
    h, owner, other, _ = tenants
    h.settings = replace(h.settings, generation_engine='cp_sat', worker_long_solve_slots=2,
                         worker_cpu_cap=max(h.settings.worker_cpu_cap, 4))
    h.app = create_app(h.settings, engine=h.app.state.engine)
    h.clients.clear()
    engine = getattr(h, 'worker_engine', owner).execution_options(rota_write_settings=h.settings)
    offset = [0]
    clock = SimpleNamespace(monotonic=lambda: monotonic() + offset[0], sleep=sleep)
    monkeypatch.setattr(worker, 'time', clock)
    monkeypatch.setattr(database, 'time', clock)
    monkeypatch.setattr(worker, '_RECOVERY_RETRIES', {})
    monkeypatch.setattr(worker, '_LEASES_TO_END', {})

    def start(role, draft):
        return h.command(role, 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'}, revision=draft['revision'])['job']['id']

    first = h.shift(h.workspace('Synthetic rota, first'), people=[])['workspace']
    second = h.command(OTHER + 'coordinator', 'workspace.create', {
        'name': 'Synthetic rota, second', 'starts_on': first['starts_on'], 'ends_on': first['ends_on']})['workspace']
    second = h.command(OTHER + 'coordinator', 'shift.create', {
        'workspace_id': second['id'], 'assignment_type_id': other['type'], 'location_id': other['location'],
        'service_ids': [other['service']], 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
        'participants': [], 'attributes': {}, 'override_reason': 'Synthetic duty'}, revision=second['revision'])['workspace']
    jobs = [start('coordinator', first), start(OTHER + 'coordinator', second)]
    for _ in jobs:
        worker.prepare_deferred_generation(engine, worker.claim_pending(engine), h.settings)
    waiting = start('coordinator', h.shift(h.workspace('Synthetic rota, waiting'), people=[])['workspace'])

    def leave(*, fresh=False):
        with transaction(owner, write=True) as db:
            for job_id in jobs:
                row = db.get(m.Job, job_id)
                row.result = {**worker.needs_more_time(row), 'stop_reason': 'operator_stop'}
                row.heartbeat_at = m.now() - timedelta(seconds=0 if fresh else worker.JOB_LEASE_SECONDS + 1)

    leave()

    def state(job_id):
        with transaction(owner) as db:
            row = db.get(m.Job, job_id)
            return row.status, bool(row.result)

    return SimpleNamespace(h=h, owner=owner, engine=engine, offset=offset, broken=jobs[0], other=jobs[1], waiting=waiting,
                           draft=first, start=start, leave=leave, state=state)


@pytest.fixture
def breaks(lost, monkeypatch):
    """`breaks(error)` makes the recovery of the oldest run fail; `tries` has when, and `error[0] = None` heals it."""
    complete, tries, error = worker.retain_generation_completion, [], [None]

    class Cancelled(Exception):
        sqlstate = '57014'

    def completion(db, job, result):
        if job.id == lost.broken and error[0]:
            tries.append(worker.time.monotonic())
            if error[0] == 'out of time':
                lost.offset[0] += lost.h.settings.command_write_budget_ms / 1000 + 1  # its next statement notices
            elif error[0] == 'statement cancelled':
                raise OperationalError('COPY', None, Cancelled('Synthetic cancel'))
            else:
                raise ValueError('Synthetic failure')
        return complete(db, job, result)

    monkeypatch.setattr(worker, 'retain_generation_completion', completion)

    def breaks(kind):
        error[0] = kind
        return tries

    return breaks


@pytest.mark.parametrize('error', ERRORS)
def test_a_run_that_cannot_be_recovered_holds_up_nobody(lost, breaks, caplog, error):
    """The first pass recovers the other lost run and takes the waiting one. The broken run keeps its saved result."""
    tries = breaks(error)
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    assert lost.state(lost.other) == ('succeeded', True) and lost.state(lost.broken) == ('running', True)
    [record] = [record for record in caplog.records if record.getMessage() == 'job_recovery_failed']
    assert (record.job_id, record.failures, record.retry_seconds) == (lost.broken, 1, 60) and record.error_code
    # Tried again after 1, 5 and 15 minutes, then every 15 minutes; between two tries nobody takes the writer for it.
    for pause in (60, 300, 900, 900):
        assert worker.claim_pending(lost.engine) is None
        count = len(tries)
        lost.offset[0] += pause
        assert worker.claim_pending(lost.engine) is None and len(tries) == count + 1
    metrics = lost.h.get('operator', '/api/operations')['metrics']
    assert metrics['expired_running_job_leases'] == 1  # Operations shows it as stuck all the time
    breaks(None)
    lost.offset[0] += 900
    assert worker.claim_pending(lost.engine) is None
    assert lost.state(lost.broken) == ('succeeded', True) and worker._RECOVERY_RETRIES == {}


def test_many_broken_runs_never_keep_new_work_waiting_for_all_of_them(lost, breaks, monkeypatch):
    """A failed try can take a whole write budget. The rest is tried in the next pass, and before those that failed."""
    monkeypatch.setattr(worker, 'RECOVERY_FAILED_SECONDS', 100)
    tries, recover, order = breaks('out of time'), worker.recover_job, []

    def recovered(db, job):
        order.append(job.id)
        return recover(db, job)

    monkeypatch.setattr(worker, 'recover_job', recovered)
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    assert order == [lost.broken] and len(tries) == 1 and lost.state(lost.other) == ('running', True)
    lost.offset[0] += 60  # by now both are due
    assert worker.claim_pending(lost.engine) is None
    assert order == [lost.broken, lost.other, lost.broken] and lost.state(lost.other) == ('succeeded', True)


def test_a_pass_recovers_a_limited_number_and_reaches_every_job_in_the_end(lost, monkeypatch):
    """New work comes between two passes. Jobs that cannot be recovered never use up the places of the others."""
    more = [lost.start('coordinator', lost.h.shift(lost.h.workspace(f'Synthetic rota {n}'), people=[])['workspace'])
            for n in range(5)]
    with transaction(lost.owner, write=True) as db:
        for job_id in more:
            row = db.get(m.Job, job_id)
            row.status, row.attempts, row.worker_id = 'running', 1, 'lost-test-worker'
            row.started_at = row.heartbeat_at = m.now() - timedelta(seconds=worker.JOB_LEASE_SECONDS + 1)
    jobs = [lost.broken, lost.other, *more]
    broken, recover, passes = set(jobs[:3]), worker.recover_job, []

    def recovered(db, job):
        passes[-1].append(job.id)
        if job.id in broken:
            raise ValueError('Synthetic failure')
        return recover(db, job)

    monkeypatch.setattr(worker, 'recover_job', recovered)
    engine = lost.engine.execution_options(rota_write_settings=replace(lost.h.settings, worker_batch_size=2))
    started = []
    for _ in range(4):
        passes.append([])
        started.append(worker.claim_pending(engine))
        lost.offset[0] += 60  # those that failed are due again, but only after the others
    assert started[0]['id'] == lost.waiting  # after the first two, and both of them failed
    assert passes[0] == jobs[:2] and all(len(tried) <= 2 for tried in passes)
    assert passes[1] == jobs[2:4] and passes[2] == jobs[4:6] and passes[3][0] == jobs[6]
    tried = [job for one in passes for job in one]
    assert all(tried.count(job) == 1 for job in jobs[3:])  # recovered at the first try, whatever failed before them


@pytest.mark.parametrize('fault', ['schema', 'database away'])
def test_a_fault_of_the_whole_worker_ends_the_pass_and_pauses_no_job(lost, monkeypatch, fault):
    """It is no job's own. Once it is over, all of them are recovered at once, without a pause."""
    gone = OperationalError('SELECT', None, Exception('connection refused'))

    def schema(db):
        raise Problem(503, 'DATABASE_NOT_READY', 'Synthetic schema fault')

    def away(db, job):
        monkeypatch.setattr(worker, 'transaction', refused)
        raise OperationalError('UPDATE', None, Exception('server closed the connection unexpectedly'))

    def refused(*args, **kwargs):
        raise gone

    with monkeypatch.context() as faulty:
        faulty.setattr(worker, *(('require_current_schema', schema) if fault == 'schema' else ('recover_job', away)))
        with pytest.raises(Problem if fault == 'schema' else OperationalError):
            worker.claim_pending(lost.engine)
    monkeypatch.setattr(worker, 'transaction', transaction)
    assert worker._RECOVERY_RETRIES == {}
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    assert lost.state(lost.broken) == lost.state(lost.other) == ('succeeded', True)


@pytest.mark.parametrize('tenants', [pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True)
def test_a_job_that_costs_the_connection_each_time_holds_up_nobody(lost, monkeypatch):
    """The database is there again at once, so the fault is this job's own."""
    recover = worker.recover_job

    def cut(db, job):
        if job.id != lost.broken:
            return recover(db, job)
        db.execute(text('SELECT pg_terminate_backend(pg_backend_pid())'))

    monkeypatch.setattr(worker, 'recover_job', cut)
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    assert lost.state(lost.other) == ('succeeded', True) and list(worker._RECOVERY_RETRIES) == [lost.broken]


@pytest.mark.parametrize('starting', [False, True], ids=['in the queue', 'at the start of a worker'])
def test_a_run_on_its_pause_keeps_no_place_of_the_running_ones(lost, breaks, starting):
    """With a single place for long runs, the waiting one takes it in the same pass."""
    lost.leave(fresh=starting)
    breaks('unexpected')
    single = lost.engine.execution_options(rota_write_settings=replace(lost.h.settings, worker_long_solve_slots=1))
    claim = worker.claim_pending(single, recovering_worker=worker.WORKER_ID if starting else None)
    assert claim['id'] == lost.waiting and lost.state(lost.broken) == ('running', True)


@pytest.mark.parametrize('failures', [1, 2])
def test_a_lease_that_could_not_be_ended_is_ended_in_a_later_pass(lost, breaks, monkeypatch, failures):
    """At the start of a worker both fail: the recovery, and the small write that frees the place. New work waits for
    that write to work, not for the end of the lease."""
    lost.leave(fresh=True)
    breaks('unexpected')
    write, refused = worker.retry_write, []

    def failing(engine, operation, *args, **kwargs):
        if operation.__name__ == 'end' and len(refused) < failures:
            refused.append(True)
            raise DatabaseWriteTimeout()
        return write(engine, operation, *args, **kwargs)

    monkeypatch.setattr(worker, 'retry_write', failing)
    single = lost.engine.execution_options(rota_write_settings=replace(lost.h.settings, worker_long_solve_slots=1))
    assert worker.claim_pending(single, recovering_worker=worker.WORKER_ID) is None  # the only place is still taken
    for _ in range(failures - 1):
        assert worker.claim_pending(single) is None
    assert worker.claim_pending(single)['id'] == lost.waiting and len(refused) == failures  # no time has passed
    assert lost.state(lost.broken) == ('running', True)


@pytest.fixture
def unended(lost, breaks, monkeypatch):
    """A worker has started, could not recover its run, and the write that frees its place fails every time."""
    lost.leave(fresh=True)
    breaks('unexpected')
    write, tries = worker.retry_write, []

    def failing(engine, operation, *args, **kwargs):
        if operation.__name__ == 'end':
            tries.append(worker.time.monotonic())
            raise DatabaseWriteTimeout()
        return write(engine, operation, *args, **kwargs)

    monkeypatch.setattr(worker, 'retry_write', failing)
    worker.claim_pending(lost.engine, recovering_worker=worker.WORKER_ID)
    return tries


def test_a_lease_that_never_could_be_ended_is_forgotten_once_it_is_over(lost, unended):
    """By then it has run out by itself, and there is nothing left to end."""
    lost.offset[0] += worker.JOB_LEASE_SECONDS - 5
    worker.claim_pending(lost.engine)
    assert len(unended) == 2
    lost.offset[0] += 10
    for _ in range(3):
        worker.claim_pending(lost.engine)
    assert len(unended) == 2 and not worker._LEASES_TO_END


def test_a_worker_shows_that_it_lives_before_each_lease_it_tries_to_end(lost, unended, monkeypatch):
    """Each of these writes can take its whole time, and there can be several."""
    steps, one = [], worker.end_lease
    first, = worker._LEASES_TO_END
    worker._LEASES_TO_END.update({(f'synthetic-{n}', 1): worker._LEASES_TO_END[first] for n in range(3)})
    monkeypatch.setattr(worker, '_touch_alive_file', lambda: steps.append('sign'))
    monkeypatch.setattr(worker, 'end_lease', lambda *args: steps.append('end') or one(*args))
    worker.claim_pending(lost.engine)
    assert steps[:8] == ['sign', 'end'] * 4


def test_a_late_end_of_a_lease_never_meets_a_later_attempt(lost, breaks, monkeypatch):
    """Recovered elsewhere and taken by this worker again, the job runs under a new lease."""
    lost.leave(fresh=True)
    breaks('unexpected')
    write = worker.retry_write

    def failing(engine, operation, *args, **kwargs):
        if operation.__name__ == 'end':
            raise DatabaseWriteTimeout()
        return write(engine, operation, *args, **kwargs)

    with monkeypatch.context() as refused:
        refused.setattr(worker, 'retry_write', failing)
        worker.claim_pending(lost.engine, recovering_worker=worker.WORKER_ID)
    renewed = m.now()
    with transaction(lost.owner, write=True) as db:
        row = db.get(m.Job, lost.broken)
        row.attempts, row.heartbeat_at = row.attempts + 1, renewed
    worker.claim_pending(lost.engine)
    with transaction(lost.owner) as db:
        assert aware(db.get(m.Job, lost.broken).heartbeat_at) == renewed


@pytest.mark.parametrize('between', ['taken by another worker', 'cancelled', 'this worker stops'])
def test_what_happens_between_recovery_and_the_next_claim(lost, monkeypatch, between):
    """A recovered run without a result waits like any other: whatever comes in between finds it there, once."""
    with transaction(lost.owner, write=True) as db:
        db.get(m.Job, lost.other).result = None
    claim, others = worker.claim_job, []

    def later(db, **kwargs):
        monkeypatch.setattr(worker, 'claim_job', claim)
        raise SystemExit('Stopped here')

    monkeypatch.setattr(worker, 'claim_job', later)
    with pytest.raises(SystemExit):  # exactly between the two transactions
        worker.claim_pending(lost.engine)
    assert lost.state(lost.broken) == ('succeeded', True) and lost.state(lost.other) == ('queued', False)
    if between == 'cancelled':
        lost.h.command(OTHER + 'coordinator', 'job.cancel', {'reason': 'Synthetic cancel'}, lost.other)
    elif between == 'taken by another worker':
        with monkeypatch.context() as another:
            another.setattr(worker, 'WORKER_ID', 'another-test-worker')
            others.append(worker.claim_pending(lost.engine))
        assert others[0]['id'] == lost.other and others[0]['attempt'] == 2
    following = worker.claim_pending(lost.engine)
    assert following['id'] == (lost.other if between == 'this worker stops' else lost.waiting)
    assert lost.state(lost.other)[0] == ('cancelled' if between == 'cancelled' else 'running')


@pytest.mark.parametrize('tenants', [pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('path', ['preparation', 'prepared finish', 'direct finish'])
def test_the_database_knows_the_organisation_before_a_run_is_prepared_or_finished(lost, monkeypatch, path):
    """Row security reads it. Without the name these transactions belong to nobody and see nothing that is protected."""
    seen = []

    def watch(name):
        original = getattr(worker, name)

        def watched(db, *args, **kwargs):
            seen.append(db.scalar(text('SELECT current_setting(:name, true)'), {'name': database.ORGANISATION_SETTING}))
            return original(db, *args, **kwargs)

        monkeypatch.setattr(worker, name, watched)

    claim = worker.claim_pending(lost.engine)
    if path == 'preparation':
        watch('current_roles')
    worker.prepare_deferred_generation(lost.engine, claim, lost.h.settings)
    if path != 'preparation':
        watch('prepare_generation_result')
        with transaction(lost.owner) as db:
            result = {**worker.needs_more_time(db.get(m.Job, claim['id'])), 'stop_reason': 'operator_stop'}
        if path == 'prepared finish':
            assert worker.prepare_generation_finish(lost.engine, claim, result, None, progress=None, error_detail=None)
        else:
            assert retry_write(lost.engine, lambda db: worker.finish_job(db, claim, result, None))
    with transaction(lost.owner) as db:
        own = db.get(m.Department, db.get(m.Job, claim['id']).department_id).organisation_id
    assert seen[:1] == [own]


def test_a_worker_starts_beside_a_run_it_cannot_recover(lost, breaks):
    """Its own runs are recovered at once, however recent their last renewal. The broken one gives its slot back."""
    lost.leave(fresh=True)
    assert worker.claim_pending(lost.engine) is None  # to anybody else both still run
    tries = breaks('unexpected')
    assert worker.claim_pending(lost.engine, recovering_worker=worker.WORKER_ID)['id'] == lost.waiting
    assert lost.state(lost.other) == ('succeeded', True) and lost.state(lost.broken) == ('running', True)
    lost.offset[0] += 60
    worker.claim_pending(lost.engine)
    assert len(tries) == 2  # it does not have to wait for the end of its lease
    worker._RECOVERY_RETRIES.clear()  # another restart, or another worker: one try at once
    worker.claim_pending(lost.engine)
    assert len(tries) == 3


def test_each_transaction_names_its_organisation_before_it_reads_the_run(lost, monkeypatch):
    """And the claim that follows belongs to none until it has its job."""
    steps, bind, one, recover, claim = [], worker.bind_organisation, worker.lost_job, worker.recover_job, worker.claim_job

    def bound(db, organisation_id):
        steps.append('name')
        return bind(db, organisation_id)

    def read(*args):
        steps.append('read')
        return one(*args)

    def recovered(db, job):
        with transaction(lost.owner) as reader:
            expected = reader.get(m.Department, job.department_id).organisation_id
        assert db.info['rota_organisation_id'] == expected
        steps.append(expected)
        return recover(db, job)

    def claimed(db, **kwargs):
        assert 'rota_organisation_id' not in db.info
        return claim(db, **kwargs)

    for name, replacement in (('bind_organisation', bound), ('lost_job', read), ('recover_job', recovered), ('claim_job', claimed)):
        monkeypatch.setattr(worker, name, replacement)
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    first, second = steps[4], steps[7]
    # Two reads list the queue, then each lost run and at last the claimed job name their organisation.
    assert steps == ['read', 'read', 'name', 'read', first, 'name', 'read', second, 'name'] and first != second


def test_two_workers_recover_a_lost_run_once(lost, monkeypatch):
    recover, together, recovered = worker.recover_job, Barrier(2), []
    listed = worker.lost_jobs

    def both(db, **kwargs):
        found = listed(db, **kwargs)
        together.wait(30)  # each has the same list before either begins
        return found

    def once(db, job):
        recovered.append(job.id)
        return recover(db, job)

    monkeypatch.setattr(worker, 'lost_jobs', both)
    monkeypatch.setattr(worker, 'recover_job', once)
    with ThreadPoolExecutor(2) as pool:
        claims = [run.result(60) for run in [pool.submit(worker.claim_pending, lost.engine) for _ in range(2)]]
    assert sorted(recovered) == sorted([lost.broken, lost.other])
    assert [claim['id'] for claim in claims if claim] == [lost.waiting]
    assert lost.state(lost.broken) == lost.state(lost.other) == ('succeeded', True)


@pytest.mark.parametrize('running_cap', [1, 2])
def test_a_person_can_end_a_run_on_its_pause_and_start_again(lost, breaks, running_cap):
    breaks('unexpected')
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    if running_cap == 2:
        # The first claim cached the default policy. A settings change advances the organisation revision.
        with transaction(lost.owner, write=True) as db:
            org = db.get(m.Organisation, lost.h.seed['organisation_id'])
            db.add(m.OrganisationSettings(organisation_id=org.id, values={
                'worker_fair_share': {'heavy_running_cap': running_cap}}))
            org.revision += 1
    lost.h.command('coordinator', 'job.create', {'workspace_id': lost.draft['id'], 'kind': 'generation'},
                   revision=lost.draft['revision'], status=409)  # one run a rota, as for any run
    lost.h.command('coordinator', 'job.cancel', {'reason': 'Synthetic cancel'}, lost.broken)
    again = lost.start('coordinator', lost.draft)
    lost.offset[0] += 60
    if running_cap == 1:
        # The other live solve in this organisation still holds its one slot.
        assert worker.claim_pending(lost.engine) is None
        assert lost.state(again)[0] == 'queued'
        lost.h.command('coordinator', 'job.cancel', {'reason': 'Synthetic cancel'}, lost.waiting)
    assert worker.claim_pending(lost.engine)['id'] == again
    assert lost.state(lost.broken)[0] == 'cancelled'


def test_the_smallest_pool_is_enough(lost, breaks):
    """One connection and no overflow: no transaction may wait for another of the same worker."""
    settings = replace(lost.h.settings, db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=1)
    engine = make_engine(lost.engine.url.render_as_string(hide_password=False), settings=settings)
    breaks('unexpected')
    lost.leave(fresh=True)
    try:
        assert worker.claim_pending(engine, recovering_worker=worker.WORKER_ID)['id'] == lost.waiting
    finally:
        engine.dispose()
    assert lost.state(lost.other) == ('succeeded', True) and lost.state(lost.broken) == ('running', True)
    with transaction(lost.owner) as db:
        renewed = db.get(m.Job, lost.broken).heartbeat_at
    assert aware(renewed) < m.now() - timedelta(seconds=worker.JOB_LEASE_SECONDS)


def test_running_out_of_time_never_discards_the_saved_schedule(lost, monkeypatch):
    """A refusal ends a run without its result. This error is one by its type, and says nothing about the schedule."""
    def late(db, job, result):
        raise DatabaseWriteTimeout()

    monkeypatch.setattr(worker, 'retain_generation_completion', late)
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    assert lost.state(lost.broken) == lost.state(lost.other) == ('running', True)


def test_a_busy_writer_is_no_failure_of_a_run(lost, monkeypatch):
    def busy(*args, **kwargs):
        raise DatabaseWriteDeferred()

    monkeypatch.setattr(worker, 'retry_write', busy)
    with pytest.raises(DatabaseWriteDeferred):
        worker.claim_pending(lost.engine)
    assert worker._RECOVERY_RETRIES == {}
