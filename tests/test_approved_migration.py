"""Exact-step approval, including the no-change and runtime verification paths."""
from dataclasses import replace
from hashlib import sha256
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

from alembic import command
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError

from migrations import safety, writer
from migrations.sql_safety import transaction_control
from scripts import manage, preflight
from . import test_postgres_roles

runtime = test_postgres_roles.runtime
runtime_preflight_root = test_postgres_roles.runtime_preflight_root

SOURCE = "revision = 'next'\ndown_revision = 'prior'\nSAFETY_CLASS = 'destructive'\n"
DIGEST = sha256(SOURCE.encode()).hexdigest()
STEP = writer.Approval('prior', 'next', DIGEST, 'next')
NOOP = replace(STEP, source='next', confirmation=None)


@pytest.fixture
def migration(monkeypatch):
    record = {'sha256': DIGEST, 'class': 'destructive'}
    monkeypatch.setattr(safety, 'read_source', lambda path: SOURCE)
    monkeypatch.setattr(safety, 'read_json', lambda *args: {'next': record})
    monkeypatch.setattr(safety, '_analyze', lambda path: {'class': 'destructive'})
    ctx = MagicMock()
    ctx.connection.connection = writer._MigrationDBAPI(MagicMock())
    ctx.connection.dialect.name = 'postgresql'
    ctx.connection.dialect.driver = 'psycopg'
    ctx.script.get_heads.return_value = ['next']
    ctx.script.get_revision.return_value = SimpleNamespace(
        revision='next', path='next.py', dependencies=None, down_revision='prior')
    ctx.get_current_heads.side_effect = [('prior',), ('next',)]
    return ctx


@pytest.mark.parametrize('approval,pending', [(STEP, ['next']), (NOOP, [])])
def test_locked_execution_rechecks_exact_post_head(migration, approval, pending):
    migration.get_current_heads.side_effect = [(approval.source,), ('next',)]
    check, run = Mock(return_value=pending), Mock()
    approval.apply(migration, check, run)
    migration.connection.exec_driver_sql.assert_called_once_with('LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE NOWAIT')
    check.assert_called_once_with(migration.connection, migration.script, ('next',) if pending else ())
    assert run.call_count == len(pending)
    assert migration.get_current_heads.call_count == 2


@pytest.mark.parametrize('approval,heads,code', [
    (STEP, (), 'SOURCE'), (STEP, ('prior', 'extra'), 'SOURCE'), (STEP, ('next',), 'SOURCE'),
    (STEP, ('pri',), 'SOURCE'), (replace(STEP, target='nex'), ('prior',), 'TARGET'),
    (replace(STEP, source='sibling'), ('sibling',), 'PARENT'),
    (replace(STEP, checksum='0' * 64), ('prior',), 'DECLARATION'),
    (replace(NOOP, checksum='0' * 64), ('next',), 'DECLARATION'),
    (replace(NOOP, confirmation='next'), ('next',), 'CONFIRMATION'),
    (NOOP, ('prior',), 'SOURCE'),
    *((replace(STEP, confirmation=c), ('prior',), 'CONFIRMATION')
      for c in (None, 'prior', 'prior,next', 'next,next', 'next,', ' next')),
])
def test_refuse_drift_and_unapproved_steps_before_mutation(migration, approval, heads, code):
    migration.get_current_heads.side_effect = [heads]
    check, run = Mock(), Mock()
    with pytest.raises(writer.Refused, match=code):
        approval.apply(migration, check, run)
    check.assert_not_called()
    run.assert_not_called()


def test_ambiguous_graph_or_missing_catalog_record_is_never_authority(migration, monkeypatch):
    script = migration.script
    script.get_heads.return_value = ['next', 'sibling']
    with pytest.raises(writer.Refused, match='TARGET'):
        STEP.validate(script, ('prior',))
    script.get_heads.return_value = ['next']
    script.get_revision.return_value.down_revision = ('prior', 'sibling')
    with pytest.raises(writer.Refused, match='PARENT'):
        STEP.validate(script, ('prior',))
    script.get_revision.return_value.down_revision = 'prior'
    monkeypatch.setattr(safety, 'read_json', lambda *args: {})
    with pytest.raises(writer.Refused, match='DECLARATION'):
        NOOP.validate(script, ('next',))


def test_reviewed_checksum_cannot_cover_changed_source(migration, monkeypatch):
    monkeypatch.setattr(safety, 'read_source', lambda path: SOURCE + '# edited\n')
    with pytest.raises(writer.Refused, match='DECLARATION'):
        STEP.validate(migration.script, ('prior',))


