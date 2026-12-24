"""A new live stream goes on from the last pulse a page got on the one it replaces, or names nothing (issue 4482)."""
import asyncio
import json
import multiprocessing
from datetime import date

import pytest
from sqlalchemy import select
from starlette.requests import Request

from apps.api import live, models as m
from apps.api.db import transaction
from tests.governance_support import identity
from tests.test_event_stream_keep_cursor import BOTH, LEAVE, _access_goes, _also_staff, _ends, _job, _parse_sse, _tell_department, _tell_job


class Streams:
    """The live stream endpoint on one loop, as one API process serves it."""
    def __init__(self, h):
        self.h, self.open = h, []
        self.endpoint = next(route.endpoint for route in h.app.routes if route.path == '/api/events')

    async def first(self, since=None, jobs=(), who='coordinator'):
        """A stream opened now: its first pulse, and a reader of the next events."""
        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        cookie = self.h.client(who).cookies['rota_session']
        request = Request({'type': 'http', 'path': '/api/events', 'headers': [(b'cookie', f'rota_session={cookie}'.encode())]}, receive)
        body = (await self.endpoint(request, once=False, workspace_id=None, job_id=list(jobs), since=since)).body_iterator
        self.open.append(body)
        assert await anext(body) == ': connected\n\n'

        async def following():
            return _parse_sse(await asyncio.wait_for(anext(body), 30))
        event, pulse = await following()
        assert event == 'pulse'
        return pulse, following


def on_streams(h, monkeypatch, scenario):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, 'sleep', lambda _delay: real_sleep(0))  # no 300 ms burst pause

    async def run():
        live.attach(asyncio.get_running_loop())
        streams = Streams(h)
        try:
            await scenario(streams)
        finally:
            for body in streams.open:
                await body.aclose()
            live.detach(asyncio.get_running_loop())

    asyncio.run(run())


async def told():
    """Everything announced so far is heard (live.changed hands it to the loop in two steps)."""
    for _ in range(4):
        await asyncio.wait_for(asyncio.to_thread(lambda: None), 5)


def followed(job):
    return {'scope': 'jobs', 'id': job}


@BOTH
def test_a_new_stream_names_what_changed_since_the_last_pulse(h, monkeypatch):
    """The check ends and a colleague writes while the page changes streams. A check that ended before the last pulse is
    named too, as the old stream did not follow it; one still going is not."""
    rota = h.workspace()
    early, job, going = _job(h, rota), _job(h, rota), _job(h, rota)

    async def scenario(streams):
        first, following = await streams.first()
        assert first['changes'] is None
        _ends(h, early)
        _tell_job(h, early)
        _tell_department(h, 'before')
        _, heard = await following()
        assert heard['changes'] == [{'scope': 'availability', 'id': 'before'}]
        _ends(h, job)
        _tell_job(h, job)
        _tell_department(h)
        await told()
        now, following = await streams.first(heard['cursor'], [early, job, going])
        assert now['changes'] == [LEAVE, followed(job), followed(early)]
        _tell_department(h, 'later')
        _, later = await following()
        assert later['changes'] == [{'scope': 'availability', 'id': 'later'}]
        same, _ = await streams.first(later['cursor'], [going])
        assert same['changes'] == []

    on_streams(h, monkeypatch, scenario)


def test_a_change_heard_while_the_first_pulse_is_read_is_named_in_it(h, monkeypatch):
    """Its counters are in that pulse already: unnamed, they would make the page read everything."""
    job, counted, reads = _job(h, h.workspace()), live.activity, []

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']

        def count(db, department_id):
            reads.append(department_id)
            if len(reads) == 1:
                _tell_department(h)
            return counted(db, department_id)
        monkeypatch.setattr(live, 'activity', count)
        pulse, _ = await streams.first(since, [job])
        assert pulse['changes'] == [LEAVE] and len(reads) == 2
        await streams.first(None, [job])
        assert len(reads) == 3

    on_streams(h, monkeypatch, scenario)


