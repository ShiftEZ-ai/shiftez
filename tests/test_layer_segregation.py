"""Exercise collection without starting services or collecting the suite again."""
from pathlib import Path
from types import SimpleNamespace
import tomllib

import pytest

from tests.conftest import pytest_collection_modifyitems


LAYERS = {'unit', 'integration', 'browser'}


def test_layer_markers_registered():
    config = tomllib.loads((Path(__file__).parents[1] / 'pyproject.toml').read_text(encoding='utf-8'))
    markers = config['tool']['pytest']['ini_options']['markers']
    assert LAYERS <= {marker.partition(':')[0] for marker in markers}


def item(*fixtures, marks=(), filename='test_example.py', function=None):
    markers = {name: getattr(pytest.mark, name) for name in marks}
    return SimpleNamespace(
        path=Path(filename), nodeid=filename, fixturenames=fixtures, obj=function,
        get_closest_marker=markers.get, add_marker=lambda mark: markers.update({mark.name: mark}),
    )


def local_server(factory):
    return factory.ThreadingHTTPServer()


def test_collection_assigns_one_layer_and_respects_explicit_marks():
    def indirect(factory):
        return local_server(factory)

    def dynamic(request, backend):
        return request.getfixturevalue(backend)

    def direct(factory):
        return factory.TestClient()

    cases = [
        (item(), 'unit'),
        (item(marks=['unit']), 'unit'),
        (item(marks=['integration']), 'integration'),
        (item('h', marks=['browser']), 'browser'),
        (item('pg', filename='test_browser_example.py'), 'browser'),
        (item(marks=['postgres']), 'integration'),
        (item(marks=['postgresql']), 'integration'),
        (item(function=dynamic), 'integration'),
        (item(function=direct), 'integration'),
        (item(function=indirect), 'integration'),
        (item('image'), 'unit'),
    ]
    pytest_collection_modifyitems([case for case, _ in cases])
    for case, expected in cases:
        assert {name for name in LAYERS if case.get_closest_marker(name)} == {expected}


def test_unit_excludes_service_fixtures(request):
    fixtures = {'h', 'pg', 'page', 'browser', 'live_server', 'database_template',
                'postgres_url', 'client', 'app', 'budget_h', 'issued_harness'}
    probes = [item(name) for name in fixtures]
    pytest_collection_modifyitems(probes)
    for case in [*probes, *request.session.items]:
        if case.get_closest_marker('unit'):
            assert fixtures.isdisjoint(case.fixturenames), case.nodeid
        assert sum(case.get_closest_marker(name) is not None for name in LAYERS) == 1, case.nodeid


def test_conflicting_layers_fail_collection():
    with pytest.raises(pytest.UsageError, match='test_example'):
        pytest_collection_modifyitems([item(marks=['unit', 'integration'])])
    with pytest.raises(pytest.UsageError, match='test_example'):
        pytest_collection_modifyitems([item('h', marks=['unit'])])
