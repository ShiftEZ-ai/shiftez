"""Who hears what about an edit: its fields (the session, findings, coverage) go only to people who may read its rota; for
a rota kept private everybody else, whatever their role, hears that something changed and nothing more."""
import json
import queue
import threading
from uuid import uuid4

import httpx
import pytest

from apps.api import live
from .test_browser import TEST_PASSWORD, live_server  # noqa: F401
from .test_home import identity

EVERY_DATABASE = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
PLANNERS = ('second', 'approver', 'auditor')  # each reads every shared rota, and none a private one of somebody else


class Reader:
    """A signed-in person with the live stream open."""
    def __init__(self, origin, name):
        self.client, self.heard = httpx.Client(base_url=origin, headers={'origin': origin}, timeout=30), queue.Queue()
        assert self.client.post('/auth/login', json={'username': name, 'password': TEST_PASSWORD}).is_success
        self.client.headers['x-csrf-token'] = self.client.cookies['rota_csrf']
        threading.Thread(target=self.listen, daemon=True).start()
        self.heard.get(timeout=30)  # the first pulse: from here on nothing is missed

    def listen(self):
        with self.client.stream('GET', '/api/events', timeout=None) as reply:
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

    def rota(name, **access):
        made = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                                                             'base_publication_id': None, **access})['workspace']
        for day in (5, 6):  # nobody in them: only such an edit is announced with its fields
            made = h.shift(made, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00', people=[])['workspace']
        return made['id'], made['revision'], [row['id'] for row in h.get('coordinator', f"/api/workspaces/{made['id']}")['shifts']]

    def edits(ident, revision, sessions):
        """Every way such an edit is saved; what each person hears of it. A cancel is short enough for a PostgreSQL
        notice, which holds 8000 bytes."""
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
        carried[name] = [{*heard[reader]} == {'scope', 'id', *live.EDIT_FIELDS} for reader in PLANNERS]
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
    assert {*second.next(made['id'])} == {'scope', 'id', *live.EDIT_FIELDS}


def test_a_reader_never_gets_the_fields_of_a_change_that_does_not_say_shared():
    """A server of an earlier version sends them without that word."""
    fields = dict.fromkeys(live.EDIT_FIELDS, {'synthetic': True})
    bare = {'scope': 'workspace', 'id': 'rota'}
    assert live.changes_for_reader([{**bare, **fields}], 'reader') == [bare]
    assert live.changes_for_reader([{**bare, **fields, 'shared': True}], 'reader') == [{**bare, **fields}]


def test_an_unknown_rota_is_announced_by_its_id_alone(h):
    from apps.api.db import transaction
    from .test_live_scopes import _workspace_edit_result
    rota, result = _workspace_edit_result()
    with transaction(h.app.state.engine, write=True) as db:
        live.signal(db, h.seed['department_id'], scope='workspace', id=rota, **{key: result[key] for key in live.EDIT_FIELDS})
        assert db.info['_live_changes'] == [(h.seed['department_id'], {'scope': 'workspace', 'id': rota})]
