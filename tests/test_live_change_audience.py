"""Who hears what about an edit: its fields (the session, findings, coverage) go only to people who may read its rota; for
a rota kept private everybody else, whatever their role, hears that something changed and nothing more."""
import json
import queue
import threading
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.api import live
from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services.workspace_access import append_access
from apps.worker.main import process_one
from packages.contracts.schemas import FIX_LIST_WIRE
from .api_command_cases import CASES
from .api_command_sweep import request_body
from .test_agent_oauth import enable, tokens_for
from .test_be18_command_latency import worker_up
from .test_browser import TEST_PASSWORD, live_server  # noqa: F401
from .test_home import identity
from .test_live_scopes import _workspace_edit_result

EVERY_DATABASE = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
PLANNERS = ('second', 'approver', 'auditor')  # each reads every shared rota, and none a private one of somebody else


def needing_nobody(h):
    """A kind of session whose empty places are no finding, so that its edit fits PostgreSQL's notice of 8000 bytes."""
    return h.configure('assignment_types', {'name': 'Needs nobody', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 2}]}})['record']['id']


class Reader:
    """A signed-in person with the live stream open."""
    def __init__(self, origin, name, headers=None):
        self.headers = headers
        self.client, self.heard = httpx.Client(base_url=origin, headers={'origin': origin}, timeout=30), queue.Queue()
        assert self.client.post('/auth/login', json={'username': name, 'password': TEST_PASSWORD}).is_success
        self.client.headers['x-csrf-token'] = self.client.cookies['rota_csrf']
        threading.Thread(target=self.listen, daemon=True).start()
        assert self.heard.get(timeout=30) == [], 'a stream that opens is told of no earlier change'  # from here on, of each

    def listen(self):
        with self.client.stream('GET', '/api/events', params=[FIX_LIST_WIRE], timeout=None, headers=self.headers) as reply:
            for line in reply.iter_lines():
                if line.startswith('data: ') and '"changes"' in line:
                    self.heard.put(json.loads(line[6:])['changes'] or [])

    def next(self, rota):
        """What the next change of this rota says to this person (a bulk save names no rota)."""
        while True:
            for change in self.heard.get(timeout=30):
                if change['scope'] == 'workspace' and change['id'] in {rota, None}:
                    return change

    def saves(self, kind, payload, target, revision):
        reply = self.client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
            'kind': kind, 'payload': payload, 'target_id': target, 'expected_revision': revision})
        assert reply.status_code == 200, reply.text
        return reply.json()


