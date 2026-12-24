"""A lost job that waits for its recovery: what is stored, who reads what, and who goes first at its row (issue 4389)."""
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.db import DatabaseWriteTimeout, transaction
from apps.api.services.recovery_wait import KEY
from apps.worker import main as worker
from tests.test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401
from tests.test_worker_lost_runs_queue import breaks, lost  # noqa: F401

ON_POSTGRES = pytest.mark.parametrize('tenants', [pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True)


def stored(lost, job_id=None):  # noqa: F811
    with transaction(lost.owner) as db:
        return db.scalar(select(m.Job.read_metadata).where(m.Job.id == (job_id or lost.broken)))


def status(lost, role='coordinator', job_id=None, **kwargs):  # noqa: F811
    return lost.h.get(role, f'/api/jobs/{job_id or lost.broken}/status', **kwargs)


def operations(lost, role='operator'):  # noqa: F811
    answer = lost.h.get(role, '/api/operations')
    return answer['metrics']['jobs_waiting_for_recovery'], answer['recovery_waits']


@pytest.mark.parametrize('error, cause', [('out of time', 'no_answer'), ('statement cancelled', 'no_answer'), ('unexpected', 'fault')])
def test_each_failed_try_is_noted_with_its_kind_and_the_next_one(lost, breaks, error, cause):  # noqa: F811
    breaks(error)
    worker.claim_pending(lost.engine)
    first = stored(lost)
    assert (first[KEY]['attempt'], first[KEY]['tries'], first[KEY]['cause']) == (1, 1, cause)
    lost.offset[0] += 60
    worker.claim_pending(lost.engine)
    second = stored(lost)
    assert second[KEY]['tries'] == 2 and second[KEY]['since'] == first[KEY]['since']
    assert timedelta(seconds=240) < datetime.fromisoformat(second[KEY]['next_try_at']) - m.now() <= timedelta(seconds=300)
    assert {key: part for key, part in second.items() if key != KEY} == {key: part for key, part in first.items() if key != KEY}
    breaks(None)
    lost.offset[0] += 300
    worker.claim_pending(lost.engine)
    assert lost.state(lost.broken) == ('succeeded', True)
    assert operations(lost) == (0, []) and not status(lost)['job'].get('recovery_wait')  # the entry left behind says nothing


def test_a_refusal_of_the_database_is_a_kind_of_its_own(lost, monkeypatch):  # noqa: F811
    def refused(db, job, result):
        raise IntegrityError('INSERT', None, Exception('Synthetic refusal'))

    monkeypatch.setattr(worker, 'retain_generation_completion', refused)
    worker.claim_pending(lost.engine)
    assert stored(lost)[KEY]['cause'] == 'refused' and stored(lost)[KEY]['code'] == 'IntegrityError'


def test_everybody_reads_only_what_is_theirs(lost, breaks):  # noqa: F811
    """The person: that it waits, and until when. The operator: which job, why and how often. An auditor: the number."""
    breaks('unexpected')
    worker.claim_pending(lost.engine)
    wait = status(lost)['job']['recovery_wait']
    assert set(wait) == {'next_try_at', 'schedule_saved'} and wait['schedule_saved'] is False  # it stopped without a schedule
    with transaction(lost.owner) as db:
        workspace = db.get(m.Job, lost.broken).workspace_id
    for path in (f'/{lost.broken}/status', f'/{lost.broken}', f'/{lost.broken}?full=true', f'?workspace_id={workspace}', ''):
        answer = json.dumps(lost.h.get('coordinator', '/api/jobs' + path))
        assert 'ValueError' not in answer and '"cause"' not in answer and '"tries"' not in answer, path
    count, [row] = operations(lost)
    assert count == 1 and set(row) == {'id', 'kind', 'created_at', 'attempt', 'tries', 'cause', 'code', 'since', 'next_try_at'}
    assert (row['id'], row['kind'], row['tries'], row['cause'], row['code']) == (lost.broken, 'generation', 1, 'fault', 'ValueError')
    assert 'ValueError' not in json.dumps(lost.h.get('operator', '/api/jobs'))
    assert operations(lost, 'auditor') == (1, [])
    lost.h.get('coordinator', '/api/operations', status=403)
    status(lost, OTHER + 'coordinator', status=404)
    with transaction(lost.owner, write=True) as db:  # somebody who runs the other organisation's department
        own = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == lost.h.seed['identities'][OTHER + 'coordinator']))
        db.add(m.RoleBinding(identity_id=own.identity_id, department_id=own.department_id, role='operator', starts_on=own.starts_on))
    assert operations(lost, OTHER + 'coordinator') == (0, [])