@BOTH
@pytest.mark.parametrize('how', ['a role lost', 'a role gained', 'another person', 'another department', 'a restart', 'a listener reconnect',
                                 'a gap', 'a write nobody named', 'no job', 'nonsense', 'no cursor'])
def test_without_proof_a_new_stream_names_nothing(h, monkeypatch, how):
    _also_staff(h)
    job = _job(h, h.workspace())

    async def scenario(streams):
        _, following = await streams.first()
        _tell_department(h, 'before')
        since, who, jobs = (await following())[1]['cursor'], 'coordinator', [job]
        if how == 'a role lost':
            _access_goes(h, 'role')
            jobs = []  # its check may no longer be followed at all
        elif how == 'a role gained':
            with transaction(h.app.state.engine, write=True) as db:
                db.add(m.RoleBinding(identity_id=h.seed['identities']['coordinator'], department_id=h.seed['department_id'],
                                     role='approver', starts_on=date(2020, 1, 1)))
        elif how == 'another person':
            identity(h, 'second', ['coordinator', 'staff'])
            who = 'second'
        elif how == 'another department':
            # The same person with the same roles there: only the department differs in what the cursor was given for.
            with transaction(h.app.state.engine, write=True) as db:
                here = db.get(m.Department, h.seed['department_id'])
                other = m.Department(organisation_id=here.organisation_id, name='Synthetic separate department')
                db.add(other)
                db.flush()
                for role in ('coordinator', 'staff'):
                    db.add(m.RoleBinding(identity_id=h.seed['identities']['coordinator'], department_id=other.id, role=role, starts_on=date(2020, 1, 1)))
                for session in db.scalars(select(m.Session).filter_by(identity_id=h.seed['identities']['coordinator'])):
                    session.department_id = other.id
            jobs = []
        elif how == 'a restart':
            live.attach(asyncio.get_running_loop())
        elif how == 'a listener reconnect':
            live.invalidate()
        elif how == 'a gap':
            for n in range(live._history_size + 1):
                live._bump(h.seed['department_id'], {**LEAVE, 'id': str(n)})
        elif how == 'a write nobody named':
            live._bump(h.seed['department_id'])
        elif how == 'no job':
            jobs = []
        elif how == 'nonsense':
            since = 'x' + since[::-1]
        elif how == 'no cursor':
            since = None
        pulse, _ = await streams.first(since, jobs, who)
        assert pulse['changes'] is None

    on_streams(h, monkeypatch, scenario)


def test_a_role_changed_while_the_stream_opens_names_nothing(h, monkeypatch):
    job, place = _job(h, h.workspace()), live.position

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']

        def then_the_role(*_):
            monkeypatch.setattr(live, 'position', place)
            _also_staff(h)
            return place()
        monkeypatch.setattr(live, 'position', then_the_role)
        pulse, _ = await streams.first(since, [job])
        assert 'staff' in pulse['roles'] and pulse['changes'] is None
        again, _ = await streams.first(pulse['cursor'], [job])  # the cursor is for the roles of now
        assert again['changes'] == []

    on_streams(h, monkeypatch, scenario)


def test_a_cursor_opens_no_job_the_reader_may_not_follow(h, monkeypatch):
    from apps.api.errors import Problem
    _also_staff(h)
    job = _job(h, h.workspace())

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']
        _access_goes(h, 'role')
        with pytest.raises(Problem) as refused:
            await streams.first(since, [job])
        assert refused.value.status == 403

    on_streams(h, monkeypatch, scenario)


def _commit(number, record_id, topic='department'):
    return json.dumps({'department_id': topic, 'scope': 'availability', 'id': record_id, 'commit': str(number)})


async def _process(payloads):
    """An API process that has heard these notifications; None: its listener connected again."""
    live.attach(asyncio.get_running_loop())
    for payload in payloads:
        live.receive(payload) if payload else live.invalidate()
        await told()


