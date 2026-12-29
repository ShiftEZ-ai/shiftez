"""A new live stream goes on from the last pulse a page got on the one it replaces, or names nothing (issue 4482)."""
import asyncio
import base64
from dataclasses import replace
import json
import multiprocessing
import uuid
from datetime import date

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.requests import Request

from apps.api import live, models as m
from apps.api.db import transaction
from apps.api.main import create_app
from apps.api.services.organisations import provision
from apps.api.settings import Settings
from scripts.system_command import LEGACY_PREFIX
from tests.governance_support import identity, second_department
from tests.test_event_stream_keep_cursor import BOTH, LEAVE, _access_goes, _also_staff, _ends, _job, _parse_sse, _tell_department, _tell_job

DATA_KEY_ATTR = f'{LEGACY_PREFIX}_data_key'  # the settings field still has its old name


class Streams:
    """The live stream endpoint on one loop, as one API process serves it."""
    def __init__(self, h):
        self.h, self.open = h, []
        self.serve(h.app)

    def serve(self, app):
        self.endpoint = next(route.endpoint for route in app.routes if route.path == '/api/events')

    async def first(self, since=None, jobs=(), who='coordinator'):
        """A stream opened now: its first pulse, and a reader of the next events."""
        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        cookie = self.h.client(who).cookies['rota_session']
        request = Request({'type': 'http', 'method': 'GET', 'path': '/api/events', 'headers': [(b'cookie', f'rota_session={cookie}'.encode())]}, receive)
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
@pytest.mark.parametrize('how', ['a role lost', 'a role gained', 'another person', 'another department', 'another organisation', 'a restart', 'a listener reconnect',
                                 'a gap', 'a write nobody named', 'a lost connection', 'access changed', 'no job', 'nonsense', 'no cursor',
                                 'a made-up place', 'a future place', 'a place not encrypted', 'cut short', 'another secret'])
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
        elif how in ('another department', 'another organisation'):
            # The same person with the same roles there: only the department differs in what the cursor was given for.
            with transaction(h.app.state.engine, write=True) as db:
                if how == 'another organisation':
                    _, other = provision(db, name='Synthetic second', timezone='Europe/Berlin', week_start=0, department_name='Synthetic there')
                else:
                    other = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic separate department')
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
        elif how == 'a lost connection':
            live._hears(False)
        elif how == 'access changed':  # a role lost and given back: the roles are what they were
            live._bump(h.seed['department_id'], {'scope': 'access', 'id': None})
        elif how == 'a made-up place':
            made = bytearray(base64.urlsafe_b64decode(since))
            made[12 + len(live._process) + 1] ^= 1  # another digit in the place, were it only encrypted and not authenticated
            since = base64.urlsafe_b64encode(made).decode()
        elif how == 'a future place':
            process, number, commit = live.position(h.seed['department_id']).split('.')
            with monkeypatch.context() as ahead:
                ahead.setattr(live, 'position', lambda _topic: f'{process}.{int(number) + 99:020}.{commit}')
                since = (await streams.first())[0]['cursor']
        elif how == 'a place not encrypted':
            since = live.position(h.seed['department_id'])
        elif how == 'cut short':
            since = since[:8]
        elif how == 'another secret':
            streams.serve(create_app(replace(h.settings, **{DATA_KEY_ATTR: '5a' * 32}), h.app.state.engine))
        elif how == 'no job':
            jobs = []
        elif how == 'nonsense':
            since = 'x' + since[::-1]
        elif how == 'no cursor':
            since = None
        pulse, _ = await streams.first(since, jobs, who)
        assert pulse['changes'] is None
        # It says no more than to a page that sends no position at all.
        plain, _ = await streams.first(None, jobs, who)
        same = lambda p: {k: v for k, v in p.items() if k not in ('as_of', 'cursor')}
        assert same(pulse) == same(plain)

    on_streams(h, monkeypatch, scenario)


