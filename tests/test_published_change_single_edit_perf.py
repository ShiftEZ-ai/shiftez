"""Parity, safety, concurrency, and query-bound tests for single publication.change edits (#5138)."""
import copy
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select, update
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api import snapshots
from apps.api.db import _is_write_sql, transaction
from apps.api.services import planning, planning_preparation, published_changes, swaps

from .test_bulk_published_duties_batched import supervised_type

POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)
both = pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)


def _sample_shift(**overrides):
    base = {
        'id': 'shift-a',
        'lineage_id': 'lineage-1',
        'revision': 1,
        'assignment_type_id': 'type-1',
        'type_revision': 2,
        'type_snapshot': {'id': 'type-1', 'name': 'Clinic', 'definition': {'requirements': [{'minimum': 1}]}},
        'location_id': 'loc-1',
        'start': '2026-10-05T06:00:00+00:00',
        'end': '2026-10-05T10:00:00+00:00',
        'cancelled': False,
        'locked': False,
        'attributes': {'tag': 'am', 'count': 1},
        'series_id': None,
        'service_ids': ['svc-b', 'svc-a'],
        'participants': [
            {
                'id': 'asgn-1',
                'person_id': 'person-1',
                'start': '2026-10-05T06:00:00+00:00',
                'end': '2026-10-05T10:00:00+00:00',
                'participation': 'staff',
                'overtime': False,
                'supervisor_person_id': None,
                'team_lead': False,
                'segments': [],
            },
            {
                'id': 'asgn-2',
                'person_id': 'person-2',
                'start': '2026-10-05T06:00:00+00:00',
                'end': '2026-10-05T10:00:00+00:00',
                'participation': 'trainee',
                'overtime': False,
                'supervisor_person_id': 'person-1',
                'team_lead': False,
                'segments': [{'start': '2026-10-05T06:00:00+00:00', 'end': '2026-10-05T08:00:00+00:00'}],
            },
        ],
    }
    base.update(overrides)
    return base


def test_same_semantic_shift_matches_semantic_content_across_edge_cases():
    a = _sample_shift()
    variants = [
        copy.deepcopy(a),
        # Ignored clone identity/revision fields
        _sample_shift(id='shift-b', lineage_id='other', revision=99),
        # Equivalent instants in different offset / datetime forms
        _sample_shift(
            start='2026-10-05T08:00:00+02:00',
            end=datetime(2026, 10, 5, 10, 0, tzinfo=UTC),
        ),
        # Different service_ids and participant ordering
        _sample_shift(service_ids=['svc-a', 'svc-b'], participants=list(reversed(copy.deepcopy(a['participants'])))),
        # Explicit vs omitted team_lead=False and empty segments
        _sample_shift(participants=[
            {k: v for k, v in a['participants'][0].items() if k not in ('team_lead', 'segments')},
            copy.deepcopy(a['participants'][1]),
        ]),
        # Changed scalar/attribute/type_snapshot values (including bool vs int and int vs float)
        _sample_shift(attributes={'tag': 'am', 'count': True}),
        _sample_shift(attributes={'tag': 'am', 'count': 1.0}),
        _sample_shift(attributes={'tag': 'pm', 'count': 1}),
        _sample_shift(type_snapshot={'id': 'type-1', 'name': 'Clinic', 'definition': {'requirements': [{'minimum': 2}]}}),
        _sample_shift(type_revision=3),
        _sample_shift(location_id='loc-2'),
        _sample_shift(cancelled=True),
        _sample_shift(locked=True),
        _sample_shift(series_id='series-1'),
        _sample_shift(service_ids=['svc-a']),
        _sample_shift(start='2026-10-05T07:00:00+00:00'),
        # Changed participant details
        _sample_shift(participants=[
            {**a['participants'][0], 'overtime': True},
            copy.deepcopy(a['participants'][1]),
        ]),
        _sample_shift(participants=[
            {**a['participants'][0], 'team_lead': True},
            copy.deepcopy(a['participants'][1]),
        ]),
        _sample_shift(participants=[
            copy.deepcopy(a['participants'][0]),
            {**a['participants'][1], 'supervisor_person_id': None},
        ]),
        _sample_shift(participants=[
            copy.deepcopy(a['participants'][0]),
            {**a['participants'][1], 'segments': [{'start': '2026-10-05T06:00:00+00:00', 'end': '2026-10-05T09:00:00+00:00'}]},
        ]),
        # Nested dict key order differences and tuple vs list equivalence in JSON
        _sample_shift(attributes={'count': 1, 'tag': 'am'}),
        _sample_shift(attributes={'tag': 'am', 'count': 1, 'nested': {'b': [1, 2], 'a': None}}),
    ]
    for b in variants:
        expected = swaps.semantic_content([a]) == swaps.semantic_content([b])
        assert swaps.same_semantic_shift(a, b) is expected, b
        assert swaps.same_semantic_shift(b, a) is expected, b

    with_list = _sample_shift(attributes={'nested': {'a': [1, 2], 'b': True}})
    with_tuple = _sample_shift(attributes={'nested': {'b': True, 'a': (1, 2)}})
    assert swaps.same_semantic_shift(with_list, with_tuple) is (
        swaps.semantic_content([with_list]) == swaps.semantic_content([with_tuple])
    )


