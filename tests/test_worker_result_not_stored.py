"""A job whose result cannot be stored ends with its reason; the worker and every other job go on (issue 4750)."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from datetime import timedelta
import json
import logging
import sys
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from apps.api import live, models as m
from apps.api.db import DatabaseCommitUnconfirmed, transaction
from apps.api.errors import Problem
from apps.api.logging_setup import JsonFormatter
from apps.api.main import create_app
from apps.api.services import generation_sequence
from apps.worker import email_delivery, main as worker, unsent
from packages.contracts import schemas as s
from tests.test_agreed_swap_continuation import agree, unrelated_change
from tests.test_catalogue_proof_jobs_rc12 import fixture as catalogue_rota, queue as queue_catalogue_proof
from tests.test_email_delivery import configuration, evidence, queued, source
from tests.test_generation_sequence import begin, linked
from tests.test_open_swaps import payload as open_swap
from tests.test_perf5_edit_reply import REASON, merge_setup, queued_preview
from tests.test_ranked_apply_flow import ranked
from tests.test_staff_swaps import ordered_clock, source_pair
from tests.test_worker_interactive_lane import both, drain, job, queue_check, queue_fill, queue_preview

LANE, CHECKS = worker.INTERACTIVE_KINDS, worker.CHECK_KINDS
REFUSAL = 'RANKED_TURNS_READ_ONLY'
PRIVATE = 'Fictional member 7, night of 4 October'  # what an error text could hold; it never reaches a log or the job
FAULTS = {'refusal': (REFUSAL, lambda: Problem(409, REFUSAL, PRIVATE)),
          'unknown': ('RuntimeError', lambda: RuntimeError(PRIVATE))}
SOLVED = {'status': 'candidate_feasible', 'additions': [], 'removals': []}


def solver(snapshot, **_kwargs):
    return dict(SOLVED)


def queue(h, kind, monkeypatch, stack):
    """Queue one job of this kind and nothing before it. Returns its id."""
    if kind == 'swap_audience':
        stack.enter_context(ordered_clock(monkeypatch))
        publication, first, *_ = source_pair(h, third=True)
        drain(h)
        h.command('staff', 'swap.offer', open_swap(publication, first, 'give'))
        with transaction(h.app.state.engine) as db:
            return db.scalar(select(m.Job.id).where(m.Job.kind == kind, m.Job.status == 'queued'))
    if kind == 'agreed_swap':  # the same kind of job: it checks a swap that a publication carried on
        stack.enter_context(ordered_clock(monkeypatch))
        publication, first, second, _ = source_pair(h, third=True)
        agree(h, publication, first, second)
        drain(h)
        unrelated_change(h, publication)
        with transaction(h.app.state.engine) as db:
            [waiting] = db.scalars(select(m.Job).where(m.Job.kind == 'swap_audience', m.Job.status == 'queued'))
            assert waiting.input_snapshot['agreed']
            return waiting.id
    if kind == 'catalogue_proof':
        catalogue_rota(h)
        drain(h)
        return queue_catalogue_proof(h)['id']
    if kind == 'generation_sequence':
        h.settings = replace(h.settings, generation_engine='cp_sat')
        h.app = create_app(h.settings, engine=h.app.state.engine)
        drafts = linked(h)
        drain(h)
        sequence = begin(h, drafts)
        assert worker.process_one(h.app.state.engine, scheduler=solver, settings=h.settings)
        # Its step reaches the storing only when it stops; one that goes on has written its own next step.
        monkeypatch.setattr(generation_sequence, 'run_step', lambda *args: generation_sequence.StepOutcome(
            'inconclusive', 'GENERATION_UNKNOWN', 'The active draft has no proved candidate'))
        return sequence
    if kind in {'merge_preview', 'merge_apply'}:
        target, draft = merge_setup(h)
        drain(h)
        preview = queued_preview(h, target, draft)['id']
        if kind == 'merge_preview':
            return preview
        assert worker.process_one(h.app.state.engine)
        merge = h.get('coordinator', '/api/jobs/' + preview)['job']['result']['merge']
        target = h.detail(target)['workspace']
        return h.command('coordinator', 'workspace.merge.apply', {
            'merge_id': merge['id'], 'reason': REASON, 'background': True}, target['id'], target['revision'])['job']['id']
    workspace = h.shift(h.workspace('Synthetic rota'), people=[])['workspace']
    drain(h)
    if kind == 'validation':
        return queue_check(h, workspace)['id']
    shift_id = h.detail(workspace)['shifts'][0]['id']
    if kind in LANE:
        return {'fill_options': queue_fill, 'planner_preview': queue_preview}[kind](h, workspace, shift_id)['id']
    workspace = h.detail(workspace)['workspace']
    return h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': kind},
                     revision=workspace['revision'])['job']['id']


def rota_data(h):
    """What a job's result may change besides its own row."""
    with transaction(h.app.state.engine) as db:
        return ([(w.id, w.revision, w.content_revision, w.status, json.dumps(w.validation, sort_keys=True))
                 for w in db.scalars(select(m.Workspace).order_by(m.Workspace.id))],
                [db.scalar(select(func.count()).select_from(table)) for table in (
                    m.Assignment, m.SwapOfferAudience, m.AuditEvent, m.JobCandidateEvidence)])


