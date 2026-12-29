"""Disposable templates preserve real migrations, independent databases and fail-closed cleanup."""
from contextlib import closing, contextmanager
import re
import uuid
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from . import conftest


def test_postgres_lifecycle_timing_is_opt_in_and_public_safe(monkeypatch, capsys):
    real_perf_counter = conftest.time.perf_counter
    monkeypatch.delenv('ROTA_PG_LIFECYCLE_TIMING', raising=False)
    monkeypatch.setattr(conftest.time, 'perf_counter', lambda: pytest.fail('Disabled timing must not read the clock'))
    with conftest._pg_lifecycle_timing('hidden_event'):
        pass
    assert capsys.readouterr().err == ''

    monkeypatch.setenv('ROTA_PG_LIFECYCLE_TIMING', 'yes')
    monkeypatch.setattr(conftest.time, 'perf_counter', real_perf_counter)
    with conftest._pg_lifecycle_timing('database_create'):
        pass
    output = capsys.readouterr().err
    assert re.fullmatch(
        r'PG_LIFECYCLE event=database_create seconds=\d+\.\d{3}\n', output)


@pytest.mark.parametrize('name,template', [
    ('postgres', None),
    ('rota_test_not_random', None),
    ('rota_test_' + 'a' * 32, 'postgres'),
    ('rota_test_' + 'a' * 32, 'rota_template_; DROP DATABASE postgres'),
])
def test_postgres_template_rejects_unowned_database_names_before_connecting(monkeypatch, name, template):
    monkeypatch.setenv('ROTA_ENV', 'test')
    monkeypatch.setenv('ROTA_ALLOW_DISPOSABLE_TEST_DB', 'yes')
    monkeypatch.setenv('TEST_POSTGRES_URL', 'postgresql+psycopg://example.invalid/disposable')
    monkeypatch.setattr('sqlalchemy.create_engine', lambda *args, **kwargs: pytest.fail('Must refuse before connecting'))
    with pytest.raises(ValueError, match='not owned'):
        with conftest.postgres_database(conftest.disposable_postgres_url(), name, template):
            pytest.fail('Must not yield an unowned database')


@pytest.mark.parametrize('environment,allowed', [('production', 'yes'), ('test', 'no')])
def test_postgres_template_cached_seed_never_bypasses_disposable_authorization(monkeypatch, environment, allowed):
    monkeypatch.setenv('ROTA_ENV', environment)
    monkeypatch.setenv('ROTA_ALLOW_DISPOSABLE_TEST_DB', allowed)
    monkeypatch.setenv('TEST_POSTGRES_URL', 'postgresql+psycopg://example.invalid/disposable')
    monkeypatch.setattr('sqlalchemy.create_engine', lambda *args, **kwargs: pytest.fail('Must refuse before connecting'))
    seed = ('postgresql+psycopg://example.invalid/rota_template_' + 'a' * 32, {})
    with pytest.raises(pytest.fail.Exception, match='never run|requires TEST_POSTGRES_URL'):
        next(conftest.postgres_harness('postgresql+psycopg://example.invalid/disposable', seed))


def test_postgres_template_create_failure_never_drops_an_existing_database(monkeypatch):
    monkeypatch.setenv('ROTA_ENV', 'test')
    monkeypatch.setenv('ROTA_ALLOW_DISPOSABLE_TEST_DB', 'yes')
    monkeypatch.setenv('TEST_POSTGRES_URL', 'postgresql+psycopg://example.invalid/disposable')
    admin = MagicMock()
    execute = admin.connect.return_value.__enter__.return_value.execute
    execute.side_effect = RuntimeError('Synthetic create failure')
    monkeypatch.setattr('sqlalchemy.create_engine', lambda *args, **kwargs: admin)
    name = 'rota_test_' + uuid.uuid4().hex
    template = 'rota_template_' + uuid.uuid4().hex
    with pytest.raises(RuntimeError, match='Synthetic create failure'):
        with conftest.postgres_database(conftest.disposable_postgres_url(), name, template):
            pytest.fail('A failed CREATE must not yield')
    assert [str(call.args[0]) for call in execute.call_args_list] == ['CREATE DATABASE ' + name + ' TEMPLATE ' + template]
    admin.dispose.assert_called_once()


