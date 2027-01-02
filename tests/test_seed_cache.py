"""Non-browser proof: configured snapshot reuse preserves DB, result and login isolation."""
from contextlib import closing
from datetime import timedelta
import sqlite3
import importlib
import pytest
from sqlalchemy import select
from types import SimpleNamespace

from apps.api import models as m
from apps.api.db import transaction
import packages.domain.time as clock
from packages.domain.time import aware

from tests.conftest import sqlite_harness
from tests.browser_seed import capture_state, authenticated, harness_storage_state, storage_state


def test_seed_reuse_clones_data_and_never_overwrites_composed_setup(tmp_path, database_template, scenario_cache):
    calls = []
    def build(h, name='A'):
        calls.append(name)
        w = h.workspace(name=name)
        return {'workspace': w, 'nested': []}
    def harness(name):
        path = tmp_path / name
        path.mkdir()
        return sqlite_harness(path, database_template)
    first = harness('one')
    h = next(first)
    result = scenario_cache(h, build)
    result['nested'].append('private mutation')
    original = result['workspace']['id']
    with closing(sqlite3.connect(h.settings.database_url.removeprefix('sqlite:///'))) as db:
        db.execute("UPDATE workspaces SET name='Changed' WHERE id=?", (original,))
        db.commit()
    second = harness('two')
    other = next(second)
    restored = scenario_cache(other, build)
    assert calls == ['A'] and restored['nested'] == []
    assert other.detail(original)['workspace']['name'] == 'A'
    assert other.browser_auth is not h.browser_auth
    scenario_cache(other, build, (), {'name': 'B'})
    assert calls == ['A', 'B']
    first.close()
    second.close()


def test_a_copy_keeps_the_age_of_waiting_work_and_signs_of_life(tmp_path, database_template, scenario_cache, monkeypatch):
    """A check that waited 30 s when the seed was built has waited 30 s in every copy, not "too long to start"."""
    def build(h):
        w = h.workspace('Fictional waiting rota')
        with transaction(h.app.state.engine, write=True) as db:
            for status in ('queued', 'succeeded'):
                db.add(m.Job(department_id=h.seed['department_id'], kind='validation', workspace_id=w['id'], status=status,
                             requested_by=h.seed['identities']['coordinator'], input_fingerprint='f' * 64, input_snapshot={},
                             created_at=m.now() - timedelta(seconds=30)))
            db.add(m.WorkerHeartbeat(worker_id='synthetic', started_at=m.now(), last_seen_at=m.now()))
        return w['id']

    def ages(h):
        with transaction(h.app.state.engine) as db:
            seen = {job.status: job.created_at for job in db.scalars(select(m.Job))}
            seen['worker'] = db.scalar(select(m.WorkerHeartbeat.last_seen_at))
            return {name: round((m.now() - aware(at)).total_seconds(), -1) for name, at in seen.items()}

    fixtures = []
    for name in ('one', 'two'):
        (tmp_path / name).mkdir()
        fixtures.append(sqlite_harness(tmp_path / name, database_template))
    try:
        first, second = map(next, fixtures)
        assert scenario_cache(first, build)
        assert ages(first) == {'queued': 30, 'succeeded': 30, 'worker': 0}
        monkeypatch.setattr(clock, '_offset', clock._offset + timedelta(minutes=10))
        scenario_cache(second, build)
        assert ages(second) == {'queued': 30, 'succeeded': 630, 'worker': 0}
        assert [job['status'] for job in second.get('coordinator', '/api/jobs?status=queued')['jobs']] == ['queued']
    finally:
        for fixture in fixtures:
            fixture.close()


def test_auth_reuse_validates_real_session_and_clears_invalid_cookies():
    calls = []
    context = SimpleNamespace(add_cookies=lambda v: calls.append(v), clear_cookies=lambda: calls.append('clear'))
    context.request = SimpleNamespace(get=lambda url: SimpleNamespace(ok=True))
    assert not authenticated(context, 'http://fixture', {}) and not calls
    assert authenticated(context, 'http://fixture', {'session': 'synthetic'})
    context.request.get = lambda url: SimpleNamespace(ok=False)
    assert not authenticated(context, 'http://fixture', {'session': 'expired'})
    assert calls[-1] == 'clear'