@pytest.mark.parametrize('secret', ['', '5a' * 32], ids=['no secret', 'a secret'])
def test_api_processes_with_one_secret_read_each_others_cursors(h, monkeypatch, secret):
    """The second process shares nothing with the first but the secret, the database and what PostgreSQL told both."""
    settings = replace(h.settings, **{DATA_KEY_ATTR: secret})
    here = h.seed['department_id']

    async def scenario(streams):
        streams.serve(create_app(settings, h.app.state.engine))
        await _process([_commit(7, 'a', here), _commit(8, 'b', here)])
        since, first = (await streams.first())[0]['cursor'], live._process
        streams.serve(create_app(settings, h.app.state.engine))
        await _process([_commit(7, 'a', here), _commit(8, 'b', here), _commit(9, 'c', here)])
        assert live._process != first
        pulse, _ = await streams.first(since)
        assert pulse['changes'] is None  # it also follows its rotas, of which the cursor says nothing
        pulse, _ = await streams.first(since, [job])
        assert [change['id'] for change in pulse['changes']] == ['b', 'c']

    job = _job(h, h.workspace())
    on_streams(h, monkeypatch, scenario)


def test_a_role_changed_while_the_stream_opens_names_nothing(h, monkeypatch):
    job, place = _job(h, h.workspace()), live.position

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']

        def then_the_role(topic):
            monkeypatch.setattr(live, 'position', place)
            _also_staff(h)
            return place(topic)
        monkeypatch.setattr(live, 'position', then_the_role)
        pulse, _ = await streams.first(since, [job])
        assert 'staff' in pulse['roles'] and pulse['changes'] is None
        again, _ = await streams.first(pulse['cursor'], [job])  # the cursor is for the roles of now
        assert again['changes'] == []

    on_streams(h, monkeypatch, scenario)


def test_each_page_of_a_person_goes_on_from_its_own_position(h, monkeypatch):
    job = _job(h, h.workspace())

    async def scenario(streams):
        (one, _), (two, following) = await streams.first(), await streams.first()
        _tell_department(h, 'both')
        _, heard = await following()
        _tell_department(h, 'later')
        await told()
        first, _ = await streams.first(one['cursor'], [job])
        second, _ = await streams.first(heard['cursor'], [job])
        assert [[c['id'] for c in pulse['changes']] for pulse in (first, second)] == [['both', 'later'], ['later']]

    on_streams(h, monkeypatch, scenario)


def test_the_position_is_opaque_to_the_page(h, monkeypatch):
    """Each is new and equally long, also where nothing happened between two of them."""
    async def scenario(streams):
        identity(h, 'second', ['coordinator', 'staff'])
        (one, following), (two, _) = await streams.first(), await streams.first(None, [], 'second')
        cursors = [one['cursor'], two['cursor'], (await streams.first())[0]['cursor']]
        for n in range(12):
            live.receive(_commit(10 ** n, 'x', h.seed['department_id'] if n == 11 else 'elsewhere'))
        await told()
        _, heard = await following()
        cursors.append(heard['cursor'])
        assert len(set(cursors)) == 4 and len({len(cursor) for cursor in cursors}) == 1
        place = live.position(h.seed['department_id'])
        assert place.endswith('100000000000')
        for cursor in cursors:
            readable = cursor.encode() + base64.urlsafe_b64decode(cursor)
            assert not [part for part in place.split('.') if part.strip().encode() in readable]
        assert 'commit' not in json.dumps(heard)
        # Next to nothing is equal in two, not even in two of one place; and the highest numbers make it no longer.
        one, two = (base64.urlsafe_b64decode(cursor) for cursor in cursors[::2])
        assert sum(a == b for a, b in zip(one, two)) < len(one) / 4
        monkeypatch.setattr(live, '_sequence', 2**64 - 2)
        live.receive(_commit(2**64 - 1, 'x', h.seed['department_id']))
        await told()
        assert live.position(h.seed['department_id']).endswith(f'{2**64 - 1}.{2**64 - 1}')
        assert len((await streams.first())[0]['cursor']) == len(cursors[0])

    on_streams(h, monkeypatch, scenario)


