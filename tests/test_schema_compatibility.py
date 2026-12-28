"""Two releases on one database: a migration names the one earlier release or schema it is compatible with.

The old release is this tree. The new one is the same code packaged with one more migration, so only what each
release knows about migrations differs. Every other revision stays refused.
"""
from collections import namedtuple
from contextlib import contextmanager
from datetime import date, timedelta
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from apps.api import models as m
from apps.api import schema
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.worker import main as worker
from migrations import safety
from scripts import manage
from .conftest import Harness
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

# These tests leave another migration recorded, so each PostgreSQL case gets a database of its own.
pytestmark = pytest.mark.postgres_fresh

ROOT = Path(__file__).resolve().parents[1]
NEXT, AFTER_NEXT = '9001_synthetic_addition', '9002_synthetic_addition'
ADD_COLUMNS = '\n    '.join(
    f"op.add_column('{table}', sa.Column('synthetic_addition', sa.String(40), nullable=True))"
    for table in ('workspaces', 'publications', 'jobs'))
DROP = "op.execute('DROP TABLE IF EXISTS synthetic_absent')"
Release = namedtuple('Release', 'revision earlier_schema')


def add_steps(folder, parent, *steps):
    """Append migrations: (revision, safety class, body, {constant: named revision})."""
    versions = folder / 'versions'
    versions.mkdir(parents=True, exist_ok=True)
    for revision, kind, body, named in steps:
        lines = ['from alembic import op', 'import sqlalchemy as sa', f'revision = {revision!r}',
                 f'down_revision = {parent!r}', f'SAFETY_CLASS = {kind!r}',
                 *(f'{name} = {value!r}' for name, value in named.items()),
                 *(["DESTRUCTIVE_REVIEWED = 'Synthetic reviewed operation; restore the verified pre-deploy backup.'"]
                   if kind == 'destructive' else []),
                 '', '', 'def upgrade():', f'    {body}', '']
        (versions / f'{revision}.py').write_text('\n'.join(lines), encoding='utf-8')
        parent = revision
    return folder


def package(tmp_path, *steps):
    """The migrations of a later release: everything here, and these steps on top."""
    folder = tmp_path / 'release' / 'migrations'
    shutil.copytree(schema.MIGRATIONS, folder, ignore=shutil.ignore_patterns('__pycache__'))
    return add_steps(folder, schema.supported_revision(), *steps)


def runs_release(revision):
    return {'COMPATIBLE_RELEASE': revision}


@contextmanager
def image(release):
    """Answer as the image that packages this release."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(schema, 'supported_revision', lambda *_: release.revision)
        patch.setattr(schema, 'earlier_schema', lambda *_: release.earlier_schema)
        yield


class Rollout:
    """One database, an old and a new release. ``owner`` runs the migrations; the releases use the harness's role."""
    def __init__(self, harness, owner, folder):
        self.owner_url, self.owner_engine, self.folder = owner.settings.database_url, owner.app.state.engine, folder
        self.releases = {'old': Release(schema.supported_revision(), schema.earlier_schema()),
                         'new': Release(schema.supported_revision(folder), schema.earlier_schema(folder))}
        with image(self.releases['new']):
            newer = Harness(harness.settings.database_url, harness.seed)
        self.harnesses = {'old': harness, 'new': newer}
        self.worker_engine = getattr(harness, 'worker_engine', harness.app.state.engine)

    @contextmanager
    def running(self, name):
        with image(self.releases[name]):
            yield self.harnesses[name]

    def migrate(self):
        config = manage.alembic_config(self.owner_url)
        config.set_main_option('script_location', str(self.folder))
        command.upgrade(config, 'head')

    def head(self):
        with transaction(self.owner_engine) as db:
            return list(db.scalars(text('SELECT version_num FROM alembic_version')))

    def job_status(self, job_id):
        with transaction(self.owner_engine) as db:
            return db.get(m.Job, job_id).status

    def close(self):
        for client in self.harnesses['new'].clients.values():
            client.close()
        self.harnesses['new'].app.state.engine.dispose()


