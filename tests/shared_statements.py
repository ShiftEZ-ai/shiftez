"""SQL compiled once per test worker, as a server compiles it once per process.

SQLAlchemy keeps compiled statements per engine, and every test makes new engines, so each test compiled everything again.
The engines of the dialects registered here share one cache instead. A statement is found by a token that stands for all
settings of the dialect, not by the dialect: a token never changes, so an entry can always be found and deleted again, also
after its dialect has changed. A dialect whose settings change gets another token and takes back what it compiled. A
setting that differs, or one this file does not know of, means that nothing is shared. A test about a cold cache is marked
`own_statements`."""
from threading import Lock, local

from sqlalchemy.dialects import registry
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.util import LRUCache, memoized_property

# About a connection, never about a statement: event listeners, the pool's health check, the isolation levels on offer, what
# psycopg is told about JSON and network addresses (each of those settings is compared itself), and the number that reading
# the indexes of a PostgreSQL table looks up once.
CONNECTION = {'dispatch', 'do_ping', '_gen_allowed_isolation_levels', '_psycopg_adapters_map', '_pg_am_btree_oid'}
# What a dialect or its helper has worked out from its other settings so far: each type, each quoted name.
MEMOS = {'_type_memos', '_strings'} | {
    name for dialect in (SQLiteDialect_pysqlite, PGDialect_psycopg) for cls in dialect.__mro__
    for name, value in vars(cls).items() if isinstance(value, memoized_property)}
OURS = {'_token', '_changes', '_compiled_here'}
_known, _guard = [], Lock()
sharing = True


def _settings(owner, dialect):
    return {name: (type(value), _settings(value, dialect)) if getattr(value, 'dialect', None) is dialect else value
            for name, value in vars(owner).copy().items()
            if value is not dialect and name not in MEMOS and name not in CONNECTION and name not in OURS}


class SharesStatements:
    """A dialect as it is, with SQLAlchemy's own identity and hash, that notices when one of its settings is set."""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name in CONNECTION or name in MEMOS:
            return
        with _guard:
            mine = vars(self)
            mine['_changes'] = mine.get('_changes', 0) + 1
            mine.pop('_token', None)
            compiled_here = mine.pop('_compiled_here', ())
        for key in compiled_here:
            STATEMENTS.cache.pop(key, None)

    def statement_token(self):
        """The same object for every dialect with these settings."""
        mine = vars(self)
        while (token := mine.get('_token')) is None:
            changes = mine.get('_changes')
            settings = type(self), _settings(self, self)
            with _guard:
                token = next((token for known, token in _known if known == settings), None)
                if token is None:
                    _known.append((settings, token := object()))
                if mine.get('_changes') == changes:  # otherwise a setting was set meanwhile: read them again
                    mine['_token'] = token
        return token

    @classmethod
    def engine_created(cls, engine):
        if sharing and engine._compiled_cache is not None:
            engine._compiled_cache = STATEMENTS  # where `clear_compiled_cache` and a test's own `clear` also look


class SharedStatements:
    """What SQLAlchemy asks of a statement cache. Its key begins with the dialect, whose token takes that place here."""

    def __init__(self, size=1500):
        # SQLAlchemy's own cache, which the threads of one engine share already: it drops the statements used least recently.
        self.cache = LRUCache(size)
        self._asked = local()

    def get(self, key, default=None):
        dialect, *rest = key
        self._asked.token = token = dialect.statement_token()
        return self.cache.get((token, *rest), default)

    def __setitem__(self, key, compiled):
        dialect, *rest = key
        token = dialect.statement_token()
        # Compiled while a setting changed, or by something other than the dialect that asks: it belongs to no token.
        if token is not getattr(self._asked, 'token', None) or compiled.dialect is not dialect:
            return
        kept = token, *rest
        self.cache[kept] = compiled
        with _guard:
            if vars(dialect).get('_token') is token:
                vars(dialect).setdefault('_compiled_here', []).append(kept)
                return
        self.cache.pop(kept, None)

    def __len__(self):
        return len(self.cache)

    def __bool__(self):
        return True

    def clear(self):
        self.cache.clear()


STATEMENTS = SharedStatements()


class SharedSQLite(SharesStatements, SQLiteDialect_pysqlite):
    supports_statement_cache = True


class SharedPostgres(SharesStatements, PGDialect_psycopg):
    supports_statement_cache = True


def use():
    registry.register('sqlite', __name__, SharedSQLite.__name__)
    registry.register('postgresql.psycopg', __name__, SharedPostgres.__name__)
