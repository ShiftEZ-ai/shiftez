"""SQL compiled once per worker for the browser tests' SQLite engines, as a server compiles it once per process.

SQLAlchemy finds a compiled statement by its dialect object, the statement and how it is called. Every engine has a
dialect of its own, so each test's two engines compiled everything again. Here the tests' SQLite dialect counts as equal
to another when every one of its attributes does, which is what a compiled statement and its bind and result processors
can depend on. An attribute this file does not know of, or one that differs, means the statement is not shared.
Both hooks are SQLAlchemy's own: a registered dialect class and the `compiled_cache` execution option."""
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.util import LRUCache, memoized_property

# What a dialect or its helper has worked out so far, filled from its other attributes: each type, each quoted name.
MEMOS = frozenset({'_type_memos', '_strings'})
HELPERS = ('identifier_preparer', 'type_compiler', 'type_compiler_instance')  # made from the dialect, one for each


class SharedSQLite(SQLiteDialect_pysqlite):
    supports_statement_cache = True

    def _settings(self):
        for name in LATE:
            getattr(self, name)
        mine = {name: value for name, value in vars(self).copy().items() if name not in MEMOS}
        for name in HELPERS:
            if hasattr(helper := mine.get(name), '__dict__'):
                mine[name] = type(helper), {k: v for k, v in vars(helper).copy().items() if v is not self and k not in MEMOS}
        return mine

    def __hash__(self):
        return hash(SharedSQLite)

    def __eq__(self, other):
        return self is other or type(other) is type(self) and self._settings() == other._settings()


# Attributes a dialect works out when they are first asked for: a fresh dialect has to have them to equal a used one.
LATE = tuple(sorted({name for cls in SharedSQLite.__mro__ for name, value in vars(cls).items() if isinstance(value, memoized_property)}))

# SQLAlchemy's own cache, which one engine's threads share already: it drops the statements used least recently.
STATEMENTS = LRUCache(2000)


def use_shared_dialect():
    """Engines made from here on for sqlite:// addresses have a dialect that can equal another's."""
    registry.register('sqlite', __name__, SharedSQLite.__name__)


def share(engine):
    if isinstance(engine.dialect, SharedSQLite):
        engine.update_execution_options(compiled_cache=STATEMENTS)