def test_change_list_is_loaded_once_per_command_transaction(h):
    """Response helpers share one mutable ORM row instead of issuing duplicate SELECTs."""
    pub, shifts = _seed_published_rota(h, n_days=1)
    h.command('coordinator', 'publication.change', {
        'kind': 'cancel', 'shift_id': shifts[0]['id'], 'reason': 'Seed change list',
    }, target=pub, hydrate_validation=False)
    calls = []

    def counted(_conn, _cursor, statement, _parameters, _context, _many):
        if 'publication_change_lists' in statement and statement.lstrip().startswith('SELECT'):
            calls.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', counted)
    try:
        with transaction(h.app.state.engine) as db:
            first = published_changes.change_list(db, pub)
            second = published_changes.change_list(db, pub)
            assert first is second
            assert db.info['_published_change_cache'][pub] is first
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', counted)
    assert len(calls) == 1

    # ScalarSelect subqueries (used by taken_back) must never pollute the cache keys.
    with transaction(h.app.state.engine) as db:
        subquery = select(m.Publication.id).where(m.Publication.id == pub).scalar_subquery()
        found = published_changes.change_list(db, subquery)
        assert found is not None and found.publication_id == pub
        assert list(db.info['_published_change_cache'].keys()) == [pub]
        assert all(isinstance(key, str) for key in db.info['_published_change_cache'])


def test_change_list_cache_invalidates_on_savepoint_rollback(h):
    """Rolling back a savepoint discards cached change-list rows created or removed inside it."""
    pub, _shifts = _seed_published_rota(h, n_days=1)
    department_id = h.seed['department_id']
    coordinator_id = h.seed['identities']['coordinator']

    with transaction(h.app.state.engine, write=True) as db:
        publication = db.get(m.Publication, pub)
        assert published_changes.change_list(db, pub) is None

        # Cold creation inside a savepoint that rolls back must not leave a ghost row in cache.
        savepoint = db.begin_nested()
        hidden = m.Workspace(
            department_id=department_id,
            created_by=coordinator_id,
            last_edited_by=coordinator_id,
            name='Savepoint change workspace',
            starts_on=publication.starts_on,
            ends_on=publication.ends_on,
            status='draft',
            base_publication_id=pub,
        )
        db.add(hidden)
        db.flush()
        row = m.PublicationChangeList(
            department_id=department_id,
            publication_id=pub,
            workspace_id=hidden.id,
            changes=[],
        )
        db.add(row)
        db.flush()
        db.info.setdefault('_published_change_cache', {})[pub] = row
        assert published_changes.change_list(db, pub) is row
        savepoint.rollback()

        assert '_published_change_cache' not in db.info
        assert published_changes.change_list(db, pub) is None

        # Deleting a persisted change list inside a rolled-back savepoint restores it cleanly.
        live_ws = m.Workspace(
            department_id=department_id,
            created_by=coordinator_id,
            last_edited_by=coordinator_id,
            name='Outer change workspace',
            starts_on=publication.starts_on,
            ends_on=publication.ends_on,
            status='draft',
            base_publication_id=pub,
        )
        db.add(live_ws)
        db.flush()
        persisted = m.PublicationChangeList(
            department_id=department_id,
            publication_id=pub,
            workspace_id=live_ws.id,
            changes=[],
        )
        db.add(persisted)
        db.flush()
        assert published_changes.change_list(db, pub) is persisted

        delete_sp = db.begin_nested()
        db.execute(delete(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == pub))
        assert published_changes.change_list(db, pub) is None
        delete_sp.rollback()

        restored = published_changes.change_list(db, pub)
        assert restored is not None and restored.id == persisted.id