class Storing:
    """Fails the storing of one job's result, after all its writes and before they are committed.

    A filter of the worker's own log line says that the computing has ended, so nothing here touches the computing."""
    def __init__(self, h, monkeypatch, caplog, job_id, make, *, times=None):
        """`make` returns the error, or None if this try may go through; `times` limits how many tries fail."""
        self.computed, self.tries, self.receipts, self.before = 0, 0, 0, None
        finish, log = worker.finish_job, logging.getLogger('rota.worker')
        caplog.set_level(logging.INFO)

        def moment(record):
            if record.getMessage() == 'job_computation_finished' and record.job_id == job_id:
                self.computed += 1
                self.before = rota_data(h)
            return True

        def fail_once_written(db, claim, result, error, **kwargs):
            stored = finish(db, claim, result, error, **kwargs)
            if claim['id'] != job_id or not self.computed or not stored:
                return stored
            if error is not None:
                self.receipts += 1
                return stored
            self.tries += 1
            if (times is None or self.tries <= times) and (fault := make()):
                db.flush()
                raise fault
            return stored

        log.addFilter(moment)
        self.end = lambda: log.removeFilter(moment)
        monkeypatch.setattr(worker, 'finish_job', fail_once_written)


@pytest.fixture
def stack():
    with ExitStack() as entered:
        yield entered


def queues_another(h):
    """A solver during whose search somebody asks for independent interactive work; `waiting` has its id."""
    workspace, waiting = h.shift(h.workspace('Synthetic rota that waits'), people=[])['workspace'], []
    drain(h)

    def solve(snapshot, **_kwargs):
        if not waiting:
            shift_id = h.detail(workspace)['shifts'][0]['id']
            waiting.append(queue_preview(h, workspace, shift_id)['id'])
        return dict(SOLVED)
    return solve, waiting


def works(h, job_id, kinds=None):
    """Passes of the worker until this job is over. None of them may end with an error."""
    for _ in range(4):
        worker.process_one(h.app.state.engine, scheduler=solver, settings=h.settings, kinds=kinds)
        if job(h, job_id)['status'] not in {'queued', 'running'}:
            return
    pytest.fail(f'the job did not end: {job(h, job_id)}')


ALL = ['validation', 'feasibility', 'swap_audience', 'catalogue_proof', 'fill_options', 'planner_preview',
       'merge_preview', 'merge_apply', 'generation', 'generation_sequence']
MAIN = [pytest.param(kind, None, id=f'{kind}-main') for kind in ALL]
SIDE = [pytest.param(kind, kinds, id=f'{kind}-side') for kinds in (LANE, CHECKS) for kind in sorted(kinds)]


@both
@pytest.mark.parametrize('fault', FAULTS)
@pytest.mark.parametrize('kind, kinds', MAIN + SIDE)
def test_a_job_whose_result_cannot_be_stored_ends_with_its_reason(h, monkeypatch, caplog, stack, kind, kinds, fault):
    code, make = FAULTS[fault]
    job_id = queue(h, kind, monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, make)
    stack.callback(storing.end)
    works(h, job_id, kinds)

    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('failed', code, 1)
    # Computed once. A refusal is not tried again, an unknown error once.
    assert (storing.computed, storing.tries, storing.receipts) == (1, 1 if fault == 'refusal' else 2, 1)
    assert rota_data(h) == storing.before  # nothing of a result that was not stored is left
    if kind == 'generation_sequence':
        detail = h.get('coordinator', f'/api/planner/generation-sequences/{job_id}')
        assert (detail['status'], detail['error_code']) == ('failed', code)
    elif kind != 'generation':  # a run keeps what its solver said, without a schedule
        assert ended['result'] == ({'audience_count': 0} if kind == 'swap_audience' else None)
    if kind in {'validation', 'generation'}:
        seen = h.get('coordinator', '/api/jobs/' + job_id)['job']
        assert seen['recovery']['message'] == s.job_stop(kind, code)['message']
    lines = [record for record in caplog.records if getattr(record, 'job_id', None) == job_id
             and record.getMessage() in {'job_finish_failed', 'generation_finish_failed'}]
    assert [line.error_code for line in lines] == [code] * storing.tries
    assert PRIVATE not in ''.join(JsonFormatter().format(record) for record in caplog.records)
    # The next job of the same worker is done as if nothing had happened.
    follows = queue_check(h, h.workspace('Synthetic rota that follows'))['id']
    works(h, follows)
    assert job(h, follows)['status'] == 'succeeded'
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.JobFeasibilityResult)) == 0