def test_another_api_process_goes_on_from_the_last_commit_both_heard():
    """PostgreSQL gives each process the same commits in the same order. A commit's changes are named again as a whole:
    the page may have got the first of them only."""
    heard = [_commit(7, 'a'), _commit(8, 'b'), _commit(8, 'c'), _commit(9, 'd')]

    async def continued(there, here):
        try:
            await _process(there)
            place = live.position()
            await _process(here)
            changes = live.continued(('department',), place)
            return changes if changes is None else [c['id'] for c in changes]
        finally:
            live.detach(asyncio.get_running_loop())

    assert asyncio.run(continued(heard[:2], heard)) == ['b', 'c', 'd']
    assert asyncio.run(continued(heard, heard)) == ['d']
    assert asyncio.run(continued(heard[:1], [None, *heard])) == ['a', 'b', 'c', 'd']
    # Not proven: this process has not heard that commit yet, started after it, or lost its connection since.
    assert asyncio.run(continued(heard, heard[:3])) is None
    assert asyncio.run(continued(heard[:1], heard[1:])) is None
    assert asyncio.run(continued(heard[:2], [*heard[:2], None, *heard[2:]])) is None
    # A writer of the release before names no commit: what it wrote after the last known one is named again.
    assert asyncio.run(continued([heard[0], heard[1].replace(', "commit": "8"', '')], heard)) == ['a', 'b', 'c', 'd']


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_notification_carries_its_commit_and_an_exact_repetition_goes_once(h):
    import psycopg
    from sqlalchemy.engine import make_url
    from sqlalchemy import text
    url = make_url(h.settings.database_url).set(drivername='postgresql').render_as_string(hide_password=False)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'LISTEN {live.CHANNEL}')
        with transaction(h.app.state.engine, write=True) as db:
            for ident in ('a', 'b', 'a'):
                live.signal(db, h.seed['department_id'], scope='availability', id=ident)
            commit = db.scalar(text('SELECT pg_current_xact_id()::text'))
        notes = [json.loads(note.payload) for note in conn.notifies(timeout=5, stop_after=2)]
    assert notes == [{'department_id': h.seed['department_id'], 'scope': 'availability', 'id': ident, 'commit': commit} for ident in 'ab']


def _api_process(url, topic, pipe):
    """What one API process hears over its own connection; it answers `position`, or `continued` from another's."""
    async def serve():
        live.attach(asyncio.get_running_loop())
        live.listen(url)
        while live.sequence() == 0:  # its connection is there (`invalidate`)
            await asyncio.sleep(0.01)
        pipe.send('ready')
        while asked := await asyncio.to_thread(pipe.recv):
            pipe.send(live.position() if asked == 'position' else live.continued((topic,), asked))
        live.detach(asyncio.get_running_loop())
    asyncio.run(serve())


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_two_api_processes_name_the_same_changes(h):
    topic, processes = h.seed['department_id'], []

    def ask(pipe, what):
        pipe.send(what)
        assert pipe.poll(30)
        return pipe.recv()

    def write(*idents):
        with transaction(h.app.state.engine, write=True) as db:
            for ident in idents:
                live.signal(db, topic, scope='availability', id=ident)

    def until(pipe, place, idents):
        """What it has heard since `place`, once that is `idents` (a notification takes a moment)."""
        for _ in range(3000):
            changes = ask(pipe, place)
            if changes is not None and [c['id'] for c in changes] == idents:
                return
        raise AssertionError(changes)
    try:
        for _ in range(2):
            here, there = multiprocessing.get_context('fork').Pipe()
            process = multiprocessing.get_context('fork').Process(target=_api_process, args=(h.settings.database_url, topic, there), daemon=True)
            process.start()
            processes.append((process, here))
            assert here.poll(30) and here.recv() == 'ready'
        (_, first), (_, second) = processes
        start = ask(first, 'position')
        assert ask(second, start) is None  # nothing heard by both yet
        write('a', 'b')
        until(first, start, ['a', 'b'])
        place = ask(first, 'position')
        write('c')
        write('d', 'e')
        until(first, place, ['c', 'd', 'e'])
        until(second, place, ['a', 'b', 'c', 'd', 'e'])  # the last commit both know, and all after it
        until(second, ask(first, 'position'), ['d', 'e'])
    finally:
        for process, pipe in processes:
            pipe.send(None)
            process.join(10)
            process.kill()