def test_department_older_problems_stop_reflects_same_transaction_toggle(h):
    """Toggling older_problems_stop in the same transaction or savepoint takes effect immediately."""
    department_id = h.seed['department_id']
    dept_table = m.Department.__table__

    with transaction(h.app.state.engine, write=True) as db:
        db.info['_request_parents'] = {}
        assert published_changes.department_older_problems_stop(db, department_id) is False

        department = db.get(m.Department, department_id)
        department.display_settings = {**(department.display_settings or {}), 'older_problems_stop': True}
        assert published_changes.department_older_problems_stop(db, department_id) is True
        db.flush()
        assert published_changes.department_older_problems_stop(db, department_id) is True

        db.execute(update(dept_table).where(dept_table.c.id == department_id).values(
            display_settings={**(department.display_settings or {}), 'older_problems_stop': False}))
        assert published_changes.department_older_problems_stop(db, department_id) is False

        savepoint = db.begin_nested()
        db.execute(update(dept_table).where(dept_table.c.id == department_id).values(
            display_settings={**(department.display_settings or {}), 'older_problems_stop': True}))
        assert published_changes.department_older_problems_stop(db, department_id) is True
        savepoint.rollback()
        assert published_changes.department_older_problems_stop(db, department_id) is False


def test_change_list_cache_invalidates_on_dml_and_orm_delete(h):
    """Core DML and ORM deletes invalidate the transaction-local change-list cache."""
    pub, shifts = _seed_published_rota(h, n_days=1)
    h.command('coordinator', 'publication.change', {
        'kind': 'cancel', 'shift_id': shifts[0]['id'], 'reason': 'Seed change list',
    }, target=pub, hydrate_validation=False)
    table = m.PublicationChangeList.__table__

    with transaction(h.app.state.engine, write=True) as db:
        loaded = published_changes.change_list(db, pub)
        assert loaded is not None
        department_id, workspace_id = loaded.department_id, loaded.workspace_id
        initial_revision = loaded.revision

        # Core UPDATE invalidates the cache and expires the loaded row's updated column.
        db.execute(update(table).where(table.c.publication_id == pub).values(revision=initial_revision + 5))
        updated = published_changes.change_list(db, pub)
        assert updated is not None and updated.revision == initial_revision + 5

        # ORM delete() statement (as used by planning._delete_draft_data) invalidates the cache.
        db.execute(delete(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == pub))
        assert published_changes.change_list(db, pub) is None

        # Re-insert and verify Core table delete() invalidation.
        recreated = m.PublicationChangeList(
            department_id=department_id, publication_id=pub, workspace_id=workspace_id, changes=[])
        db.add(recreated)
        db.flush()
        assert published_changes.change_list(db, pub) is recreated
        db.execute(delete(table).where(table.c.publication_id == pub))
        assert published_changes.change_list(db, pub) is None

        # Re-insert and verify ORM session.delete() invalidates both pre-flush and post-flush.
        orm_row = m.PublicationChangeList(
            department_id=department_id, publication_id=pub, workspace_id=workspace_id, changes=[])
        db.add(orm_row)
        db.flush()
        assert published_changes.change_list(db, pub) is orm_row
        db.delete(orm_row)
        assert published_changes.change_list(db, pub) is None
        db.flush()
        assert published_changes.change_list(db, pub) is None