def test_additive_step_does_not_accept_a_destructive_confirmation(migration, monkeypatch):
    source = SOURCE.replace('destructive', 'additive')
    checksum = sha256(source.encode()).hexdigest()
    monkeypatch.setattr(safety, 'read_source', lambda path: source)
    monkeypatch.setattr(safety, 'read_json', lambda *args: {'next': {'sha256': checksum, 'class': 'additive'}})
    monkeypatch.setattr(safety, '_analyze', lambda path: {'class': 'additive'})
    approval = replace(STEP, checksum=checksum, confirmation=None)
    assert approval.validate(migration.script, ('prior',)) == ['next']
    with pytest.raises(writer.Refused, match='CONFIRMATION'):
        replace(approval, confirmation='next').validate(migration.script, ('prior',))


@pytest.mark.parametrize('approval,pending', [(STEP, []), (STEP, ['extra', 'next']), (NOOP, ['next'])])
def test_pending_count_and_identity_are_mandatory(migration, approval, pending):
    migration.get_current_heads.side_effect = [(approval.source,)]
    run = Mock()
    with pytest.raises(writer.Refused, match='PENDING'):
        approval.apply(migration, Mock(return_value=pending), run)
    run.assert_not_called()


def test_plain_checkout_is_not_an_approved_writer(migration):
    migration.connection.connection = MagicMock()
    with pytest.raises(writer.Refused, match='MIGRATION_SESSION_REQUIRED'):
        STEP.apply(migration, Mock(return_value=['next']), Mock())
    migration.connection.exec_driver_sql.assert_not_called()


@pytest.mark.parametrize('approval', [STEP, NOOP])
def test_lost_or_extra_final_head_fails_even_on_noop(migration, approval):
    migration.get_current_heads.side_effect = [(approval.source,), ('next', 'extra')]
    with pytest.raises(writer.Refused, match='POST_HEAD'):
        approval.apply(migration, Mock(return_value=['next'] if approval == STEP else []), Mock())


@pytest.mark.parametrize('extra', [
    ['--source-revision', 'prior'], ['--confirm-destructive', 'next', '--confirm-destructive', 'next'],
    ['--database-url', 'private-input'], ['--empty'],
])
def test_approval_options_are_single_and_exclusive(monkeypatch, capsys, extra):
    monkeypatch.setattr(sys, 'argv', ['manage.py', 'migrate-approved', '--source-revision', 'prior',
                                     '--target-revision', 'next', '--declaration-sha256', DIGEST, *extra])
    with pytest.raises(SystemExit, match='MIGRATION_APPROVAL_ARGUMENTS_INVALID'):
        manage.main()
    assert not any(capsys.readouterr())


@pytest.mark.parametrize('approval', [STEP, NOOP])
def test_command_hands_off_only_the_independent_approval(monkeypatch, capsys, approval):
    argv = ['manage.py', 'migrate-approved', '--source-revision', approval.source,
            '--target-revision', approval.target, '--declaration-sha256', DIGEST]
    if approval.confirmation:
        argv.extend(['--confirm-destructive', approval.confirmation])
    monkeypatch.setattr(sys, 'argv', argv)
    monkeypatch.setattr(manage, 'secret_from_env', lambda name: 'synthetic-url')
    run = Mock()
    monkeypatch.setattr(manage, 'migrate_approved', run)
    manage.main()
    run.assert_called_once_with('synthetic-url', approval)
    assert capsys.readouterr().out == 'MIGRATION_POST_HEAD_VERIFIED\n'


@pytest.mark.parametrize('options', [
    ['--connect'], ['--require-production'], ['--connect', '--require-production', '--target-revision', 'other'],
    ['--connect', '--require-production', '--runtime-login-only'],
])
def test_target_cannot_be_checked_by_a_partial_preflight(monkeypatch, options):
    monkeypatch.setattr(sys, 'argv', ['preflight.py', '--target-revision', 'next', *options])
    with pytest.raises(SystemExit) as error:
        preflight.main()
    assert error.value.code == 2


def test_exact_destination_and_redacted_failure(monkeypatch, capsys):
    def fail(config, revision):
        assert config.attributes['migration_guard']
        assert revision == 'next'
        print('private-output')
        raise RuntimeError('private-driver-detail')

    upgrade = Mock(side_effect=fail)
    monkeypatch.setattr(command, 'upgrade', upgrade)
    with pytest.raises(SystemExit, match='^MIGRATION_SESSION_FAILED$'):
        manage.migrate_approved('postgresql+psycopg://synthetic.invalid/fixture', STEP)
    assert upgrade.call_args.args[1] == 'next'
    assert not any(capsys.readouterr())


