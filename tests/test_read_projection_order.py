"""Read projections keep their original source and observation through the end of a response."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import FrozenInstanceError
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.dialects import postgresql, sqlite

from apps.api import models as m
from apps.api.db import (OrganisationContextError, PreparedJson, RequestDatabase, encode_json, organisation_engine,
                         request_database, transaction)
from apps.api.services import read_projections as reads
from packages.contracts import schemas


@pytest.mark.parametrize('observed', [False, True])
@pytest.mark.parametrize('change', ['committed', 'during', 'unchanged', 'replaced', 'deleted'])
def test_deferred_write_plan(observed, change):
    """Compile the actual store against synthetic observations. Real transaction tests cover the locks below."""
    db, _ = _deferred_plan(observed, change)
    assert refresh(db, ['w']) == {'w': {'label': 'computed'}}
    skipped = change in ('committed', 'during', 'replaced') or (observed and change == 'deleted')
    assert db.info.get('read_projection_store_skipped', False) == skipped


def _reader(observed, dialect):
    db = MagicMock(info={}, new=(), dirty=(), deleted=())
    engine = db.get_bind.return_value.engine
    engine.dialect.name = dialect
    engine.get_execution_options.return_value = {'rota_write_settings': SimpleNamespace(command_lock_timeout_ms=50)}
    connection = engine.connect.return_value.__enter__.return_value
    connection.info = {}
    connection.dialect.name = dialect
    db.connection.return_value.info = {}
    previous = [('w', 'old', {'name': 'old'})] if observed else []
    db.execute.side_effect = lambda statement: (
        [('w', 'org', 7, *(previous[0] if previous else (None, None, None)))]
        if 'input_revision' in str(statement) else previous)
    return db, connection


def _deferred_plan(observed, change):
    db, connection = _reader(observed, 'postgresql')
    with deferred() as queue:
        result = reads.cached(db, ['w'], 'home', {'w': 'computed'}, lambda _: {'label': 'synthetic'})
    result['w']['label'] = 'decorated'
    [store] = queue
    current = change == 'replaced' or (change == 'unchanged' and observed)
    connection.scalar.return_value = change != 'during'
    connection.scalars.return_value = ['w'] if current else []
    observed_source = [('w', 'org', 8 if change == 'committed' else 7)]
    connection.execute.side_effect = lambda statement, *args: (
        observed_source if 'input_revision' in str(statement) else MagicMock(rowcount=int(change != 'replaced')))
    store()
    writes = [call.args[0].compile(dialect=postgresql.dialect()) for call in connection.execute.call_args_list if call.args[0].is_dml]
    if change in ('committed', 'during') or (observed and change == 'deleted'):
        assert not writes, [write.string for write in writes]
    else:
        [write] = writes
        assert {'label': 'synthetic'} in write.params.values()
        if observed:
            assert 'UPDATE workspace_read_projections' in write.string
            assert 'IS NOT DISTINCT FROM' in write.string and 'old' in write.params.values()
        else:
            assert 'INSERT INTO workspace_read_projections' in write.string and 'DO NOTHING' in write.string
    return db, connection


def test_deferred_connection_rebinds_before_checking_the_source():
    _, connection = _deferred_plan(False, 'unchanged')
    lock = connection.scalar.call_args.args[0].compile(dialect=postgresql.dialect())
    assert 'pg_try_advisory_xact_lock_shared' in lock.string
    assert reads._projection_key('org') in lock.params.values()
    assert connection.execution_options.call_args.kwargs['isolation_level'] == 'READ COMMITTED'
    actions = [call for call in connection.method_calls if call[0] in ('execute', 'scalar')]
    _, bind, acquire, check, write = actions
    assert 'set_config' in str(bind.args[0]) and bind.args[1].get('value') == 'org'
    assert 'pg_try_advisory_xact_lock_shared' in str(acquire.args[0])
    assert 'input_revision' in str(check.args[0]) and write.args[0].is_insert


def test_only_complete_stamps_can_be_reused():
    stamp = reads.ordered_stamp('current')
    assert reads.ordered_stamp(stamp) == stamp and len(stamp) <= 64
    for legacy in [None, 'current', '"abcd"', 'a' * 64, stamp[:-1], stamp + '\n', stamp[:-2] + 'x"']:
        assert not reads._ordered(legacy)


@pytest.mark.parametrize('dialect', [sqlite.dialect(), postgresql.dialect()])
def test_lookup_precedes_build_and_cannot_upgrade_a_prepared_value(dialect):
    from apps.api.services.workspace_access import _workspace_graph_criteria

    db, _ = _reader(True, dialect.name)
    db.info['rota_organisation_id'] = 'org'

    def build(wid, stale):
        assert stale is None
        [lookup] = db.execute.call_args_list
        query = lookup.args[0].options(*_workspace_graph_criteria('synthetic', False))
        compiled = query.compile(dialect=dialect)
        assert 'input_revision' in compiled.string and 'LEFT OUTER JOIN' in compiled.string
        assert 'workspace_access_versions.visibility' in compiled.string and 'org' in compiled.params.values()
        return {'workspace': wid}

    assert reads.cached(db, ['w'], 'publication_coverage', {'w': 'old'}, build, reuse=True,
                        source_revision=6) == {'w': {'workspace': 'w'}}
    db.get_bind.assert_not_called()
    db.connection.return_value.execute.assert_not_called()


# Database cases use the same disposal boundary and callback as the HTTP middleware.
BACKENDS = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]
C = m.WorkspaceReadProjection
AUDIENCE = 'synthetic-order'


@contextmanager
def deferred():
    queued = []
    token = request_database.set(RequestDatabase(lambda fn, *a, **kw: queued.append(partial(fn, *a, **kw))))
    try:
        yield queued
    finally:
        request_database.reset(token)


def test_deferred_rule_maps_bind_one_immutable_snapshot_per_workspace():
    import psycopg
    from psycopg.adapt import PyFormat
    from psycopg.types.json import Json
    from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg

    dialect = PGDialect_psycopg(dbapi=psycopg, json_serializer=encode_json)
    dumper = dialect._psycopg_adapters_map.get_dumper(Json, PyFormat.TEXT)(Json)
    bind = C.__table__.c.value.type.dialect_impl(dialect).bind_processor(dialect)
    db, connection = _reader(True, 'postgresql')
    db.info['rota_organisation_id'] = 'org'
    rule = {'adjusted': {'by': 'actor', 'note': 'Zoë “مرحباً”'}, 'line_people': {'a': [[0, 1]]}}
    marker = {'by': 'actor'}
    values = {'refresh': {'rules': [rule], 'markers': [marker]},
              'new': {'rules': [], 'markers': [], 'note': '{"by_name":"text"}'}}
    expected = {wid: dumper.dump(bind(value)) for wid, value in values.items()}
    stamps = dict.fromkeys(values, 'next')
    with deferred() as queue:
        reads._store(db, reads.CANONICAL_AUDIENCE, 'rule_map', values, stamps, {'refresh': None}, source=('org', 7))
    [store] = queue
    rule['adjusted']['by_name'] = 'Visible only to this viewer'
    rule['line_people']['a'][0].append(2)
    marker['by_name'] = None
    values.clear()
    stamps.clear()
    snapshots = store.args[3]
    assert snapshots.keys() == expected.keys()
    assert store.keywords == {'source': ('org', 7), 'deferred': True}
    for wid, snapshot in snapshots.items():
        text = encode_json(snapshot)
        assert text.encode() == expected[wid]
        assert encode_json(snapshot) is text
        with pytest.raises(FrozenInstanceError):
            snapshot.text = 'null'

    connection.scalar.return_value = True
    connection.scalars.return_value = ['refresh']
    connection.execute.side_effect = lambda stmt, *args: (
        [(wid, 'org', 7) for wid in expected] if 'input_revision' in str(stmt) else MagicMock(rowcount=1))
    assert store()
    update, insert = (call.args[0].compile(dialect=dialect) for call in connection.execute.call_args_list
                      if call.args[0].is_dml)
    assert 'IS NOT DISTINCT FROM' in update.string and 'DO NOTHING' in insert.string
    for statement, wid in [(update, 'refresh'), (insert, 'new')]:
        assert wid in statement.params.values() and 'next' in statement.params.values()
        [key] = [key for key, value in statement.params.items() if value is snapshots[wid]]
        assert dumper.dump(statement._bind_processors[key](statement.params[key])) == expected[wid]


def test_deferred_rule_map_never_trusts_prepared_text():
    db, _ = _reader(False, 'postgresql')
    value = PreparedJson({'rules': [], 'markers': []}, text='{"by_name":"not canonical"}')
    with deferred() as queue:
        reads._store(db, reads.CANONICAL_AUDIENCE, 'rule_map', {'w': value}, {'w': 'new'}, None, source=('org', 7))
    [store] = queue
    assert encode_json(store.args[3]['w']) == encode_json(dict(value))
    with deferred() as queue:
        reads._store(db, reads.CANONICAL_AUDIENCE, 'rule_map', {'w': value.text}, {'w': 'new'}, None, source=('org', 7))
    assert db.info['read_projection_store_skipped'] and not queue


@pytest.mark.parametrize('invalid', [{'settings': {'within': 1}}, {'ranked_turns': {'decision': {}, 'pools': []}},
                                    {'not_json': object()}])
def test_invalid_canonical_map_skips_the_whole_deferred_batch(monkeypatch, invalid):
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', False)
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', False)
    db, _ = _reader(False, 'postgresql')
    values = {'one': {'rules': []}, 'two': {'rules': [invalid]}}
    with deferred() as queue:
        reads._store(db, reads.CANONICAL_AUDIENCE, 'rule_map', values, dict.fromkeys(values, 'new'), None,
                     source=('org', 7))
    assert db.info['read_projection_store_skipped'] and not queue


@pytest.mark.parametrize('source', [None, ('other', 7), ('org', 7)])
@pytest.mark.parametrize('enabled', [False, True])
def test_ordinary_projection_scans_only_once_when_needed(monkeypatch, source, enabled):
    class Rules(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', enabled)
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', enabled)
    rules = Rules([{'settings': {'mode': 'spread'}, 'ranked_turns': None}])
    db, connection = _reader(False, 'postgresql')
    db.info['rota_organisation_id'] = 'org'
    connection.scalar.return_value = True
    connection.execute.side_effect = lambda statement, *args: (
        [('w', 'org', 7)] if 'input_revision' in str(statement) else MagicMock(rowcount=1))
    reads._store(db, 'audience', 'rule_map', {'w': {'rules': rules}}, {'w': 'stamp'}, None, source=source)
    allowed = source == ('org', 7)
    assert rules.scans == int(allowed and not enabled)
    assert db.info.get('read_projection_store_skipped', False) is not allowed
    assert any(call.args[0].is_insert for call in connection.execute.call_args_list) is allowed


@pytest.mark.parametrize('supervision,ranked', [(False, False), (True, False), (False, True), (True, True)])
def test_projection_store_respects_each_format_and_its_exceptions(monkeypatch, supervision, ranked):
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', supervision)
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', ranked)
    weekly = {'settings': {'within': 1}}
    turns = {'kind': 'balance_goal', 'aim': schemas.RANKED_TURNS}
    catalogue = {'family': 'spread', 'numbers': {}, 'setting_labels': {'weekly_rounds': 'Label'}}
    for row, allowed in [
        ({'ranked_turns': None}, True), (weekly, supervision), (turns, ranked),
        ([weekly, turns], supervision and ranked), ({'status': 'retired', 'definition': turns}, True),
        ({'status': 'retired', 'definition': weekly}, supervision), (catalogue, True),
        ({**catalogue, 'setting_help': {'weekly_rounds': []}}, supervision), ({'overtime_pins': [1]}, True),
    ]:
        values = {'w': {'rules': [({'nested': row},)]}}
        original = deepcopy(values)
        db, _ = _reader(False, 'postgresql')
        db.info['rota_organisation_id'] = 'org'
        with deferred() as queue:
            reads._store(db, 'audience', 'rule_map', values, {'w': 'stamp'}, None, source=('org', 7))
        assert values == original
        assert db.info.get('read_projection_store_skipped', False) is not allowed, row
        assert len(queue) == int(allowed), row
        if allowed:
            [store] = queue
            values['w']['rules'].clear()
            assert store.args[3] == original and store.keywords['source'] == ('org', 7)


def stored(engine):
    with transaction(engine) as db:
        return {wid: (stamp, value) for wid, stamp, value in db.execute(
            select(C.workspace_id, C.stamp, C.value).where(C.kind == 'home', C.audience == AUDIENCE))}


def seed(db, wid, stamp='previous'):
    db.add(C(workspace_id=wid, audience=AUDIENCE, kind='home', stamp=stamp, value={'label': 'previous'}))


def refresh(db, ids, value='computed'):
    return reads.cached(db, ids, 'home', dict.fromkeys(ids, value), lambda _: {'label': value}, audience=AUDIENCE)


@pytest.mark.postgres
@pytest.mark.parametrize('when', ['before', 'during', 'after', 'after-refill'])
def test_deferred_batch_orders_both_insert_and_refresh_against_invalidation(pg, when):
    org = pg.seed['organisation_id']
    engine = organisation_engine(pg.app.state.engine, org)
    ids = [pg.workspace(name)['id'] for name in ('Observed', 'Not observed')]
    with transaction(engine, write=True) as db:
        seed(db, ids[0])
    with deferred() as queue, transaction(engine, snapshot=True) as reader:
        reply = refresh(reader, ids)
        assert reply == dict.fromkeys(ids, {'label': 'computed'})
        reply[ids[0]]['label'] = 'decorated'
    [publish] = queue
    assert stored(engine) == {ids[0]: ('previous', {'label': 'previous'})}
    if when == 'before':
        publish()
        assert stored(engine) == dict.fromkeys(ids, (reads.ordered_stamp('computed'), {'label': 'computed'}))
    with transaction(engine, write=True) as writer, writer.no_autoflush:
        reads.forget_names(writer, org)
        if when == 'during':
            publish()
            # In particular, a missing key could have committed unnoticed by the writer's DELETE.
            assert ids[1] not in stored(engine)
    assert not stored(engine)
    if when == 'after-refill':
        with transaction(engine) as db:
            refresh(db, ids, 'new')
    if when.startswith('after'):
        publish()
    if when != 'after-refill':
        assert not stored(engine)
        with transaction(engine) as db:
            refresh(db, ids, 'new')
    assert stored(engine) == dict.fromkeys(ids, (reads.ordered_stamp('new'), {'label': 'new'}))
    with transaction(engine) as db:
        assert reads.cached(db, ids, 'home', dict.fromkeys(ids, 'new'), lambda _: pytest.fail('lost hit'),
                            audience=AUDIENCE) == dict.fromkeys(ids, {'label': 'new'})


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_invalidation_inside_a_build_does_not_relabel_the_old_value(h):
    org = h.seed['organisation_id']
    engine = organisation_engine(h.app.state.engine, org)
    ids = [h.workspace(name)['id'] for name in ('Observed', 'Absent')]
    with transaction(engine, write=True) as db:
        seed(db, ids[0])

    with transaction(engine) as reader:
        def build(missing):
            assert set(missing) == set(ids)
            previous = reader.scalar(select(m.Person.display_name).where(m.Person.id == h.seed['people'][0]))
            with transaction(engine, write=True) as writer:
                writer.get(m.Person, h.seed['people'][0]).display_name = 'Updated synthetic label'
                reads.forget_names(writer, org)
            return {wid: {'label': previous} for wid in ids}

        answer = reads.cached(reader, ids, 'home', dict.fromkeys(ids, 'before'), build_many=build, audience=AUDIENCE)
        assert answer[ids[0]]['label'] != 'Updated synthetic label'
    assert not stored(engine)


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_observed_null_can_refresh_but_a_new_null_and_replacement_survive(h):
    engine = organisation_engine(h.app.state.engine, h.seed['organisation_id'])
    observed, missing, replaced, vanished = ids = [
        h.workspace(name)['id'] for name in ('Observed null', 'Missing', 'Replaced', 'Deleted')]
    with transaction(engine, write=True) as db:
        seed(db, observed, None)
        seed(db, replaced)
        seed(db, vanished)

    def build(misses):
        assert set(misses) == set(ids)
        with transaction(engine, write=True) as writer:
            seed(writer, missing, None)
            row = writer.get(C, (replaced, AUDIENCE, 'home'))
            row.stamp, row.value = 'newer', {'label': 'newer'}
            writer.delete(writer.get(C, (vanished, AUDIENCE, 'home')))
        return {wid: {'label': 'computed'} for wid in ids}

    with deferred() as queue, transaction(engine) as reader:
        reads.cached(reader, ids, 'home', dict.fromkeys(ids, 'computed'), build_many=build, audience=AUDIENCE)
    assert len(queue) == (1 if engine.dialect.name == 'postgresql' else 0)
    for publish in queue:
        publish()
    assert stored(engine) == {
        observed: (reads.ordered_stamp('computed'), {'label': 'computed'}),
        missing: (None, {'label': 'previous'}),
        replaced: ('newer', {'label': 'newer'}),
    }


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
def test_command_and_verification_cover_only_the_affected_organisation(h):
    from apps.api.auth import PASSWORDS, authenticate
    from tests.conftest import TEST_PASSWORD
    from tests.test_organisation_isolation import OTHER, second_organisation
    from tests.test_planning_groups_drafts import private

    engine, org = h.app.state.engine, h.seed['organisation_id']
    with transaction(engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        h.seed['identities'].update(other['identities'])
    there = h.command(OTHER + 'coordinator', 'workspace.create', {
        'name': 'Other rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['workspace']['id']
    shared, hidden = h.workspace()['id'], private(h)['id']
    person = h.configure('people', {'display_name': 'Synthetic label', 'active': False})['record']
    token = h.client('approver').cookies['rota_session']
    with transaction(engine, write=True) as db:
        seed(db, there)
        seed(db, hidden)
        db.add(C(workspace_id=shared, audience=AUDIENCE, kind='fingerprint', stamp='saved', value='saved'))
    with transaction(engine) as reader:
        authenticate(reader, token)
        assert reader.get(m.Workspace, hidden) is None
        # Neither an invisible workspace nor a foreign workspace can supply a hit or a store target.
        assert refresh(reader, [hidden, there], 'unavailable') == dict.fromkeys([hidden, there], {'label': 'unavailable'})
    previous = ('previous', {'label': 'previous'})
    assert stored(engine) == {hidden: previous, there: previous}
    with deferred() as queue, transaction(organisation_engine(engine, org)) as reader:
        refresh(reader, [shared, hidden], 'synthetic label')
    h.command('admin', 'person.anonymise', {'reason': 'Synthetic removal'}, person['id'], person['revision'])
    for publish in queue:
        publish()
    assert stored(engine) == {there: previous}
    with transaction(engine) as db:
        assert not reads.has_unverified_projections(db, other['organisation_id'])
        with pytest.raises(OrganisationContextError):
            reads.has_unverified_projections(db, org)
    with transaction(engine) as db:
        assert not reads.has_unverified_projections(db, org)
        assert db.get(C, (shared, AUDIENCE, 'fingerprint')).value == 'saved'
        refresh(db, [shared], 'current')
    current = reads.ordered_stamp('current')
    for marker in (None, 'a' * 64, current[:-1], current[:-2] + 'x"', current + '\n'):
        with transaction(engine, write=True) as db:
            db.execute(delete(C).where(C.workspace_id == hidden, C.audience == AUDIENCE))
            seed(db, hidden, marker)
        with transaction(engine) as reader:
            authenticate(reader, token)
            assert reader.get(m.Workspace, hidden) is None
            assert reads.has_unverified_projections(reader, org)
    with transaction(organisation_engine(engine, org)) as db:
        refresh(db, [hidden], 'current')
    with transaction(engine) as db:
        assert not reads.has_unverified_projections(db, org)
    assert stored(engine) == {there: previous, **dict.fromkeys([hidden, shared], (current, {'label': 'current'}))}
    other_engine = organisation_engine(engine, other['organisation_id'])
    with transaction(other_engine) as db:
        refresh(db, [there], 'other')
    with transaction(other_engine) as db:
        assert reads.cached(db, [there], 'home', {there: 'other'}, lambda _: pytest.fail('lost other hit'),
                            audience=AUDIENCE) == {there: {'label': 'other'}}


@pytest.mark.postgres
def test_guard_is_held_through_store_but_not_during_build_or_for_other_organisations(pg):
    from sqlalchemy import func

    org, engine = pg.seed['organisation_id'], pg.app.state.engine
    wid = pg.workspace()['id']
    locks = []

    def can_invalidate(organisation):
        with engine.begin() as probe:
            return probe.scalar(select(func.pg_try_advisory_xact_lock(reads._projection_key(organisation))))

    def build(_wid):
        assert can_invalidate(org)
        return {'label': 'computed'}

    def check_store(_conn, _cursor, statement, *_args):
        if statement.startswith('INSERT INTO workspace_read_projections'):
            locks.append((can_invalidate(org), can_invalidate('other')))

    event.listen(engine, 'after_cursor_execute', check_store)
    try:
        with transaction(organisation_engine(engine, org)) as reader:
            reads.cached(reader, [wid], 'home', {wid: 'computed'}, build, audience=AUDIENCE)
    finally:
        event.remove(engine, 'after_cursor_execute', check_store)
    assert locks == [(False, True)]
    assert can_invalidate(org)
    assert stored(engine) == {wid: (reads.ordered_stamp('computed'), {'label': 'computed'})}


@pytest.mark.parametrize('dialect', [sqlite.dialect(), postgresql.dialect()])
def test_batch_writes_only_current_keys_and_distinguishes_null_from_absence(dialect):
    connection = MagicMock(dialect=dialect)
    rows = [('old', 'org', 5), ('foreign', 'other', 6), ('missing', 'org', 6), ('replacement', 'org', 6), ('null', 'org', 6)]
    connection.execute.side_effect = [rows, MagicMock(rowcount=2), MagicMock(rowcount=1)]
    connection.scalars.return_value = ['null', 'replacement']
    keys = ['old', 'foreign', 'missing', 'replacement', 'null']
    reads._write_batch(connection, 'audience', 'home', {wid: {'wid': wid} for wid in keys},
                       dict.fromkeys(keys, 'new'), {'replacement': 'earlier', 'null': None}, ('org', 6))
    query, update, insert = (call.args[0].compile(dialect=dialect) for call in connection.execute.call_args_list)
    assert 'organisations.input_revision' in query.string and 'org' in query.params.values()
    assert 'UPDATE workspace_read_projections' in update.string and 'earlier' in update.params.values()
    assert ('IS NOT DISTINCT FROM' if dialect.name == 'postgresql' else 'IS refresh.observed') in update.string
    assert [v for v in update.params.values() if isinstance(v, dict)] == [{'wid': 'null'}, {'wid': 'replacement'}]
    assert 'DO NOTHING' in insert.string
    assert [v for v in insert.params.values() if isinstance(v, dict)] == [{'wid': 'missing'}]


@pytest.mark.parametrize('snapshot', [False, True])
def test_sqlite_lost_writer_race_is_disposable(h, snapshot):
    org = h.seed['organisation_id']
    engine = organisation_engine(h.app.state.engine, org)
    wid = h.workspace()['id']
    with transaction(engine, snapshot=snapshot) as reader:
        if snapshot:
            reader.get(m.Organisation, org)
        with transaction(engine, write=True) as writer:
            reads.forget_names(writer, org)
            if not snapshot:
                refresh(reader, [wid])
        if snapshot:
            refresh(reader, [wid])
        assert reader.info['read_projection_store_skipped']
    assert not stored(engine)


@pytest.mark.parametrize('observed', [False, True])
@pytest.mark.parametrize('committed', [False, True])
def test_sqlite_write_plan(observed, committed):
    db, _ = _reader(observed, 'sqlite')
    connection = db.connection.return_value
    connection.dialect.name = 'sqlite'
    connection.connection.driver_connection.in_transaction = False
    connection.execute.side_effect = [[('w', 'org', 8 if committed else 7)], [(1,)] if observed else MagicMock(rowcount=1)]
    refresh(db, ['w'])
    assert db.info.get('read_projection_store_skipped', False) == committed
    statements = [call.args[0] for call in connection.execute.call_args_list]
    writes = [stmt.compile(dialect=sqlite.dialect()) for stmt in statements if stmt.is_dml]
    if committed:
        assert not writes, [write.string for write in writes]
    else:
        [write] = writes
        assert {'label': 'computed'} in write.params.values()
        assert ('IS refresh.observed' if observed else 'DO NOTHING') in write.string
    connection.exec_driver_sql.assert_called_once_with('BEGIN')
    assert 'input_revision' in str(statements[0])


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
@pytest.mark.parametrize(('kind', 'path'), [('home', '/api/home'), ('requests', '/api/requests/all')])
def test_department_refresh_preserves_the_original_validator_revision(h, monkeypatch, kind, path):
    engine, org = h.app.state.engine, h.seed['organisation_id']
    h.workspace()
    client = h.client('coordinator')
    original = reads.cached_department
    revisions = []

    def change_before_lookup(db, actor, *args, **kwargs):
        if args[0] == kind:
            with transaction(engine, write=True) as writer:
                revisions.append(writer.get(m.Organisation, org).input_revision)
                reads.forget_names(writer, org)
        return original(db, actor, *args, **kwargs)

    def stamps():
        with transaction(engine) as db:
            return list(db.scalars(select(C.stamp).where(C.kind == kind)))

    with monkeypatch.context() as patch:
        patch.setattr(reads, 'cached_department', change_before_lookup)
        assert client.get(path).status_code == 200
    assert len(revisions) == 1 and not stamps()
    with transaction(engine) as db:
        assert db.get(m.Organisation, org).input_revision == revisions[0] + 1
    assert client.get(path).status_code == 200
    [stamp] = stamps()
    assert reads._ordered(stamp)


@pytest.mark.parametrize('prepared', ['fresh', 'invalidated', 'mismatch', 'direct'])
def test_published_projections_use_the_acquisition_revision(monkeypatch, prepared):
    from apps.api import snapshots
    from apps.api.services import rota_summary as summary

    db, _ = _reader(False, 'postgresql')
    org = m.Organisation(id='org', input_revision=6 if prepared in ('invalidated', 'mismatch') else 7)
    dept = m.Department(id='d', organisation_id='org')
    db.get.side_effect = lambda cls, _: org if cls is m.Organisation else dept
    workspace = m.Workspace(id='w', department_id='d', status='published',
                            validation={'scope': 'command_changes', 'evaluated_at': 'then'})
    frozen = dict(organisation={'input_revision': 3}, fingerprint='fp', department={}, shifts=[], focus_ids=[])
    monkeypatch.setattr(reads, 'fingerprint_stamp', lambda *a, **kw: 'stamp')
    def acquire(*_):
        org.input_revision = 7
    monkeypatch.setattr(snapshots, '_fingerprint_shared_inputs', acquire)
    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *a, **kw: frozen)
    if prepared != 'direct':
        with deferred():
            snapshots.fingerprints(db, [workspace], checks={'w': {}}, reload=False)
    current = 'other' if prepared == 'mismatch' else 'fp'
    direct = MagicMock(return_value=dict(frozen, fingerprint=current))
    monkeypatch.setattr(summary, 'domain_snapshot', direct)
    monkeypatch.setattr(summary, 'workspace_generation_context', lambda *_: (dept, org, {}))
    monkeypatch.setattr(summary, 'shown_names_stamp', lambda *_: 'names')
    monkeypatch.setattr(summary, 'checking_workspaces', lambda *_: {})
    monkeypatch.setattr(summary, 'evaluate', lambda *a, **kw: {})
    monkeypatch.setattr(summary, 'schedule_score', lambda data, *_: {'token': data['fingerprint']})
    monkeypatch.setattr(summary, 'fix_list_context', lambda *_: {'people': {}})
    monkeypatch.setattr(summary, 'remember_fix_list', lambda *a, **kw: None)
    monkeypatch.setattr(summary, '_score_fingerprint', lambda data: data['fingerprint'])
    with deferred() as queue:
        assert summary.summary_check(db, workspace, current_fingerprint=current)[1]['score']['token'] == current
        assert summary.workspace_validation(db, workspace, current)['score']['token'] == current
    assert direct.call_count == (2 if prepared in ('direct', 'mismatch') else 0)
    assert [call.args[2] for call in queue] == ([] if prepared == 'invalidated' else ['summary_check_v2', 'workspace_score'])
    assert frozen['organisation']['input_revision'] == 3


@pytest.mark.postgres
def test_warmer_retries_after_invalidation_rolls_back(pg, monkeypatch):
    from tests.test_worker_published_rules import Clock, forget_projections, home, issued, projection, warming

    _, wid = issued(pg, Clock(monkeypatch), home(pg))
    engine = pg.app.state.engine
    forget_projections(pg)
    with pytest.raises(RuntimeError, match='could not store'), transaction(engine, write=True) as writer:
        reads.forget_names(writer, pg.seed['organisation_id'])
        assert not warming.warm_one(engine)
        warming.warm_all(engine)
    assert not projection(pg, wid, 'warm') and not projection(pg, wid, 'summary_check_v2')
    assert warming.warm_one(engine) and projection(pg, wid, 'summary_check_v2')
    assert projection(pg, wid, 'warm') and not warming.warm_one(engine)


@pytest.mark.parametrize('h', BACKENDS, indirect=True)
@pytest.mark.parametrize('observed', [False, True])
def test_rule_map_refresh_respects_null_observation(h, monkeypatch, observed):
    engine, wid, store = h.app.state.engine, h.workspace()['id'], reads._store
    key = wid, reads.CANONICAL_AUDIENCE, 'rule_map'

    def insert_null():
        with transaction(engine, write=True) as db:
            db.add(C(workspace_id=wid, audience=key[1], kind='rule_map', stamp=None, value={'old': True}))

    def race(db, audience, kind, *args, **kwargs):
        if kind == 'rule_map' and not observed:
            insert_null()
        return store(db, audience, kind, *args, **kwargs)

    if observed:
        insert_null()
    monkeypatch.setattr(reads, '_store', race)
    h.get('coordinator', f'/api/workspaces/{wid}/rule-map')
    with transaction(engine) as db:
        row = db.get(C, key)
        assert (reads._ordered(row.stamp) and 'rules' in row.value) if observed else (row.stamp, row.value) == (None, {'old': True})
