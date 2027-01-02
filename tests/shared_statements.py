"""SQL compiled once per test worker, as a server compiles it once per process.

SQLAlchemy keeps compiled statements per engine, and every test makes new engines, so each test compiled everything again.
Here the engines of the two test dialects also look in one shared store, and share only what never changes:

- **The store holds masters.** A master is what compiling wrote, without the dialect. Nobody executes it. An engine makes a copy of its own, for its own dialect, and keeps that in its own cache.
- **A dialect shares for its settings at its first statement.** Setting or deleting anything afterwards, on the dialect or on
  a helper, ends the sharing for that dialect for good, and empties its own cache. There is no way back.
- **Only plain settings are shared:** numbers, text, and what a module holds for as long as the worker lives. Anything else,
  and anything this file does not know of, means that the engine compiles its own.

A test about a cold cache is marked `own_statements`."""
from enum import Enum
from itertools import count
import sys
from threading import RLock, local
from types import BuiltinFunctionType, FunctionType, ModuleType

from sqlalchemy.dialects import registry
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.util.langhelpers import memoized_property

OWN_STATEMENTS, SHARED_STATEMENTS, SETTINGS = 500, 2000, 32
# About a connection, never about a statement: event listeners, the pool's health check, the isolation levels on offer, what
# psycopg is told about JSON and network addresses (each of those settings is compared itself), the version of the driver
# (compared as the driver), and the number that reading the indexes of a PostgreSQL table looks up once.
CONNECTION = {'dispatch', 'do_ping', '_gen_allowed_isolation_levels', '_psycopg_adapters_map', 'dbapi_version',
              '_pg_am_btree_oid'}
HELPERS = ('identifier_preparer', 'type_compiler', 'type_compiler_instance')
sharing = True
_guard = RLock()  # around the settings of every dialect here, and the list of those that are shared
_shared_settings = {}


def _worked_out(*classes):
    """What a dialect, helper or statement works out from the rest when it is first asked for."""
    return {name for cls in classes for base in cls.__mro__ for name, value in vars(base).items()
            if isinstance(value, memoized_property) or 'memoized' in type(value).__name__.lower()}


