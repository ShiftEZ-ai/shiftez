"""Linked draft history in one cold staffing read."""
from collections import namedtuple
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import staffing
from packages.contracts.schemas import FillOptionsInput
from tests.clock_support import freeze_clock
from tests.rota_strategies import DEPARTMENT, ROTA, snapshot, uid
from tests.test_linked_quota_history import A, B, ZONE, week


class HistoryRead:
    """Return synthetic rows for the real key, history and preparation queries."""

    def __init__(self, case):
        self.actor = Actor(uid('planner'), DEPARTMENT, uid('org'), 'Planner', frozenset({'coordinator'}), None, '')
        self.workspace = week(18, ROTA, None if case == 'unlinked' else B)
        self.workspace.revision = 3
        self.parent, self.ancestor = week(11, B, A), week(4, A, None)
        if case == 'competing':
            self.ancestor.issued_zone = ZONE
        if case == 'archived':
            self.parent.archived_at = datetime(2026, 10, 17, tzinfo=UTC)
        self.rows = [] if case == 'missing' else [self.parent, self.ancestor]
        self.info = {'rota_organisation_id': self.actor.organisation_id, 'workspace_actor': self.actor}
        self.department = SimpleNamespace(id=DEPARTMENT, organisation_id=self.actor.organisation_id,
                                          revision=4, catalogue_revision=5, generation_defaults={})
        self.org = SimpleNamespace(id=self.actor.organisation_id, revision=6, input_revision=7,
                                   availability_revision=8, timezone=ZONE)
        self.new, self.dirty, self.deleted = [], [], []
        self.options = {'isolation_level': 'REPEATABLE READ', 'postgresql_readonly': True}
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'), info={},
                                    get_execution_options=lambda: self.options)
        self.tx = object()
        self.history = []

    def get_transaction(self):
        return self.tx

    def in_nested_transaction(self):
        return False

    def get_bind(self):
        return self.bind

    connection = get_bind

    def get(self, cls, key, **kwargs):
        row = {m.Workspace: self.workspace, m.Organisation: self.org, m.Department: self.department}[cls]
        assert key == row.id
        return row

    def scalar(self, query):
        assert query.column_descriptions[0]["entity"] is m.Event
        return None

    def execute(self, query):
        columns = query.selected_columns.keys()
        if 'issued_zone' in columns:
            self.history.append('history')
            return self.rows
        if 'k' in columns:
            return [('o', '6', '7', '8', ZONE), ('d', DEPARTMENT, '4', '5', None)]
        if 'catalogue_revision' in columns:
            return [namedtuple('Revision', 'id revision catalogue_revision')(DEPARTMENT, 4, 5)]
        assert len(columns) == 2 and columns[0] == 'id'
        self.history.append('issued')
        return SimpleNamespace(all=lambda: [(A, datetime(2026, 10, 11, 6, tzinfo=UTC))])


@pytest.mark.unit
@pytest.mark.parametrize('case', ['linked', 'competing', 'unlinked', 'missing', 'archived'])
def test_cold_fill_stamp_and_candidate_parity(monkeypatch, case):
    freeze_clock(monkeypatch)
    monkeypatch.setattr(staffing, '_engine_refs', lambda db: (lambda: db, lambda: db))
    monkeypatch.setattr(staffing, '_STAFFING_INDEX_CACHE', {})
    stamps = []

    def gather(db, workspace, *, cache_preview_base, include_manifest_sources, **kwargs):
        assert cache_preview_base and not include_manifest_sources
        data = snapshot({'zone': ZONE, 'first': '2026-10-18', 'people': 2, 'duties': [[0, 'day']],
                         'rules': [], 'leave': [], 'cover': {'day': [1, 1]}, 'placed': []})
        # Model the independent quota read. Missing and archived sources
        # have the same empty stamp hint. Only missing sources enter this set.
        missing = set()
        hint = snapshots.context_draft_hint(db, workspace, missing=missing)
        assert missing == ({ROTA} if case == 'missing' else set())
        data.update(snapshots._quota_context_hint(hint, None))
        snapshots._store_preview_edit_base_from_snapshot(
            db, workspace, data, [], shared_inputs={}, base_read_quality={}, events=[],
            window_derived=None, applied_population=None, **kwargs)
        return data

    monkeypatch.setattr(snapshots, '_gather_snapshot', gather)
    monkeypatch.setattr(snapshots, '_preview_edit_base_key', lambda db, w, stamp: stamps.append(stamp))
    value = FillOptionsInput(workspace_id=ROTA, expected_revision=3, shift_id=uid('d0'))
    fresh = HistoryRead(case)
    fresh.options['isolation_level'] = 'READ COMMITTED'
    expected = staffing.fill_options(fresh, fresh.actor, value)
    current = HistoryRead(case)
    actual = staffing.fill_options(current, current.actor, value)
    assert actual == expected and actual['assignment_stamp'] and len(actual['candidates']) == 2
    assert len(stamps) == 2 and stamps[0] == stamps[1]
    one = [] if case == 'unlinked' else ['history', 'issued'] if case == 'competing' else ['history']
    assert fresh.history == one * 5
    assert current.history == one * 2
    queued = HistoryRead(case)
    assert staffing.fill_options(queued, queued.actor, value, expected_source='synthetic') == expected
    assert queued.history == one * 5


