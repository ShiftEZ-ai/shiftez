"""Engines of one test worker share compiled SQL exactly when their dialects have the same settings."""
from concurrent.futures import ThreadPoolExecutor
import gc
from itertools import count
import json
from pathlib import Path
import subprocess
import sys
import weakref

import pytest
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, create_engine, event, insert, literal_column, select

from tests import conftest, shared_statements

NOTES = Table('shared_statement_notes', MetaData(), Column('id', Integer, primary_key=True), Column('word', String(20)),
              Column('data', JSON))
ROWS = count(1)


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def engine(request, tmp_path, monkeypatch):
    """Makes an engine with its own database or table, and records how each statement was found in an empty cache."""
    conftest._load_integration_dependencies()
    monkeypatch.setattr(shared_statements, 'STATEMENTS', shared_statements.SharedStatements())
    made = []

    def make(**options):
        if request.param == 'sqlite':
            url = f'sqlite:///{tmp_path}/{len(made)}.db'
        else:
            url = request.getfixturevalue('postgres_worker_url')
        new = create_engine(url, **options)
        found = []
        event.listen(new, 'before_cursor_execute', lambda *args: found.append(args[4].cache_hit.name))
        NOTES.drop(new, checkfirst=True)
        NOTES.create(new)
        made.append(new)
        found.clear()
        return new, found

    yield make
    if made:
        NOTES.drop(made[-1], checkfirst=True)
    for used in made:
        used.dispose()


def write_and_read(engine, word):
    with engine.begin() as db:
        db.execute(insert(NOTES).values(id=next(ROWS), word=word, data={'word': word}))
        return db.execute(select(NOTES.c.word, NOTES.c.data).where(NOTES.c.word == word)).one()


def test_a_second_engine_compiles_nothing_and_reads_its_own_rows(engine):
    first, _ = engine()
    assert write_and_read(first, 'one') == ('one', {'word': 'one'})
    second, found = engine()
    assert write_and_read(second, 'two') == ('two', {'word': 'two'})
    assert found == ['CACHE_HIT', 'CACHE_HIT']


@pytest.mark.parametrize('options', [
    {'json_serializer': lambda value: json.dumps({'kept': value})},
    {'json_deserializer': lambda text: 'read another way'},
    {'label_length': 20},
], ids=['json_serializer', 'json_deserializer', 'label_length'])
def test_an_engine_with_another_setting_compiles_its_own(engine, options):
    write_and_read(engine()[0], 'one')
    other, found = engine(**options)
    word, data = write_and_read(other, 'two')
    assert found == ['CACHE_MISS', 'CACHE_MISS']
    assert (word, data) == ('two', {'json_serializer': {'kept': {'word': 'two'}}, 'json_deserializer': 'read another way',
                                    'label_length': {'word': 'two'}}[next(iter(options))])


def test_a_changed_setting_ends_the_sharing_and_takes_back_its_statements(engine):
    first, _ = engine()
    write_and_read(first, 'one')
    first.dialect.label_length = 20
    other, found = engine()
    assert write_and_read(other, 'two') == ('two', {'word': 'two'})
    assert found == ['CACHE_MISS', 'CACHE_MISS']  # nobody is given a statement whose own dialect has changed
    other.dialect.a_setting_nobody_knows = 1
    found.clear()
    assert write_and_read(other, 'three') == ('three', {'word': 'three'})
    assert found == ['CACHE_MISS', 'CACHE_MISS']


def test_reading_a_tables_indexes_changes_nothing_for_its_statements(engine):
    first, found = engine()
    write_and_read(first, 'one')
    Table(NOTES.name, MetaData(), autoload_with=first)  # PostgreSQL's dialect then remembers a number it looked up
    found.clear()
    assert write_and_read(first, 'two')
    assert found == ['CACHE_HIT', 'CACHE_HIT']


# The cache deletes its oldest statements once it holds half as many again as its limit, and goes on until it has. A
# statement it could not find again kept it, and the whole worker, going for ever.
FULL_CACHE = """
import sys
from sqlalchemy import create_engine, literal_column, select
from tests import shared_statements
shared_statements.use()
engine = create_engine('sqlite://')
with engine.connect() as db:
    for number in range(4000):
        if number == 2200:
            engine.dialect.default_schema_name = 'changed'
        assert db.scalar(select(literal_column(str(number)))) == number
print(len(engine._compiled_cache))
"""


def test_a_full_cache_is_cleared_after_its_dialect_has_changed():
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run([sys.executable, '-c', FULL_CACHE], cwd=root, capture_output=True, text=True, timeout=60, check=True)
    assert 0 < int(done.stdout) <= 2250


def test_threads_fill_and_clear_a_small_cache_while_dialects_change(monkeypatch, tmp_path):
    conftest._load_integration_dependencies()
    monkeypatch.setattr(shared_statements, 'STATEMENTS', shared_statements.SharedStatements(20))
    engines = [create_engine(f'sqlite:///{tmp_path}/{number}.db') for number in range(4)]

    def work(worker):
        used = engines[worker % 4]
        with used.connect() as db:
            for number in range(400):
                if number % 50 == worker:
                    used.dialect.label_length = 20 + number % 3
                value = worker * 1000 + number % 60
                assert db.scalar(select(literal_column(str(value)).label('a_label_longer_than_twenty'))) == value

    with ThreadPoolExecutor(8) as pool:
        for job in [pool.submit(work, worker) for worker in range(8)]:
            job.result(timeout=60)
    for used in engines:
        used.dispose()
    assert len(shared_statements.STATEMENTS) <= 30


@pytest.mark.own_statements
def test_a_test_about_a_cold_cache_compiles_its_own(engine):
    for word in ('one', 'two'):
        cold, found = engine()
        write_and_read(cold, word)
        assert found == ['CACHE_MISS', 'CACHE_MISS']
        assert cold._compiled_cache is not shared_statements.STATEMENTS


def test_a_finished_engine_is_let_go():
    conftest._load_integration_dependencies()
    used = create_engine('sqlite://')
    with used.connect() as db:
        db.execute(select(1, NOTES.c.id).where(False).limit(0).with_only_columns(1))
    gone = weakref.ref(used)
    used.dispose()
    del used, db
    gc.collect()
    assert gone() is None


def test_the_apps_engines_share(h):
    from apps.api import models as m
    from apps.api.db import make_engine
    statement = select(m.Organisation.id).where(m.Organisation.id == h.seed['organisation_id'])
    with h.app.state.engine.connect() as db:
        db.execute(statement)
    another, found = make_engine(h.settings.database_url, settings=h.settings), []
    event.listen(another, 'before_cursor_execute', lambda *args: found.append(args[4].cache_hit.name))
    with another.connect() as db:
        assert db.scalar(statement) == h.seed['organisation_id']
    another.dispose()
    assert found == ['CACHE_HIT']