@pytest.fixture
def rollout():
    """Build rollouts and close the engines of their new release."""
    built = []

    def build(harness, owner, folder):
        built.append(Rollout(harness, owner, folder))
        return built[-1]

    yield build
    for item in built:
        item.close()


def readiness(h):
    h.app.state.process_warmed = 'done'  # the lifespan's own step; its listeners are not part of this check
    return TestClient(h.app, base_url=h.settings.public_origin).get('/health/ready').status_code


def draft(h, week):
    start = date(2026, 10, 4) + timedelta(weeks=week)
    return start, h.workspace(f'Synthetic rollout {week}', start.isoformat(), (start + timedelta(days=7)).isoformat())


def add_session(h, start, workspace):
    return h.shift(workspace, f'{start}T08:00:00+02:00', f'{start}T12:00:00+02:00')['workspace']


def queue(h, workspace, kind='validation'):
    return h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': kind},
                     revision=workspace['revision'])['job']['id']


def work(rollout, h, job_id, claimed=lambda: None):
    """Passes of the worker's main loop until it has run this job; other queued work may go first."""
    for _ in range(5):
        if rollout.job_status(job_id) != 'queued':
            break
        worker.process_one(rollout.worker_engine, settings=h.settings, recovered=claimed)
    return rollout.job_status(job_id)