def test_explicit_transaction_boundaries_cannot_hide_in_batches():
    for statement in ('COMMIT', 'END WORK', 'ABORT', 'ROLLBACK', "PREPARE TRANSACTION 'example'",
                      'CoMmIt /* nested /* */ */ AND CHAIN', 'ROLLBACK WORK AND NO CHAIN'):
        assert transaction_control('SELECT 1; /* comment */ ' + statement)
    assert transaction_control('CREATE TRIGGER t AFTER INSERT ON x EXECUTE FUNCTION begin(); COMMIT; END')
    assert not transaction_control("DO $$ BEGIN PERFORM 'COMMIT'; END $$; SELECT 2")


@pytest.fixture
def offline_checkout(migration):
    """Run the PostgreSQL dialect and real SQLAlchemy execution paths with a recording pool."""
    raw = MagicMock()
    raw.cursor.return_value.description = None
    engine = Engine(Mock(), PGDialect_psycopg(), make_url('postgresql+psycopg://'))
    engine.dialect.dbapi = SimpleNamespace(Error=OSError)
    engine.pool.connect.return_value = raw
    with writer.guarded_connection(engine) as db, db.begin():
        migration.connection = db
        yield raw


@pytest.mark.parametrize('attempt', [
    lambda db: db.connection.driver_connection.execute('COMMIT'),
    lambda db: db.connection.driver_connection.cursor().execute('COMMIT'),
    lambda db: db.connection.dbapi_connection.execute('END'),
    lambda db: db.connection.driver_connection.pgconn.exec_(b'COMMIT'),
    lambda db: db.connection.commit(),
    lambda db: db.connection.rollback(),
    lambda db: db.connection.execute('ROLLBACK'),
    lambda db: db.connection.cursor().execute('SELECT 1; END WORK'),
    lambda db: db.connection.cursor().executemany('COMMIT', [()]),
    lambda db: db.connection.cursor().execute(b'COMMIT'),
    lambda db: db.connection.cursor().copy('COMMIT'),
    lambda db: db.connection.cursor().connection.execute('COMMIT'),
    lambda db: db.connection.cursor('named').execute('COMMIT'),
    lambda db: db.exec_driver_sql('SELECT 1; COMMIT AND CHAIN'),
])
def test_transaction_break_never_reaches_driver(migration, offline_checkout, attempt):
    raw = offline_checkout
    with pytest.raises(writer.Refused, match='MIGRATION_(TRANSACTION_CONTROL|DRIVER_ACCESS)'):
        STEP.apply(migration, Mock(return_value=['next']), lambda: attempt(migration.connection))
    raw.driver_connection.execute.assert_not_called()
    raw.driver_connection.cursor.assert_not_called()
    raw.dbapi_connection.execute.assert_not_called()
    raw.driver_connection.pgconn.exec_.assert_not_called()
    raw.commit.assert_not_called()
    raw.rollback.assert_not_called()
    raw.execute.assert_not_called()
    raw.cursor.return_value.execute.assert_called_once()
    assert raw.cursor.return_value.execute.call_args.args[0] == 'LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE NOWAIT'
    raw.cursor.return_value.executemany.assert_not_called()
    raw.cursor.return_value.copy.assert_not_called()
    raw.cursor.return_value.connection.execute.assert_not_called()


def test_approved_bind_allows_normal_sql_and_batches(migration, offline_checkout):
    db = migration.connection
    cursor = offline_checkout.cursor.return_value

    def run():
        db.exec_driver_sql('CREATE TABLE probe (id integer)')
        db.execute(text('INSERT INTO probe VALUES (:id)'), [{'id': 1}, {'id': 2}])
        cursor.description = [('id', None, None, None, None, None, None)]
        cursor.fetchall.return_value = [(1,), (2,)]
        assert db.scalars(text('SELECT id FROM probe')).all() == [1, 2]

    STEP.apply(migration, Mock(return_value=['next']), run)
    assert cursor.execute.call_args_list[1].args[0] == 'CREATE TABLE probe (id integer)'
    cursor.executemany.assert_called_once_with('INSERT INTO probe VALUES (%(id)s)', [{'id': 1}, {'id': 2}])
    assert db.connection.driver_connection is offline_checkout.driver_connection