@EVERY_DATABASE
def test_an_edit_of_a_private_rota_says_only_that_it_changed(live_server, h):
    identity(h, 'second', ['coordinator'])
    kind = needing_nobody(h)

    def rota(name, **access):
        made = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                                                             'base_publication_id': None, **access})['workspace']
        for day in (5, 6):  # nobody in them: only such an edit is announced with its fields
            made = h.shift(made, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00', people=[], typ=kind)['workspace']
        return made['id'], made['revision'], [row['id'] for row in h.get('coordinator', f"/api/workspaces/{made['id']}")['shifts']]

    def edits(ident, revision, sessions):
        """Every way such an edit is saved; what each person hears of it."""
        cancel = {'workspace_id': ident, 'action': 'cancel', 'reason': 'Synthetic'}
        for name, kind, payload, target in (
                ('single', 'shift.action', {**cancel, 'shift_ids': sessions[:1]}, None),
                ('undo', 'workspace.undo', {'reason': 'Synthetic'}, ident),
                ('redo', 'workspace.redo', {'reason': 'Synthetic'}, ident),
                ('bulk', 'bulk.apply', {'reason': 'Synthetic', 'item_kind': 'shift.action', 'items': [
                    {'payload': {**cancel, 'shift_ids': sessions[1:]}, 'expected_revision': None}]}, None)):
            if name == 'bulk':
                payload['items'][0]['expected_revision'] = revision
            revision = owner.saves(kind, payload, target, None if name == 'bulk' else revision)['workspace']['revision']
            yield name, {reader: who.next(ident) for reader, who in readers.items()}

    private, shared = rota('Private plan', visibility='private', purpose='sandbox'), rota('Shared plan')
    readers = {name: Reader(live_server, name) for name in ('coordinator', *PLANNERS, 'staff')}  # (after the set-up: not heard)
    owner = readers['coordinator']
    assert [readers[name].client.get(f'/api/workspaces/{private[0]}').status_code for name in PLANNERS] == [404] * 3
    for name, heard in edits(*private):
        assert heard.pop('coordinator').keys() == {'scope', 'id', 'command'}, name
        assert heard == dict.fromkeys((*PLANNERS, 'staff'), {'scope': 'workspace', 'id': None if name == 'bulk' else private[0]}), name

    carried = {}
    for name, heard in edits(*shared):
        assert heard['staff'].keys() == {'scope', 'id'}, name
        carried[name] = [{*heard[reader]} == {'scope', 'id', *live.ROTA_FIELDS} for reader in PLANNERS]
    assert carried['redo'] == [True] * 3, 'the edit is not announced with its fields: this test would prove nothing'


@EVERY_DATABASE
def test_an_edit_after_sharing_is_announced_whole(live_server, h):
    identity(h, 'second', ['coordinator'])
    made = h.command('coordinator', 'workspace.create', {'name': 'Plan', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                                                         'base_publication_id': None, 'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    made = h.shift(made, people=[])['workspace']
    [session] = h.get('coordinator', f"/api/workspaces/{made['id']}")['shifts']
    owner, second = Reader(live_server, 'coordinator'), Reader(live_server, 'second')
    made = owner.saves('workspace.share', {'reason': 'Synthetic'}, made['id'], made['revision'])['workspace']
    assert second.next(made['id']) == {'scope': 'workspace', 'id': made['id']}
    owner.saves('shift.action', {'workspace_id': made['id'], 'action': 'cancel', 'reason': 'Synthetic', 'shift_ids': [session['id']]},
                None, made['revision'])
    assert {*second.next(made['id'])} == {'scope', 'id', *live.ROTA_FIELDS}


def test_a_reader_never_gets_the_fields_of_a_change_that_does_not_say_shared():
    """A server of an earlier version sends them without that word."""
    fields = dict.fromkeys(live.ROTA_FIELDS, {'synthetic': True})
    bare = {'scope': 'workspace', 'id': 'rota'}
    assert live.changes_for_reader([{**bare, **fields}], 'reader') == [bare]
    assert live.changes_for_reader([{**bare, **fields, 'shared': True}], 'reader') == [{**bare, **fields}]


def test_an_unknown_rota_is_announced_by_its_id_alone(h):
    rota, result = _workspace_edit_result()
    with transaction(h.app.state.engine, write=True) as db:
        live.signal(db, h.seed['department_id'], scope='workspace', id=rota, **{key: result[key] for key in live.EDIT_FIELDS})
        assert db.info['_live_changes'] == [(h.seed['department_id'], {'scope': 'workspace', 'id': rota})]


def set_access(h, db, rota, visibility):
    actor = authenticate(db, h.client('coordinator').cookies.get('rota_session'), settings=h.settings)
    append_access(db, actor, db.get(m.Workspace, rota), visibility, 'sandbox', 'Synthetic')


def cancelled(rota, session):
    return 'shift.action', {'workspace_id': rota['id'], 'action': 'cancel', 'reason': 'Synthetic', 'shift_ids': [session]}, None


def unstaffed(h, sessions):
    kind, rota = needing_nobody(h), h.workspace('Synthetic plan')
    for day in range(sessions):
        rota = h.shift(rota, f'2026-10-0{4 + day}T08:00:00+02:00', f'2026-10-0{4 + day}T12:00:00+02:00', people=[], typ=kind)['workspace']
    return rota, [row['id'] for row in h.get('coordinator', f"/api/workspaces/{rota['id']}")['shifts']]


@EVERY_DATABASE
def test_a_rota_made_private_tells_neither_an_open_stream_nor_a_new_one(live_server, h):
    """What was announced before stays in the server's history: nobody who connects again is sent it."""
    identity(h, 'second', ['coordinator'])
    rota, sessions = unstaffed(h, 2)
    owner, second = Reader(live_server, 'coordinator'), Reader(live_server, 'second')
    revision = owner.saves(*cancelled(rota, sessions[0]), rota['revision'])['workspace']['revision']
    assert second.next(rota['id']).keys() == {'scope', 'id', *live.ROTA_FIELDS}
    with transaction(h.app.state.engine, write=True) as db:
        set_access(h, db, rota['id'], 'private')
    again = Reader(live_server, 'second', {'last-event-id': '1'})
    owner.saves(*cancelled(rota, sessions[1]), revision)
    assert [reader.next(rota['id']) for reader in (second, again)] == [{'scope': 'workspace', 'id': rota['id']}] * 2


@EVERY_DATABASE
def test_a_role_withdrawn_while_the_stream_is_open_ends_the_details(live_server, h):
    person = identity(h, 'second', ['coordinator', 'staff'])
    rota, sessions = unstaffed(h, 3)
    owner, second = Reader(live_server, 'coordinator'), Reader(live_server, 'second')
    revision = owner.saves(*cancelled(rota, sessions[0]), rota['revision'])['workspace']['revision']
    assert second.next(rota['id']).keys() == {'scope', 'id', *live.ROTA_FIELDS}
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(m.RoleBinding.__table__.delete().where(m.RoleBinding.identity_id == person, m.RoleBinding.role == 'coordinator'))
    revision = owner.saves(*cancelled(rota, sessions[1]), revision)['workspace']['revision']
    assert second.heard.get(timeout=30) == []  # another audience from here on: read again, with nothing named
    owner.saves(*cancelled(rota, sessions[2]), revision)
    assert second.next(rota['id']) == {'scope': 'workspace', 'id': rota['id']}


def test_an_agent_token_opens_no_live_update(h, tmp_path):
    enable(h, tmp_path)
    token = tokens_for(h)['access_token']
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        for path in ('/api/events', '/api/pulse'):
            assert client.get(path, headers={'authorization': f'Bearer {token}'}).status_code == 401, path


@pytest.fixture
def announced(monkeypatch):
    """Every change this process makes for the live stream, commands and worker alike."""
    found, make = [], live._change

    def keep(*args, **fields):
        found.append(make(*args, **fields))
        return found[-1]
    monkeypatch.setattr(live, '_change', keep)
    return found


def with_details(announced, rota):
    return [change for change in announced if change and change['scope'] == 'workspace' and change['id'] == rota and
            change.keys() & {*live.ROTA_FIELDS, 'shared'}]


@EVERY_DATABASE
def test_access_changed_beside_an_edit_counts_as_it_is_left(h, announced):
    rota, result = h.workspace()['id'], _workspace_edit_result()[1]
    result['workspace']['id'] = rota

    def edits(db):
        announced.clear()
        live.signal(db, h.seed['department_id'], scope='workspace', id=rota, **{key: result[key] for key in live.EDIT_FIELDS})
        return bool(with_details(announced, rota))
    with transaction(h.app.state.engine, write=True) as db:
        assert edits(db)
        set_access(h, db, rota, 'private')
        assert not edits(db)
    with transaction(h.app.state.engine, write=True) as db:
        assert not edits(db)
        set_access(h, db, rota, 'shared')
        assert edits(db)


@pytest.mark.parametrize('name,private', [
    *((name, private) for name in ('shift.create', 'shift.action', 'shift.update', 'draft.move', 'generation.apply', 'series.expand',
                                   'workspace.reconcile_closures') for private in (False, True)),
    ('workspace.merge.apply', False)])  # drafts are merged into a shared rota only
def test_no_command_and_no_worker_details_an_edit_of_a_private_rota(h, announced, monkeypatch, name, private):
    """The same edit of a shared rota does say its details, once: a merge is applied by the worker, which names the rota only."""
    change = CASES[name](h, name)
    rota = change.payload.get('workspace_id') or change.target
    worker_up(h)  # the check of an edit that only seats people runs there
    if private:
        with transaction(h.app.state.engine, write=True) as db:
            set_access(h, db, rota, 'private')
    fields = live._workspace_edit_fields

    def nobody_seated(result):  # people in a session keep its details back too: here only the rota's access may
        delta = result.get('delta') if isinstance(result, dict) else None
        return fields({**result, 'delta': {**delta, 'shifts': [{**row, 'participants': []} for row in delta['shifts']]}} if delta else result)
    monkeypatch.setattr(live, '_workspace_edit_fields', nobody_seated)
    announced.clear()
    reply = h.client(change.role).post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=request_body(name, change))
    assert reply.status_code == 200, reply.text
    while process_one(h.app.state.engine):
        pass
    assert any(row and row['scope'] == 'workspace' and row['id'] == rota for row in announced)
    assert bool(with_details(announced, rota)) is (not private and name != 'workspace.merge.apply')