def test_published_change_caches_clear_across_reused_session_commit_and_rollback(h):
    """A reused Session clears its change-list cache on commit() and rollback()."""
    pub, shifts = _seed_published_rota(h, n_days=2)
    department_id = h.seed['department_id']
    r1 = h.command('coordinator', 'publication.change', {
        'kind': 'cancel', 'shift_id': shifts[0]['id'], 'reason': 'First change',
    }, target=pub, hydrate_validation=False)

    with Session(h.app.state.engine, expire_on_commit=False) as session:
        assert len(published_changes.change_list(session, pub).changes) == 1
        assert published_changes.department_older_problems_stop(session, department_id) is False
        assert pub in session.info['_published_change_cache']
        session.commit()
        assert '_published_change_cache' not in session.info

        # Another writer updates both the change list and department older_problems_stop.
        h.command('coordinator', 'publication.change', {
            'kind': 'cancel', 'shift_id': shifts[1]['id'], 'reason': 'Second change',
        }, target=pub, revision=r1['workspace']['revision'], hydrate_validation=False)
        with transaction(h.app.state.engine, write=True) as writer:
            dept = writer.get(m.Department, department_id)
            dept.display_settings = {**(dept.display_settings or {}), 'older_problems_stop': True}

        assert len(published_changes.change_list(session, pub).changes) == 2
        assert published_changes.department_older_problems_stop(session, department_id) is True
        session.rollback()
        assert '_published_change_cache' not in session.info

        # Another writer deletes the change list and disables older_problems_stop.
        with transaction(h.app.state.engine, write=True) as writer:
            writer.execute(delete(m.PublicationChangeList).where(m.PublicationChangeList.publication_id == pub))
            dept = writer.get(m.Department, department_id)
            dept.display_settings = {**(dept.display_settings or {}), 'older_problems_stop': False}

        assert published_changes.change_list(session, pub) is None
        assert published_changes.department_older_problems_stop(session, department_id) is False


def _seed_published_rota(h, *, n_days=4):
    w = h.workspace(end='2026-10-18')
    people = h.seed['people']
    for d in range(n_days):
        day = f'2026-10-{5 + d:02d}'
        w = h.shift(w, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[people[d % 2]])['workspace']
    pub = h.publish(h.detail(w)['workspace'])['publication_id']
    shifts = h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts']
    return pub, shifts


