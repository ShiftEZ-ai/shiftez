"""The browser harness's own app is built on first use (conftest.AppOnUse) and is then the app create_app gives today."""
from dataclasses import replace

from fastapi.testclient import TestClient
import pytest

from . import conftest
from .conftest import AppOnUse, Harness, TEST_PASSWORD


@pytest.fixture
def harness(tmp_path, database_template):
    yield from conftest.sqlite_harness(tmp_path, database_template, app_on_use=True)


@pytest.fixture
def built(harness, monkeypatch):
    """The apps built from here on, as (settings, engine)."""
    made, create_app = [], conftest.create_app

    def counted(settings, engine=None):
        made.append((settings, engine))
        return create_app(settings, engine=engine)
    monkeypatch.setattr(conftest, 'create_app', counted)
    return made


def test_reading_the_engine_builds_no_app_and_the_first_request_builds_one(harness, built):
    assert isinstance(harness.app, AppOnUse) and harness.app.state.engine.dialect.name == 'sqlite'
    assert built == []
    assert harness.get('coordinator', '/api/me')['roles']
    harness.client('admin')
    assert built == [(harness.settings, harness.app.state.engine)]


def test_what_a_test_put_in_the_state_first_stays_and_never_changes_what_is_built(harness, built):
    settings, engine = harness.app.state.settings, harness.app.state.engine
    later = harness.app.state.settings = replace(settings, agent_access_enabled=not settings.agent_access_enabled)
    clients = harness.app.state.agent_clients = object()
    override = harness.app.dependency_overrides
    override['name'] = 'value'
    assert built == [(settings, engine)]
    app = harness.app._built()
    assert app.state is harness.app.state
    assert (app.state.settings, app.state.agent_clients, app.state.engine) == (later, clients, engine)
    assert app.state.process_warmed is None and app.state.serves_process is False
    assert app.dependency_overrides == {'name': 'value'}
    harness.app.title = 'Renamed'
    assert app.title == 'Renamed'


def test_it_is_the_same_app_as_one_built_at_once(harness):
    now = conftest.create_app(harness.settings, engine=harness.app.state.engine)

    def shape(app):
        return ([(type(r).__name__, r.path, sorted(getattr(r, 'methods', None) or ())) for r in app.routes],
                [m.cls.__name__ for m in app.user_middleware], sorted(app.state._state))
    assert shape(harness.app) == shape(now)


def test_settings_that_cannot_start_are_refused_at_once(harness):
    with pytest.raises(RuntimeError) as at_once:
        conftest.create_app(replace(harness.settings, environment='production'))
    with pytest.raises(RuntimeError) as made:
        AppOnUse(replace(harness.settings, environment='production'))
    assert str(made.value) == str(at_once.value)


def test_an_app_that_cannot_be_built_fails_every_use(harness, monkeypatch):
    def broken(settings, engine=None):
        raise RuntimeError('cannot start')
    monkeypatch.setattr(conftest, 'create_app', broken)
    for _ in range(2):
        with pytest.raises(RuntimeError, match='cannot start'):
            with TestClient(harness.app, base_url=harness.settings.public_origin) as client:
                client.post('/auth/login', json={'username': 'admin', 'password': TEST_PASSWORD})


def test_other_tests_still_build_their_app_at_once(h):
    assert isinstance(h, Harness) and not isinstance(h.app, AppOnUse)