def test_push_failure_in_housekeeping_does_not_record_a_healthy_heartbeat(h, monkeypatch, caplog):
    from apps.worker import push_delivery

    def fail(*args, **kwargs):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(push_delivery, 'dispatch_pending', fail)
    assert not worker.process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.WorkerHeartbeat.worker_id)) is None
    assert 'push_dispatch_failed' in caplog.text and PRIVATE not in caplog.text


@both
@pytest.mark.parametrize('kind', ['validation', 'merge_apply', 'generation'])
def test_an_unknown_error_that_does_not_come_back_costs_nothing(h, monkeypatch, caplog, stack, kind):
    job_id = queue(h, kind, monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, FAULTS['unknown'][1], times=1)
    stack.callback(storing.end)
    works(h, job_id)
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('succeeded', None, 1) and ended['result']
    assert (storing.computed, storing.tries, storing.receipts) == (1, 2, 0)
    if kind == 'merge_apply':  # applied once
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(func.count()).select_from(m.AuditEvent).where(
                m.AuditEvent.detail['job_id'].as_string() == job_id)) == 1


@both
def test_two_unknown_storage_failures_end_with_their_reason(h, monkeypatch, caplog, stack):
    job_id = queue(h, 'validation', monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, FAULTS['unknown'][1], times=2)
    stack.callback(storing.end)
    works(h, job_id)
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('failed', 'RuntimeError', 1)
    assert storing.tries == 2 and storing.receipts == 1



@both
@pytest.mark.parametrize('back', [True, False], ids=['comes back', 'stays away'])
@pytest.mark.parametrize('kind', ['validation', 'generation'])
def test_a_database_that_is_away_while_storing_is_nobodys_fault(h, monkeypatch, caplog, stack, kind, back):
    """The result waits for it. If it stays away, the attempt is left to its lease, with no error in the job.

    Either way the job that waits meanwhile gets its turn as soon as the database is back."""
    solve, waiting = queues_another(h)
    job_id = queue(h, kind, monkeypatch, stack)
    if kind == 'validation':
        solve({})
    away, returned, offset = [False], [False], [0.0]

    def gone():
        away[0] = True
        return OperationalError('COMMIT', None, Exception('connection refused'))

    storing = Storing(h, monkeypatch, caplog, job_id, lambda: None if returned[0] else gone())
    stack.callback(storing.end)
    connect, waits = worker.transaction, []

    def transact(*args, **kwargs):
        if away[0]:
            raise gone()
        return connect(*args, **kwargs)

    def write(*args, _write=worker.retry_write, **kwargs):
        if away[0]:
            raise gone()
        return _write(*args, **kwargs)

    def advance(seconds):
        waits.append(seconds)
        offset[0] += seconds if back else 200
        if back and len(waits) == 3:
            away[0], returned[0] = False, True

    monkeypatch.setattr(worker, 'transaction', transact)
    monkeypatch.setattr(worker, 'retry_write', write)
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0], sleep=advance))
    assert worker.process_one(h.app.state.engine, scheduler=solve, settings=h.settings)
    if back:
        assert waits == [.1, .2, .4]
    away[0] = False
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('succeeded' if back else 'running', None, 1)
    assert storing.computed == 1 and not [record for record in caplog.records if 'finish_failed' in record.getMessage()]
    # The fake clock above forces the first lease to expire while the database is away. Restore it before checking
    # that a healthy pass can take the waiting job, rather than making that check compete with lease recovery.
    monkeypatch.setattr(worker, 'time', time)
    works(h, waiting[0])
    assert job(h, waiting[0])['status'] == 'succeeded'


def loses_the_connection():
    return OperationalError('COMMIT', None, Exception('connection reset'))


@both
def test_abandoned_feasibility_cleanup_only_removes_its_own_staged_result(h, monkeypatch, caplog, stack):
    job_id = queue(h, 'feasibility', monkeypatch, stack)
    other_id = queue(h, 'feasibility', monkeypatch, stack)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job_id).status = 'failed'
        db.add(m.JobFeasibilityResult(job_id=other_id, attempt=1, payload={'job': 'other'}))
        worker.prune_abandoned_feasibility_results(db, limit=10)
        assert db.get(m.JobFeasibilityResult, (job_id, 1)) is None
        assert db.get(m.JobFeasibilityResult, (other_id, 1)).payload == {'job': 'other'}


