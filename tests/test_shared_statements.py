"""Engines of one test worker share compiled SQL exactly when their dialects have the same settings, and never change."""
from enum import Enum
import gc
from itertools import count
import json
from pathlib import Path
import subprocess
import sys
import threading
import weakref

import pytest
from sqlalchemy import (JSON, LABEL_STYLE_TABLENAME_PLUS_COL, Column, Integer, MetaData, String, Table, create_engine, event,
                        insert, literal, literal_column, select)
from sqlalchemy.sql.elements import ClauseElement

from tests import conftest, shared_statements

NOTES = Table('shared_statement_notes', MetaData(), Column('id', Integer, primary_key=True), Column('word', String(20)),
              Column('data', JSON))
ROWS = count(1)
LONG = 'shared_statement_notes_word'  # a label that SQLAlchemy makes itself, and shortens to what the dialect allows
LABELLED = select(NOTES.c.word).set_label_style(LABEL_STYLE_TABLENAME_PLUS_COL)
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def engine(request, tmp_path, monkeypatch):
    """Makes an engine with its own database or table, and records how each statement was found. The store starts empty."""
    conftest._load_integration_dependencies()
    monkeypatch.setattr(shared_statements, 'MASTERS', shared_statements.Statements(2000))
    monkeypatch.setattr(shared_statements, '_shared_settings', {})
    made = []

    def make(**options):
        url = (f'sqlite:///{tmp_path}/{len(made)}.db' if request.param == 'sqlite'
               else request.getfixturevalue('postgres_worker_url'))
        with monkeypatch.context() as ordinary:
            ordinary.setattr(shared_statements, 'sharing', False)
            other = create_engine(url)
        NOTES.drop(other, checkfirst=True)
        NOTES.create(other)
        other.dispose()
        new, found = create_engine(url, **options), []
        event.listen(new, 'before_cursor_execute', lambda *args: found.append((args[4].cache_hit.name.removeprefix('CACHE_'), args[2])))
        made.append(new)
        return new, found

    yield make
    for used in made:
        used.dispose()


def write_and_read(engine, word):
    with engine.begin() as db:
        db.execute(insert(NOTES).values(id=next(ROWS), word=word, data={'word': word}))
        return db.execute(select(NOTES.c.word, NOTES.c.data).where(NOTES.c.word == word)).one()


def run(engine, statement=LABELLED, **options):
    with engine.connect() as db:
        return db.execution_options(**options).execute(statement).all()


def hits(found):
    return [hit for hit, _ in found]


def reaches(start, wanted):
    """Whether an object leads to another, through anything but modules, classes and functions."""
    seen, left = set(), [start]
    while left:
        now = left.pop()
        if now is wanted:
            return True
        if id(now) not in seen and not isinstance(now, (type, type(sys), type(run), str, int)):
            seen.add(id(now))
            left.extend(gc.get_referents(now))
    return False


# What is shared

def test_a_second_engine_compiles_nothing_and_reads_its_own_rows(engine):
    first, _ = engine()
    assert write_and_read(first, 'one') == ('one', {'word': 'one'})
    second, found = engine()
    assert write_and_read(second, 'two') == ('two', {'word': 'two'})
    assert hits(found) == ['HIT', 'HIT']


def test_reading_a_tables_indexes_changes_nothing_for_its_statements(engine):
    first, found = engine()
    run(first)
    Table(NOTES.name, MetaData(), autoload_with=first)  # PostgreSQL's dialect then remembers a number it looked up
    second, found = engine()
    run(second)
    Table(NOTES.name, MetaData(), autoload_with=second)
    found.clear()
    run(second, select(literal_column('2')))
    run(first, select(literal_column('2')))
    run(second, select(literal_column('2')))
    assert hits(found) == ['MISS', 'HIT']
    assert first._compiled_cache._settings is second._compiled_cache._settings is not False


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


