"""Engines of one test worker share compiled SQL exactly when their dialects have the same settings."""
import gc
import json
import weakref

import pytest
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, create_engine, event, insert, select

from tests import conftest, shared_statements

NOTES = Table('shared_statement_notes', MetaData(), Column('id', Integer, primary_key=True), Column('word', String(20)),
              Column('data', JSON))


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def engine(request, tmp_path):
    """Makes an engine with its own database or table, and records how each statement was found."""
    conftest._load_integration_dependencies()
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
        db.execute(insert(NOTES).values(id=1, word=word, data={'word': word}))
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


def test_a_setting_changed_later_ends_the_sharing(engine):
    write_and_read(engine()[0], 'one')
    changed, found = engine()
    changed.dialect.a_setting_nobody_knows = 1
    write_and_read(changed, 'two')
    assert found == ['CACHE_MISS', 'CACHE_MISS']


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