@pytest.fixture
def quick(monkeypatch):
    """Without the pauses between two tries, and with one transaction a try: a write repeats a lost one by itself."""
    pauses, write = [], worker.retry_write
    monkeypatch.setattr(worker, 'retry_write', lambda *args, **kwargs: write(*args, **{**kwargs, 'attempts': 1}))
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=time.monotonic, sleep=pauses.append))
    return pauses


@both
@pytest.mark.parametrize('receipt', ['stored', 'loses it too'])
def test_a_run_whose_own_result_loses_the_connection_ends_and_the_next_job_gets_its_turn(
        h, monkeypatch, caplog, stack, quick, receipt):
    """The database answers everybody else, so waiting for the end of the lease would only hold up the others."""
    solve, waiting = queues_another(h)
    job_id = queue(h, 'generation', monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, loses_the_connection)
    stack.callback(storing.end)
    if receipt == 'loses it too':
        finish = worker.finish_job

        def neither(db, claim, result, error, **kwargs):
            stored = finish(db, claim, result, error, **kwargs)
            if claim['id'] == job_id and error is not None:
                raise loses_the_connection()
            return stored
        monkeypatch.setattr(worker, 'finish_job', neither)
    assert worker.process_one(h.app.state.engine, scheduler=solve, settings=h.settings)
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('failed', 'DATABASE_UNAVAILABLE', 1)
    assert storing.tries == worker.OWN_LOSSES == 3 and storing.receipts == (1 if receipt == 'stored' else 3)
    assert sum(quick) < 2  # seconds, not the lease
    seen = h.get('coordinator', '/api/jobs/' + job_id)['job']
    assert seen['recovery']['message'] == s.job_stop('generation', 'DATABASE_UNAVAILABLE')['message']
    works(h, waiting[0])
    assert job(h, waiting[0])['status'] == 'succeeded'
    while worker.process_one(h.app.state.engine, scheduler=solve, settings=h.settings):
        pass
    assert storing.computed == 1 and job(h, job_id)['attempts'] == 1  # no later attempt takes the same result up again


@both
def test_only_losses_in_a_row_count_against_a_run(h, monkeypatch, caplog, stack, quick):
    """Twice its own, then the database is away, then twice again: the fifth and last loss is only the second in a row."""
    job_id = queue(h, 'generation', monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, loses_the_connection, times=5)
    stack.callback(storing.end)
    answers, asked = worker.database_answers, []

    def answers_but_once(engine):
        asked.append(True)
        return answers(engine) and len(asked) != 3

    monkeypatch.setattr(worker, 'database_answers', answers_but_once)
    works(h, job_id)
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('succeeded', None, 1)
    assert storing.computed == 1 and storing.tries == 6 and len(asked) == 5


@both
def test_a_database_with_another_schema_ends_the_pass_and_not_the_job(h, monkeypatch, caplog, stack):
    job_id = queue(h, 'validation', monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, lambda: Problem(503, 'MIGRATION_REQUIRED', 'Synthetic'))
    stack.callback(storing.end)
    with pytest.raises(Problem) as ended_with:
        worker.process_one(h.app.state.engine)
    assert ended_with.value.code == 'MIGRATION_REQUIRED'
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], storing.tries) == ('running', None, 1)


@both
@pytest.mark.parametrize('taken', ['cancelled', 'a newer attempt'])
def test_the_second_try_never_writes_over_what_happened_meanwhile(h, monkeypatch, caplog, stack, taken):
    job_id = queue(h, 'validation', monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, FAULTS['unknown'][1], times=1)
    stack.callback(storing.end)
    answers = worker.database_answers

    def meanwhile(engine):
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            row.status, row.attempts = ('cancelled', 1) if taken == 'cancelled' else ('running', 2)
        return answers(engine)

    monkeypatch.setattr(worker, 'database_answers', meanwhile)
    assert worker.process_one(h.app.state.engine)
    ended = job(h, job_id)
    assert (ended['status'], ended['attempts']) == (('cancelled', 1) if taken == 'cancelled' else ('running', 2))
    assert ended['result'] is None and ended['error_code'] is None
    assert storing.computed == 1 and rota_data(h) == storing.before