class Statements:
    """Compiled statements, never more than a fixed number. A full store first drops the half used longest ago, in one pass."""

    def __init__(self, size):
        self._size, self._lock, self._uses, self._kept = size, RLock(), count(), {}

    def get(self, key):
        with self._lock:
            if (entry := self._kept.get(key)) is None:
                return None
            entry[1] = next(self._uses)
            return entry[0]

    def put(self, key, value):
        with self._lock:
            if len(self._kept) >= self._size and key not in self._kept:
                newest = sorted(self._kept.items(), key=lambda item: item[1][1])[-(self._size // 2):]
                self._kept = dict(newest)
            self._kept[key] = [value, next(self._uses)]

    def clear(self):
        with self._lock:
            self._kept = {}

    def __len__(self):
        with self._lock:
            return len(self._kept)


MASTERS = Statements(SHARED_STATEMENTS)


class EngineStatements:
    """One engine's statement cache, as SQLAlchemy uses it. It asks the store for what this engine has not compiled."""

    def __init__(self, dialect):
        self._dialect, self._asked = dialect, local()
        self._own, self._settings = Statements(OWN_STATEMENTS), None  # the settings that it shares, or False for never

    def stop(self):
        """Compile everything anew from here on, and never share again. Call it under the guard."""
        self._own, self._settings = Statements(OWN_STATEMENTS), False

    def get(self, key):
        with _guard:
            if not sharing and self._settings is not False:
                self.stop()
            if self._settings is None:
                self._settings = _settings_to_share(self._dialect)
            own, settings = self._own, self._settings
        self._asked.now = key, own
        if (compiled := own.get(key)) is None and settings is not False and _classes_unchanged():
            if (master := MASTERS.get((settings, *key[1:]))) is not None:
                compiled = _copy_for(master, self._dialect)
                own.put(key, compiled)
        return compiled

    def __setitem__(self, key, compiled):
        asked, own = getattr(self._asked, 'now', (None, None))
        self._asked.now = None, None
        if asked is not key:
            return
        own.put(key, compiled)
        # Read only now: if anything changed while this was compiled, the sharing has ended, and nobody asks `own` again.
        if (settings := self._settings) is not False and _classes_unchanged():
            if compiled.preparer is self._dialect.identifier_preparer:
                MASTERS.put((settings, *key[1:]), _master(compiled))

    def clear(self):
        with _guard:
            self.stop()

    def __len__(self):
        return len(self._own)

    def __bool__(self):
        return True


def _master(compiled):
    """Taken before anybody executes it, so it holds only what compiling wrote."""
    return type(compiled), {name: value for name, value in vars(compiled).items() if name not in ('dialect', 'preparer')}


def _copy_for(master, dialect):
    cls, kept = master
    compiled = cls.__new__(cls)
    vars(compiled).update(kept, dialect=dialect, preparer=dialect.identifier_preparer)
    return compiled


def _plain(value):
    """Whether a value can neither change nor belong to a test."""
    if value is None or type(value) in (bool, int, float, str, bytes) or isinstance(value, ModuleType):
        return True
    if type(value) is tuple:
        return all(type(part) in (int, str) for part in value)  # such as a version
    if isinstance(value, Enum):
        return _plain(type(value))
    if isinstance(value, (type, FunctionType, BuiltinFunctionType)):
        # Not one made by a test, or a method: only what its module holds for as long as the worker lives.
        return getattr(sys.modules.get(value.__module__), value.__qualname__, None) is value
    return False


def _plain_settings(owner, skip):
    found = tuple((name, type(value), value) for name, value in sorted(vars(owner).items()) if name not in skip)
    return found if all(_plain(value) for _, _, value in found) else None


def _settings_to_share(dialect):
    """An object that stands for these settings, the same for every dialect that has them, or False."""
    cls = type(dialect)
    found = [cls, _plain_settings(dialect, {*CONNECTION, *cls.worked_out, *HELPERS, '_statements'})]
    for name in HELPERS:
        helper = vars(dialect).get(name)
        if type(helper) is not (cls.preparer if name == 'identifier_preparer' else cls.type_compiler_cls):
            return False
        found.append(_plain_settings(helper, {'dialect', '_strings'}))
    if None in found:
        return False
    found = tuple(found)
    if found not in _shared_settings and len(_shared_settings) >= SETTINGS:
        return False
    return _shared_settings.setdefault(found, object())


def _changing(dialect, name):
    """Something on a dialect, or on a helper of it, is about to be set or deleted."""
    if (statements := vars(dialect).get('_statements')) is None or name in CONNECTION:
        return
    # Before its first statement a dialect still finds out about its server. What it works out itself is never set.
    if statements._settings is not None or name in type(dialect).worked_out:
        statements.stop()


class _Dialect:
    def __setattr__(self, name, value):
        with _guard:
            _changing(self, name)
            super().__setattr__(name, value)

    def __delattr__(self, name):
        with _guard:
            _changing(self, name)
            super().__delattr__(name)

    @classmethod
    def engine_created(cls, engine):
        if sharing and engine._compiled_cache is not None:
            vars(engine.dialect)['_statements'] = engine._compiled_cache = EngineStatements(engine.dialect)


class _Helper:
    def _changing(self, name):
        dialect = vars(self).get('dialect')
        if dialect is not None and any(vars(dialect).get(helper) is self for helper in HELPERS):
            _changing(dialect, name)

    def __setattr__(self, name, value):
        with _guard:
            self._changing(name)
            super().__setattr__(name, value)

    def __delattr__(self, name):
        with _guard:
            self._changing(name)
            super().__delattr__(name)


class SharedSQLite(_Dialect, SQLiteDialect_pysqlite):
    supports_statement_cache = True
    preparer = type('SharedSQLitePreparer', (_Helper, SQLiteDialect_pysqlite.preparer), {})
    type_compiler_cls = type('SharedSQLiteTypes', (_Helper, SQLiteDialect_pysqlite.type_compiler_cls), {})


class SharedPostgres(_Dialect, PGDialect_psycopg):
    supports_statement_cache = True
    preparer = type('SharedPostgresPreparer', (_Helper, PGDialect_psycopg.preparer), {})
    type_compiler_cls = type('SharedPostgresTypes', (_Helper, PGDialect_psycopg.type_compiler_cls), {})


DIALECTS = SharedSQLite, SharedPostgres
for _dialect in DIALECTS:
    _dialect.worked_out = _worked_out(_dialect) | {'_type_memos'}
_classes = []  # what each class that writes SQL held when the worker began


def _classes_unchanged():
    """Whether nobody has patched a class that writes SQL: that changes every dialect at once."""
    return all(vars(cls) == held for cls, held in _classes)


def use():
    registry.register('sqlite', __name__, SharedSQLite.__name__)
    registry.register('postgresql.psycopg', __name__, SharedPostgres.__name__)
    if not _classes:
        writers = {base: None for dialect in DIALECTS for cls in (
            dialect, dialect.statement_compiler, dialect.preparer, dialect.type_compiler_cls) for base in cls.__mro__}
        _classes.extend((cls, dict(vars(cls))) for cls in writers if cls is not object)