@pytest.mark.parametrize('change', ['a later attempt', 'finished', 'damaged'])
def test_an_entry_that_does_not_count_is_never_shown(lost, breaks, change):  # noqa: F811
    """What a worker of an earlier version leaves: it keeps the entry it does not know, and writes none of its own."""
    breaks('unexpected')
    worker.claim_pending(lost.engine)
    with transaction(lost.owner, write=True) as db:
        row = db.get(m.Job, lost.broken)
        if change == 'a later attempt':
            worker._record_attempt(row, status='lease_expired')
            row.attempts += 1
        elif change == 'finished':
            row.status, row.completed_at = 'succeeded', m.now()
            worker._record_attempt(row)
        else:
            row.read_metadata = {**row.read_metadata, KEY: {**row.read_metadata[KEY], 'tries': 'many'}}
    assert KEY in stored(lost)
    assert not status(lost)['job'].get('recovery_wait') and operations(lost)[1] == []


@pytest.mark.parametrize('attempt', ['many', '', None, [1], {'a': 1}, 1.5, 10 ** 20], ids=str)
def test_a_damaged_attempt_never_stops_operations_or_the_page(lost, breaks, attempt):  # noqa: F811
    """The query itself reads the attempt, so it has to stand any value there."""
    breaks('unexpected')
    worker.claim_pending(lost.engine)
    with transaction(lost.owner, write=True) as db:
        row = db.get(m.Job, lost.broken)
        row.read_metadata = {**row.read_metadata, KEY: {**row.read_metadata[KEY], 'attempt': attempt}}
    assert operations(lost) == (0, []) and not status(lost)['job'].get('recovery_wait')


@pytest.mark.parametrize('metadata', [None, 'text', ['list'], 5, {KEY: 'text'}, {KEY: ['list']}, {KEY: None}], ids=str)
def test_damaged_metadata_never_stops_operations(lost, metadata):  # noqa: F811
    with transaction(lost.owner, write=True) as db:
        db.execute(m.Job.__table__.update().where(m.Job.id == lost.broken).values(read_metadata=metadata))
    assert operations(lost) == (0, [])


@pytest.mark.parametrize('trouble', ['the write fails', 'the metadata is damaged'])
def test_the_recovery_never_depends_on_the_note(lost, breaks, monkeypatch, trouble):  # noqa: F811
    breaks('unexpected')
    write = worker.retry_write

    def failing(engine, operation, *args, **kwargs):
        if operation.__name__ == 'note' and trouble == 'the write fails':
            raise DatabaseWriteTimeout()
        return write(engine, operation, *args, **kwargs)

    monkeypatch.setattr(worker, 'retry_write', failing)
    if trouble == 'the metadata is damaged':
        with transaction(lost.owner, write=True) as db:
            db.execute(m.Job.__table__.update().where(m.Job.id == lost.broken).values(read_metadata=['bad']))
    assert worker.claim_pending(lost.engine)['id'] == lost.waiting
    assert lost.state(lost.other) == ('succeeded', True) and lost.state(lost.broken)[0] in {'running', 'failed'}
    if trouble == 'the metadata is damaged':
        assert stored(lost) == ['bad'] or KEY not in stored(lost)