def test_storage_state_requires_a_proved_seeded_session(monkeypatch):
    import tests.browser_seed as browser_seed

    monkeypatch.setattr(browser_seed, 'auth_cache_valid', lambda harness, auth: False)
    assert storage_state('http://fixture', {'rota_session': 'stale'}, harness=object(), role='admin') is None
    state = storage_state('http://fixture', {'rota_session': 'synthetic'})
    assert state == {'cookies': [{'name': 'rota_session', 'value': 'synthetic', 'url': 'http://fixture'}],
                     'origins': []}


def test_harness_storage_state_isolates_browser_sessions_and_rejects_revoked(tmp_path, database_template):
    fixture = sqlite_harness(tmp_path, database_template, app_on_use=True)
    h = next(fixture)
    try:
        # Never triggers AppOnUse._built() when no client exists yet.
        assert harness_storage_state('http://127.0.0.1:8000', h, 'coordinator') is None
        assert h.app._app is None

        # Once a harness client already exists, browser sign-in gets a private Session row:
        # signing out or expiring the browser session never revokes h.clients[role].
        h.workspace('Cookie reuse fixture')
        first = harness_storage_state('http://127.0.0.1:8000', h, 'coordinator')
        second = harness_storage_state('http://127.0.0.1:8000', h, 'coordinator')
        assert first is not None and second is not None
        first_cookies = {c['name']: c['value'] for c in first['cookies']}
        second_cookies = {c['name']: c['value'] for c in second['cookies']}
        assert first_cookies.get('rota_session') and first_cookies.get('rota_csrf')
        assert first_cookies['rota_session'] != h.clients['coordinator'].cookies['rota_session']
        assert first_cookies['rota_session'] != second_cookies['rota_session']
        assert storage_state('http://127.0.0.1:8000', first_cookies, harness=h, role='coordinator') is not None
        assert h.get('coordinator', '/api/me')['display_name']

        # Custom server_env disables harness session reuse (live server may use different auth/session env).
        h.server_env = {'ROTA_SESSION_IDLE_MINUTES': '2'}
        assert harness_storage_state('http://127.0.0.1:8000', h, 'coordinator') is None
        del h.server_env

        # A logged-out/revoked client session is rejected and falls back to real login.
        assert h.client('coordinator').post('/auth/logout').status_code == 200
        assert harness_storage_state('http://127.0.0.1:8000', h, 'coordinator') is None
    finally:
        fixture.close()


@pytest.mark.parametrize('module,name', [('test_browser_bulk_changes','permission_overlap'),
    ('test_browser_rule_catalogue_v2','converted_world'), ('test_browser_bulk_sheet','walk_in'),
    ('test_browser_person_profile','related'), ('test_browser_overflow','adversarial'), ('test_browser_sticky','busy_draft')])
def test_audited_browser_roots_can_be_snapshotted_without_chromium(tmp_path, database_template, scenario_cache, module, name):
    build = getattr(importlib.import_module('tests.' + module), name).__wrapped__
    generators = []
    results = []
    states = []
    counts = []
    calls = []
    def observed(h):
        calls.append(True)
        return build(h)
    try:
        for index in range(2):
            path = tmp_path / str(index)
            path.mkdir()
            fixture = sqlite_harness(path, database_template)
            generators.append(fixture)
            h = next(fixture)
            results.append(scenario_cache(h, observed))
            states.append(capture_state(h))
            with closing(sqlite3.connect(h.settings.database_url.removeprefix('sqlite:///'))) as db:
                tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                counts.append({table: db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in tables})
        assert results[0] == results[1] and states[0] == states[1] and counts[0] == counts[1] and len(calls) == 1
    finally:
        for fixture in generators: fixture.close()