def test_fast_postgres_reset_truncates_every_table_and_reseeds(monkeypatch):
    engine = MagicMock()
    db = engine.begin.return_value.__enter__.return_value
    db.scalars.return_value.all.return_value = ['"rota_test"."people"', '"rota_test"."workspaces"']
    autocommit = engine.connect.return_value.execution_options.return_value.__enter__.return_value
    autocommit.scalars.return_value.all.return_value = ['"rota_test"."departments"', '"rota_test"."workspaces"']
    autocommit.scalar.return_value = True
    seeded = {'organisation_id': 'synthetic-reset'}
    @contextmanager
    def fake_transaction(_engine, **_kwargs):
        yield db
    monkeypatch.setattr(conftest, 'make_engine', lambda *args, **kwargs: engine)
    monkeypatch.setattr(conftest, 'transaction', fake_transaction, raising=False)
    monkeypatch.setattr(conftest, 'seed_demo', lambda db, passwords: seeded)
    monkeypatch.setattr(conftest, '_clear_postgres_process_caches', lambda: None)
    assert conftest._reset_postgres_database('postgresql+psycopg://synthetic/reset', {'old': True}) == seeded
    statements = [str(call.args[0]) for call in db.execute.call_args_list]
    assert any('TRUNCATE TABLE "rota_test"."people", "rota_test"."workspaces" '
               'RESTART IDENTITY CASCADE' in statement for statement in statements)
    stats_statements = [str(call.args[0]) for call in autocommit.execute.call_args_list]
    assert any('DELETE FROM pg_catalog.pg_statistic' in statement for statement in stats_statements)
    assert any('ANALYZE "rota_test"."departments", "rota_test"."workspaces"' in statement for statement in stats_statements)
    assert any('SELECT pg_stat_reset()' in statement for statement in stats_statements)
    engine.dispose.assert_called_once()


@pytest.mark.postgres
def test_fast_postgres_reset_clears_stale_planner_and_autovacuum_stats(postgres_worker_url, postgres_template):
    """TRUNCATE alone keeps stale pg_statistic histograms and pg_stat_user_tables counters across reused tests."""
    conftest._load_integration_dependencies()  # `make_engine`/`transaction` are lazy in fresh xdist workers
    template_url, template_seed = postgres_template
    template_name = make_url(template_url).database
    with conftest.postgres_database(postgres_worker_url, 'rota_test_' + uuid.uuid4().hex, template_name) as url:
        scoped_url = make_url(url).update_query_dict(make_url(template_url).query).render_as_string(hide_password=False)
        engine = conftest.make_engine(scoped_url)
        try:
            with conftest.transaction(engine, write=True) as db:
                db.execute(text(
                    "INSERT INTO departments (id, organisation_id, name, revision, created_at) "
                    "SELECT gen_random_uuid()::text, :o, 'Synthetic dep ' || n, 1, now() "
                    "FROM generate_series(1, 200) n"
                ), {'o': template_seed['organisation_id']})
                db.execute(text(
                    "INSERT INTO workspaces (id, department_id, name, starts_on, ends_on, status, "
                    "created_by, last_edited_by, revision, content_revision, created_at) "
                    "SELECT gen_random_uuid()::text, :d, 'Synthetic rota ' || n, DATE '2026-10-04', DATE '2026-10-11', "
                    "'draft', :u, :u, 1, 1, now() FROM generate_series(1, 60) n"
                ), {'d': template_seed['department_id'], 'u': template_seed['identities']['coordinator']})
            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as db:
                db.execute(text('ANALYZE departments, workspaces'))
        finally:
            engine.dispose()

        conftest._reset_postgres_database(scoped_url, template_seed)

        engine = conftest.make_engine(scoped_url)
        try:
            with engine.connect() as db:
                stats = {row['relname']: dict(row) for row in db.execute(text("""
                    SELECT c.relname, c.relpages, c.reltuples,
                           (SELECT count(*) FROM pg_statistic st WHERE st.starelid = c.oid) AS st_rows,
                           COALESCE(s.n_mod_since_analyze, 0) AS n_mod_since_analyze
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
                    WHERE n.nspname = current_schema() AND c.relname IN ('departments', 'workspaces')
                """)).mappings()}
            assert stats['workspaces']['st_rows'] == 0 and stats['workspaces']['reltuples'] <= 0.0
            assert stats['departments']['reltuples'] == 1.0
            assert stats['departments']['n_mod_since_analyze'] == 0
            assert stats['workspaces']['n_mod_since_analyze'] == 0
        finally:
            engine.dispose()