@both
def test_an_unstored_end_commits_before_a_failed_job_signal(h, monkeypatch, caplog, stack):
    job_id = queue(h, 'validation', monkeypatch, stack)
    finish = worker.finish_job

    def broken(db, claim, result, error, **kwargs):
        if claim['id'] == job_id:
            raise RuntimeError(PRIVATE)
        return finish(db, claim, result, error, **kwargs)

    monkeypatch.setattr(worker, 'finish_job', broken)
    monkeypatch.setattr(worker.live, 'signal', lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError(PRIVATE)))
    works(h, job_id)
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('failed', 'RuntimeError', 1)
    assert 'job_end_not_told' in caplog.text


@both
def test_a_result_storage_failure_still_drops_the_held_job(h, monkeypatch, caplog, stack):
    job_id = queue(h, 'validation', monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, FAULTS['unknown'][1])
    stack.callback(storing.end)
    stop = worker.OrderlyStop()
    dropped = []
    drop = stop.drop

    def record_drop(held):
        dropped.append(held.job_id)
        return drop(held)

    monkeypatch.setattr(stop, 'drop', record_drop)
    worker.process_one(h.app.state.engine, scheduler=solver, settings=h.settings, stop=stop)
    assert dropped == [job_id]


@both
@pytest.mark.parametrize('kind', ['validation', 'swap_audience'])
def test_three_database_losses_end_every_kind_of_job(h, monkeypatch, caplog, stack, quick, kind):
    job_id = queue(h, kind, monkeypatch, stack)
    storing = Storing(h, monkeypatch, caplog, job_id, loses_the_connection, times=3)
    stack.callback(storing.end)
    works(h, job_id)
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('failed', 'DATABASE_UNAVAILABLE', 1)
    assert storing.tries == worker.OWN_LOSSES == 3


@both
@pytest.mark.parametrize('fault', FAULTS)
@pytest.mark.parametrize('kind', ['validation', 'swap_audience', 'generation', 'generation_sequence'])
def test_a_job_whose_failure_cannot_be_stored_either_still_ends_with_the_first_reason(
        h, monkeypatch, caplog, stack, kind, fault):
    code, make = FAULTS[fault]
    job_id = queue(h, kind, monkeypatch, stack)
    finish = worker.finish_job

    def broken(db, claim, result, error, **kwargs):
        if claim['id'] != job_id:
            return finish(db, claim, result, error, **kwargs)
        raise make() if error is None else ValueError(PRIVATE)

    monkeypatch.setattr(worker, 'finish_job', broken)
    works(h, job_id)
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('failed', code, 1)
    with transaction(h.app.state.engine) as db:  # who waits for it is told
        if kind == 'swap_audience':
            [notice] = [row.payload for row in db.scalars(select(m.Outbox)) if 'audience_pending' in row.payload]
            assert (notice['audience_pending'], notice['audience_failed']) == (False, True)
        if kind == 'generation':
            assert db.scalar(select(func.count()).select_from(m.Outbox).where(
                m.Outbox.event_key == f'generation-finished:{job_id}:failed:1')) == 1
    assert PRIVATE not in ''.join(JsonFormatter().format(record) for record in caplog.records)


def messages(h, kind):
    """How many messages say that this failed job has ended."""
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.Outbox)))
    if kind == 'swap_audience':
        return sum(row.payload.get('audience_pending') is False and row.payload['audience_failed'] for row in rows)
    if kind == 'agreed_swap':
        return sum(row.event_key.endswith(':prepare_refused') for row in rows)
    return sum(row.kind == 'generation_finished' for row in rows)


class Telling:
    """One job ends with the least that can be stored, and its end cannot be told: not the message, or only not the signal."""
    def __init__(self, h, monkeypatch, job_id, part):
        self.failing, self.told, self.signalled, self.passed = True, 0, 0, 0
        finish, tell, signal = worker.finish_job, worker.tell_job_end, worker.signal_job_end
        self.engine, monotonic = h.app.state.engine, worker.time.monotonic

        def broken(db, claim, result, error, **kwargs):
            if claim['id'] == job_id:
                raise RuntimeError(PRIVATE)
            return finish(db, claim, result, error, **kwargs)

        def tell_or_fail(db, job):
            self.told += 1
            tell(db, job)
            if self.failing and part == 'message':
                db.flush()
                raise RuntimeError(PRIVATE)

        def signal_or_fail(db, claim):
            if self.failing and part == 'signal':
                raise RuntimeError(PRIVATE)
            self.signalled += 1
            signal(db, claim)

        monkeypatch.setattr(worker.time, 'monotonic', lambda: monotonic() + self.passed)
        monkeypatch.setattr(worker, 'finish_job', broken)
        monkeypatch.setattr(worker, 'tell_job_end', tell_or_fail)
        monkeypatch.setattr(worker, 'signal_job_end', signal_or_fail)
        works(h, job_id)
        assert job(h, job_id)['status'] == 'failed'
        self.failing = False

    def later(self):
        self.passed += 3600  # the next try is due
        unsent.put_back(self.engine, 'job ends')