@contextmanager
def _count_operations(engine, monkeypatch):
    counts = {'sql': 0, 'command_passes': 0, 'domain_snapshots': 0, 'workspace_shifts': 0, 'semantic_content': 0,
              'revision_reads': {}, 'scope_writes': [], 'snapshot_passes': {}}
    replay = updated = checking = None

    def on_sql(_conn, _cursor, statement, *_):
        nonlocal updated, checking
        counts['sql'] += 1
        if replay is None:
            return
        sql = statement.lstrip()
        if checking and _is_write_sql(sql):
            counts['scope_writes'].append(sql.split()[0])
        if sql.startswith('UPDATE publication_change_lists '):
            updated = True
        if sql.startswith('SELECT publication_change_lists.revision '):
            counts['revision_reads'][replay][int(updated)] += 1
            checking = updated

    event.listen(engine, 'before_cursor_execute', on_sql)
    orig_cmd = published_changes.command
    orig_compute = planning.command_compute
    orig_ds = snapshots._domain_snapshot
    orig_ws = snapshots.workspace_shifts
    orig_sc = swaps.semantic_content

    def wrap_cmd(db, *args, **kwargs):
        nonlocal replay, updated, checking
        counts['command_passes'] += 1
        state = db.info['_planning_preparation']
        replay = state['replay']
        counts['revision_reads'][replay] = [0, 0]  # before and after flushing the change-list edit
        updated = checking = False
        try:
            return orig_cmd(db, *args, **kwargs)
        finally:
            counts['snapshot_passes'][replay] = state['next_snapshot']
            replay = None

    def wrap_compute(db, kind, *args, **kwargs):
        nonlocal checking
        if kind == 'rota_check':
            checking = False  # the scope has been keyed and applied
        return orig_compute(db, kind, *args, **kwargs)

    def wrap_ds(*args, **kwargs):
        counts['domain_snapshots'] += 1
        return orig_ds(*args, **kwargs)

    def wrap_ws(*args, **kwargs):
        counts['workspace_shifts'] += 1
        return orig_ws(*args, **kwargs)

    def wrap_sc(*args, **kwargs):
        counts['semantic_content'] += 1
        return orig_sc(*args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(published_changes, 'command', wrap_cmd)
            patch.setattr(planning, 'command_compute', wrap_compute)
            patch.setattr(snapshots, '_domain_snapshot', wrap_ds)
            patch.setattr(snapshots, 'workspace_shifts', wrap_ws)
            patch.setattr(published_changes, 'workspace_shifts', wrap_ws)
            patch.setattr(swaps, 'semantic_content', wrap_sc)
            yield counts
    finally:
        event.remove(engine, 'before_cursor_execute', on_sql)


@both
def test_single_publication_change_bounds_passes_queries_and_preserves_parity(h, monkeypatch):
    pub, shifts = _seed_published_rota(h, n_days=4)
    _p0, _p1, p2 = h.seed['people'][:3]

    # 1. Cold start (replace): creates change list + hidden workspace, at most 2 passes (no wasted 2nd prep pass)
    with _count_operations(h.app.state.engine, monkeypatch) as cold:
        r1 = h.command('coordinator', 'publication.change', {
            'kind': 'replace', 'shift_id': shifts[0]['id'],
            'assignment_id': shifts[0]['participants'][0]['id'],
            'person_id': p2, 'reason': 'Cover shift 0',
        }, target=pub, hydrate_validation=False)
    assert cold['sql'] <= 150
    assert cold['command_passes'] == 2
    assert cold['revision_reads'] == {False: [0, 0], True: [0, 0]}
    assert cold['snapshot_passes'] == {False: 0, True: 0}
    assert cold['semantic_content'] == 0
    assert cold['workspace_shifts'] <= 2
    assert r1['change'] == r1['changes'][-1]
    assert 'urgent_route' in r1 and r1['change_diff']['base_publication_id'] == pub
    assert len(r1['change_diff']['sessions']) == 1
    rev = r1['workspace']['revision']

    # 2. Warm replace: 2 passes, prepared snapshot reused on replay (<=2 _domain_snapshot calls, 0 in replay), 0 semantic_content
    key = str(uuid4())
    with _count_operations(h.app.state.engine, monkeypatch) as warm_replace:
        r2 = h.command('coordinator', 'publication.change', {
            'kind': 'replace', 'shift_id': shifts[1]['id'],
            'assignment_id': shifts[1]['participants'][0]['id'],
            'person_id': p2, 'reason': 'Cover shift 1',
        }, target=pub, revision=rev, key=key, hydrate_validation=False)
    assert warm_replace['sql'] <= 150
    assert warm_replace['command_passes'] == 2
    assert warm_replace['domain_snapshots'] <= 2
    assert warm_replace['workspace_shifts'] <= 4
    assert warm_replace['semantic_content'] == 0
    assert r2['change'] == r2['changes'][-1]
    assert len(r2['change_diff']['sessions']) == 2
    # Idempotency replay returns the committed receipt identically
    assert h.command('coordinator', 'publication.change', {
        'kind': 'replace', 'shift_id': shifts[1]['id'],
        'assignment_id': shifts[1]['participants'][0]['id'],
        'person_id': p2, 'reason': 'Cover shift 1',
    }, target=pub, revision=rev, key=key, hydrate_validation=False) == r2
    rev = r2['workspace']['revision']

    # 3. Warm add
    with _count_operations(h.app.state.engine, monkeypatch) as warm_add:
        r3 = h.command('coordinator', 'publication.change', {
            'kind': 'add', 'shift_id': shifts[2]['id'],
            'person_id': p2, 'reason': 'Add extra cover',
        }, target=pub, revision=rev, hydrate_validation=False)
    assert warm_add['command_passes'] == 2
    assert warm_add['domain_snapshots'] <= 2
    assert warm_add['semantic_content'] == 0
    rev = r3['workspace']['revision']

    # 4. Warm absence (stages availability — must still be seen by validation)
    with _count_operations(h.app.state.engine, monkeypatch) as warm_absence:
        r4 = h.command('coordinator', 'publication.change', {
            'kind': 'absence', 'shift_id': shifts[3]['id'],
            'assignment_id': shifts[3]['participants'][0]['id'],
            'reason': 'Sick leave',
        }, target=pub, revision=rev, hydrate_validation=False)
    assert warm_absence['command_passes'] == 2
    assert warm_absence['domain_snapshots'] == 1
    assert warm_absence['semantic_content'] == 0
    rev = r4['workspace']['revision']

    # 5. Warm cancel + undo
    with _count_operations(h.app.state.engine, monkeypatch) as warm_cancel:
        r5 = h.command('coordinator', 'publication.change', {
            'kind': 'cancel', 'shift_id': shifts[2]['id'],
            'reason': 'Cancel session 2',
        }, target=pub, revision=rev, hydrate_validation=False)
    assert warm_cancel['command_passes'] == 2
    assert warm_cancel['domain_snapshots'] == 1
    rev = r5['workspace']['revision']

    with _count_operations(h.app.state.engine, monkeypatch) as warm_undo:
        r6 = h.command('coordinator', 'publication.change.undo', {
            'change_id': r5['change']['id'], 'reason': 'Restore session 2',
        }, target=pub, revision=rev, hydrate_validation=False)
    assert warm_undo['command_passes'] == 2
    assert warm_undo['domain_snapshots'] == 1
    assert warm_undo['semantic_content'] == 0
    for counts, before in ((warm_replace, 1), (warm_add, 1), (warm_absence, 0), (warm_cancel, 0)):
        assert counts['snapshot_passes'] == {False: before + 1, True: before + 1}
        assert counts['revision_reads'] == {False: [before, 1], True: [before, 1]}
        assert counts['scope_writes'] == []
    assert warm_undo['revision_reads'] == {False: [0, 2], True: [0, 2]}

    # Verify full parity against fresh review_payload, pending-changes, ChangeSet, and AuditEvent
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, r6['workspace']['id'])
        fresh_review = published_changes.review_payload(db, ws)
        assert len(fresh_review['change_diff']['sessions']) == 4
        assert db.scalar(select(m.AuditEvent.id).where(
            m.AuditEvent.action == 'publication.change', m.AuditEvent.target_id == pub).limit(1)) is not None
        assert db.scalar(select(m.ChangeSet.id).where(m.ChangeSet.workspace_id == ws.id).limit(1)) is not None
    pending_read = h.get('coordinator', f'/api/publications/{pub}/pending-changes')
    assert len([c for c in pending_read['changes'] if c['status'] == 'draft']) == 4