def test_a_master_leads_to_no_dialect_and_no_engine_writes_to_it(engine):
    first, _ = engine()
    write_and_read(first, 'one')
    masters = [entry[0] for entry in shared_statements.MASTERS._kept.values()]
    held = [dict(kept) for _, kept in masters]
    write_and_read(engine()[0], 'two')
    assert len(masters) == 2 and [dict(kept) for _, kept in masters] == held
    assert not any(reaches(master, first.dialect) for master in masters)
    copies = [entry[0] for entry in first._compiled_cache._own._kept.values()]
    assert copies and all(reaches(copy, first.dialect) for copy in copies)  # the search itself works


# What is not shared

@pytest.mark.parametrize('options', [
    {'json_serializer': lambda value: json.dumps({'kept': value})},
    {'json_deserializer': lambda text: 'read another way'},
    {'label_length': 20},
], ids=['json_serializer', 'json_deserializer', 'label_length'])
def test_an_engine_with_another_setting_compiles_its_own(engine, options):
    write_and_read(engine()[0], 'one')
    other, found = engine(**options)
    word, data = write_and_read(other, 'two')
    assert hits(found) == ['MISS', 'MISS']
    assert (word, data) == ('two', {'json_serializer': {'kept': {'word': 'two'}}, 'json_deserializer': 'read another way',
                                    'label_length': {'word': 'two'}}[next(iter(options))])


def test_nothing_of_a_test_is_shared_or_kept(engine):
    class Serializer:
        def __call__(self, value):
            return json.dumps(value)

    held = Serializer()

    def closure(value):
        return held(value)

    for serializer in (Serializer(), closure, Serializer().__call__):
        used, _ = engine(json_serializer=serializer)
        run(used)
        assert used._compiled_cache._settings is False
    gone = weakref.ref(closure)
    used.dialect.do_commit = closure
    assert not shared_statements._shared_settings and not len(shared_statements.MASTERS)
    assert not any(reaches(shared_statements._shared_settings, thing) for thing in (closure, used.dialect))
    assert gone() is closure


@pytest.mark.parametrize(('one', 'other'), [(1, True), (0, False), (1, 1.0), ((1, 2), (1, True)), ('1', 1)], ids=str)
def test_settings_that_look_alike_are_kept_apart(engine, one, other):
    used = []
    for value in (one, other, one):
        new, _ = engine()
        new.dialect.a_setting = value
        run(new)
        used.append(new._compiled_cache._settings)
    assert used[0] is used[2] is not False and used[1] is not used[0]


@pytest.mark.parametrize('value', [
    pytest.param((1, [2]), id='tuple_with_list'),
    pytest.param(([],), id='single_list_tuple'),
    pytest.param([], id='list'),
    pytest.param({}, id='dict'),
    pytest.param(object(), id='object'),
    pytest.param(lambda: 1, id='lambda'),
    pytest.param(json.JSONEncoder().encode, id='bound_method'),
])
def test_a_setting_that_can_change_or_end_is_not_shared(engine, value):
    used, _ = engine()
    used.dialect.a_setting = value
    run(used)
    assert used._compiled_cache._settings is False


def test_a_setting_of_a_kind_made_by_a_test_is_not_shared(engine):
    for value in (Enum('Made', 'ONE').ONE, type('Made', (), {})):
        used, _ = engine()
        used.dialect.a_setting = value
        run(used)
        assert used._compiled_cache._settings is False


def test_only_so_many_settings_are_shared(engine, monkeypatch):
    monkeypatch.setattr(shared_statements, 'SETTINGS', 1)
    for length, hit in ((20, 'MISS'), (21, 'MISS'), (21, 'MISS'), (20, 'HIT')):
        used, found = engine(label_length=length)
        run(used)
        assert hits(found) == [hit], length
    assert len(shared_statements._shared_settings) == 1