@both
@pytest.mark.parametrize('reply', ['confirmed', 'lost'])
@pytest.mark.parametrize('part', ['message', 'signal'])
@pytest.mark.parametrize('kind', ['swap_audience', 'agreed_swap', 'generation'])
def test_an_end_that_could_not_be_told_is_told_later_and_once(h, monkeypatch, stack, kind, part, reply):
    """`lost`: the first late try is saved, but the worker never hears so and tries again."""
    write, lost = unsent.retry_write, [False]

    def saved_without_a_reply(engine, operation):
        write(engine, operation)
        if lost[0]:
            lost[0] = False
            raise DatabaseCommitUnconfirmed()

    job_id = queue(h, kind, monkeypatch, stack)
    monkeypatch.setattr(unsent, 'retry_write', saved_without_a_reply)
    telling = Telling(h, monkeypatch, job_id, part)
    lost[0] = reply == 'lost'
    assert messages(h, kind) == (1 if part == 'signal' else 0)
    with_the_end = telling.signalled
    for _ in range(4):
        telling.later()
    assert messages(h, kind) == 1
    assert telling.signalled - with_the_end == (2 if reply == 'lost' else 1)
    if part == 'signal':
        assert telling.told == 1  # the message was stored with the end: only the signal is tried again


@both
@pytest.mark.parametrize('part', ['message', 'signal'])
def test_the_end_of_an_earlier_run_is_not_told_once_the_job_was_queued_again(h, monkeypatch, stack, part):
    """A job that is queued again and refused before it starts has failed again, with the same number of attempts."""
    job_id = queue(h, 'generation', monkeypatch, stack)
    telling = Telling(h, monkeypatch, job_id, part)
    before = messages(h, 'generation'), telling.told, telling.signalled
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job_id).revision += 2  # queued again, then refused: that end was told with itself
    telling.later()
    assert (messages(h, 'generation'), telling.told, telling.signalled) == before


@both
def test_a_late_message_waits_while_the_database_has_another_schema(h, monkeypatch, stack):
    job_id = queue(h, 'agreed_swap', monkeypatch, stack)
    telling = Telling(h, monkeypatch, job_id, 'message')
    signalled = telling.signalled

    def other_schema(_db):
        raise Problem(503, 'MIGRATION_REQUIRED', PRIVATE)

    with monkeypatch.context() as patch:
        patch.setattr(worker, 'require_current_schema', other_schema)
        for _ in range(unsent.TRIES + 1):  # no fault of this message, so it uses up none of its tries
            telling.later()
    assert (messages(h, 'agreed_swap'), telling.signalled) == (0, signalled)
    telling.later()
    assert (messages(h, 'agreed_swap'), telling.signalled) == (1, signalled + 1)


def test_a_job_that_cannot_even_be_ended_is_left_to_its_lease_and_the_others_go_on(h, monkeypatch, stack):
    job_id = queue(h, 'validation', monkeypatch, stack)

    def broken(*_args, **_kwargs):
        raise RuntimeError(PRIVATE)

    with monkeypatch.context() as patch:
        patch.setattr(worker, 'finish_job', broken)
        patch.setattr(worker, 'end_unstored_job', broken)
        assert worker.process_one(h.app.state.engine)
    assert job(h, job_id) == {'status': 'running', 'error_code': None, 'attempts': 1, 'result': None}
    # Use the independent interactive lane so the held lease cannot consume the waiting job's check slot.
    follows = queue(h, 'planner_preview', monkeypatch, stack)
    works(h, follows)
    assert job(h, follows)['status'] == 'succeeded'


@both
def test_the_worker_process_survives_a_stored_rule_that_this_version_only_reads(h, monkeypatch, stack):
    """No fault is put in here: the refusal is the product's own, and `main` is what the container runs."""
    with monkeypatch.context() as patch:
        patch.setattr(s, 'CANDIDATE_TIER_WRITES', True)
        h.policy(ranked(h, h.seed['people'][:2]))
        workspace = h.shift(h.workspace('Synthetic rota with the rule'))['workspace']
        drain(h)
    job_id = queue_check(h, workspace)['id']
    monkeypatch.setenv('ROTA_ENV', 'test')
    monkeypatch.setattr(sys, 'argv', ['worker', '--once'])
    monkeypatch.setattr(worker, 'configure_logging', lambda: None)
    monkeypatch.setattr(worker.Settings, 'from_env', lambda: h.settings)
    monkeypatch.setattr(worker, 'make_engine', lambda *args, **kwargs: h.app.state.engine)
    worker.main()
    ended = job(h, job_id)
    assert (ended['status'], ended['error_code'], ended['attempts']) == ('failed', REFUSAL, 1)
    seen = h.get('coordinator', '/api/jobs/' + job_id)['job']
    assert seen['recovery']['message'] == s.job_stop('validation', REFUSAL)['message']