def test_publication_change_swap_move_supervise_and_safety_enforcement(h):
    # Activate mandatory 11h minimum rest clinical safety rule
    rest_rule = h.policy({'kind': 'min_rest', 'hours': 11}, {})
    assert rest_rule['status'] == 'active'
    # Supervised shift type with trainee + supervisor pairing
    sup_type = supervised_type(h)
    sup1, sup2 = h.seed['people'][0], h.seed['people'][1]
    h.command('credentialer', 'grant.bulk_create', {
        'person_ids': [sup1, sup2], 'capability_ids': [h.seed['supervisor_capability']],
        'starts_on': '2025-01-01', 'evidence': 'Synthetic supervisor grant', 'reason': 'Test',
    })
    trainee = h.command('admin', 'catalogue.create', {
        'catalogue': 'people', 'value': {'display_name': 'Synthetic Trainee'}, 'reason': 'Test',
    })['record']['id']
    h.command('admin', 'membership.bulk_create', {
        'person_ids': [trainee], 'category_id': h.seed['trainee_category'],
        'starts_on': '2025-01-01', 'reason': 'Test trainee',
    })
    h.command('credentialer', 'eligibility.bulk_create', {
        'person_ids': [trainee], 'service_ids': [h.seed['services'][0]],
        'starts_on': '2025-01-01', 'reason': 'Test trainee eligibility',
    })

    w = h.workspace(end='2026-10-18')
    # Seed two consecutive sessions that will test mandatory rest violation when assigned to the same person,
    # plus a supervised session for supervise/move/swap checks.
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T16:00:00+02:00', people=[sup1])['workspace']
    w = h.shift(w, '2026-10-05T20:00:00+02:00', '2026-10-06T04:00:00+02:00', people=[sup2])['workspace']
    w = h.command('coordinator', 'shift.create', {
        'workspace_id': w['id'], 'assignment_type_id': sup_type,
        'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
        'start': '2026-10-08T08:00:00+02:00', 'end': '2026-10-08T12:00:00+02:00', 'attributes': {},
        'participants': [
            {'person_id': sup1, 'start': '2026-10-08T08:00:00+02:00', 'end': '2026-10-08T12:00:00+02:00'},
            {'person_id': sup2, 'start': '2026-10-08T08:00:00+02:00', 'end': '2026-10-08T12:00:00+02:00'},
            {'person_id': trainee, 'start': '2026-10-08T08:00:00+02:00', 'end': '2026-10-08T12:00:00+02:00',
             'supervisor_person_id': sup1},
        ],
    }, w['id'], w['revision'])['workspace']
    pub = h.publish(h.detail(w)['workspace'])['publication_id']
    shifts = h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts']
    s_day, s_night, s_sup = shifts[0], shifts[1], shifts[2]

    # 1. Supervise change (re-pair trainee from sup1 to sup2)
    r1 = h.command('coordinator', 'publication.change', {
        'kind': 'supervise', 'shift_id': s_sup['id'],
        'person_id': trainee, 'supervisor_person_id': sup2, 'reason': 'Switch supervisor',
    }, target=pub)
    assert r1['validation']['valid'] is True
    rev = r1['workspace']['revision']

    # 2. Mandatory clinical safety rule (MIN_REST) MUST still fire on warm publication.change!
    # Assigning sup1 to the 20:00 night shift leaves only 4h rest after their 08:00-16:00 day shift.
    r2 = h.command('coordinator', 'publication.change', {
        'kind': 'replace', 'shift_id': s_night['id'],
        'assignment_id': s_night['participants'][0]['id'],
        'person_id': sup1, 'reason': 'Unsafe short rest cover',
    }, target=pub, revision=rev)
    rest_errors = [f for f in r2['validation']['findings']
                   if f['severity'] == 'error' and f['person_id'] == sup1 and f['code'] == 'MIN_REST']
    assert rest_errors, f"Mandatory MIN_REST finding missing: {r2['validation']['findings']}"
    assert r2['validation']['valid'] is False

    # 3. Swap between two shifts still works and enforces parity
    r3 = h.command('coordinator', 'publication.change.undo', {
        'change_id': r2['change']['id'], 'reason': 'Undo unsafe cover',
    }, target=pub, revision=r2['workspace']['revision'])
    assert r3['validation']['valid'] is True

    r4 = h.command('coordinator', 'publication.change', {
        'kind': 'swap', 'shift_id': s_day['id'], 'assignment_id': s_day['participants'][0]['id'],
        'target_shift_id': s_night['id'], 'target_assignment_id': s_night['participants'][0]['id'],
        'reason': 'Swap day and night',
    }, target=pub, revision=r3['workspace']['revision'])
    assert len(r4['change_diff']['sessions']) == 3

    # 4. Move person from one session to another
    r5 = h.command('coordinator', 'publication.change.undo', {
        'change_id': r4['change']['id'], 'reason': 'Undo swap',
    }, target=pub, revision=r4['workspace']['revision'])
    r6 = h.command('coordinator', 'publication.change', {
        'kind': 'move', 'shift_id': s_day['id'], 'assignment_id': s_day['participants'][0]['id'],
        'target_shift_id': s_night['id'], 'reason': 'Move to night session',
    }, target=pub, revision=r5['workspace']['revision'])
    assert len(r6['change_diff']['sessions']) == 3


