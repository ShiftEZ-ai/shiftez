"""PostgreSQL exclusion shared by the online Alembic environment and runtime checks."""
from dataclasses import dataclass
import re
import warnings

from sqlalchemy import event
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


def _reject_transaction_sql(_db, _cursor, statement, *_):
    if transaction_control(statement):
        raise Refused('MIGRATION_TRANSACTION_CONTROL')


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
        if db.dialect.name != 'postgresql' or db.dialect.driver != 'psycopg' or not db.in_transaction():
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
            # Inside the existing transaction psycopg creates a savepoint and forbids
            # commit() (including Alembic autocommit_block). Reject SQL equivalents too.
            event.listen(db, 'before_cursor_execute', _reject_transaction_sql)
            try:
                with db.connection.driver_connection.transaction():
                    run()
            finally:
                event.remove(db, 'before_cursor_execute', _reject_transaction_sql)
        if migration.get_current_heads() != (self.target,):
            raise Refused('MIGRATION_POST_HEAD_MISMATCH')