def test_fast_postgres_database_loads_integration_dependencies_when_worker_starts_fresh(monkeypatch):
    fake_engine = MagicMock()
    loaded = []

    def fake_load():
        loaded.append(True)
        monkeypatch.setattr(conftest, 'make_engine', lambda *args, **kwargs: fake_engine)
        monkeypatch.setattr(conftest, 'event', MagicMock(), raising=False)

    monkeypatch.setattr(conftest, 'make_engine', None)
    monkeypatch.setattr(conftest, '_load_integration_dependencies', fake_load)
    monkeypatch.setattr(conftest, '_postgres_schema_fingerprint', lambda engine: ('stable',))
    monkeypatch.setattr(conftest, '_postgres_active_connections', lambda engine: 0)
    monkeypatch.setattr(conftest, 'Harness', lambda *args: type('HarnessStub', (), {
        'app': type('App', (), {'state': type('State', (), {'engine': MagicMock()})()})(),
        'clients': {}, 'seed': {'seed': True}})())
    monkeypatch.setattr(conftest, '_clear_postgres_process_caches', lambda: None)

    db = conftest._PostgresFastDatabase('worker', ('template', {'seed': True}), 'reused')
    with db.harness() as harness:
        assert harness.seed == {'seed': True}
    assert loaded == [True]
    assert db._unsafe is False


def test_fast_postgres_database_uses_fresh_clone_after_reset_error(monkeypatch):
    @contextmanager
    def clone(*_args):
        yield 'fresh-clone'

    db = conftest._PostgresFastDatabase('worker', ('template', {'seed': True}), 'reused')
    db._first = False
    db._schema = ('stable',)
    monkeypatch.setattr(conftest, 'make_engine', lambda *args, **kwargs: MagicMock())
    monkeypatch.setattr(conftest, '_postgres_active_connections', lambda engine: 0)
    monkeypatch.setattr(conftest, '_reset_postgres_database', lambda *args: (_ for _ in ()).throw(RuntimeError('synthetic reset error')))
    monkeypatch.setattr(conftest, 'postgres_harness', clone)
    monkeypatch.setattr(conftest, '_clear_postgres_process_caches', lambda: None)
    with db.harness() as harness:
        assert harness == 'fresh-clone'
    assert db._unsafe is True


def test_fast_postgres_database_marks_ddl_and_isolates_the_next_test(monkeypatch):
    @contextmanager
    def clone(*_args):
        yield 'fresh-clone'

    class FakeApp:
        class State:
            engine = MagicMock()
        state = State()

    db = conftest._PostgresFastDatabase('worker', ('template', {'seed': True}), 'reused')
    fake_engine = MagicMock()
    monkeypatch.setattr(conftest, 'make_engine', lambda *args, **kwargs: fake_engine)
    monkeypatch.setattr(conftest, '_postgres_schema_fingerprint', lambda engine: ('stable',))
    monkeypatch.setattr(conftest, '_postgres_active_connections', lambda engine: 0)
    monkeypatch.setattr(conftest, 'Harness', lambda *args: type('HarnessStub', (), {
        'app': FakeApp(), 'clients': {}, 'seed': {'seed': True}})())
    monkeypatch.setattr(conftest, 'postgres_harness', clone)
    monkeypatch.setattr(conftest, '_clear_postgres_process_caches', lambda: None)
    monkeypatch.setattr(conftest, 'event', MagicMock(listen=lambda _engine, _name, callback:
                                                    callback(None, None, 'CREATE TABLE synthetic_extra (id integer)', None, False)),
                         raising=False)
    with db.harness() as harness:
        assert harness.seed == {'seed': True}
    assert db._unsafe is True
    with db.harness() as harness:
        assert harness == 'fresh-clone'