# --- Messages sent beside the jobs ------------------------------------------------------------------------------------

def inbox_event(h):
    """A queued inbox event for one person; returns how many of its notifications exist."""
    _, parent = source(h, also_email=False)

    def notes():
        with transaction(h.app.state.engine) as db:
            return db.scalar(select(func.count()).select_from(m.Notification).where(m.Notification.outbox_id == parent))
    return notes


def sends(monkeypatch):
    """Counts the emails a provider accepts."""
    sent = []
    monkeypatch.setattr(email_delivery, 'send', lambda db, delivery, *args: sent.append(delivery.outbox_id))
    return sent


@both
def test_an_error_while_queued_messages_are_sent_waits_for_the_next_pass(h, monkeypatch, caplog, stack):
    job_id = queue(h, 'validation', monkeypatch, stack)
    notes, dispatch = inbox_event(h), worker.dispatch_batch
    broken = [True]

    def halfway(db, *args, **kwargs):
        done = dispatch(db, *args, **kwargs)
        if broken[0]:
            db.flush()
            raise RuntimeError(PRIVATE)
        return done

    monkeypatch.setattr(worker, 'dispatch_batch', halfway)
    assert worker.process_one(h.app.state.engine)
    assert worker.process_push_one(h.app.state.engine, h.settings, record_worker_heartbeat=False) is False
    assert notes() == 0 and job(h, job_id)['status'] == 'succeeded'
    assert [r.error_code for r in caplog.records if r.getMessage() == 'notice_dispatch_failed'] == ['RuntimeError']
    assert PRIVATE not in ''.join(JsonFormatter().format(record) for record in caplog.records)
    broken[0], counts = False, []
    worker.organisation_faults._RESTING.clear()
    for _ in range(2):
        worker.process_one(h.app.state.engine)
        counts.append(notes())
    assert counts[0] == counts[1] > 0  # told once


@both
def test_email_settings_that_cannot_be_read_keep_only_their_own_emails_waiting(h, monkeypatch, caplog):
    values, sent = configuration(h), sends(monkeypatch)
    _, parent = source(h)
    assert queued(h, parent) == 1

    def settings(stored):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).email_settings = stored

    settings({**values, 'batch_size': 'many'})
    worker.process_one(h.app.state.engine)
    assert sent == [] and [state for _, _, state, _ in evidence(h)] == ['queued']
    [line] = [record for record in caplog.records if record.getMessage() == 'email_settings_unreadable']
    assert line.department_id == h.seed['department_id']
    settings(values)
    for _ in range(2):
        worker.process_one(h.app.state.engine)
    assert len(sent) == 1 and [state for _, _, state, _ in evidence(h)] == ['sent']


def test_a_failed_read_of_the_waiting_emails_does_not_end_the_pass(h, monkeypatch, caplog, stack):
    job_id = queue(h, 'validation', monkeypatch, stack)

    def fails(_engine):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(worker, 'departments_with_email', fails)
    assert worker.process_one(h.app.state.engine) and job(h, job_id)['status'] == 'succeeded'
    assert 'email_queue_read_failed' in caplog.text and PRIVATE not in caplog.text


@both
@pytest.mark.parametrize('recorded', ['at once', 'on the next try'])
def test_an_email_a_provider_accepted_is_never_sent_again(h, monkeypatch, recorded):
    """The error comes after the provider took it: the row's own words are undone with the transaction."""
    configuration(h)
    sent = sends(monkeypatch)
    _, parent = source(h)
    assert queued(h, parent) == 1
    signal, broken = live.signal, [True]

    def fails(db, department_id, **kwargs):
        if broken[0] and sent:
            raise RuntimeError(PRIVATE)
        return signal(db, department_id, **kwargs)

    monkeypatch.setattr(live, 'signal', fails)
    if recorded == 'on the next try':
        bind = email_delivery.bind_organisation

        def bind_fails(*args):
            if broken[0] and sent:
                raise RuntimeError(PRIVATE)
            return bind(*args)
        monkeypatch.setattr(email_delivery, 'bind_organisation', bind_fails)
    worker.process_one(h.app.state.engine)
    assert len(sent) == 1
    assert [state for _, _, state, _ in evidence(h)] == ['sent' if recorded == 'at once' else 'queued']
    broken[0] = False
    for _ in range(2):
        worker.process_one(h.app.state.engine)
    assert len(sent) == 1 and [(state, error, box) for state, error, box, _ in evidence(h)] == [('sent', None, 'sent')]
    assert email_delivery._ACCEPTED == set()


