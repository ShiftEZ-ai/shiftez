"""Record reads build each column list's SQL once, and every read keeps its own filter, order and rows."""
import pytest
from sqlalchemy import Column, event

from apps.api import models as m
from apps.api import serialization
from apps.api.db import transaction


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def harness(request):
    return request.getfixturevalue(request.param)


def people(db, where, **options):
    return serialization.records_many(db, {'people': (m.Person, where)}, **options)['people']


def test_a_second_read_builds_no_column_list_and_keeps_its_own_filter(harness, monkeypatch):
    first, second = harness.seed['people'][:2]
    with transaction(harness.app.state.engine) as db:
        serialization._record_projection.cache_clear()
        assert [row['id'] for row in people(db, m.Person.id == first)] == [first]
        built = serialization._record_projection.cache_info().misses
        assert [row['id'] for row in people(db, m.Person.id == second)] == [second]
        assert people(db, m.Person.organisation_id == 'another organisation') == []
        assert serialization._record_projection.cache_info().misses == built == 1


def test_the_same_columns_in_another_order_or_number_are_their_own(harness):
    ids = harness.seed['people'][:2]
    where = m.Person.id.in_(ids)
    with transaction(harness.app.state.engine) as db:
        full = people(db, where, order_by={'people': (m.Person.id,)})
        down = people(db, where, order_by={'people': (m.Person.id.desc(),)})
        short = people(db, where, exclude={'people': ('display_name',)}, order_by={'people': (m.Person.id,)})
    assert [row['id'] for row in full] == sorted(ids) and down == full[::-1]
    assert short == [{key: value for key, value in row.items() if key != 'display_name'} for row in full]
    assert 'display_name' in full[0]


def test_a_reader_may_change_its_rows(harness):
    where = m.Organisation.id == harness.seed['organisation_id']
    with transaction(harness.app.state.engine) as db:
        one, = serialization.records_many(db, {'organisations': (m.Organisation, where)})['organisations']
        kept = dict(one)
        one.clear()
        assert serialization.records_many(db, {'organisations': (m.Organisation, where)})['organisations'] == [kept]


def test_a_kept_column_list_writes_the_same_sql_as_a_new_one(harness):
    statements = []
    where = m.Department.id == harness.seed['department_id']
    sources = {'departments': (m.Department, where), 'rotations': (m.Rotation, m.Rotation.department_id == harness.seed['department_id'])}
    with transaction(harness.app.state.engine) as db:
        event.listen(db.connection(), 'before_cursor_execute', lambda *a: statements.append((a[2], a[3])))
        kept = serialization.records_many(db, sources), serialization.records_many(db, sources)
        serialization._record_projection.cache_clear()
        new = serialization.records_many(db, sources)
    assert kept[0] == kept[1] == new and statements[0] == statements[1] == statements[2]


def test_a_kept_column_list_holds_model_columns_and_nothing_of_a_tenant(harness, monkeypatch):
    """What packages/contracts/tenancy.py declares: no filter, request value, organisation or row in the key or the SQL."""
    build, kept = serialization._record_projection, {}

    def recorded(name, columns, sqlite):
        kept[name] = columns, sqlite, build(name, columns, sqlite)
        return kept[name][2]

    monkeypatch.setattr(serialization, '_record_projection', recorded)
    draft = harness.shift(harness.workspace())['workspace']
    for role, path in (('coordinator', f'/api/workspaces/{draft["id"]}'), ('coordinator', '/api/home'), ('auditor', '/api/audit')):
        harness.get(role, path)
    assert {'people', 'policies', 'memberships', 'availability'} <= kept.keys()
    for name, (columns, sqlite, ((source, encoded), _)) in kept.items():
        assert type(sqlite) is bool
        assert all(type(key) is str and isinstance(column, Column) and column.table.metadata is m.Base.metadata
                   for key, column in columns), name
        values = {*source.element.compile().params.values(), *encoded.compile().params.values()}
        assert values == {name, *(key for key, _ in columns)}, name