@pytest.mark.parametrize('helper', ['identifier_preparer', 'type_compiler', 'type_compiler_instance'])
def test_a_dialect_with_a_helper_of_another_kind_compiles_its_own(engine, helper):
    run(engine()[0])
    other, found = engine()
    plain = type(getattr(other.dialect, helper)).__mro__[2]
    setattr(other.dialect, helper, plain(other.dialect))
    run(other)
    assert hits(found) == ['MISS'] and other._compiled_cache._settings is False


def test_an_engine_without_a_cache_stays_without(engine):
    used, found = engine(query_cache_size=0)
    run(used)
    run(used)
    assert used._compiled_cache is None and hits(found) == ['CACHING_DISABLED', 'CACHING_DISABLED']


def test_a_statement_with_translated_schemas_is_its_engines_own(engine):
    used, _ = engine()
    here = Table(NOTES.name, MetaData(), Column('id', Integer), schema='elsewhere')
    for _ in range(2):
        assert run(used, select(here.c.id), schema_translate_map={'elsewhere': None}) == []
    assert len(shared_statements.MASTERS) == 0
    assert used._compiled_cache._settings is not False  # the map's own copy of a helper changed, not the helper
    run(used)
    assert len(shared_statements.MASTERS) == 1


@pytest.mark.own_statements
def test_a_test_about_a_cold_cache_compiles_its_own(engine):
    for word in ('one', 'two'):
        cold, found = engine()
        write_and_read(cold, word)
        assert hits(found) == ['MISS', 'MISS']
        assert not isinstance(cold._compiled_cache, shared_statements.EngineStatements)


def test_an_engine_made_before_a_test_about_a_cold_cache_compiles_its_own_there(engine, monkeypatch):
    run(engine()[0])
    made_before, found = engine()
    monkeypatch.setattr(shared_statements, 'sharing', False)
    run(made_before)
    assert hits(found) == ['MISS']


def test_a_cleared_engine_compiles_its_own_and_others_keep_sharing(engine):
    run(engine()[0])
    used, found = engine()
    run(used)
    used.clear_compiled_cache()
    run(used)
    assert hits(found) == ['HIT', 'MISS']
    other, found = engine()
    run(other)
    assert hits(found) == ['HIT']


def test_a_patched_class_ends_the_sharing_while_it_lasts(engine, monkeypatch):
    run(engine()[0])
    used, found = engine()
    compiler = used.dialect.statement_compiler
    write = compiler.visit_select
    with monkeypatch.context() as patched:
        patched.setattr(compiler, 'visit_select', lambda *args, **kw: write(*args, **kw) + ' -- patched', raising=False)
        run(used)
        run(used, select(literal_column('7')))
    assert [(hit, sql.endswith('-- patched')) for hit, sql in found] == [('MISS', True), ('MISS', True)]
    other, found = engine()
    run(other)
    run(other, select(literal_column('7')))
    assert [(hit, sql.endswith('-- patched')) for hit, sql in found] == [('HIT', False), ('MISS', False)]


# A dialect that changes

def test_a_dialect_shares_for_its_settings_at_its_first_statement(engine):
    run(engine(label_length=20)[0])
    other, found = engine()
    other.dialect.label_length = 20
    run(other)
    assert hits(found) == ['HIT'] and LONG not in found[0][1]


CHANGES = {
    'set': (lambda dialect: setattr(dialect, 'label_length', 20), lambda sql: LONG not in sql),
    'helper set': (lambda dialect: setattr(dialect.identifier_preparer, 'initial_quote', '<'), None),
    'unknown': (lambda dialect: setattr(dialect, 'a_setting_nobody_knows', 1), None),
    'method': (lambda dialect: setattr(dialect, 'do_commit', dialect.do_commit), None),
}