def test_a_position_rests_on_the_departments_own_commits(h, monkeypatch):
    """On an open stream, on a new one, and on one of another API process: only these count."""
    job, here = _job(h, h.workspace()), h.seed['department_id']

    async def scenario(streams):
        first, _ = await streams.first()
        live.receive(_commit(7, 'x', 'elsewhere'))
        await told()
        same, following = await streams.first(first['cursor'], [job])
        assert same['changes'] == []
        waits, wait = [], live.wait

        async def told_first(topics, seen, _timeout):
            waits.append(topics)
            live.receive(_commit(7 + len(waits), 'x', 'elsewhere'))
            await told()
            await wait(topics, seen, 0)
            if len(waits) == 3:
                _tell_department(h)
                await told()
        monkeypatch.setattr(live, 'wait', told_first)
        event, pulse = await following()
        assert event == 'pulse' and pulse['changes'] == [LEAVE] and len(waits) == 3
        monkeypatch.setattr(live, 'wait', wait)
        # From another process: no commit of this department was heard yet, only one, or two.
        for own, names in (([], None), ([7], None), ([5, 7], ['x'])):
            for others in ((), (8,), (8, 9)):
                heard = [_commit(n, 'x', here if n in own else 'elsewhere') for n in (*own, *others)]
                await _process(heard)
                since = (await streams.first())[0]['cursor']
                await _process([_commit(6, 'x', 'elsewhere'), *heard])
                changes = (await streams.first(since, [job]))[0]['changes']
                assert (changes and [change['id'] for change in changes]) == names, others
                while streams.open:  # a sign-in may keep only so many
                    await streams.open.pop().aclose()

    on_streams(h, monkeypatch, scenario)


def test_what_other_organisations_write_keeps_nobody_from_going_on(h, monkeypatch):
    job, here = _job(h, h.workspace()), h.seed['department_id']
    others = [_commit(100 + n, 'x', f'job:elsewhere:{n}', 'another organisation') for n in range(12)]

    async def scenario(streams):
        live.configure(replace(h.settings, live_history_topics=4))
        ids = lambda pulse: pulse['changes'] and [change['id'] for change in pulse['changes']]
        own = [_commit(n, f'own {n}', here, h.seed['organisation_id']) for n in (7, 8, 9)]
        await _process(own[:1])
        first, _ = await streams.first()
        for payload in (*others, own[1], *others):
            live.receive(payload)
        await told()
        assert ids((await streams.first(first['cursor'], [job]))[0]) == ['own 8']
        place = (await streams.first())[0]['cursor']
        await _process([own[0], *others, own[1], *others, own[2], *others])  # another API process
        assert ids((await streams.first(place, [job]))[0]) == ['own 8', 'own 9']

    on_streams(h, monkeypatch, scenario)


def test_a_position_holds_in_its_own_department_only(h, monkeypatch):
    """The same person with the same role in both. A staff page follows no rota: nothing but the department differs."""
    h.client('staff')  # signed in while there is no department to choose
    elsewhere, who = second_department(h), h.seed['identities']['staff']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=who, department_id=elsewhere, role='staff', starts_on=date(2020, 1, 1)))

    async def scenario(streams):
        since = (await streams.first(who='staff'))[0]['cursor']
        assert (await streams.first(since, who='staff'))[0]['changes'] == []
        with transaction(h.app.state.engine, write=True) as db:
            for session in db.scalars(select(m.Session).filter_by(identity_id=who)):
                session.department_id = elsewhere
        there, _ = await streams.first(since, who='staff')
        assert (there['department_id'], there['roles'], there['changes']) == (elsewhere, ['staff'], None)

    on_streams(h, monkeypatch, scenario)