@ON_POSTGRES
@pytest.mark.parametrize('holder', ['cancel', 'another worker'])
def test_whoever_holds_the_row_goes_first_and_nothing_of_theirs_is_lost(lost, monkeypatch, holder):  # noqa: F811
    """The note never waits for the row, so a person's Cancel never waits for the note. One that waited would run out of
    its time here, because the lock is only given back after it."""
    write, ended = worker.retry_write, []

    def watched(engine, operation, *args, **kwargs):
        try:
            result = write(engine, operation, *args, **kwargs)
        except Exception as exc:
            ended.append(type(exc).__name__)
            raise
        ended.append('done')
        return result

    def committed():
        with transaction(lost.owner) as reader:
            return tuple(reader.execute(select(m.Job.status, m.Job.attempts, m.Job.revision, m.Job.read_metadata)
                                        .where(m.Job.id == lost.broken)).one())

    monkeypatch.setattr(worker, 'retry_write', watched)
    before = committed()
    with transaction(lost.owner, write=True, serialize=False) as db:
        row = db.scalar(select(m.Job).where(m.Job.id == lost.broken).with_for_update())
        if holder == 'cancel':
            row.status, row.completed_at = 'cancelled', m.now()
        else:
            row.attempts += 1
        row.read_metadata = {**row.read_metadata, 'written_meanwhile': True}
        db.flush()
        worker.note_recovery_wait(lost.engine, lost.broken, 1, 60, ValueError('Synthetic failure'))
        assert ended == ['done'] and committed() == before  # skipped: neither waited nor written
    worker.note_recovery_wait(lost.engine, lost.broken, 1, 60, ValueError('Synthetic failure'))  # and after them it is too late
    assert KEY not in stored(lost) and stored(lost)['written_meanwhile']


@ON_POSTGRES
def test_the_note_keeps_what_was_written_before_it_and_a_cancel_follows_it(lost, breaks):  # noqa: F811
    with transaction(lost.owner, write=True) as db:
        row = db.get(m.Job, lost.broken)
        row.read_metadata = {**row.read_metadata, 'written_meanwhile': True}
    breaks('unexpected')
    worker.claim_pending(lost.engine)
    assert stored(lost)['written_meanwhile'] and stored(lost)[KEY]['tries'] == 1
    lost.h.command('coordinator', 'job.cancel', {'reason': 'Synthetic cancel'}, lost.broken)
    assert lost.state(lost.broken)[0] == 'cancelled' and stored(lost)['written_meanwhile']
    assert not status(lost)['job'].get('recovery_wait') and operations(lost) == (0, [])


@pytest.mark.parametrize('first', ['the recovery', 'the cancel'])
def test_a_cancel_beside_a_recovery_that_finishes_has_one_result(lost, breaks, first):  # noqa: F811
    """Both need the run's row, so one of them is first. The other finds what it left, and says so."""
    breaks('unexpected')
    worker.claim_pending(lost.engine)
    breaks(None)
    lost.offset[0] += 60
    cancel = dict(kind='job.cancel', payload={'reason': 'Synthetic cancel'}, target=lost.broken)
    if first == 'the recovery':
        worker.claim_pending(lost.engine)
        answer = lost.h.command('coordinator', cancel['kind'], cancel['payload'], cancel['target'], status=409)
        assert answer['error']['message'] == 'This run has already finished; review its result'
        assert lost.state(lost.broken) == ('succeeded', True)
    else:
        lost.h.command('coordinator', cancel['kind'], cancel['payload'], cancel['target'])
        worker.claim_pending(lost.engine)
        assert lost.state(lost.broken)[0] == 'cancelled'
        # The history has the Cancel, never what an operator reads about its recovery.
        for path in ('/api/audit?people=false', '/api/audit.csv?people=false'):
            history = lost.h.client('auditor').get(path).text
            assert 'Synthetic cancel' in history and 'ValueError' not in history and KEY not in history, path
    assert not status(lost)['job'].get('recovery_wait')
