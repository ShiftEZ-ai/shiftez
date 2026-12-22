"""Every cache and every cached route is part of the freshness checks (see cache_freshness.py), so that a later one is too.

These checks take a second and run for every change to the API: they fail for a cache or a cached read that the slower
tests would not compare."""
import pytest

from apps.api.main import create_app
from apps.api.settings import Settings
from packages.contracts.tenancy import CACHES
from .api_command_cases import CASES
from .cache_freshness import (EMPTIED, NOT_AN_ANSWER, NOT_ON_THE_SERVER, NOT_READ, READS, cached_routes, difference, held)
from .command_freshness import ON_POSTGRES

pytestmark = pytest.mark.invariant(guards=("apps/api/", "apps/worker/", "packages/"))


@pytest.fixture(scope='module')
def app(tmp_path_factory):
    # Only the registered routes are read: the lifespan never runs and the engine stays unopened.
    path = tmp_path_factory.mktemp('guards') / 'unopened.db'
    return create_app(Settings(environment='test', database_url=f'sqlite:///{path}'))


def test_every_server_cache_is_emptied_or_holds_no_answer():
    server = {name for name in CACHES if not name.startswith(NOT_ON_THE_SERVER)}
    assert server - EMPTIED.keys() - NOT_AN_ANSWER.keys() == set(), 'add the new cache to EMPTIED in tests/cache_freshness.py'
    assert (EMPTIED.keys() | NOT_AN_ANSWER.keys()) - server == set(), 'these caches are gone: take them off the list'
    assert EMPTIED.keys() & NOT_AN_ANSWER.keys() == set()


def test_every_listed_process_cache_can_be_emptied(app):
    missing = {name for name in EMPTIED if not name.startswith('projection:') and held(app, name) is None}
    # Declared before its code: packages/domain/participation.py has no such cache yet.
    assert missing <= {'domain/participation:_cached_presence_intervals'}


def test_every_cached_route_is_read_before_and_after_each_command(app):
    routes, read = cached_routes(app), {read.route for read in READS}
    assert routes - read - NOT_READ.keys() == set(), 'add the new cached route to READS in tests/cache_freshness.py'
    assert NOT_READ.keys() - routes == set(), 'these routes are gone or no longer cached: take them off the list'
    known = {f'{method} {route.path}' for route in app.routes for method in getattr(route, 'methods', None) or ()}
    assert read - known == set()


def test_the_postgres_part_names_existing_commands():
    assert ON_POSTGRES <= CASES.keys()


def test_a_difference_names_its_place():
    assert difference({'a': [1, 2]}, {'a': [1, 3]}) == ["$.a[1]: remembered '2', now '3'"]
    assert difference({'a': []}, {'a': [1], 'b': 1}) == ['$.a: remembered 0 rows, now 1', '$.b: only in the current answer']
    assert difference({'a': 1}, {'a': 1}) == []