@pytest.mark.postgres
@pytest.mark.parametrize('change', [
    pytest.param(None, id='nothing'),
    pytest.param("UPDATE alembic_version SET version_num='9002_synthetic_addition'", id='another-revision'),
    pytest.param("INSERT INTO alembic_version (version_num) VALUES ('9002_synthetic_addition')", id='second-head'),
    pytest.param("COMMENT ON TABLE alembic_version IS 'synthetic note'", id='compatibility-note'),
])
def test_a_changed_migration_record_never_reaches_the_next_test(postgres_worker_url, postgres_template, change):
    """Neither the table definitions nor TRUNCATE show such a change, and Alembic makes it on an engine of its own."""
    conftest._load_integration_dependencies()
    template_url, _seed = postgres_template

    def recorded(url):
        engine = conftest.make_engine(url)
        try:
            with engine.connect() as db:
                return (list(db.scalars(text('SELECT version_num FROM alembic_version'))),
                        db.scalar(text("SELECT obj_description(to_regclass('alembic_version'), 'pg_class')")))
        finally:
            engine.dispose()

    with conftest.postgres_database(postgres_worker_url, 'rota_test_' + uuid.uuid4().hex,
                                    make_url(template_url).database) as url:
        url = make_url(url).update_query_dict(make_url(template_url).query).render_as_string(hide_password=False)
        expected = recorded(url)
        shared = conftest._PostgresFastDatabase(postgres_worker_url, postgres_template, url)
        with shared.harness() as first:
            assert first.settings.database_url == url
            if change:
                engine = conftest.make_engine(url)
                try:
                    with engine.begin() as db:
                        db.execute(text(change))
                finally:
                    engine.dispose()
                assert recorded(url) != expected
        with shared.harness() as following:
            reused = following.settings.database_url == url
            assert reused is (change is None)
            assert recorded(following.settings.database_url) == expected
            assert following.client('coordinator').get('/api/me').status_code == 200


@pytest.mark.postgres
def test_postgres_template_clones_keep_seed_and_isolate_changes(pg, postgres_worker_url, postgres_template, monkeypatch):
    monkeypatch.setattr(conftest, 'migrate', lambda url: pytest.fail('Clones must not repeat migrations'))
    template_url, seed = postgres_template
    template_name = make_url(template_url).database
    first_name = make_url(pg.settings.database_url).database
    pg.workspace()
    pg.seed['people'].append('only-this-harness')
    admin = create_engine(postgres_worker_url, hide_parameters=True)
    try:
        with closing(conftest.postgres_harness(postgres_worker_url, postgres_template)) as provision:
            other = next(provision)
            other_name = make_url(other.settings.database_url).database
            assert len({first_name, other_name, template_name, make_url(postgres_worker_url).database}) == 4
            assert other.seed == seed
            assert 'only-this-harness' not in other.seed['people']
            assert other.seed is not seed
            with pg.app.state.engine.connect() as first, other.app.state.engine.connect() as second:
                assert first.scalar(text('SELECT count(*) FROM workspaces')) == 1
                assert second.scalar(text('SELECT count(*) FROM workspaces')) == 0
                assert first.scalar(text('SELECT current_schema()')) == second.scalar(text('SELECT current_schema()'))
                key = uuid.uuid4().int % (2 ** 31)
                first.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': key})
                assert second.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': key})
            assert other.client('admin').get('/api/me').status_code == 200
        with admin.connect() as db:
            assert not db.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname=:name)'), {'name': other_name})
            assert db.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname=:name)'), {'name': template_name})
    finally:
        admin.dispose()


@pytest.mark.postgres
def test_postgres_template_migration_failure_drops_owned_template(postgres_worker_url, monkeypatch):
    attempted = []
    def broken_migration(url):
        attempted.append(make_url(url).database)
        raise RuntimeError('Synthetic migration failure')
    conftest._load_integration_dependencies()  # `migrate` is a name of conftest only once the app is loaded
    monkeypatch.setattr(conftest, 'migrate', broken_migration)
    with pytest.raises(RuntimeError, match='Synthetic migration failure'):
        next(conftest.postgres_template.__wrapped__(postgres_worker_url))
    assert len(attempted) == 1
    admin = create_engine(postgres_worker_url, hide_parameters=True)
    try:
        with admin.connect() as db:
            assert not db.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname=:name)'), {'name': attempted[0]})
    finally:
        admin.dispose()


