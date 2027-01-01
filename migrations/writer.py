"""PostgreSQL exclusion shared by the online Alembic environment and runtime checks."""
from dataclasses import dataclass
import re
import warnings

from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

from migrations import safety
from migrations.source_safety import scan_cache
from migrations.sql_safety import transaction_control


class Refused(RuntimeError):
    """Only fixed diagnostic codes, never connection or migration output."""


# One key per database, including before the version table exists. Ordinary migrations
# can commit between steps, so their lock lives until env.py closes its dedicated session.
_KEY = "hashtextextended('shiftez.alembic_version', 0)"


def exclude_writers(db, *, reading=False):
    lock = 'pg_try_advisory_xact_lock_shared' if reading else 'pg_try_advisory_lock'
    if db.exec_driver_sql(f'SELECT {lock}({_KEY})').scalar_one() is not True:
        raise Refused('MIGRATION_WRITER_BUSY')


def _check_sql(statement):
    if not isinstance(statement, str) or transaction_control(statement):
        raise Refused('MIGRATION_TRANSACTION_CONTROL')


class _MigrationCursor:
    """Only the DBAPI operations needed by SQLAlchemy. Never leak the cursor or its connection."""

    def __init__(self, cursor):
        self._cursor = cursor

    def __getattr__(self, name):
        if name in {'description', 'rowcount', 'arraysize', 'lastrowid', 'fetchone', 'fetchmany', 'fetchall', 'close'}:
            return getattr(self._cursor, name)
        raise Refused('MIGRATION_DRIVER_ACCESS')

    def execute(self, statement, *args):
        _check_sql(statement)
        self._cursor.execute(statement, *args)
        return self

    def executemany(self, statement, parameters):
        _check_sql(statement)
        self._cursor.executemany(statement, parameters)


class _MigrationDBAPI:
    """Restrict this checkout during upgrade only, including access through result cursors."""

    def __init__(self, checkout):
        self._checkout = checkout
        self._running = False

    def __getattr__(self, name):
        if self._running and name not in {'info', 'is_valid', 'closed', 'broken'}:
            raise Refused('MIGRATION_DRIVER_ACCESS')
        return getattr(self._checkout, name)

    def cursor(self, *args, **kwargs):
        if not self._running:
            return self._checkout.cursor(*args, **kwargs)
        if args or kwargs:
            raise Refused('MIGRATION_DRIVER_ACCESS')
        return _MigrationCursor(self._checkout.cursor())

    def _run_step(self, run):
        # psycopg's nested transaction protects commit() but cannot stop SQL COMMIT.
        # Keep the actual driver private while the migration owns the bind.
        with self._checkout.driver_connection.transaction():
            self._running = True
            try:
                run()
            finally:
                self._running = False


def guarded_connection(engine):
    return Connection(engine, connection=_MigrationDBAPI(engine.raw_connection()))


@dataclass(frozen=True)
class Approval:
    source: str
    target: str
    checksum: str
    confirmation: str | None = None

    def __post_init__(self):
        if (not all(re.fullmatch(r'[a-zA-Z0-9_]+', value) for value in (self.source, self.target))
                or not re.fullmatch(r'[0-9a-f]{64}', self.checksum)):
            raise Refused('MIGRATION_APPROVAL_INVALID')

    def validate(self, script, current):
        if current != (self.source,):
            raise Refused('MIGRATION_SOURCE_MISMATCH')
        with warnings.catch_warnings():
            warnings.filterwarnings('error', 'Revision .* is present more than once')
            if script.get_heads() != [self.target]:
                raise Refused('MIGRATION_TARGET_MISMATCH')
        target = script.get_revision(self.target)
        if (target.revision != self.target or target.dependencies is not None
                or isinstance(target.down_revision, tuple)
                or (self.source != self.target and target.down_revision != self.source)):
            raise Refused('MIGRATION_PARENT_MISMATCH')
        path = target.path
        declared, record = safety.declaration(path)
        if (not record or record.get('sha256') != self.checksum or record.get('class') != declared
                or safety.revision(path) != self.target or safety.declaration_errors(path)):
            raise Refused('MIGRATION_DECLARATION_INVALID')
        advance = self.source != self.target
        required = self.target if advance and safety.needs_confirmation(path) else None
        if self.confirmation != required:
            raise Refused('MIGRATION_CONFIRMATION_MISMATCH')
        return [self.target] if advance else []

    def apply(self, migration, check_pending, run):
        db = migration.connection
        if (db.dialect.name != 'postgresql' or db.dialect.driver != 'psycopg'
                or not db.in_transaction() or not isinstance(db.connection, _MigrationDBAPI)):
            raise Refused('MIGRATION_SESSION_REQUIRED')
        # EXCLUSIVE permits a legacy Alembic client to read the old head and start
        # (possibly autocommit) DDL before it attempts to update the version row.
        try:
            db.exec_driver_sql('LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE NOWAIT')
        except DBAPIError as error:
            if getattr(error.orig, 'sqlstate', None) == '55P03':
                raise Refused('MIGRATION_VERSION_BUSY') from None
            raise
        with scan_cache():
            expected = self.validate(migration.script, migration.get_current_heads())
            confirmed = (self.confirmation,) if self.confirmation else ()
            if check_pending(db, migration.script, confirmed) != expected:
                raise Refused('MIGRATION_PENDING_MISMATCH')
        if expected:
            db.connection._run_step(run)
        if migration.get_current_heads() != (self.target,):
            raise Refused('MIGRATION_POST_HEAD_MISMATCH')