def assert_refused(h, engine):
    """Saves, readiness and the worker all stop, and nothing is written."""
    body = {'name': 'Refused draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None}
    assert h.command('coordinator', 'workspace.create', body, status=503)['error']['code'] == 'MIGRATION_REQUIRED'
    assert readiness(h) == 503
    with pytest.raises(Problem) as refused, transaction(engine, write=True) as db:
        worker.claim_job(db)
    assert refused.value.code == 'MIGRATION_REQUIRED'


# ---- The rule itself ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('name', ['COMPATIBLE_RELEASE', 'COMPATIBLE_SCHEMA'])
@pytest.mark.parametrize(('kind', 'body', 'named', 'problem'), [
    ('additive', 'pass', 'second', None),
    ('additive', 'pass', 'first', None),
    ('additive', 'pass', 'third', 'not an earlier revision'),
    ('additive', 'pass', 'unknown', 'not an earlier revision'),
    ('additive', 'pass', 'base', 'not an earlier revision'),
    ('additive', 'pass', '-1', 'not an earlier revision'),
    ('additive', 'pass', ('first', 'second'), 'not an earlier revision'),
    ('destructive', "op.drop_table('kept')", 'second', "['third'] not proven additive"),
])
def test_a_migration_names_one_exact_earlier_revision_reached_by_additive_steps(tmp_path, name, kind, body, named, problem):
    create = "op.create_table('kept', sa.Column('id', sa.String(36), primary_key=True))"
    folder = add_steps(tmp_path / 'migrations', None, ('first', 'additive', create, {}),
                       ('second', 'additive', 'pass', {}), ('third', kind, body, {name: named}))
    errors = safety.compatibility_errors(scripts(folder), 'third')
    assert (errors == []) if problem is None else (len(errors) == 1 and name in errors[0] and problem in errors[0])


def test_a_destructive_step_in_between_breaks_the_compatibility(tmp_path):
    folder = add_steps(tmp_path / 'migrations', None,
                       ('first', 'additive', "op.create_table('kept', sa.Column('id', sa.String(36), primary_key=True))", {}),
                       ('second', 'destructive', "op.drop_table('kept')", {}),
                       ('third', 'additive', 'pass', runs_release('first')))
    error, = safety.compatibility_errors(scripts(folder), 'third')
    assert "['second'] not proven additive" in error


def scripts(folder):
    config = Config()
    config.set_main_option('script_location', str(folder))
    return ScriptDirectory.from_config(config)


def test_every_packaged_compatibility_statement_is_valid():
    packaged = scripts(schema.MIGRATIONS)
    errors = {step.revision: found for step in packaged.walk_revisions()
              if (found := safety.compatibility_errors(packaged, step.revision))}
    assert errors == {}


def test_the_recorded_text_is_a_contract_between_releases():
    # A release already in production compares this exact text: changing it breaks the next rolling deploy.
    assert schema.compatibility_note('0002_next', '0001_first') == 'schema 0002_next also runs release 0001_first'


@pytest.mark.parametrize(('named', 'accepted'), [('head', True), (None, False), ('0177_workspace_baseline_manifest', False)])
def test_a_new_release_runs_on_exactly_the_one_earlier_schema_it_names(h, named, accepted):
    h.client('coordinator')
    named = schema.supported_revision() if named == 'head' else named
    with image(Release(NEXT, named)):
        if accepted:
            assert readiness(h) == 200
            assert h.workspace()['id']
        else:
            assert_refused(h, h.app.state.engine)


# ---- A rolling deploy and the way back, with the restricted roles and row security of production --------------------

@pytest.mark.postgres
def test_both_releases_save_and_publish_before_and_after_the_migration(pg, runtime, rollout, tmp_path):  # noqa: F811
    current = schema.supported_revision()
    both = rollout(runtime, pg, package(tmp_path, (
        NEXT, 'additive', ADD_COLUMNS, {'COMPATIBLE_RELEASE': current, 'COMPATIBLE_SCHEMA': current})))
    for week, expected in ((0, current), (2, NEXT)):
        assert both.head() == [expected]
        for offset, (first, second) in enumerate((('old', 'new'), ('new', 'old'))):
            # One release starts the draft, the other edits and publishes it, and the first reads the result.
            with both.running(first) as h:
                assert readiness(h) == 200
                start, workspace = draft(h, week + offset)
            with both.running(second) as h:
                assert readiness(h) == 200
                published = h.publish(add_session(h, start, workspace))
            with both.running(first) as h:
                assert h.detail(workspace)['workspace']['status'] == 'published'
                assert h.get('coordinator', '/api/reports/' + published['publication_id'])
        if expected == current:
            both.migrate()


@pytest.mark.postgres
@pytest.mark.parametrize('kind', ['validation', 'generation'])
@pytest.mark.parametrize('release', ['old', 'new'])
def test_a_worker_run_in_progress_finishes_across_the_migration(pg, runtime, rollout, tmp_path, release, kind):  # noqa: F811
    current = schema.supported_revision()
    both = rollout(runtime, pg, package(tmp_path, (
        NEXT, 'additive', ADD_COLUMNS, {'COMPATIBLE_RELEASE': current, 'COMPATIBLE_SCHEMA': current})))
    with both.running(release) as h:
        start, workspace = draft(h, 0)
        started = queue(h, add_session(h, start, workspace), kind)

        def migrate_while_it_runs():
            if both.job_status(started) == 'running':
                both.migrate()

        assert work(both, h, started, migrate_while_it_runs) == 'succeeded'
        assert both.head() == [NEXT]
        # The same worker then takes new work on the new schema.
        start, workspace = draft(h, 1)
        later = queue(h, add_session(h, start, workspace), kind)
        assert work(both, h, later) == 'succeeded'


@pytest.mark.postgres
def test_the_old_image_is_accepted_for_the_way_back(pg, rollout, tmp_path, monkeypatch, capsys):
    """The deploy script's own check, then the gate and the migration step of a rollback to the old digest."""
    current = schema.supported_revision()
    both = rollout(pg, pg, package(tmp_path, (NEXT, 'additive', ADD_COLUMNS, runs_release(current))))
    both.migrate()
    checked = prior_image_check(both.owner_url)
    assert (checked.returncode, checked.stdout.split()) == (0, ['accepted', NEXT]), checked.stderr
    assert manage.check_migrations(both.owner_url) == []
    monkeypatch.setattr(sys, 'argv', ['manage.py', 'migrate', '--database-url', both.owner_url])
    manage.main()
    assert 'nothing to migrate' in capsys.readouterr().out
    assert both.head() == [NEXT]
    with both.running('old') as h:
        assert readiness(h) == 200 and h.workspace()['id']


def prior_image_check(url):
    """Run the check that scripts/deploy_digest.sh gives to the prior image, here in this tree as that image."""
    source = (ROOT / 'scripts/deploy_digest.sh').read_text(encoding='utf-8')
    code = re.search(r"^PRIOR_SCHEMA_CHECK='\n(.*?)\n'$", source, re.S | re.M).group(1)
    env = {key: value for key, value in os.environ.items() if not key.startswith('DATABASE_URL')}
    return subprocess.run([sys.executable, '-c', code], cwd=ROOT, env={**env, 'DATABASE_URL': url},
                          capture_output=True, text=True, timeout=90)


@pytest.mark.postgres
@pytest.mark.parametrize('steps', [
    pytest.param([(NEXT, 'additive', ADD_COLUMNS, {})], id='additive-but-not-named'),
    pytest.param([(NEXT, 'destructive', DROP, {})], id='destructive'),
    pytest.param([(NEXT, 'additive', ADD_COLUMNS, 'current'), (AFTER_NEXT, 'additive', 'pass', {})], id='earlier-statement'),
    pytest.param([(NEXT, 'additive', ADD_COLUMNS, {}), (AFTER_NEXT, 'additive', 'pass', runs_release(NEXT))],
                 id='names-only-the-release-between'),
])
def test_the_old_release_refuses_every_other_schema(pg, rollout, tmp_path, steps):
    pg.client('coordinator')
    steps = [(*step[:3], runs_release(schema.supported_revision()) if step[3] == 'current' else step[3]) for step in steps]
    both = rollout(pg, pg, package(tmp_path, *steps))
    both.migrate()
    assert both.head() == [steps[-1][0]]
    with both.running('old') as h:
        assert_refused(h, both.worker_engine)
    refused = prior_image_check(both.owner_url)
    assert refused.returncode != 0 and refused.stdout == ''
    assert 'not at the supported migration revision' in refused.stderr
    with pytest.raises(SystemExit, match='downgrade'):
        manage.check_migrations(both.owner_url)


@pytest.mark.postgres
def test_a_recorded_statement_never_covers_an_unknown_schema_or_several_heads(pg, rollout, tmp_path):
    pg.client('coordinator')
    both = rollout(pg, pg, package(tmp_path, (NEXT, 'additive', ADD_COLUMNS, runs_release(schema.supported_revision()))))
    both.migrate()
    engine = pg.app.state.engine
    with both.running('old') as h:
        assert readiness(h) == 200
        with transaction(engine, write=True) as db:
            db.execute(text("INSERT INTO alembic_version (version_num) VALUES ('other_branch')"))
        assert_refused(h, engine)
        with transaction(engine, write=True) as db:
            db.execute(text("DELETE FROM alembic_version WHERE version_num <> 'other_branch'"))
        assert_refused(h, engine)


@pytest.mark.postgres
def test_a_false_statement_stops_the_migration_and_leaves_the_old_schema(pg, rollout, tmp_path):
    current = schema.supported_revision()
    both = rollout(pg, pg, package(tmp_path, (NEXT, 'destructive', DROP, runs_release(current))))
    with pytest.raises(RuntimeError, match='not proven additive'):
        both.migrate()
    assert both.head() == [current]
    with both.running('old') as h:
        assert readiness(h) == 200 and h.workspace()['id']


@pytest.mark.postgres
def test_the_deploy_gate_refuses_a_false_statement_before_the_migration(pg, tmp_path, monkeypatch):
    folder = package(tmp_path, (NEXT, 'destructive', DROP, runs_release(schema.supported_revision())))
    config = manage.alembic_config(pg.settings.database_url)
    config.set_main_option('script_location', str(folder))
    monkeypatch.setattr(manage, 'alembic_config', lambda url: config)
    with pytest.raises(SystemExit, match='COMPATIBLE_RELEASE'):
        manage.check_migrations(pg.settings.database_url, {NEXT})