@pytest.mark.parametrize('is_worker', [True, False])
def test_runtime_approval_requires_role_permissions_and_exact_head(monkeypatch, is_worker):
    settings = SimpleNamespace(environment='production', database_url='postgresql+psycopg://synthetic.invalid/fixture', check=Mock())
    monkeypatch.setattr(preflight, 'bundle_directory', MagicMock())
    monkeypatch.setattr(preflight, 'supported_revision', lambda directory: 'next')
    engine = MagicMock()
    engine.dialect.name = 'postgresql'
    db = engine.connect.return_value.__enter__.return_value
    db.exec_driver_sql.return_value.scalar_one.return_value = True
    db.scalars.return_value.all.return_value = ['next']
    monkeypatch.setattr(preflight, 'create_engine', Mock(return_value=engine))
    inspector = Mock()
    inspector.get_table_names.return_value = preflight.m.Base.metadata.tables.keys()
    monkeypatch.setattr(preflight, 'schema_inspect', Mock(return_value=inspector))
    permissions = Mock(return_value=['private-finding'])
    monkeypatch.setattr(preflight, 'runtime_privilege_findings', permissions)

    def verify(**options):
        checks = {'connect': True, 'require_production': True, 'target_revision': 'next', **options}
        return preflight.inspect(settings, worker=is_worker, **checks)

    for override in ({'connect': False}, {'require_production': False}, {'target_revision': 'old'}):
        assert not verify(**override)['passed']
    engine.connect.assert_not_called()
    refused = verify()
    assert not refused['passed'] and 'private-finding' not in json.dumps(refused)
    assert permissions.call_args.args == (db,)
    settings.check.assert_called_with(require_authentication=not is_worker)
    permissions.return_value = []
    assert verify()['passed']
    db.scalars.return_value.all.return_value = ['next', 'other']
    assert not verify()['passed']
    db.exec_driver_sql.return_value.scalar_one.return_value = False
    db.scalars.return_value.all.return_value = ['next']
    assert not verify()['passed']


@pytest.fixture
def approved_database(tmp_path, monkeypatch, postgres_worker_url, request):
    """A two-revision release using the real env.py and a dedicated disposable database."""
    from .conftest import postgres_database

    versions = tmp_path / 'versions'
    versions.mkdir()
    (versions / 'prior.py').write_text("revision = 'prior'\ndown_revision = None\n")
    source = SOURCE + """
from alembic import op
import sqlalchemy as sa
def upgrade():
    op.create_table('approved_probe', sa.Column('id', sa.Integer, primary_key=True))
""" + getattr(request, 'param', '')
    (versions / 'next.py').write_text(source)
    checksum = sha256(source.encode()).hexdigest()
    record = {'sha256': checksum, 'class': 'destructive',
              'review': 'Synthetic one-step migration for transaction and exclusion qualification.'}
    monkeypatch.setattr(safety, 'read_json', lambda *args: {'next': record})
    config_for = manage.alembic_config

    def config(url):
        candidate = config_for(url)
        candidate.set_main_option('version_locations', str(versions))
        return candidate

    monkeypatch.setattr(manage, 'alembic_config', config)
    with postgres_database(postgres_worker_url, 'rota_test_' + uuid4().hex) as url:
        command.stamp(config(url), 'prior')
        engine = create_engine(url)
        try:
            yield url, engine, replace(STEP, checksum=checksum)
        finally:
            engine.dispose()


