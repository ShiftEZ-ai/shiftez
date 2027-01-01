"""Test apps share a field's validator exactly when every part of the field is the same."""
import gc
import json
import weakref

import pytest
from fastapi import FastAPI, Query
from fastapi.testclient import TestClient

from tests import conftest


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