def test_a_first_pulse_disturbed_at_each_read_names_nothing(h, monkeypatch):
    """Its counters hold a change its names do not: the page reads everything."""
    job, counted, reads = _job(h, h.workspace()), live.activity, []

    async def scenario(streams):
        since = (await streams.first())[0]['cursor']

        def count(db, department_id):
            reads.append(department_id)
            _tell_department(h, f'read {len(reads)}')
            return counted(db, department_id)
        monkeypatch.setattr(live, 'activity', count)
        pulse, following = await streams.first(since, [job])
        assert pulse['changes'] is None and len(reads) == 3
        monkeypatch.setattr(live, 'activity', counted)
        _, later = await following()
        assert [change['id'] for change in later['changes']] == ['read 3']

    on_streams(h, monkeypatch, scenario)


def test_a_change_heard_while_an_open_stream_reads_is_left_for_the_next(h, monkeypatch):
    job, reader = _job(h, h.workspace()), live.changes_for_reader

    async def scenario(streams):
        _, following = await streams.first()

        def and_another(changes, identity_id):
            monkeypatch.setattr(live, 'changes_for_reader', reader)
            _tell_department(h, 'meanwhile')
            return reader(changes, identity_id)
        monkeypatch.setattr(live, 'changes_for_reader', and_another)
        _tell_department(h, 'heard')
        _, pulse = await following()
        await told()
        again, _ = await streams.first(pulse['cursor'], [job])
        assert [[c['id'] for c in p['changes']] for p in (pulse, again)] == [['heard'], ['meanwhile']]

    on_streams(h, monkeypatch, scenario)


@BOTH
@pytest.mark.parametrize('what', ['the sign-in', 'an installation right', 'test data'])
def test_an_open_page_refreshes_after_an_access_change(h, monkeypatch, what):
    here, elsewhere = h.seed['department_id'], second_department(h)
    reader = identity(h, 'reader', ['staff'])
    h.client('reader'), h.client('separate-admin')  # signed in while there is no department to choose
    with transaction(h.app.state.engine, write=True) as db:
        bind = lambda who, role: m.RoleBinding(identity_id=who, department_id=elsewhere, role=role, starts_on=date(2020, 1, 1))
        right = bind(reader, 'installation_admin')
        db.add_all([right, bind(h.seed['identities']['separate-admin'], 'installation_admin')])
        db.flush()
        target, steps = {
            'the sign-in': (reader, [('identity.disable', {}), ('identity.enable', {})]),
            'an installation right': (right.id, [('role.revoke', {}), ('role.restore', {})]),
            'test data': (reader, [('account.test_classification', {'is_test': marked}) for marked in (True, False)])}[what]
        revision = db.get(m.RoleBinding if target == right.id else m.Identity, target).revision

    async def tell(ident):
        with transaction(h.app.state.engine, write=True) as db:
            live.signal(db, here, scope='availability', id=ident)
        for _ in range(20):
            if any(change and change['id'] == ident for _, _, change, _ in live._changes.get(here, ())):
                return
            await live.wait(here, live.version(here), 30)
        raise AssertionError('not heard')

    async def scenario(streams):
        nonlocal revision
        live.listen(h.settings.database_url)
        if h.app.state.engine.dialect.name == 'postgresql':
            await live.wait(here, live.version(here), 30)
        first, _ = await streams.first(who='reader')
        await tell('before')
        since, _ = await streams.first(first['cursor'], who='reader')
        assert [change['id'] for change in since['changes']] == ['before']
        for kind, fields in steps:
            revision = h.command('separate-admin', kind, {**fields, 'reason': 'Synthetic'}, target, revision)['record']['revision']
        await tell('after')
        again, _ = await streams.first(since['cursor'], who='reader')
        assert again['roles'] == since['roles'] and again['changes'] is None
        for department in (here, elsewhere):  # once for each command
            assert [change['scope'] for _, _, change, _ in live._changes[department] if change].count('access') == len(steps)

    on_streams(h, monkeypatch, scenario)