@pytest.mark.postgres
def test_an_accepted_email_whose_row_is_locked_is_recorded_once_it_is_free(pg, monkeypatch):
    configuration(pg)
    assert queued(pg, source(pg)[1]) == 1
    engine = pg.app.state.engine
    with transaction(engine) as db:
        outbox_id = db.scalar(select(m.Outbox.id).where(m.Outbox.kind == 'email'))
        organisation_id = db.scalar(select(m.Department.organisation_id).join(m.Outbox, m.Outbox.department_id == m.Department.id)
                                    .where(m.Outbox.id == outbox_id))
    monkeypatch.setattr(email_delivery, '_ACCEPTED', {outbox_id})
    with ThreadPoolExecutor(1) as pool:
        with transaction(engine) as holder:
            holder.scalar(select(m.Outbox.id).where(m.Outbox.id == outbox_id).with_for_update())
            recording = pool.submit(email_delivery._after_fault, engine, outbox_id, RuntimeError(PRIVATE),
                                    organisation_id=organisation_id)
            with transaction(engine) as db:
                waiting = text('SELECT count(*) FROM pg_locks WHERE NOT granted AND pg_backend_pid() <> pid')
                limit = time.monotonic() + 30
                while not db.scalar(waiting) and not recording.done() and time.monotonic() < limit:
                    pass
                assert not recording.done()  # it waits for the row instead of passing over it
        recording.result(30)
    assert [(state, error, box) for state, error, box, _ in evidence(pg)] == [('sent', None, 'sent')]
    assert email_delivery._ACCEPTED == set()


@both
def test_an_email_that_fails_before_it_is_sent_is_put_off_and_holds_up_no_other(h, monkeypatch):
    configuration(h)
    sent = sends(monkeypatch)
    for _ in range(2):
        assert queued(h, source(h)[1]) == 1
    with transaction(h.app.state.engine) as db:
        first, second = db.scalars(select(m.Outbox.id).where(m.Outbox.kind == 'email').order_by(
            m.Outbox.created_at, m.Outbox.id))
    dispatch, broken = email_delivery.dispatch, [True]

    def fails(db, settings, **kwargs):
        if broken[0] and [child.id for child in kwargs['children']] == [first]:
            raise RuntimeError(PRIVATE)
        return dispatch(db, settings, **kwargs)

    monkeypatch.setattr(email_delivery, 'dispatch', fails)
    for _ in range(2):
        worker.process_one(h.app.state.engine)
    assert sent == [second]
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Outbox, first)
        assert (row.state, row.attempts, row.last_error) == ('retry', 1, 'EMAIL_DELIVERY_ERROR')
        assert row.next_attempt_at is not None
        row.next_attempt_at = m.now() - timedelta(seconds=1)
    broken[0] = False
    worker.process_one(h.app.state.engine)
    assert sent == [second, first]


def test_direct_email_dispatch_clears_accepted_marker_on_commit(h, monkeypatch):
    configuration(h)
    sent = sends(monkeypatch)
    _, parent = source(h)
    assert queued(h, parent) == 1
    with transaction(h.app.state.engine, write=True) as db:
        assert email_delivery.dispatch(db, h.settings) == {h.seed['department_id']}
        assert len(email_delivery._ACCEPTED) == 1
    assert email_delivery._ACCEPTED == set()
    assert len(sent) == 1 and [(state, error, box) for state, error, box, _ in evidence(h)] == [('sent', None, 'sent')]


def test_direct_email_dispatch_keeps_accepted_marker_on_rollback_until_committed(h, monkeypatch):
    configuration(h)
    sent = sends(monkeypatch)
    _, parent = source(h)
    assert queued(h, parent) == 1
    with pytest.raises(RuntimeError, match=PRIVATE), transaction(h.app.state.engine, write=True) as db:
        email_delivery.dispatch(db, h.settings)
        raise RuntimeError(PRIVATE)
    assert len(sent) == 1
    assert [state for _, _, state, _ in evidence(h)] == ['queued']
    assert len(email_delivery._ACCEPTED) == 1
    with transaction(h.app.state.engine, write=True) as db:
        assert email_delivery.dispatch(db, h.settings) == {h.seed['department_id']}
    assert len(sent) == 1
    assert [(state, error, box) for state, error, box, _ in evidence(h)] == [('sent', None, 'sent')]
    assert email_delivery._ACCEPTED == set()
