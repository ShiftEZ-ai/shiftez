"""Statements are shared between engines that compile alike, and only between those (shared_statements.py)."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest
from sqlalchemy import JSON, Column, DateTime, Integer, MetaData, String, Table, create_engine, event, select
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.util import LRUCache

from . import shared_statements
from .shared_statements import HELPERS, MEMOS, SharedSQLite, share

META = MetaData()
NOTES = Table('notes', META, Column('id', Integer, primary_key=True), Column('name', String), Column('body', JSON),
              Column('at', DateTime))


@pytest.fixture(autouse=True)
def statements(monkeypatch):
    cache = LRUCache(2000)
    monkeypatch.setattr(shared_statements, 'STATEMENTS', cache)
    monkeypatch.setitem(registry.impls, 'sqlite', lambda: SharedSQLite)
    return cache


@pytest.fixture
def engine(tmp_path):
    made = []

    def make(**options):
        new = create_engine(f'sqlite:///{tmp_path}/{len(made)}.db', **options)
        share(new)
        META.create_all(new)
        made.append(new)
        return new
    yield make
    for one in made:
        one.dispose()


def read(engine):
    """How the statement was found: compiled now, or taken from the cache."""
    found = []

    def seen(_connection, _cursor, _statement, _parameters, context, _many):
        found.append(context.cache_hit.name)
    event.listen(engine, 'before_cursor_execute', seen)
    try:
        with engine.begin() as connection:
            rows = connection.execute(select(NOTES).where(NOTES.c.name == 'a')).all()
    finally:
        event.remove(engine, 'before_cursor_execute', seen)
    return found[-1], rows


def test_a_second_equal_engine_takes_the_statement_of_the_first(engine):
    first, second = engine(), engine()
    assert first.dialect is not second.dialect and first.dialect == second.dialect
    # Fails here if an upgrade looks statements up in another way, or gives the dialect an attribute of its own per engine.
    assert read(first)[0] == 'CACHE_MISS'
    assert read(second)[0] == 'CACHE_HIT'


def test_every_attribute_of_the_dialect_decides(engine):
    dialect = engine().dialect
    assert dialect == engine().dialect  # both have worked out their late attributes now
    for name in list(vars(dialect)):
        other = engine().dialect
        assert other == dialect, name
        setattr(other, name, object())
        assert (other == dialect) is (name in MEMOS), name
    other = engine().dialect
    other.added_by_an_upgrade = 1
    assert other != dialect
    for name in HELPERS:
        for attribute in vars(getattr(dialect, name)):
            other = engine().dialect
            setattr(getattr(other, name), attribute, object())
            assert (other == dialect) is (attribute in MEMOS), (name, attribute)


def test_engines_with_different_settings_never_share(engine):
    def shouting(value):
        return json.dumps(value).upper()
    plain = engine()
    for options in ({'json_serializer': shouting}, {'json_deserializer': lambda text: 'read otherwise'},
                    {'paramstyle': 'named'}, {'native_datetime': True}):
        other = engine(**options)
        assert other.dialect != plain.dialect, options
        assert [read(plain)[0], read(other)[0]][1] == 'CACHE_MISS', options


def test_each_engine_keeps_its_own_way_of_writing_and_reading_json(engine):
    plain = engine()
    other = engine(json_serializer=lambda value: json.dumps({'kept': value}), json_deserializer=lambda text: ['read', text])
    for one in (plain, other):
        with one.begin() as connection:
            connection.execute(NOTES.insert(), {'id': 1, 'name': 'a', 'body': {'b': 1}})
    assert read(plain)[1][0].body == {'b': 1}
    assert read(other)[1][0].body == ['read', '{"kept": {"b": 1}}']


def test_threads_of_many_engines_read_their_own_rows_while_the_cache_drops_statements(engine, monkeypatch):
    monkeypatch.setattr(shared_statements, 'STATEMENTS', small := LRUCache(5))
    engines = [engine() for _ in range(4)]
    for number, one in enumerate(engines):
        with one.begin() as connection:
            connection.execute(NOTES.insert(), [{'id': i, 'name': f'{number}-{i}'} for i in range(40)])
    start = threading.Barrier(8)

    def work(worker):
        number = worker % len(engines)
        start.wait()
        for i in range(200):
            columns = [NOTES.c.name, NOTES.c.id, NOTES.c.at, NOTES.c.body][:i % 4 + 1]
            query = select(*columns).where(NOTES.c.id == i % 40).limit(1 + i % 7)
            with engines[number].connect() as connection:
                assert connection.execute(query).one().name == f'{number}-{i % 40}'
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(work, range(8)))
    assert 0 < len(small) <= small.size_threshold + 8


def test_an_engine_of_another_kind_is_left_alone():
    class Other:
        dialect = SQLiteDialect_pysqlite()

        def update_execution_options(self, **_):
            raise AssertionError('not shared')
    share(Other())