def test_a_page_never_gets_the_organisation_a_notification_names(h, monkeypatch):
    """Not where a change is named, not where everything is read again, and not where a stream is refused."""
    from apps.api.errors import Problem
    job, here, organisation = _job(h, h.workspace()), h.seed['department_id'], h.seed['organisation_id']

    async def scenario(streams):
        first, following = await streams.first()
        say = lambda number, scope='availability': live.receive(json.dumps({**json.loads(_commit(number, 'x', here, organisation)), 'scope': scope}))
        say(7)
        await told()
        _, named = await following()
        went_on, _ = await streams.first(first['cursor'], [job])
        assert named['changes'] == went_on['changes'] == [{'scope': 'availability', 'id': 'x'}]
        say(8, 'access')
        await told()
        _, access = await following()
        everything, _ = await streams.first(first['cursor'], [job])
        assert everything['changes'] is None
        say(9, 'no such scope')
        await told()
        _, unnamed = await following()
        assert unnamed['changes'] is None
        with pytest.raises(Problem) as refused:
            await streams.first(first['cursor'], [str(uuid.uuid4())])
        for told_to_the_page in (named, went_on, access, everything, unnamed, vars(refused.value)):
            text = json.dumps(told_to_the_page, default=str)
            assert organisation not in text and 'organisation_id' not in text and 'commit' not in text

    on_streams(h, monkeypatch, scenario)


def test_processes_of_two_versions_beside_each_other_miss_nothing():
    """During an update a server of the version before still writes: it names neither its commit nor the organisation."""
    organisation, before = 'organisation', lambda ident, topic='department': json.dumps({'department_id': topic, 'scope': 'availability', 'id': ident})
    heard = [_commit(6, 'first', 'department', organisation), _commit(7, 'new 1', 'department', organisation), before('old 1'), _commit(8, 'new 2', 'department', organisation),
             before('x', 'job:department:1'), before('old 2'), before('old 3'), _commit(9, 'new 3', 'department', organisation)]
    ids = [json.loads(payload)['id'] for payload in heard if json.loads(payload)['department_id'] == 'department']

    async def scenario():
        try:
            places = []
            for upto in range(2, len(heard) + 1):
                await _process(heard[:upto])
                here = live.position('department')
                places.append((here, [i for i in ids[sum(json.loads(p)['department_id'] == 'department' for p in heard[:upto]):]]))
                assert live.continued(('department',), here) == []
            assert live.changes_since('department', 0) and len(live._held) == 1  # one organisation, whoever wrote first
            await _process(heard[2:])  # and one where the version before was heard first
            assert len(live._held) == 1
            await _process(heard)
            for place, later in places:
                named = live.continued(('department',), place)
                assert named is not None and set(later) <= {change['id'] for change in named}, place
        finally:
            live.detach(asyncio.get_running_loop())
    asyncio.run(scenario())


def test_a_longer_text_than_any_position_reads_everything(h):
    reply = h.client('staff').get('/api/events', params={'once': 'true', 'since': 'x' * 5000})
    assert reply.status_code == 200 and '"changes": null' in reply.text


def test_losing_or_getting_a_role_is_announced_as_access():
    for kind in ('role.grant', 'role.revoke', 'role.restore'):
        assert 'access' in [change['scope'] for change in live.command_changes(kind, {}, {}, target_id='binding')]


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