@pytest.mark.parametrize('name', CHANGES)
def test_a_change_after_the_first_statement_ends_the_sharing_for_good(engine, name):
    change, right = CHANGES[name]
    run(engine()[0])
    used, found = engine()
    run(used)
    change(used.dialect)
    run(used)
    assert hits(found) == ['HIT', 'MISS'] and (right is None or right(found[-1][1]))
    run(used, select(literal_column('3')))
    other, found = engine()
    run(other)
    run(other, select(literal_column('3')))
    assert hits(found) == ['HIT', 'MISS'] and LONG in found[0][1]  # the changed dialect gave nothing to the others


def test_deleting_a_patched_setting_brings_back_the_right_sql(engine):
    """monkeypatch deletes what it has set on an instance that had only its class's value."""
    used, found = engine()
    used.dialect.max_identifier_length = 20
    run(used)
    del used.dialect.max_identifier_length
    run(used)
    assert [LONG in sql for _, sql in found] == [False, True]
    other, found = engine()
    run(other)
    assert LONG in found[0][1]


def test_deleting_something_of_a_helper_ends_the_sharing(engine):
    used, found = engine()
    run(used)
    del used.dialect.identifier_preparer._double_percents
    assert used._compiled_cache._settings is False


def test_a_helper_changed_before_the_first_statement_shares_with_nobody_else(engine):
    statement = select(NOTES.c.word.label('Needs quotes'))
    run(engine()[0], statement)
    used, found = engine()
    helper = used.dialect.identifier_preparer
    helper.initial_quote, helper.final_quote, helper.escape_quote = '"', '"', "'"
    run(used, statement)
    assert hits(found) == ['MISS']


@pytest.mark.parametrize('when', ['before', 'after'])
def test_a_worked_out_value_that_is_set_ends_the_sharing(engine, when):
    statement = select(literal('x'))
    run(engine()[0], statement)
    used, found = engine()
    if when == 'after':
        run(used, statement)
    used.dialect._bind_typing_render_casts = False
    run(used, statement)
    assert hits(found)[-1] == 'MISS' and '::' not in found[-1][1]
    other, found = engine()
    run(other, statement)
    assert hits(found) == ['HIT'] and ('::' in found[0][1]) is (other.dialect.name == 'postgresql')


@pytest.mark.parametrize('first', [True, False], ids=['first statement', 'later statement'])
def test_a_setting_that_changes_and_comes_back_while_compiling_gives_nobody_its_sql(engine, monkeypatch, first):
    used, _ = engine(label_length=40)
    if not first:
        run(used, select(1))
    compile_, done = ClauseElement._compiler, []

    def there_and_back(self, dialect, **kw):
        if dialect is not used.dialect or done:
            return compile_(self, dialect, **kw)
        done.append(dialect)
        dialect.label_length = 12
        try:
            return compile_(self, dialect, **kw)
        finally:
            dialect.label_length = 40

    with monkeypatch.context() as patched:
        patched.setattr(ClauseElement, '_compiler', there_and_back)
        run(used)
    assert done
    for again in (used, engine(label_length=40)[0]):
        found = []
        event.listen(again, 'before_cursor_execute', lambda *args, found=found: found.append(args[2]))
        run(again)
        assert LONG in found[0]


def test_a_statement_nobody_asked_for_is_not_kept(engine):
    used, _ = engine()
    compiled = LABELLED.compile(dialect=used.dialect)
    used._compiled_cache[used.dialect, 'a key', (), False, False] = compiled
    assert len(used._compiled_cache) == 0 == len(shared_statements.MASTERS)


def test_settings_are_read_while_nobody_can_change_them(engine, monkeypatch):
    used, _ = engine()
    read, waited = shared_statements._plain_settings, []

    def slowly(owner, skip):
        found = read(owner, skip)
        if not waited:
            other = threading.Thread(target=setattr, args=(used.dialect, 'label_length', 20), daemon=True)
            other.start()
            other.join(.3)
            waited.append(other)
            assert other.is_alive() and used.dialect.label_length is None
        return found

    monkeypatch.setattr(shared_statements, '_plain_settings', slowly)
    run(used)
    waited[0].join(30)
    assert used.dialect.label_length == 20 and used._compiled_cache._settings is False