@pytest.mark.unit
def test_history_reader_expires_with_the_authorised_snapshot():
    db = HistoryRead('linked')
    draft, actor = db.workspace, db.actor
    hint = snapshots.context_draft_hint(db, draft)
    read = staffing._fill_context_reader(db, actor, draft, hint)
    assert read(db, draft) == hint and hint['context_draft']['history'][0]['id'] == A
    assert read(db, db.parent) is None
    assert read(HistoryRead('linked'), draft) is None
    db.info['rota_organisation_id'] = uid('other')
    assert read(db, draft) is None
    db.info['rota_organisation_id'] = actor.organisation_id
    db.info.pop('workspace_actor')
    assert read(db, draft) is None
    db.info['workspace_actor'] = actor
    db.info['workspace_shared_only'] = True
    assert read(db, draft) is None
    db.info.pop('workspace_shared_only')
    db.bind.info['rota_write'] = {}
    assert read(db, draft) is None
    db.bind.info.clear()
    db.tx = object()
    db.ancestor.content_revision += 1
    assert read(db, draft) is None
    assert snapshots.context_draft_hint(db, draft) != hint
    db.options['postgresql_readonly'] = False
    assert staffing._fill_context_reader(db, actor, draft, hint) is None
    db.bind.dialect.name = 'sqlite'
    db.options['postgresql_readonly'] = True
    assert staffing._fill_context_reader(db, actor, draft, hint) is None


@pytest.mark.postgres
def test_fill_route_reads_history_twice_and_rechecks_authority(pg, monkeypatch):
    from tests.governance_support import identity
    from tests.test_linked_quota_receipts import assign, chain
    from tests.test_participation_segments import at

    first, _, third = chain(pg, 21)
    target = pg.shift(third, at('08:00', '2026-10-20'), at('12:00', '2026-10-20'), people=[])
    payload = {'workspace_id': third['id'], 'shift_id': target['shift_id'],
               'expected_revision': target['workspace']['revision']}
    planner = identity(pg, 'linked-planner', ['coordinator'])
    client = pg.client('linked-planner')
    engine = pg.app.state.engine
    freeze_clock(monkeypatch)

    def fill(count, status=200):
        history = []

        def record(conn, cursor, statement, parameters, context, executemany):
            if 'draft_history' in statement:
                history.append(conn.get_transaction())

        event.listen(engine, 'before_cursor_execute', record)
        try:
            reply = client.post('/api/planner/fill-options', json=payload)
        finally:
            event.remove(engine, 'before_cursor_execute', record)
        assert reply.status_code == status, reply.text
        assert len(history) == count
        if count:
            assert history[0] is not None and all(tx is history[0] for tx in history)
        return reply.json()

    with monkeypatch.context() as fresh:
        fresh.setattr(staffing, '_STAFFING_INDEX_CACHE', {})
        fresh.setattr(staffing, '_fill_context_reader', lambda *_: None)
        expected = fill(5)
    actual = fill(2)
    assert actual == expected == fill(1)
    assert actual['assignment_stamp'] and actual['candidates']
    assign(pg, first, '2026-10-06')
    changed = fill(2)
    assert changed['assignment_stamp'] != actual['assignment_stamp']
    assert changed['source_fingerprint'] != actual['source_fingerprint']
    with transaction(engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == planner)).revoked = True
    assert fill(0, 403)['error']['code'] == 'FORBIDDEN'