def _commit(number, record_id, topic='department', organisation=None):
    return json.dumps({'department_id': topic, **({'organisation_id': organisation} if organisation else {}),
                       'scope': 'availability', 'id': record_id, 'commit': str(number)})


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
            place = live.position('department')
            await _process(here)
            changes = live.continued(('department',), place)
            return changes if changes is None else [c['id'] for c in changes]
        finally:
            live.detach(asyncio.get_running_loop())

    assert asyncio.run(continued(heard[:2], heard)) == ['b', 'c', 'd']
    assert asyncio.run(continued(heard, heard)) == ['d']
    assert asyncio.run(continued(heard[:2], [None, *heard])) == ['b', 'c', 'd']
    # Not proven: that is the first commit heard here, this process has not heard that commit yet, started after it, or lost its connection since.
    assert asyncio.run(continued(heard[:1], heard)) is None
    assert asyncio.run(continued(heard, heard[:3])) is None
    assert asyncio.run(continued(heard[:1], heard[1:])) is None
    assert asyncio.run(continued(heard[:2], [*heard[:2], None, *heard[2:]])) is None
    # A writer of the release before names no commit: what it wrote after the last known one is named again.
    assert asyncio.run(continued([*heard[:3], heard[3].replace(', "commit": "9"', '')], heard)) == ['b', 'c', 'd']


def test_another_api_process_never_goes_on_from_a_commit_it_holds_in_part():
    """The page got the first of three changes. Where that is the oldest the other process holds, or is held no more, the
    second may be missing there."""
    commit = [_commit(8, ident) for ident in 'bcd']

    async def continued(earlier, later):
        try:
            live.configure(replace(Settings(), live_history_size=4))
            await _process([*earlier, commit[0]])
            place = live.position('department')
            await _process([*earlier, *commit, *(_commit(9 + n, f'later {n}') for n in range(later))])
            changes = live.continued(('department',), place)
            return changes if changes is None else [c['id'] for c in changes]
        finally:
            live.detach(asyncio.get_running_loop())

    before = [_commit(7, 'a')]
    assert asyncio.run(continued(before, 0)) == ['b', 'c', 'd']
    for later in (3, 1, 2, 4):  # the first misses `c`, the others only have to be refused
        assert asyncio.run(continued(before, later)) is None, later
        assert asyncio.run(continued([], later)) is None, later


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_notification_leaves_room_for_its_commit(h):
    """PostgreSQL refuses a longer one, and with it the whole save."""
    import psycopg
    from sqlalchemy.engine import make_url
    url = make_url(h.settings.database_url).set(drivername='postgresql').render_as_string(hide_password=False)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'LISTEN {live.CHANNEL}')
        for length in range(7750, 8000, 10):
            with transaction(h.app.state.engine, write=True) as db:
                live.signal(db, h.seed['department_id'], scope='availability', id='x' * length)
        sizes = [len(note.payload) for note in conn.notifies(timeout=5, stop_after=5)]
    assert sizes and max(sizes) < 8000


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_notification_carries_its_commit_and_an_exact_repetition_goes_once(h):
    import psycopg
    from sqlalchemy.engine import make_url
    url = make_url(h.settings.database_url).set(drivername='postgresql').render_as_string(hide_password=False)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'LISTEN {live.CHANNEL}')
        with transaction(h.app.state.engine, write=True) as db:
            for ident in ('a', 'b', 'a'):
                live.signal(db, h.seed['department_id'], scope='availability', id=ident)
            commit = db.scalar(text('SELECT pg_current_xact_id()::text'))
        notes = [json.loads(note.payload) for note in conn.notifies(timeout=5, stop_after=2)]
    assert notes == [{'department_id': h.seed['department_id'], 'scope': 'availability', 'id': ident,
                      'organisation_id': h.seed['organisation_id'], 'commit': commit} for ident in 'ab']


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_what_is_taken_back_to_a_savepoint_is_not_announced(h):
    """The rest of the transaction is one commit, with the number it had before the savepoint."""
    import psycopg
    from sqlalchemy.engine import make_url
    url = make_url(h.settings.database_url).set(drivername='postgresql').render_as_string(hide_password=False)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'LISTEN {live.CHANNEL}')
        with transaction(h.app.state.engine, write=True) as db:
            say = lambda ident: live.signal(db, h.seed['department_id'], scope='availability', id=ident)
            say('before')
            back = db.begin_nested()
            say('taken back')
            back.rollback()
            with db.begin_nested():
                say('kept')
            say('after')
            commit = db.scalar(text('SELECT pg_current_xact_id()::text'))
        notes = [json.loads(note.payload) for note in conn.notifies(timeout=5, stop_after=3)]
    assert [(note['id'], note['commit']) for note in notes] == [(ident, commit) for ident in ('before', 'kept', 'after')]