def test_a_finished_engine_is_let_go():
    conftest._load_integration_dependencies()
    used = create_engine('sqlite://')
    run(used, select(1))
    gone = weakref.ref(used), weakref.ref(used.dialect)
    used.dispose()
    del used
    gc.collect()
    assert [one() for one in gone] == [None, None]


# A full store

def test_a_full_store_keeps_what_was_used_last():
    kept = shared_statements.Statements(10)
    for number in range(10):
        kept.put(number, str(number))
    assert kept.get(0) == '0' and len(kept) == 10
    kept.put(10, '10')
    assert len(kept) == 6 and [kept.get(number) for number in (0, 1, 5, 6, 9, 10)] == ['0', None, None, '6', '9', '10']


def in_a_process(script, *arguments):
    """Run it with a hard limit: a thread that never ends would otherwise keep this worker for ever."""
    done = subprocess.run([sys.executable, '-c', script, *map(str, arguments)], cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout.split()


# In #6656 a statement that could not be found again kept the clean-up, and the whole worker, going for ever.
FULL = """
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
    assert 0 < int(in_a_process(FULL)[0]) <= 2250


THREADS = """
import contextlib, os, sys, threading, traceback
from sqlalchemy import create_engine, literal_column, select
from tests import shared_statements
shared_statements.use()
shared_statements.MASTERS = shared_statements.Statements(20)
shared_statements.OWN_STATEMENTS = 10
sys.setswitchinterval(1e-6)
engines, failed = [create_engine(f'sqlite:///{sys.argv[1]}/{number % 4}.db') for number in range(8)], []

def work(worker):
    try:
        for turn in range(400):
            used = engines[(worker + turn) % 8]
            if turn % 40 == worker:
                engines[(worker + turn) % 8] = used = create_engine(f'sqlite:///{sys.argv[1]}/{worker % 4}.db')
            if turn % 50 == worker:
                used.dialect.label_length = 20 + turn % 3
            if turn % 70 == worker:
                used.dialect.max_identifier_length = 20 + turn % 3
                with contextlib.suppress(AttributeError):  # another thread may have deleted it
                    del used.dialect.max_identifier_length
            if turn % 90 == worker:
                used.clear_compiled_cache()
            value = worker * 1000 + turn % 60
            with used.connect() as db:
                row = db.execute(select(literal_column(str(value)).label('a_label_longer_than_twenty'))).one()
            assert row == (value,)
            assert len(shared_statements.MASTERS) <= 20 and len(used._compiled_cache) <= 10
    except BaseException:
        failed.append(traceback.format_exc())

threads = [threading.Thread(target=work, args=(worker,), daemon=True) for worker in range(8)]
for thread in threads: thread.start()
for thread in threads: thread.join(60)
print(*failed, file=sys.stderr, flush=True)
os._exit(bool(failed) or any(thread.is_alive() for thread in threads))
"""


def test_threads_fill_clear_and_change_at_once(tmp_path):
    in_a_process(THREADS, tmp_path)


STORE = """
import os, sys, threading, traceback
from tests.shared_statements import Statements
sys.setswitchinterval(1e-6)
kept, failed = Statements(8), []

def work(worker):
    try:
        for turn in range(30000):
            key = (worker + turn) % 23
            assert kept.get(key) in (None, str(key))
            kept.put(key, str(key))
            assert len(kept) <= 8
    except BaseException:
        failed.append(traceback.format_exc())

threads = [threading.Thread(target=work, args=(worker,), daemon=True) for worker in range(8)]
for thread in threads: thread.start()
for thread in threads: thread.join(60)
print(*failed, file=sys.stderr, flush=True)
os._exit(bool(failed) or any(thread.is_alive() for thread in threads))
"""


def test_threads_use_one_store_at_once():
    in_a_process(STORE)