@pytest.mark.postgres
def test_postgres_template_harness_failure_drops_owned_clone(postgres_worker_url, postgres_template, monkeypatch):
    attempted = []
    def broken_harness(url, seed):
        attempted.append(make_url(url).database)
        raise RuntimeError('Synthetic harness failure')
    monkeypatch.setattr(conftest, 'Harness', broken_harness)
    with pytest.raises(RuntimeError, match='Synthetic harness failure'):
        next(conftest.postgres_harness(postgres_worker_url, postgres_template))
    assert len(attempted) == 1
    admin = create_engine(postgres_worker_url, hide_parameters=True)
    try:
        with admin.connect() as db:
            assert not db.scalar(text('SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname=:name)'), {'name': attempted[0]})
    finally:
        admin.dispose()


@pytest.mark.postgres
def test_postgres_template_scale_harness_uses_seeded_clone(scale_harness):
    harness = scale_harness('pg')
    with harness.app.state.engine.connect() as db:
        assert db.scalar(text('SELECT count(*) FROM departments')) == 1
        assert db.scalar(text('SELECT count(*) FROM workspaces')) == 0
    assert harness.client('coordinator').get('/api/me').status_code == 200


def test_xdist_controller_prepares_one_seed_and_owns_its_lifetime(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    monkeypatch.setenv('ROTA_ENV', 'test')
    monkeypatch.setenv('ROTA_ALLOW_DISPOSABLE_TEST_DB', 'yes')
    monkeypatch.setenv('TEST_POSTGRES_URL', 'postgresql+psycopg://example.invalid/disposable')
    events, cleanups = [], []
    @contextmanager
    def template(url):
        events.append('created')
        try:
            yield 'postgresql+psycopg://example.invalid/rota_template_' + 'a' * 32, {'people': ['synthetic']}
        finally:
            events.append('dropped')
    monkeypatch.setattr(conftest, 'postgres_template', template)
    config = SimpleNamespace(add_cleanup=cleanups.append)
    nodes = [SimpleNamespace(config=config, workerinput={}) for _ in range(4)]
    for node in nodes:
        conftest.pytest_configure_node(node)
    assert events == ['created'] and len(cleanups) == 1
    assert all(node.workerinput == nodes[0].workerinput for node in nodes)
    cleanups[0]()
    assert events == ['created', 'dropped']


def test_shared_worker_template_reuses_controller_seed_without_clone(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv('ROTA_ENV', 'test')
    monkeypatch.setenv('ROTA_ALLOW_DISPOSABLE_TEST_DB', 'yes')
    monkeypatch.setenv('TEST_POSTGRES_URL', 'postgresql+psycopg://example.invalid/disposable')
    monkeypatch.setattr(conftest, 'postgres_database',
                        lambda *args, **kwargs: pytest.fail('A shared controller template must not be cloned per worker'))
    seed = {'people': ['synthetic']}
    request = SimpleNamespace(config=SimpleNamespace(workerinput={'rota_postgres_template': (
        'postgresql+psycopg://example.invalid/rota_template_' + 'a' * 32 + '?options=-csearch_path=rota_test', seed)}))
    template = next(conftest.worker_postgres_template.__wrapped__(
        'postgresql+psycopg://example.invalid/rota_worker_' + 'b' * 32, request))
    assert template[0].endswith('?options=-csearch_path=rota_test')
    assert template[1] == seed and template[1] is not seed


@pytest.mark.parametrize('environment,allowed', [('production', 'yes'), ('test', 'no')])
def test_shared_worker_template_rechecks_disposable_authorization(monkeypatch, environment, allowed):
    from types import SimpleNamespace
    monkeypatch.setenv('ROTA_ENV', environment)
    monkeypatch.setenv('ROTA_ALLOW_DISPOSABLE_TEST_DB', allowed)
    monkeypatch.setenv('TEST_POSTGRES_URL', 'postgresql+psycopg://example.invalid/disposable')
    monkeypatch.setattr('sqlalchemy.create_engine', lambda *args, **kwargs: pytest.fail('Must refuse before connecting'))
    request = SimpleNamespace(config=SimpleNamespace(workerinput={'rota_postgres_template': (
        'postgresql+psycopg://example.invalid/rota_template_' + 'a' * 32, {})}))
    with pytest.raises(pytest.fail.Exception, match='never run|requires TEST_POSTGRES_URL'):
        next(conftest.worker_postgres_template.__wrapped__('postgresql+psycopg://example.invalid/disposable', request))
