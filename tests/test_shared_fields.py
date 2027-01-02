"""Test apps share a field's validator exactly when every part of the field is the same."""
import gc
import json
from typing import Annotated, Literal
import weakref

import annotated_types
import pytest
from fastapi import FastAPI, Query
from fastapi.testclient import TestClient
from pydantic import AfterValidator, BaseModel, ConfigDict

from tests import conftest, shared_fields


@pytest.fixture(autouse=True)
def loaded():
    conftest._load_integration_dependencies()


def app_with(annotation, field):
    app = FastAPI()

    @app.get('/')
    def read(value: annotation = field):
        return {'value': value}

    return app


def adapter(app):
    return next(route for route in app.routes if route.path == '/').dependant.query_params[0]._type_adapter


def test_the_same_field_of_two_apps_is_built_once():
    one, other = (app_with(str, Query('a', pattern='^[a-c]$', max_length=3)) for _ in range(2))
    assert adapter(one) is adapter(other)
    for app in (one, other):
        client = TestClient(app)
        assert client.get('/', params={'value': 'b'}).json() == {'value': 'b'}
        assert client.get('/').json() == {'value': 'a'}
        assert client.get('/', params={'value': 'd'}).status_code == 422


@pytest.mark.parametrize(('annotation', 'field', 'value', 'status'), [
    (str, Query('1', pattern='^[1-4]$'), '4', 200),
    (str, Query('1', max_length=1), '12', 422),
    (str, Query('2', pattern='^[1-3]$'), '4', 422),
    (int, Query(1, ge=1, le=3), '4', 422),
    (int, Query(1, ge=1), '4', 200),
    (bool, Query(True), '4', 422),
], ids=['another pattern', 'another length', 'another default', 'another type', 'one constraint less', 'true is not one'])
def test_a_field_that_differs_keeps_its_own_rules(annotation, field, value, status):
    first = app_with(str, Query('1', pattern='^[1-3]$'))
    second = app_with(int, Query(1))
    other = app_with(annotation, field)
    assert adapter(other) is not adapter(first) and adapter(other) is not adapter(second)
    assert TestClient(other).get('/', params={'value': value}).status_code == status


def test_a_second_real_app_builds_no_field_and_has_the_same_schema(h, monkeypatch):
    from fastapi._compat import v2
    first = json.dumps(h.app.openapi())

    def refuse(*_, **__):
        raise AssertionError('a validator was built again')

    monkeypatch.setattr(v2, 'TypeAdapter', refuse)
    second = conftest.create_app(h.settings)
    monkeypatch.undo()
    try:
        assert json.dumps(second.openapi()) == first
    finally:
        second.state.engine.dispose()


def test_a_finished_app_is_let_go():
    app = app_with(str, Query('kept'))
    gone = weakref.ref(app.router)
    from fastapi.dependencies import models
    for name in ('_is_gen_callable_cached', '_is_async_gen_callable_cached', '_is_coroutine_callable_cached'):
        getattr(models, name).cache_clear()
    del app
    gc.collect()
    assert gone() is None


def built(annotation, config=None, **attributes):
    from fastapi._compat import v2
    return v2.ModelField(name='value', field_info=v2.FieldInfo(annotation=annotation, **attributes), config=config)._type_adapter


@pytest.mark.parametrize('annotation', [str | None, Literal['a', 'b'], Annotated[str, 'note'], list[int] | None, dict[str, int]], ids=str)
def test_each_kind_of_annotation_is_built_once(annotation):
    assert built(annotation) is built(annotation)


@pytest.mark.parametrize(('one', 'other'), [
    (Literal[1], Literal[True]), (list[int], tuple[int]), (int | None, int), (Annotated[str, 'a'], Annotated[str, 'b'])], ids=str)
def test_annotations_that_look_alike_are_kept_apart(one, other):
    assert built(one) is not built(other)


def test_a_configuration_that_changes_later_decides_only_for_its_own_field():
    config = ConfigDict(str_max_length=3)
    first = built(str, config)
    config['str_max_length'] = 10
    second = built(str, ConfigDict(str_max_length=10))
    with pytest.raises(ValueError, match='at most 3'):
        first.validate_python('longer')
    assert second.validate_python('longer') == 'longer'


def test_a_list_that_changes_later_decides_only_for_its_own_field():
    examples = ['a']
    first = built(str, examples=examples)
    examples.append('b')
    assert built(str, examples=['a', 'b']) is not first and built(str, examples=['a']) is first


def test_a_default_list_and_a_default_tuple_are_kept_apart():
    assert built(list[int], default=[1]) is built(list[int], default=[1]) is not built(list[int], default=(1,))


def test_a_constraint_of_a_kind_made_by_a_test_is_not_kept():
    class Limit(annotated_types.Ge):
        pass

    assert built(Annotated[int, annotated_types.Ge(1)]) is built(Annotated[int, annotated_types.Ge(1)])
    assert built(Annotated[int, Limit(1)]) is not built(Annotated[int, Limit(1)])


def test_nothing_made_by_a_test_is_kept():
    class Made(BaseModel):
        word: str

    def check(value):
        return value

    before = len(shared_fields._built)
    for annotation in (Made, Made | None, list[Made], Annotated[str, AfterValidator(check)]):
        assert built(annotation) is not built(annotation)
    assert built(str, default_factory=lambda: 'x') is not built(str, default_factory=lambda: 'x')
    assert len(shared_fields._built) == before


def test_only_so_many_validators_are_kept(monkeypatch):
    monkeypatch.setattr(shared_fields, 'LIMIT', len(shared_fields._built))
    assert built(Literal['one too many']) is not built(Literal['one too many'])