@both
def test_prepared_snapshot_stamp_fails_closed_when_change_list_moves(h, monkeypatch):
    """Concurrent change-list revision bumps must invalidate preparation_stamp for amended workspaces."""
    pub, shifts = _seed_published_rota(h, n_days=2)
    p2 = h.seed['people'][2]
    r1 = h.command('coordinator', 'publication.change', {
        'kind': 'replace', 'shift_id': shifts[0]['id'],
        'assignment_id': shifts[0]['participants'][0]['id'],
        'person_id': p2, 'reason': 'Initial change',
    }, target=pub, hydrate_validation=False)
    ws_id = r1['workspace']['id']

    with transaction(h.app.state.engine, write=True) as db:
        ws = db.get(m.Workspace, ws_id)
        before_stamp = snapshots.preparation_stamp(db, ws)
        assert 'change_list_revision' in before_stamp
        row = published_changes.change_list(db, pub)
        row.revision += 1
        db.flush()
        after_stamp = snapshots.preparation_stamp(db, ws)
        assert after_stamp['change_list_revision'] == before_stamp['change_list_revision'] + 1
        assert after_stamp != before_stamp

    # Commit a change to the list alone between the rolled-back trial and the real writer.
    prepare = planning_preparation.prepare_then_replay

    def move_list(kind, *args, **kwargs):
        plan = prepare(kind, *args, **kwargs)
        with transaction(h.app.state.engine, write=True) as db:
            published_changes.change_list(db, pub).revision += 1
        return plan

    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', move_list)
    key = str(uuid4())
    reply = h.command('coordinator', 'publication.change', {
        'kind': 'cancel', 'shift_id': shifts[1]['id'], 'reason': 'Stale cancellation',
    }, target=pub, revision=r1['workspace']['revision'], key=key, status=409)
    assert reply['error']['code'] == 'STALE_INPUTS'
    assert h.committed('coordinator', key) is None
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, ws_id).revision == r1['workspace']['revision']
        row = published_changes.change_list(db, pub)
        assert row.revision == after_stamp['change_list_revision'] + 1
        assert [change['id'] for change in row.changes] == [r1['change']['id']]
