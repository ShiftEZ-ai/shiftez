"""SQL compiled once per test worker, as a server compiles it once per process.

SQLAlchemy finds a compiled statement by its dialect object, and every engine has one of its own, so each test's engines
compiled everything again. The dialects registered here are equal when all their settings are, and their engines share one
cache. The settings are compared once per engine, not on every lookup. A setting that differs, or one this file does not
know of, means that nothing is shared. A test about a cold cache is marked `own_statements`."""
from threading import Lock

from sqlalchemy.dialects import registry
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.util import LRUCache, memoized_property

# SQLAlchemy's own cache, which the threads of one engine share already: it drops the statements used least recently.
STATEMENTS = LRUCache(1500)
# About a connection, never about a statement: event listeners, the pool's health check, the isolation levels on offer, and
# what psycopg is told about JSON and network addresses (each of those settings is compared itself).
CONNECTION = {'dispatch', 'do_ping', '_gen_allowed_isolation_levels', '_psycopg_adapters_map'}
# What a dialect or its helper has worked out from its other settings so far: each type, each quoted name.
MEMOS = {'_kind', '_type_memos', '_strings'} | {
    name for dialect in (SQLiteDialect_pysqlite, PGDialect_psycopg) for cls in dialect.__mro__
    for name, value in vars(cls).items() if isinstance(value, memoized_property)}
_kinds, _guard = [], Lock()
sharing = True


def _settings(owner, dialect):
    return {name: (type(value), _settings(value, dialect)) if getattr(value, 'dialect', None) is dialect else value
            for name, value in vars(owner).copy().items()
            if value is not dialect and name not in MEMOS and name not in CONNECTION}


class SharesStatements:
    def _statement_kind(self):
        kind = vars(self).get('_kind')
        if kind is None:
            settings = type(self), _settings(self, self)
            with _guard:
                kind = next((known for known in _kinds if sharing and known[0] == settings), None)
                if kind is None:
                    kind = (settings,)
                    if sharing:
                        _kinds.append(kind)
            vars(self)['_kind'] = kind
        return kind

    def __setattr__(self, name, value):
        vars(self).pop('_kind', None)
        super().__setattr__(name, value)

    def __hash__(self):
        return id(self._statement_kind())

    def __eq__(self, other):
        return self is other or isinstance(other, SharesStatements) and self._statement_kind() is other._statement_kind()

    @classmethod
    def engine_created(cls, engine):
        if sharing:
            engine._compiled_cache = STATEMENTS  # where `clear_compiled_cache` and a test's own `clear` also look


class SharedSQLite(SharesStatements, SQLiteDialect_pysqlite):
    supports_statement_cache = True


class SharedPostgres(SharesStatements, PGDialect_psycopg):
    supports_statement_cache = True


def use():
    registry.register('sqlite', __name__, SharedSQLite.__name__)
    registry.register('postgresql.psycopg', __name__, SharedPostgres.__name__)
