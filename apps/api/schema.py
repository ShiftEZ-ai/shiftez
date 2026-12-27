"""Read the one supported schema head from the packaged migration graph.

This avoids a second hand-maintained revision constant drifting after a migration.
Release files are immutable for a running process; deploy/restart with new code.

Two releases share one database during a rolling deploy and after a rollback. A migration can therefore name exactly
one other revision, never a range (what the two statements promise: DELIVERY.md, Schema Compatibility Between Releases):

- COMPATIBLE_RELEASE: the release packaged with that revision also runs on this migration's schema. That release does
  not contain this migration, so the migration step records the statement as the comment of ``alembic_version``. Only
  the owner of the table can write it; the API and the worker can only read it.
- COMPATIBLE_SCHEMA: this release also runs on that earlier schema.

Every other revision is refused, and so are several recorded heads. SQLite has no comments: only the exact revision is
accepted there, plus the earlier schema a release names itself.
"""
from functools import lru_cache
import logging
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory

MIGRATIONS = Path(__file__).resolve().parents[2] / 'migrations'


def _head(migrations):
    config = Config()
    config.set_main_option('script_location', str(migrations.resolve()))
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    if len(heads) != 1:
        raise RuntimeError('The packaged release must have exactly one supported migration head')
    return scripts.get_revision(heads[0])


@lru_cache(maxsize=4)
def supported_revision(migrations: Path = MIGRATIONS) -> str:
    return _head(migrations).revision


@lru_cache(maxsize=4)
def earlier_schema(migrations: Path = MIGRATIONS) -> str | None:
    """The one earlier schema this release says it also runs on."""
    return getattr(_head(migrations).module, 'COMPATIBLE_SCHEMA', None)


def compatibility_note(schema, release):
    """Read by releases that are already running: never change this text."""
    return f'schema {schema} also runs release {release}'


def accepts_schema(db):
    """Whether this release runs on the recorded schema: its own, or one that names it or that it names, exactly."""
    from sqlalchemy import text
    versions = list(db.scalars(text("SELECT version_num FROM alembic_version")))
    own = supported_revision()
    if versions == [own]:
        return True
    if len(versions) != 1:
        return False
    if versions == [earlier_schema()]:
        return True
    if db.get_bind().dialect.name != 'postgresql':
        return False
    # The note names its schema, so one left by another migration, or read during the next one, never matches.
    note = db.scalar(text("SELECT obj_description(to_regclass('alembic_version'), 'pg_class')"))
    return note == compatibility_note(versions[0], own)


def require_current_schema(db):
    """Fail closed before operational writes on an uninitialised/incompatible DB."""
    from sqlalchemy.exc import SQLAlchemyError
    from .errors import Problem, require
    try:
        accepted = accepts_schema(db)
    except SQLAlchemyError as exc:
        # The fault stays visible as codes; its statement and driver message (which can name the server) never
        # reach the 503's logged traceback.
        original = getattr(exc, "orig", None)
        logging.getLogger("rota.db").warning("database_schema_unavailable", extra={
            "error_code": getattr(original, "sqlstate", None) or type(original or exc).__name__,
            "exception_type": type(exc).__name__})
        raise Problem(503, "DATABASE_NOT_READY", "Database schema is unavailable; no operational change was committed") from None
    require(accepted, "MIGRATION_REQUIRED",
            "Database is not at the supported migration revision; no operational change was committed", 503)