@pytest.mark.postgres
@pytest.mark.parametrize('approved_database', [
    '    op.get_bind().execute(sa.text("INSERT INTO approved_probe VALUES (:id)"), [{"id": 1}, {"id": 2}])\n',
], indirect=True)
def test_postgres_ordinary_and_approved_writers_exclude_each_other_through_commit(approved_database, monkeypatch):
    url, engine, step = approved_database
    assert manage.check_migrations(url, ['next']) == ['next']
    with engine.connect() as other:
        writer.exclude_writers(other)
        other.commit()  # An ordinary writer may cross Alembic autocommit boundaries.
        with pytest.raises(writer.Refused, match='WRITER_BUSY'):
            manage.migrate(url)
        with pytest.raises(SystemExit, match='WRITER_BUSY'):
            manage.migrate_approved(url, step)
    engine.dispose()  # End the session that held the lock.
    with engine.connect() as reader:
        assert reader.scalar(text('SELECT version_num FROM alembic_version')) == 'prior'
        with pytest.raises(SystemExit, match='VERSION_BUSY'):
            manage.migrate_approved(url, step)
    original = manage._check_pending_migrations
    observed = []

    def check(db, script, confirmed):
        result = original(db, script, confirmed)

        def excluded(phase):
            with engine.connect() as other, pytest.raises(writer.Refused, match='WRITER_BUSY'):
                writer.exclude_writers(other, reading=True)
            with engine.connect() as legacy, pytest.raises(DBAPIError) as busy:
                legacy.exec_driver_sql('LOCK TABLE alembic_version IN ACCESS SHARE MODE NOWAIT')
            assert busy.value.orig.sqlstate == '55P03'
            observed.append(phase)

        def running(_db, _cursor, sql, *_):
            if 'CREATE TABLE approved_probe' in sql:
                excluded('ddl')

        event.listen(db, 'before_cursor_execute', running)
        event.listen(db, 'commit', lambda _: excluded('commit'))
        return result

    monkeypatch.setattr(manage, '_check_pending_migrations', check)
    manage.migrate_approved(url, step)
    assert observed == ['ddl', 'commit']
    manage.migrate_approved(url, replace(step, source='next', confirmation=None))
    assert observed == ['ddl', 'commit', 'commit']
    with engine.begin() as db:
        assert db.scalars(text('SELECT version_num FROM alembic_version')).all() == ['next']
        assert db.scalars(text('SELECT id FROM approved_probe ORDER BY id')).all() == [1, 2]


@pytest.mark.postgres
def test_postgres_refuses_changed_head_after_backup(approved_database):
    url, engine, step = approved_database
    assert manage.check_migrations(url, ['next']) == ['next']
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE alembic_version SET version_num='sibling'")
    with pytest.raises(SystemExit, match='SOURCE_MISMATCH'):
        manage.migrate_approved(url, step)
    with engine.connect() as db:
        assert db.scalar(text("SELECT to_regclass('approved_probe')")) is None
        assert db.scalars(text('SELECT version_num FROM alembic_version')).all() == ['sibling']


@pytest.mark.postgres
@pytest.mark.parametrize('approved_database,reason', [
    ('    with op.get_context().autocommit_block():\n        pass\n', 'DRIVER_ACCESS'),
    ('    op.execute("COMMIT")\n', 'TRANSACTION_CONTROL'),
    ('    op.get_bind().connection.driver_connection.execute("COMMIT")\n', 'DRIVER_ACCESS'),
    ('    op.get_bind().connection.driver_connection.cursor().execute("COMMIT")\n', 'DRIVER_ACCESS'),
    ('    op.get_bind().connection.cursor().execute("SELECT 1; END WORK")\n', 'TRANSACTION_CONTROL'),
    ('    op.get_bind().connection.cursor().executemany("COMMIT", [()])\n', 'TRANSACTION_CONTROL'),
    ('    op.execute("INSERT INTO alembic_version VALUES (\'extra\')")\n', 'POST_HEAD_MISMATCH'),
], indirect=['approved_database'])
def test_postgres_transaction_break_or_bad_final_head_rolls_back(approved_database, reason):
    url, engine, step = approved_database
    with pytest.raises(SystemExit, match=f'^MIGRATION_{reason}$'):
        manage.migrate_approved(url, step)
    with engine.connect() as db:
        assert db.scalar(text("SELECT to_regclass('approved_probe')")) is None
        assert db.scalars(text('SELECT version_num FROM alembic_version')).all() == ['prior']


@pytest.mark.postgres
def test_postgres_current_head_needs_both_runtime_checks(pg, runtime, runtime_preflight_root,
                                                       common_passwords_file, monkeypatch):
    from .test_deployment_preflight import clean_env, production

    users = runtime_preflight_root / 'users.yml'
    users.write_text('{}')
    head = preflight.supported_revision(runtime_preflight_root / 'migrations')
    with monkeypatch.context() as env:
        clean_env(env)
        for engine, is_worker, allowed in (
            (runtime.app.state.engine, False, True), (runtime.worker_engine, True, True),
            (pg.app.state.engine, False, False), (pg.app.state.engine, True, False),
        ):
            settings = production(database_url=engine.url.render_as_string(hide_password=False),
                                  identity_users_file=str(users), common_passwords_file=str(common_passwords_file),
                                  fmuc_data_key='01' * 32)
            result = preflight.inspect(settings, connect=True, require_production=True, worker=is_worker,
                                       root=runtime_preflight_root, target_revision=head)
            checks = {check['check']: check['status'] for check in result['checks']}
            assert checks['database_migration'] == 'passed'
            assert checks['runtime_privileges'] == ('passed' if allowed else 'failed')
            assert result['passed'] is allowed