@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_notification_names_the_organisation_of_its_department(h):
    """The worker serves one organisation in each transaction; what it says of another's department names that one's own."""
    import psycopg
    from sqlalchemy.engine import make_url
    from apps.api.db import bind_organisation
    from apps.worker.main import dispatch_batch
    own, here, today = h.seed['organisation_id'], h.seed['department_id'], m.now().date()
    with transaction(h.app.state.engine, write=True) as db:
        other, department = provision(db, name='Synthetic second', timezone='Europe/Berlin', week_start=0, department_name='Synthetic there')
        there, other = department.id, other.id
        reader = m.Identity(issuer='local-development', subject='synthetic-there', display_name='Synthetic reader')
        db.add(reader)
        db.flush()
        db.add_all([m.RoleBinding(identity_id=reader.id, department_id=there, role='staff', starts_on=date(2020, 1, 1)),
                    m.DepartmentContent(department_id=there, kind='announcement', name='Synthetic notice', description='Synthetic', active=True,
                                        starts_on=today, audience={'everyone': True})])
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, own)
        db.add(m.Outbox(department_id=here, event_key='synthetic', kind='request_created', payload={'request_id': str(uuid.uuid4())}))
    url = make_url(h.settings.database_url).set(drivername='postgresql').render_as_string(hide_password=False)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f'LISTEN {live.CHANNEL}')
        with transaction(h.app.state.engine, write=True) as db:
            bind_organisation(db, other)
            assert dispatch_batch(db) == {there}
        with transaction(h.app.state.engine, write=True) as db:
            bind_organisation(db, own)
            assert dispatch_batch(db) == {here}
            live.signal(db, live.job_topic(there, 'job'), scope='jobs', id='job')
            live.signal(db, 'no-department', scope='jobs', id='last')
        notes = []
        for note in conn.notifies(timeout=10):
            notes.append(json.loads(note.payload))
            if notes[-1]['id'] == 'last':
                break
    last, named = notes.pop(), {(note['department_id'], note['organisation_id']) for note in notes}
    assert named == {(here, own), (there, other), (live.job_topic(there, 'job'), other)}
    assert last.keys() == {'department_id', 'scope', 'id', 'commit'}  # none where there is no such department


def _api_process(url, topic, pipe):
    """What one API process hears over its own connection; it answers `position`, or `continued` from another's."""
    async def serve():
        live.attach(asyncio.get_running_loop())
        live.listen(url)
        if live.sequence() == 0:  # until its connection is there (`invalidate` wakes every topic)
            await live.wait((topic,), live.version((topic,)), 30)
        assert live.sequence()
        pipe.send('ready')
        while asked := await asyncio.to_thread(pipe.recv):
            pipe.send(live.position(topic) if asked == 'position' else live.continued((topic,), asked))
        live.detach(asyncio.get_running_loop())
    asyncio.run(serve())


class Processes:
    """API processes beside each other, each with its own LISTEN connection."""
    def __init__(self, h):
        self.h, self.topic, self.open = h, h.seed['department_id'], []

    def start(self):
        here, there = multiprocessing.get_context('fork').Pipe()
        process = multiprocessing.get_context('fork').Process(target=_api_process, args=(self.h.settings.database_url, self.topic, there), daemon=True)
        process.start()
        self.open.append((process, here))
        assert here.poll(30) and here.recv() == 'ready'
        return here

    def close(self):
        for process, pipe in self.open:
            pipe.send(None)
            process.join(10)
            process.kill()

    def ask(self, pipe, what):
        """`position`, or the ids changed since one (None: not proven)."""
        pipe.send(what)
        assert pipe.poll(30)
        reply = pipe.recv()
        return reply if what == 'position' or reply is None else [c['id'] for c in reply]

    def until(self, pipe, place, idents):
        """A notification takes a moment."""
        for _ in range(3000):
            if (found := self.ask(pipe, place)) == idents:
                return
        raise AssertionError(found)

    def write(self, *idents, db=None):
        if db is None:
            with transaction(self.h.app.state.engine, write=True) as db:
                return self.write(*idents, db=db)
        for ident in idents:
            live.signal(db, self.topic, scope='availability', id=ident)


