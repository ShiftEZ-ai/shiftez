"""Each command of the authorisation sweep, once more: after it no remembered answer is out of date (Refs #1227).

The requests come from api_command_cases.py, where a new command kind must have one (test_api_declaration_guards.py), so
each later command is checked here as well. The cases are spread over the same files as the authorisation sweep."""
from contextlib import ExitStack, contextmanager
import os
import uuid

import pytest
from sqlalchemy.engine import make_url

from .api_command_cases import CASES
from .api_command_sweep import cases, request_body
from .api_command_world import _release, postgres_worlds, sqlite_worlds
from .api_refusal_sweep import headers
from .cache_freshness import EMPTIED, Freshness, empty, held, revisions_rise
from .conftest import Harness, postgres_database
from .unit_seed import _backup_sqlite

# PostgreSQL runs the same code with other statements, isolation levels and stores: one command of each way to write.
ON_POSTGRES = {
    'shift.create', 'shift.update', 'draft.swap', 'generation.apply', 'workspace.redo', 'workspace.archive', 'workspace.publish',
    'workspace.merge.apply', 'series.expand', 'publication.change', 'catalogue.update:people', 'membership.create', 'catalogue.update',
    'policy.activate', 'policy.retire', 'availability.record', 'request.decide', 'swap.offer', 'closure.create',
    'catalogue.update:events',
}

# Command kinds that no case here sends, so nothing is proven for them, each with its reason. A new kind without a case
# fails test_every_command_kind_has_a_case_or_a_reason.
AS_A_FORM = 'Its files arrive as a form, not as a command: the two POST routes of /api/score-imports run in test_route_freshness.py'
NOT_PROVEN = {
    'publication.changes.stage': 'Its multipart request runs in test_route_freshness.py at /api/schedule/continuity/stage.',
    'import.reference_preview': 'Needs a column mapping that only a deployment has: without it no source row is found',
    'score_import.upload': AS_A_FORM,
    'score_import.add_files': AS_A_FORM,
    'score_check.upload': AS_A_FORM,
}


def standing_rotas(h):
    """A published rota and a draft that changes it, in a week that no case uses.

    Without them most commands would change nothing that a planner has on the screen."""
    day, first, second = '2026-11-23T{}:00+01:00'.format, *h.seed['people'][:2]
    rota = h.workspace('Synthetic standing rota', '2026-11-23', '2026-11-30')
    for clock, person in (('08:00', first), ('13:00', second)):
        rota = h.shift(rota, day(clock), day(f'{int(clock[:2]) + 4}:00'), people=[person])['workspace']
    publication = h.publish(rota)['publication_id']
    amendment = h.workspace('Synthetic standing change', '2026-11-23', '2026-11-30', base=publication)
    h.seed['standing'] = {'workspaces': [rota['id'], amendment['id']], 'publications': [publication]}
    return h.seed


def forget_process_caches(app):
    """Forget every answer that this process remembers."""
    for name in EMPTIED:
        cache = held(app, name)
        cache.cache_clear() if hasattr(cache, 'cache_clear') else cache.clear()


@contextmanager
def standing_template(database, folder, source, worker_url):
    """The migrated seed with the standing rotas, in the form that sqlite_worlds() or postgres_worlds() starts from."""
    template, seed = source
    if database == 'sqlite':
        path = folder / 'standing.db'
        _backup_sqlite(template, path)
        h = Harness(f'sqlite:///{path}', seed)
        try:
            seed = standing_rotas(h)
        finally:
            _release(h)
        yield path, seed
        return
    parsed = make_url(template)
    with postgres_database(worker_url, 'rota_template_' + uuid.uuid4().hex, parsed.database) as url:
        scoped = make_url(url).update_query_dict(parsed.query).render_as_string(hide_password=False)
        h = Harness(scoped, seed)
        try:
            seed = standing_rotas(h)
        finally:
            _release(h)
        yield scoped, seed


@contextmanager
def seeded_worlds(database, folder, source, worker_url=None):
    """Seed one world. What it yields opens a copy of that world: a database, app and engine for one case."""
    with standing_template(database, folder, source, worker_url) as template:
        made = sqlite_worlds(folder, *template) if database == 'sqlite' else postgres_worlds(worker_url, template)
        with made as world:
            @contextmanager
            def fresh():
                with world() as current:
                    forget_process_caches(current.api.app)  # an earlier case's answers belong to another copy with the same ids
                    yield current
            yield fresh


SEEDED = pytest.StashKey[dict]()  # database -> what seeded_worlds() yielded, for this test process


@pytest.fixture(scope='module')
def worlds(request, tmp_path_factory):
    """Opens a fresh copy of the seeded world, which each test process builds once per database, for all files.

    The session holds the world, not this fixture: beside a parameter that is no fixture (`parameters`) pytest gives
    this one the scope of a single case, whatever is declared here, and each file that imports it has its own."""
    database, seeded = getattr(request, 'param', 'sqlite'), request.session.stash.setdefault(SEEDED, {})
    if database not in seeded:
        if database == 'sqlite':
            source = request.getfixturevalue('database_template'),
        else:
            if os.getenv('ROTA_ALLOW_TEST_ROLES') != 'yes':
                pytest.fail('The production-shaped database role needs ROTA_ALLOW_TEST_ROLES=yes')
            source = request.getfixturevalue('postgres_template'), request.getfixturevalue('postgres_worker_url')
        stack = ExitStack()
        seeded[database] = stack.enter_context(seeded_worlds(database, tmp_path_factory.mktemp('worlds'), *source))
        # Registered after the session fixtures it is made from, so it is closed before their databases are dropped.
        request.session.addfinalizer(stack.close)
        request.session.addfinalizer(lambda: seeded.pop(database))
    return seeded[database]


def parameters(file):
    """(database, command) for one test file: every command on SQLite and the named ones on PostgreSQL too."""
    return ([pytest.param('sqlite', name) for name in cases(file)]
            + [pytest.param('postgres', name, marks=pytest.mark.postgres) for name in cases(file) if name in ON_POSTGRES])


def check_command(prepared, name):
    world, change = prepared(CASES[name], name)
    client = world.client(change.role)  # signed in before the first read
    empty(world)  # an earlier case's answers belong to another database with the same ids

    def send():
        with revisions_rise(world, name):
            reply = client.post('/api/commands', headers=headers(world, client), json=request_body(name, change))
            assert reply.status_code < 300, reply.text

    Freshness(world).after(send, name)