@pytest.fixture
def processes(h):
    made = Processes(h)
    yield made
    made.close()


ON_POSTGRES = pytest.mark.parametrize('h', ['postgresql'], indirect=True)


@ON_POSTGRES
def test_two_api_processes_name_the_same_changes(processes):
    p = processes
    first, second = p.start(), p.start()
    start = p.ask(first, 'position')
    assert p.ask(second, start) is None  # nothing heard by both yet
    p.write('first')
    p.write('a', 'b')
    p.until(first, start, ['first', 'a', 'b'])
    place = p.ask(first, 'position')
    p.write('c')
    p.write('d', 'e')
    p.until(first, place, ['c', 'd', 'e'])
    p.until(second, place, ['a', 'b', 'c', 'd', 'e'])  # the last commit both know, and all after it
    p.until(second, p.ask(first, 'position'), ['d', 'e'])


@ON_POSTGRES
def test_a_process_started_after_a_position_was_given_names_nothing(processes):
    p = processes
    first = p.start()
    start = p.ask(first, 'position')
    p.write('a')
    p.until(first, start, ['a'])
    place = p.ask(first, 'position')
    late = p.start()
    p.write('first there')
    p.write('b')
    p.until(first, place, ['first there', 'b'])
    p.until(late, p.ask(first, 'position'), ['b'])  # it has heard that one, and still not what `place` rests on
    assert p.ask(late, place) is None


@ON_POSTGRES
def test_a_process_whose_connection_was_lost_names_nothing_from_before(processes):
    p = processes
    pipe = p.start()
    start = p.ask(pipe, 'position')
    p.write('a')
    p.until(pipe, start, ['a'])
    place = p.ask(pipe, 'position')
    with transaction(p.h.app.state.engine, write=True) as db:
        lost = db.execute(text("""SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
            WHERE datname = current_database() AND query LIKE 'LISTEN %'""")).scalar()
    assert lost == 1
    p.write('missed')  # it connects again after a second
    p.until(pipe, place, None)
    deaf = p.ask(pipe, 'position')
    p.write('missed too')
    assert p.ask(pipe, deaf) is None
    for n in range(3000):  # until it hears again
        p.write(f'heard {n}')
        now = p.ask(pipe, 'position')
        p.write('last')
        if any(p.ask(pipe, now) for _ in range(20)):
            break
    assert p.ask(pipe, place) is None and p.ask(pipe, deaf) is None


@ON_POSTGRES
def test_a_commit_that_ends_last_is_named_last(processes):
    """Two transactions at once: the one that began first commits after the position was given. The number of a commit only
    says which one it is; its place is where PostgreSQL delivers it, for every process alike."""
    p = processes
    first, second = p.start(), p.start()
    start = p.ask(first, 'position')
    p.write('first')
    with Session(p.h.app.state.engine) as slow, Session(p.h.app.state.engine) as quick:
        p.write('slow', db=slow)
        p.write('quick', db=quick)
        began = [int(db.scalar(text('SELECT pg_current_xact_id()::text'))) for db in (slow, quick)]
        assert began[0] < began[1]
        quick.commit()
        p.until(first, start, ['first', 'quick'])
        place = p.ask(first, 'position')
        assert p.ask(first, place) == []
        slow.commit()
    p.until(first, place, ['slow'])
    p.until(second, place, ['quick', 'slow'])
    p.until(second, p.ask(first, 'position'), ['slow'])
