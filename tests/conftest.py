"""Real migrated database fixtures. Expected results are asserted independently."""
from contextlib import closing, contextmanager, ExitStack
import copy
import importlib
import inspect
import json
import os
import pkgutil
import re
import sqlite3
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from textwrap import indent
import pytest
os.environ.setdefault("ROTA_ENV", "test")  # unset means production (fail safe); tests opt out explicitly
# Every script a test hands to Node prints all it has before it exits (tests/node_whole_output.mjs).
_WHOLE_OUTPUT = "--import=" + (Path(__file__).parent / "node_whole_output.mjs").resolve().as_uri()
if _WHOLE_OUTPUT not in os.environ.get("NODE_OPTIONS", ""):
    os.environ["NODE_OPTIONS"] = f"{os.environ.get('NODE_OPTIONS', '')} {_WHOLE_OUTPUT}".strip()
# One test calendar: fixtures use fixed dates (most in 2026-10-04 .. 2026-10-11), so "now" is pinned just before them
# for the app (packages/domain/time.now), the tests and every browser page (test_browser.py), and time flows from
# there. The suite therefore passes on any real date. ROTA_TEST_NOW moves it (e.g. to see what a later date would do).
from packages.domain.time import pin_clock
TEST_NOW = os.getenv("ROTA_TEST_NOW", "2026-10-03T07:00:00+00:00")
pin_clock(TEST_NOW)
from packages.contracts.schemas import BILLING_ROLE, INSTALLATION_ADMIN_ROLE

# Integration dependencies are loaded only when a database/API fixture is actually used. This keeps collection and
# pure unit tests independent of FastAPI, SQLAlchemy, Argon2, the migration CLI and browser seed helpers.
_INTEGRATION_LOADED = False
# Keep the lazily loaded hooks addressable for isolated unit tests that replace them with fakes.  The real
# implementations are assigned by `_load_integration_dependencies()` before any integration fixture uses them.
make_engine = transaction = m = migrate = demo_data = capture_state = restore_state = None

def _load_integration_dependencies():
    global _INTEGRATION_LOADED, TestClient, event, select, create_app, Settings, MANUAL_PLACEMENT_BLOCKERS
    global make_engine, transaction, m, migrate, demo_data, capture_state, restore_state
    if _INTEGRATION_LOADED:
        return
    from fastapi.testclient import TestClient as _TestClient
    from sqlalchemy import event as _event, select as _select
    from apps.api.main import create_app as _create_app
    from apps.api.settings import Settings as _Settings
    from apps.api.services.planning import MANUAL_PLACEMENT_BLOCKERS as _MANUAL_PLACEMENT_BLOCKERS
    from apps.api.db import make_engine as _make_engine, transaction as _transaction
    from apps.api import models as _models
    from argon2 import PasswordHasher
    import scripts.manage as _manage
    from scripts.manage import migrate as _migrate, demo_data as _demo_data
    from tests.browser_seed import capture_state as _capture_state, restore_state as _restore_state
    _manage.PASSWORDS = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    TestClient, event, select = _TestClient, _event, _select
    create_app, Settings = _create_app, _Settings
    MANUAL_PLACEMENT_BLOCKERS = _MANUAL_PLACEMENT_BLOCKERS
    make_engine, transaction, m = _make_engine, _transaction, _models
    migrate, demo_data = _migrate, _demo_data
    capture_state, restore_state = _capture_state, _restore_state
    _load_late_modules()
    from tests import shared_statements
    shared_statements.use()
    from tests import shared_fields
    shared_fields.use()
    _INTEGRATION_LOADED = True


def _load_late_modules():
    """Import every product module now, also those the product imports only when a request needs them.

    Such a module copies names as it is first imported (``from ... import name``). If a test had replaced one of them
    at that moment, the module would keep the stand-in for the rest of the process, after monkeypatch's undo."""
    import apps
    import packages
    for package in (apps, packages):
        for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
            importlib.import_module(module.name)


TEST_PASSWORD = 'obviously-fake-test-password-123!'
LISTED_PASSWORD = "synthetic straße password 45!"
ROLES = ("admin", "coordinator", "approver", "credentialer", "staff", "operator", "auditor")


@pytest.fixture(scope="module")
def _reusable_live_server(tmp_path_factory):
    """Share the browser listener fixture with modules that import ``live_server``.

    ``live_server`` is defined in ``test_browser.py`` and imported by most browser modules. Pytest registers that
    imported fixture in each consumer module, while dependencies are resolved from the consumer's fixture namespace.
    Keeping the reusable listener here makes its dependency available for every consumer without requiring each test
    module to import a private helper fixture.
    """
    from tests.test_browser import _reusable_live_server_impl

    yield from _reusable_live_server_impl(tmp_path_factory)


@pytest.fixture
def overtime_line_limit_writes(monkeypatch):
    """The writer-activation stage: per-line overtime limits and converted pins may be written.
    Request it before `live_server`, which forks the API with the module state at that moment."""
    from packages.contracts import schemas
    monkeypatch.setattr(schemas, 'OVERTIME_LINE_LIMIT_WRITES', True)


@pytest.fixture
def common_passwords_file(tmp_path):
    """A copy of tests/fixtures/common-passwords.txt, the mounted list format: one SHA-256 per line of a casefolded
    UTF-8 password. Its only line is the known answer for LISTED_PASSWORD.casefold(), "synthetic strasse password 45!"."""
    path = tmp_path / "password-policy"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "common-passwords.txt", path)
    return path


@pytest.fixture
def synthetic_initial_seed(tmp_path, monkeypatch):
    """Supply invented configuration through the loader's existing directory boundary."""
    from scripts import initial_seed
    directory = tmp_path / "synthetic-seed"
    directory.mkdir()
    shutil.copyfile(Path(__file__).parent / "fixtures/seeds/synthetic-v1.json", directory / "production-v1.json")
    monkeypatch.setattr(initial_seed, "SEEDS", directory)
    return directory


@pytest.fixture
def public_oidc_dns(monkeypatch):
    """Synthetic provider hosts resolve publicly; OIDC network traffic remains mocked by each fixture."""
    from apps.api import oidc
    resolve = oidc.socket.getaddrinfo

    def addresses(host, port, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".test"):
            return [(oidc.socket.AF_INET, oidc.socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(oidc.socket, "getaddrinfo", addresses)


@pytest.fixture(scope="session")
def client_modules(tmp_path_factory):
    """CI shares a source-bound build; consumers only read it in fresh Node processes."""
    from scripts.compiled_client import CLIENT_MODULES_ENV, prepare, shared_modules
    root = Path(__file__).resolve().parents[1]
    if os.environ.get(CLIENT_MODULES_ENV):
        return shared_modules(root)
    return prepare(tmp_path_factory.mktemp('compiled-client'), root)


TEST_ZONE = "Etc/GMT-2"


def seed_demo(db, passwords):
    _load_integration_dependencies()
    # Apply the fixture zone before the demo seed derives calendars from it.
    def pin_organisation_zone(session, _context, _instances):
        organisation, = (row for row in session.new if isinstance(row, m.Organisation))
        organisation.timezone = TEST_ZONE

    event.listen(db, "before_flush", pin_organisation_zone, once=True)
    return demo_data(db, passwords)


@pytest.fixture(scope="session")
def database_template(tmp_path_factory):
    _load_integration_dependencies()
    path = tmp_path_factory.mktemp("template") / "base.db"
    base = tmp_path_factory.getbasetemp()
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if (os.name == "posix" and worker and base.name == f"popen-{worker}"
            and os.environ.get("ROTA_ALLOW_DISPOSABLE_TEST_DB") == "yes"):
        return _worker_template(base.parent, path)
    return path, _build_template(path)


def _worker_template(root, path):
    """Publish a closed DB and matching seed together inside this local xdist run only."""
    from tests.golden_cache import _scenario_lock

    shared = root / "migrated-seed"
    with _scenario_lock(root / "migrated-seed.lock"):
        if not shared.exists():
            # A crash leaves only a private staging directory. The next worker starts from scratch.
            staging = path.parent / "building"
            staging.mkdir()
            with pytest.MonkeyPatch.context() as env:
                # Only the disposable, unpublished seed can be regenerated after interrupted writes.
                if "ROTA_SQLITE_SYNCHRONOUS" not in os.environ:
                    env.setenv("ROTA_SQLITE_SYNCHRONOUS", "OFF")
                seed = _build_template(staging / "base.db")
            (staging / "seed.json").write_text(json.dumps(seed), encoding="utf-8")
            staging.rename(shared)
    shutil.copyfile(shared / "base.db", path)
    return path, json.loads((shared / "seed.json").read_text(encoding="utf-8"))


def _build_template(path):
    url = "sqlite:///" + str(path)
    migrate(url)
    engine = make_engine(url)
    try:
        with transaction(engine, write=True) as db:
            return seed_demo(db, {role: TEST_PASSWORD for role in ROLES})
    finally:
        engine.dispose()

class AppOnUse:
    """A harness's own API app, built when a test first uses it. Most browser tests read only its engine: their page
    talks to the live server's app, and building a second one costs as much as the first. It is always built from the
    settings and the engine it was made with, whatever a test put in `state` meanwhile."""
    _OWN = frozenset({'state', '_made_from', '_app', '_building'})

    def __init__(self, settings, engine=None):
        from threading import Lock
        from starlette.datastructures import State
        settings.check(require_proxy=True)  # create_app's first step: settings it refuses are refused here already
        engine = engine or make_engine(settings.database_url, settings=settings)
        self._made_from, self._app, self._building = (settings, engine), None, Lock()
        self.state = State({'engine': engine, 'settings': settings})

    def _built(self):
        with self._building:
            if self._app is None:
                settings, engine = self._made_from
                app = create_app(settings, engine=engine)
                for name, value in app.state._state.items():
                    self.state._state.setdefault(name, value)
                app.state = self.state
                self._app = app
        return self._app

    async def __call__(self, scope, receive, send):
        await self._built()(scope, receive, send)

    def __getattr__(self, name):
        if name.startswith('__') or name in self._OWN:
            raise AttributeError(name)
        return getattr(self._built(), name)

    def __setattr__(self, name, value):
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._built(), name, value)


class Harness:
    def __init__(self, url, seed, *, app_on_use=False):
        _load_integration_dependencies()
        # Shared fixtures exercise the legacy job and rule-activation paths; CP-SAT fixtures opt in.
        self.settings = Settings(environment="test", database_url=url, generation_engine="legacy",
                                 sqlite_synchronous=os.getenv("ROTA_SQLITE_SYNCHRONOUS") or ("OFF" if os.getenv("ROTA_ALLOW_DISPOSABLE_TEST_DB") == "yes" else "FULL"))
        self.app = AppOnUse(self.settings) if app_on_use else create_app(self.settings)
        self.seed = copy.deepcopy(seed)
        self.clients = {}

    def client(self, role):
        if role not in self.clients:
            if role in {INSTALLATION_ADMIN_ROLE, BILLING_ROLE} and role not in self.seed['identities']:
                # The role matrices need a pure holder. Historical and last-holder fixtures start without one.
                from tests.governance_support import identity
                identity(self, role, [role])
            client = TestClient(self.app, base_url=self.settings.public_origin)
            client.headers["origin"] = self.settings.public_origin
            response = client.post("/auth/login", json={"username": role, "password": TEST_PASSWORD})
            assert response.status_code == 200, response.text
            client.headers["x-csrf-token"] = client.cookies["rota_csrf"]
            self.clients[role] = client
        return self.clients[role]

    def process_jobs(self, **kwargs):
        """Run queued work through the next generation job with its frozen engine."""
        from dataclasses import replace
        from apps.worker.main import process_one
        if 'settings' in kwargs:
            return process_one(self.app.state.engine, **kwargs)
        with transaction(self.app.state.engine) as db:
            queued = list(db.scalars(select(m.Job).where(m.Job.status == 'queued')
                                    .order_by(m.Job.created_at, m.Job.id)))
            target_id = next((job.id for job in queued if job.kind == 'generation'), None)
        while True:
            with transaction(self.app.state.engine) as db:
                queued = list(db.scalars(select(m.Job).where(m.Job.status == 'queued')
                                        .order_by(m.Job.created_at, m.Job.id)))
                engines = {job.input_snapshot.get('generation_engine', 'legacy')
                           for job in queued if job.kind == 'generation'}
                if len(engines) > 1:
                    raise AssertionError('process_jobs found queued generation jobs with different engines; process one engine at a time')
                next_job = queued[0] if queued else None
                if next_job is not None and next_job.kind == 'generation':
                    kwargs['settings'] = replace(self.settings,
                                                  generation_engine=next_job.input_snapshot.get('generation_engine', 'legacy'))
                else:
                    kwargs.pop('settings', None)
            processed = process_one(self.app.state.engine, **kwargs)
            if target_id is None:
                return processed
            with transaction(self.app.state.engine) as db:
                target = db.get(m.Job, target_id)
                if target is None or target.status not in {'queued', 'running'}:
                    return processed
            if not processed:
                return processed

    def command(self, role, kind, payload=None, target=None, revision=None, status=200, key=None, expected_fingerprint=None,
                *, hydrate_validation=True):
        response = self.client(role).post("/api/commands", headers={"idempotency-key": key or str(uuid.uuid4())},
            json={"kind": kind, "payload": payload or {}, "target_id": target, "expected_revision": revision,
                  **({"expected_fingerprint": expected_fingerprint} if expected_fingerprint is not None else {})})
        assert response.status_code in (status if isinstance(status, tuple) else (status,)), response.text
        reply = response.json()
        if not hydrate_validation:
            return reply
        # Command replies carry the rota check as a summary only (serialization.compact_reply); tests that assert on
        # the findings read the full check the server stored on the rota, which is the same evaluation.
        workspace = reply.get("workspace")
        summary = reply.get("validation") or (workspace or {}).get("validation")
        if response.status_code == 200 and isinstance(workspace, dict) and workspace.get("id") and isinstance(summary, dict) and "findings" not in summary:
            read = self.client("coordinator").get("/api/workspaces/" + workspace["id"])
            # Keep the synthetic hydration GET invisible so callers still observe a cold workspace read after a command.
            from apps.api.serialization import invalidate_workspace_json_cache
            invalidate_workspace_json_cache(self.app.state.engine, workspace_id=workspace["id"])
            stored = (read.json()["workspace"].get("validation") if read.status_code == 200 else None) or {}
            if stored.get('scope') == 'command_changes':
                # A detail-only current score is not part of the retained partial command check.
                stored = {key: value for key, value in stored.items() if key != 'score'}
            if stored.get("evaluated_at") == summary.get("evaluated_at"):
                reply = {**reply, "workspace": {**workspace, "validation": stored},
                         **({"validation": stored} if "validation" in reply else {})}
        return reply

    def get(self, role, path, status=200):
        response = self.client(role).get(path)
        assert response.status_code == status, response.text
        return response.json()

    def committed(self, role, key):
        response = self.client(role).get('/api/commands/' + key)
        if response.status_code == 404:
            assert response.json()['error']['code'] == 'RECEIPT_NOT_FOUND', response.text
            return None
        assert response.status_code == 200, response.text
        return response.json()['result']

    def route_json(self, role, path, transform):
        """Prefetch a simulated JSON answer in process; the route callback only fulfils it."""
        body = transform(self.get(role, path))
        return lambda route: route.fulfill(json=body)

    def workspace(self, name="Independent acceptance fixture", start="2026-10-04", end="2026-10-11", base=None):
        return self.command("coordinator", "workspace.create", {"name": name, "starts_on": start, "ends_on": end, "base_publication_id": base})["workspace"]

    def detail(self, workspace):
        return self.get("coordinator", "/api/workspaces/" + (workspace if isinstance(workspace,str) else workspace["id"]))

    def shift(self, w, start="2026-10-04T08:00:00+02:00", end="2026-10-04T12:00:00+02:00", people=None, service=0, location=0, typ=None, attributes=None, status=200, role="coordinator", *, seed_restricted=False):
        """Strict shift.create unless seed_restricted opts into retaining a person a manual reason cannot place:
        restriction, non-admissible unavailability or away rotation.

        A restricted seed is audited as bulk.apply with a bulk reason and lands as a bulk change set:
        history or Undo immediately afterwards sees a bulk entry, not a single shift.create.
        """
        people = [self.seed["people"][0]] if people is None else people
        participants = [p if isinstance(p,dict) else {"person_id": p, "start": start, "end": end} for p in people]
        reason = "Synthetic assignment for independent validation"
        payload = {"workspace_id": w["id"], "assignment_type_id": typ or self.seed["type"],
            "location_id": self.seed["locations"][location], "service_ids": [self.seed["services"][service]], "start": start, "end": end,
            "participants": participants, "attributes": attributes or {},
            "override_reason": reason}
        reply = self.command(role, "shift.create", payload, revision=w["revision"],
            status=(200, 422) if seed_restricted and status == 200 else status)
        if not (seed_restricted and status == 200 and "error" in reply):
            return reply
        error = reply["error"]
        details = error.get("details") if isinstance(error, dict) else None
        findings = details.get("findings", []) if isinstance(details, dict) else []
        restricted = (isinstance(error, dict) and error.get("code") == "EDIT_INVALID" and bool(findings)
                      and isinstance(findings, list) and all(isinstance(f, dict) and f.get("code") in MANUAL_PLACEMENT_BLOCKERS for f in findings))
        assert restricted, json.dumps(reply)
        # RUL-E04 bulk seeds retain these findings; a manual reason cannot admit the blocker.
        payload.pop("override_reason")
        self.command(role, "bulk.apply", {"items": [{"item_kind": "shift.create", "target_id": w["id"],
            "expected_revision": w["revision"], "payload": payload}], "reason": reason})
        return {"workspace": self.detail(w)["workspace"]}

    def lifecycle(self, w, action, role="coordinator", status=200):
        return self.command(role, "workspace."+action, {"reason": "Independent test review decision"}, w["id"], w["revision"], status=status)

    def refresh_draft_baseline(self, draft, role="coordinator"):
        """Refresh a draft's immutable inputs after a fixture changes department sources."""
        preview = self.command(role, "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
        applied = self.command(role, "workspace.baseline.refresh.apply", {
            "expected_baseline_hash": preview["baseline"]["snapshot_hash"],
            "expected_comparison_hash": preview["comparison_hash"],
            "decisions": {source: "use_department" for source in preview["conflicts"]},
            "reason": "Refresh the draft baseline for reviewed fixture inputs",
        }, draft["id"], preview["revision"])
        return applied["workspace"]

    def publish(self, w):
        w = self.lifecycle(w,"submit")["workspace"]
        w = self.lifecycle(w,"approve","approver")["workspace"]
        return self.lifecycle(w,"publish")

    def configure(self, kind, value, target=None, revision=None, role="admin", status=200):
        return self.command(role, "catalogue.update" if target else "catalogue.create", {"catalogue":kind,"value":value,"reason":"Synthetic configuration for independent acceptance"}, target, revision, status=status)

    def policy(self, rule, scope=None, severity="mandatory", exception=False, workspace_id=None, checked=()):
        """An active synthetic rule. `checked`: the current rotas it reaches, each given the feasibility check a CP-SAT
        deployment requires before activation (policies.require_context_receipts), run by the test worker."""
        proposal = self.command("coordinator","policy.create", {"name":"Synthetic rule " + str(uuid.uuid4())[:8],"owner":"Test policy owner","source":"Constructed fixture, not approved hospital policy","starts_on":"2020-01-01",
            "definition":{"rule":rule,"scope":scope or {},"severity":severity,"exception_allowed":exception,"workspace_id":workspace_id}})["record"]
        checks = []
        if checked:
            from apps.worker.main import process_one
            for w in checked:
                w = self.detail(w)["workspace"]
                checks.append(self.command("approver", "job.create", {"workspace_id": w["id"], "kind": "feasibility",
                    "rule_changes": [{"policy_id": proposal["id"], "expected_revision": proposal["revision"]}]}, revision=w["revision"])["job"]["id"])
                assert process_one(self.app.state.engine)
        return self.command("approver","policy.activate",{"reason":"Independent synthetic review",**({"check_job_ids":checks} if checks else {})},proposal["id"],proposal["revision"])["record"]

    def stored_advisory_safety(self, rule, scope=None):
        """Retain a historical severity that current authoring refuses."""
        policy = self.policy(rule, scope)
        with transaction(self.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy['id'])
            row.definition = {**row.definition, 'severity': 'advisory'}
            db.get(m.Organisation, self.seed['organisation_id']).input_revision += 1
            policy['definition'] = row.definition
        return policy

    def cover_target(self, amount, scope=None, *, settings=None, strength='medium'):
        from packages.domain.rule_catalogue_migration import who_where

        scope = scope or {}
        who, where = who_where(scope)
        current = next(e['rule'] for e in self.get('coordinator', '/api/rules/catalogue')['entries']
                       if e['id'] == 'people_per_session')
        lines = list(current['definition']['rule']['lines']) if current else []
        lines.append({'id': str(uuid.uuid4()), 'who': who, 'where': where,
                      **{k: scope[k] for k in ('weekdays', 'start_time', 'end_time') if k in scope},
                      'numbers': {'target': {'value': amount, 'level': strength}},
                      'settings': {'minimum_cover': settings} if settings else {}})
        proposal = self.command('coordinator', 'rule.propose', {
            'catalogue_id': 'people_per_session', 'lines': lines, 'reason': 'Synthetic cover target',
            'expected_policy_id': current['id'] if current else None,
            'expected_revision': current['revision'] if current else None,
        })['record']
        return self.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'},
                            proposal['id'], proposal['revision'])['record']

    def snapshot(self,w):
        from apps.api.snapshots import domain_snapshot
        with transaction(self.app.state.engine) as db:
            return domain_snapshot(db, db.get(m.Workspace,w["id"]))

def sqlite_harness(tmp_path, database_template, *, app_on_use=False):
    template,seed=database_template
    path=tmp_path/"test.db"
    # The migrated and seeded template is immutable between tests.  Copying the sealed file lets
    # the filesystem perform one sequential transfer, while sqlite3.Connection.backup opens both
    # databases and copies pages through SQLite's API for every harness.
    shutil.copyfile(template, path)
    harness=Harness("sqlite:///"+str(path),seed,app_on_use=app_on_use)
    yield harness
    for client in harness.clients.values():
        client.close()
    harness.app.state.engine.dispose()


@pytest.fixture
def h(tmp_path, database_template, request):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        yield request.getfixturevalue('pg')
        return
    in_browser = request.node.get_closest_marker('browser') is not None
    for harness in sqlite_harness(tmp_path, database_template, app_on_use=in_browser):
        if in_browser:
            scenario_cache = request.getfixturevalue('scenario_cache')
            harness.cached_scenario = lambda build, *args, **kw: scenario_cache(harness, build, args, kw)
        yield harness


def grant_branding_editor(h):
    _load_integration_dependencies()
    from datetime import date

    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                             role=INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    return h


@pytest.fixture
def branding_editor(h):
    return grant_branding_editor(h)


@pytest.fixture
def schedule_look():
    """Which look of the Schedule a test opens: 'earlier', or 'default' (what a person gets who chose none: the new one on
    a computer, the earlier one on a phone). Marked both_looks, a test runs once in each (below)."""
    return 'earlier'


def pytest_generate_tests(metafunc):
    if 'score_check_enabled' in metafunc.fixturenames:
        metafunc.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
    if metafunc.definition.get_closest_marker('both_looks'):
        metafunc.parametrize('schedule_look', ['default', 'earlier'], ids=['default_look', 'earlier_look'])


_INTEGRATION_FIXTURES = {
    'h', 'pg', 'database_template', 'postgres_url', 'live_server', 'client', 'app',
    'budget_h', 'issued_harness', 'harness', 'sqlite_harness', 'db', 'server',
    'http_client', 'api_client', 'worker', 'tmp_path', 'tmp_path_factory', 'tmpdir',
}
_BOUNDARY_NAMES = {
    'getfixturevalue', 'Harness', 'sqlite_harness', 'postgres_harness', 'TestClient',
    'create_app', 'make_engine', 'create_engine', 'sqlite3', 'subprocess', 'sleep',
    'read_text', 'read_bytes', 'write_text', 'write_bytes', 'HTTPServer', 'ThreadingHTTPServer',
    'TCPServer', 'ThreadingTCPServer', 'process_one',
}


def _uses_boundary(item):
    # Parametrized tests produce many items with the same function and fixture closure.  The
    # boundary walk is structural, so doing it once per closure avoids repeating inspect.unwrap
    # and helper traversal tens of thousands of times during collection.
    cache = getattr(_uses_boundary, '_cache', None)
    if cache is None:
        cache = _uses_boundary._cache = {}
    marker_boundary = any(item.get_closest_marker(name) is not None for name in ('postgres', 'postgresql'))
    key = (item.obj, tuple(item.fixturenames), marker_boundary)
    if key in cache:
        return cache[key]
    if item.get_closest_marker('postgres') or not _INTEGRATION_FIXTURES.isdisjoint(item.fixturenames):
        cache[key] = True
        return True
    # Dynamic backend fixtures and direct clients are absent from pytest's fixture closure.
    # Check referenced names, never parameter values, docstrings or unrelated module imports.
    definitions = getattr(getattr(item, '_fixtureinfo', None), 'name2fixturedefs', {})
    functions = [getattr(item, 'obj', None), *(defs[-1].func for defs in definitions.values() if defs)]
    seen = set()
    while functions:
        function = inspect.unwrap(functions.pop())
        if not (inspect.isfunction(function) or inspect.ismethod(function)) or function in seen:
            continue
        seen.add(function)
        names = function.__code__.co_names
        if not _BOUNDARY_NAMES.isdisjoint(names):
            cache[key] = True
            return True
        # Follow test helpers such as context managers that start a local HTTP server.
        for name in names:
            helper = function.__globals__.get(name)
            if inspect.isfunction(helper) and helper.__module__.startswith('tests.'):
                functions.append(helper)
    cache[key] = False
    return False


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    """Assign layers and PostgreSQL aliases before pytest applies marker filters."""
    for item in items:
        # Hosted CI assigns browser files by this prefix.
        if ((item.path.name.startswith('test_browser') or {'page', 'browser', 'chromium'} & set(item.fixturenames))
                and item.get_closest_marker('browser') is None):
            item.add_marker(pytest.mark.browser)
        callspec = getattr(item, 'callspec', None)
        parameters = getattr(callspec, 'params', {})
        if (any(item.get_closest_marker(name) is not None for name in ('postgres', 'postgresql'))
                or {'pg', 'postgres_worker_url', 'postgres_template'} & set(item.fixturenames)
                or any(parameters.get(name) == 'postgresql' for name in ('h', 'harness'))
                or ('postgresql' in getattr(callspec, 'id', '').split('-')
                    and any(isinstance(value, str) and value in {'pg', 'postgres', 'postgresql'}
                            for value in parameters.values()))):
            for name in ('postgres', 'postgresql'):
                if item.get_closest_marker(name) is None:
                    item.add_marker(getattr(pytest.mark, name))

        layers = [name for name in ('unit', 'integration', 'browser') if item.get_closest_marker(name)]
        if len(layers) > 1:
            raise pytest.UsageError(f"{item.nodeid}: conflicting test layers {layers}")
        if not layers:
            item.add_marker(pytest.mark.integration if _uses_boundary(item) else pytest.mark.unit)
        elif layers == ['unit'] and _uses_boundary(item):
            raise pytest.UsageError(f"{item.nodeid}: unit test uses an integration boundary")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """A test about a cold statement cache, and every CPU or wall time budget, compiles its own SQL."""
    own = any(item.get_closest_marker(name) for name in ('own_statements', 'cpu_budget', 'wall_benchmark'))
    if own:
        _load_integration_dependencies()
    if _INTEGRATION_LOADED:
        from tests import shared_statements
        shared_statements.sharing = not own


def pytest_collection_finish(session):
    """The collected tests and modules live as long as the process: full collections need not walk them again,
    and are as rare as in a process that serves the API."""
    from apps.process_memory import settle_collections
    settle_collections()


@pytest.fixture
def score_check_enabled(h):
    """Feature tests opt in explicitly; ordinary harnesses retain the shipped off state."""
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).score_check_enabled = True


@pytest.fixture
def cp_sat_engine(request):
    """Use the CP-SAT scheduler for score-check tests that queue generation jobs."""
    from dataclasses import replace
    callspec = getattr(request.node, 'callspec', None)
    harness_name = getattr(callspec, 'params', {}).get('backend', 'h')
    if harness_name not in {'h', 'pg'}:
        harness_name = 'h'
    h = request.getfixturevalue(harness_name)
    _load_integration_dependencies()
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    return h


@pytest.fixture(scope="session")
def golden_case(tmp_path_factory, database_template):
    """One API-seeded isolated database and one execution per reviewed scenario."""
    from scripts.golden_scenarios import compile_scenario, load_pack
    from tests.golden_checks import check_scenario

    from functools import cache
    specs = {spec['id']: spec for spec in load_pack()}

    @cache
    def run(scenario_id, check=check_scenario):
        spec = specs[scenario_id]
        fixture = sqlite_harness(tmp_path_factory.mktemp('golden-' + spec['id']), database_template)
        harness = next(fixture)
        try:
            from dataclasses import replace
            harness.app.state.engine.dispose()
            harness.settings = replace(harness.settings, generation_engine='cp_sat')
            harness.app = create_app(harness.settings)
            from apps.worker.main import process_one
            compiled = compile_scenario(harness.command, spec, read=harness.get, committed=harness.committed,
                work=lambda: process_one(harness.app.state.engine, solver_workers=1))
            from tests.test_staff_wishes import department_settings
            me = harness.get('admin', '/api/me')
            harness.command('admin', 'department.settings', {
                **department_settings(harness), 'generation_defaults': compiled['generation_options']},
                me['department']['id'], me['organisation']['revision'])
            draft = harness.detail(compiled['workspace'])['workspace']
            if 'captured_opening' in spec['expect']:
                spec = {**spec, '_before_refresh': harness.snapshot(draft)}
            if spec['inputs'].get('refresh_baseline', True):
                draft = harness.refresh_draft_baseline(draft)
            data = harness.snapshot(draft)
            if spec['expect'].keys() & {'staleness', 'context_draft', 'publication', 'proposal_review', 'role_change'}:
                # These assertions also use API state outside the seeded snapshot.
                spec = {**spec, '_harness': harness}
            return check(data, compiled['ids'], spec)
        finally:
            next(fixture, None)
    return run


@pytest.fixture(scope='session')
def scenario_cache(tmp_path_factory, database_template):
    """One immutable configured seed per browser scenario/worker; each test still owns its DB and contexts."""
    _load_integration_dependencies()
    from sqlalchemy import select, true, update
    cached = {}
    def signature(path):
        with closing(sqlite3.connect(path)) as db:
            return tuple(db.iterdump())
    pristine = signature(database_template[0])
    def keep_ages(engine, passed):
        """A check waits, and a worker counts as heard from, for minutes only. In a copy both are as old as when the seed
        was built, however long ago an earlier test built it."""
        with transaction(engine, write=True) as db:
            for table, where, columns in (
                    (m.Job.__table__, m.Job.status.in_(('queued', 'running')), ('created_at', 'started_at', 'heartbeat_at')),
                    (m.WorkerHeartbeat.__table__, true(), ('started_at', 'last_seen_at'))):
                key, = table.primary_key
                for row in db.execute(select(table).where(where)).mappings().all():
                    db.execute(update(table).where(key == row[key.name]).values(
                        {name: row[name] + passed for name in columns if row[name] is not None}))
    def restore(harness, build, args=(), kw=None):
        kw = kw or {}
        url = harness.settings.database_url
        # Never overwrite a composed fixture, an earlier login, or direct SQL setup.
        if (not url.startswith('sqlite:///') or harness.clients or getattr(harness, 'browser_auth', None)
                or signature(url.removeprefix('sqlite:///')) != pristine):
            return build(harness, *args, **kw)
        key = build, args, tuple(sorted(kw.items()))
        if key not in cached:
            result = build(harness, *args, **kw)
            path = tmp_path_factory.mktemp('browser-scenario') / 'seed.db'
            with closing(sqlite3.connect(url.removeprefix('sqlite:///'))) as source, closing(sqlite3.connect(path)) as destination:
                source.backup(destination)
            auth = {role: dict(client.cookies) for role, client in harness.clients.items()}
            cached[key] = path, copy.deepcopy(result), capture_state(harness), auth, m.now()
        else:
            path, *_, built = cached[key]
            harness.app.state.engine.dispose()
            with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(url.removeprefix('sqlite:///'))) as destination:
                source.backup(destination)
            keep_ages(harness.app.state.engine, m.now() - built)
        _, result, state, auth, _ = cached[key]
        restore_state(harness, state)
        harness.browser_auth = copy.deepcopy(auth)
        return copy.deepcopy(result)
    return restore


@pytest.fixture(scope="module")
def scale_harness(tmp_path_factory, database_template, request):
    """Own an isolated database per shared scale measurement, with normal harness cleanup."""
    def create(database="h"):
        if database == "pg":
            fixture = postgres_harness(request.getfixturevalue("postgres_worker_url"), request.getfixturevalue("postgres_template"))
        elif database == "h":
            fixture = sqlite_harness(tmp_path_factory.mktemp("scale"), database_template)
        else:
            raise ValueError("Unknown scale database: " + database)
        harness = next(fixture)
        request.addfinalizer(lambda: next(fixture, None))
        return harness
    return create


_held_collections = None  # while a browser test runs: whether garbage collection was on before it


def hold_collections():
    """Cyclic garbage is not collected again until pytest has let go of the running test."""
    import gc
    global _held_collections
    if _held_collections is None:
        _held_collections = gc.isenabled()
        gc.disable()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    """After a browser test, collect on this thread, which is Playwright's own, and only now: until here pytest holds the
    test's fixtures, and a collection would walk its whole app to free nothing of it. Once the module's fixtures have ended
    too, what is left is meant to stay, such as loaded modules and shared caches, and later collections need not walk it
    either. Set aside earlier, a module's own server would never be freed. tryfirst: outside every other plugin, so that no
    time limit of a test counts the collection."""
    import gc
    global _held_collections
    try:
        return (yield)
    finally:
        if _held_collections is not None:
            was_enabled, _held_collections = _held_collections, None
            try:
                gc.collect()
                module_ended = nextitem is None or nextitem.getparent(pytest.Module) is not item.getparent(pytest.Module)
                # A failed test's app is still held, by the exception pytest leaves in `sys` until the next test's call.
                # Set aside now, it would never be freed: a later collection frees it.
                failed = any(getattr(sys, name, None) is not None for name in ('last_exc', 'last_value'))
                if module_ended and not failed:
                    gc.freeze()
            finally:
                if was_enabled:
                    gc.enable()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """Keep phase reports on the item and retain captured subprocess output in JUnit."""
    report = yield
    error = call.excinfo.value if report.failed and call.excinfo is not None else None
    if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)) and (error.stderr or error.stdout):
        status = (f"Timed out after {error.timeout} seconds" if isinstance(error, subprocess.TimeoutExpired)
                  else f"Exit code: {error.returncode}")
        lines = [status]
        for stream, output in (("stderr", error.stderr), ("stdout", error.stdout)):
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            # CI uses unindented pytest exception lines for failure classification.
            tail = indent((output or "")[-4000:] or "(empty)", "  ")
            lines.append(f"{stream} tail:\n{tail}")
        details = "\n".join(lines)
        if hasattr(report.longrepr, "addsection"):
            report.longrepr.addsection("Subprocess output", details)
        else:
            report.longrepr = f"{report.longreprtext}\n\nSubprocess output\n{details}"
    setattr(item, "rep_" + report.when, report)
    return report


# --disable-dev-shm-usage: container runners give /dev/shm Docker's 64 MiB default, too small for Chromium's shared memory.
CHROMIUM_ARGS=["--no-sandbox","--disable-dev-shm-usage"]
# By default the headless shell fits every letter to whole pixels (full hinting), which makes some lines several percent
# wider than in the whole browser, so they wrap elsewhere. The whole browser takes the system's setting, slight hinting on
# Ubuntu: with it the shell gives the same widths and the same pixels (test_browser_font_swap.py).
SHELL_ARGS=[*CHROMIUM_ARGS,"--font-render-hinting=slight"]
BROWSER_ENGINES=("chromium","webkit","firefox")


def pytest_addoption(parser):
    parser.addoption("--browser-engine",choices=BROWSER_ENGINES,default=BROWSER_ENGINES[0],
                     help="Engine behind the browser fixtures (default: %(default)s)")


def launch_browser(playwright,engine):
    """Launch one engine. The executable override, channel and flags belong to Chromium only."""
    if engine!="chromium":return getattr(playwright,engine).launch(headless=True)
    # Without CHROMIUM_EXECUTABLE: Playwright's pinned full Chromium (channel "chromium", new headless) on every host, not
    # whatever `chromium` a runner image has on PATH, nor the default headless shell, which reports Notification.permission
    # "denied" whatever the context grants.
    executable=os.getenv("CHROMIUM_EXECUTABLE") or None
    return playwright.chromium.launch(executable_path=executable,channel=None if executable else "chromium",headless=True,args=CHROMIUM_ARGS)


BROWSER_CLEANUP_SECONDS = 5


def browser_cleanup_call(method, /, *args, **kwargs):
    """Bound a Playwright command on its own dispatcher, including commands with no API timeout."""
    import asyncio
    from playwright._impl._sync_base import SyncBase

    owner = getattr(method, "__self__", None)
    if not isinstance(owner, SyncBase):
        return method(*args, **kwargs)

    async def bounded():
        # shortcut: the public sync API exposes no enclosing deadline; re-check this bridge on a Playwright upgrade.
        if "full_page" in kwargs:
            kwargs["fullPage"] = kwargs.pop("full_page")
        command = getattr(owner._impl_obj, method.__name__)(*args, **kwargs)
        task = asyncio.create_task(command)
        done, _ = await asyncio.wait({task}, timeout=BROWSER_CLEANUP_SECONDS)
        if not done:
            # The driver's cancellation acknowledgement can hang too. Let context/browser close interrupt it.
            task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
            task.cancel()
            raise TimeoutError(f"Browser cleanup timed out in {method.__name__} after {BROWSER_CLEANUP_SECONDS}s")
        return task.result()

    return owner._sync(bounded())


class BrowserSession:
    """The worker's Playwright driver and Chromium, started again when either has died, so one crash fails its own test
    instead of every later test on the worker (maintenance browser 2/6: one dead driver connection failed 177 tests, maintenance)."""
    def __init__(self,start,launch):
        self._start,self._launch,self.playwright,self.browser=start,launch,None,None
        self.whole=False  # whether the whole desktop browser is open, for a test marked full_browser
        self.last_test=None  # the test that last took the browser: named when the next one finds it dead

    def alive(self):
        # shortcut: Playwright has no public probe for a dead driver connection (playwright 1.64.1 sync API: its dispatcher
        # greenlet ends and every call raises "Playwright connection closed"); re-check on a Playwright upgrade.
        return (self.browser is not None and self.browser.is_connected()
                and not getattr(getattr(self.browser,"_dispatcher_fiber",None),"dead",False))

    def ensure(self,whole=False):
        """The open browser, of the kind the test needs: the other kind is closed first, so one driver runs at a time."""
        if self.alive():
            if self.whole==whole:
                return self.browser
            self.close()
        self.whole=whole
        if self.browser is not None:
            import warnings
            warnings.warn("Playwright and Chromium relaunched: the previous test left a dead browser or driver connection; "
                          "its own failure is the original crash"+(f" (first victim: {self.last_test})" if self.last_test else ""))
            self.close()
        self.playwright=self._start()
        try:self.browser=self._launch(self.playwright)
        except BaseException:
            self.close()
            raise
        return self.browser

    def close(self):
        browser,playwright,self.browser,self.playwright=self.browser,self.playwright,None,None
        if browser is not None:
            try:
                browser_cleanup_call(browser.close)
            except Exception as exc:
                print(f"Browser close failed, stopping its Playwright driver ({type(exc).__name__})")
        if playwright is not None:
            # The driver normally closes Chromium on pipe EOF. Bound its own shutdown too.
            process = playwright._impl_obj._connection._transport._proc
            def stop_driver():
                try:
                    process.kill()
                    print("Browser cleanup deadline expired, killed the Playwright driver")
                except ProcessLookupError:
                    pass
            deadline = playwright._loop.call_later(BROWSER_CLEANUP_SECONDS, stop_driver)
            try:
                playwright.stop()
            except Exception as exc:
                print(f"Playwright driver stop failed ({type(exc).__name__})")
                stop_driver()
            finally:
                deadline.cancel()


def launch_test_browser(playwright,engine,whole=False):
    """The browser behind the fixtures: Chromium's headless shell, the same engine without the desktop browser around it,
    for about 40% less CPU. The whole Chromium opens for a test marked full_browser, because the shell reports
    Notification.permission "denied" whatever is granted and does not load a failed page again by itself, and for every
    test of the nightly run (ROTA_FULL_CHROMIUM=yes)."""
    if whole or engine!="chromium" or os.getenv("CHROMIUM_EXECUTABLE") or os.getenv("ROTA_FULL_CHROMIUM")=="yes":
        return launch_browser(playwright,engine)
    return playwright.chromium.launch(headless=True,args=SHELL_ARGS)


@pytest.fixture(scope="session")
def chromium(pytestconfig):
    """Launched once per test session (per xdist worker): a cold Chromium start costs about a second per test.
    --browser-engine puts another engine behind the same session."""
    from playwright.sync_api import sync_playwright
    engine=pytestconfig.getoption("browser_engine")
    def launch(p):
        try:
            return launch_test_browser(p,engine,session.whole)
        except Exception as exc:pytest.fail(f"A real {engine.capitalize()} is required for browser qualification: {exc}")
    session=BrowserSession(lambda:sync_playwright().start(),launch)
    session.ensure()
    yield session
    session.close()


def disposable_postgres_url():
    """Validate destructive test authorization before provisioning any database or schema."""
    url=os.getenv('TEST_POSTGRES_URL')
    if os.getenv('ROTA_ENV')=='production':pytest.fail('Disposable PostgreSQL fixtures create and drop databases and schemas; never run them with ROTA_ENV=production')
    if not url or os.getenv('ROTA_ALLOW_DISPOSABLE_TEST_DB')!='yes':
        pytest.fail('PostgreSQL qualification requires TEST_POSTGRES_URL and ROTA_ALLOW_DISPOSABLE_TEST_DB=yes for a disposable database; no SQLite fallback')
    if not url.startswith('postgresql+psycopg://'):pytest.fail('Use the pinned psycopg PostgreSQL driver')
    return url


_PG_OUTPUT_LIMIT = 256
_pg_output_count = 0
_pg_output_capped = False


@contextmanager
def _pg_lifecycle_timing(event):
    """Optionally emit one bounded, public-safe duration for a PostgreSQL fixture boundary."""
    global _pg_output_capped, _pg_output_count
    enabled = os.getenv('ROTA_PG_LIFECYCLE_TIMING', '').lower() in {'1', 'true', 'yes'}
    if not enabled:
        yield
        return
    if _pg_output_count >= _PG_OUTPUT_LIMIT:
        if not _pg_output_capped:
            print(f'PG_LIFECYCLE event=output_capped limit={_PG_OUTPUT_LIMIT}', file=sys.stderr, flush=True)
            _pg_output_capped = True
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        _pg_output_count += 1
        print(f'PG_LIFECYCLE event={event} seconds={time.perf_counter() - started:.3f}',
              file=sys.stderr, flush=True)


@contextmanager
def postgres_database(url, name, template=None):
    """Create and drop only this fixture's random database, including on setup failure."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    disposable_postgres_url()
    if not re.fullmatch(r'rota_(?:worker|template|test)_[0-9a-f]{32}',name):
        raise ValueError('Refusing a database not owned by the disposable fixture')
    if template is not None and not re.fullmatch(r'rota_template_[0-9a-f]{32}',template):
        raise ValueError('Refusing a template not owned by the disposable fixture')
    with _pg_lifecycle_timing('admin_engine_setup'):
        admin=create_engine(url,isolation_level='AUTOCOMMIT',hide_parameters=True)
    created=False
    try:
        with _pg_lifecycle_timing('database_create'), admin.connect() as db:
            db.execute(text('CREATE DATABASE '+name+(' TEMPLATE '+template if template else '')))
        created=True
        yield make_url(url).set(database=name).render_as_string(hide_password=False)
    finally:
        try:
            if created:
                with _pg_lifecycle_timing('database_drop'), admin.connect() as db:
                    db.execute(text('DROP DATABASE '+name+' WITH (FORCE)'))
        finally:
            with _pg_lifecycle_timing('admin_engine_dispose'):
                admin.dispose()


@pytest.fixture(scope="session")
def postgres_worker_url():
    """One empty owned database per worker for tests exercising migration predecessors."""
    with _pg_lifecycle_timing('worker_database_lifetime'), postgres_database(
            disposable_postgres_url(), 'rota_worker_' + uuid.uuid4().hex) as url:
        yield url


@contextmanager
def postgres_template(postgres_worker_url):
    """Build an owned migrated seed; close every connection before cloning."""
    _load_integration_dependencies()
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    with _pg_lifecycle_timing('template_lifetime'), postgres_database(
            postgres_worker_url, 'rota_template_' + uuid.uuid4().hex) as url:
        schema='rota_test_'+uuid.uuid4().hex
        with _pg_lifecycle_timing('template_schema_setup'):
            engine=make_engine(url)
            try:
                with engine.begin() as db:db.execute(text('CREATE SCHEMA '+schema))
            finally:
                engine.dispose()
        scoped_url=make_url(url).update_query_dict({'options':'-csearch_path='+schema}).render_as_string(hide_password=False)
        with _pg_lifecycle_timing('template_migrations'):
            migrate(scoped_url)
        with _pg_lifecycle_timing('template_seed'):
            engine=make_engine(scoped_url)
            try:
                with transaction(engine,write=True) as db:seed=seed_demo(db,{role:TEST_PASSWORD for role in ROLES})
                _reset_postgres_planner_stats(engine, reset_cumulative=False)
            finally:
                engine.dispose()
        yield scoped_url,seed


_POSTGRES_FAST_RESET_ENV = 'ROTA_POSTGRES_FAST_RESET'
_POSTGRES_FORCE_CLONE_ENV = 'ROTA_POSTGRES_FORCE_CLONE'
_POSTGRES_FAST_RESET_MARKERS = frozenset({'postgres_fresh', 'postgres_clone', 'postgres_isolated'})


def _postgres_fast_reset_enabled():
    """Return whether ordinary PostgreSQL fixtures may reuse their worker database."""
    value = os.getenv(_POSTGRES_FAST_RESET_ENV, 'yes').strip().lower()
    return value not in {'0', 'false', 'no', 'off'} and os.getenv(_POSTGRES_FORCE_CLONE_ENV, '').strip().lower() not in {
        '1', 'true', 'yes', 'on'
    }


def _postgres_test_requests_clone(node):
    if node is not None and any(getattr(node, 'get_closest_marker', lambda _name: None)(name) is not None
                                for name in _POSTGRES_FAST_RESET_MARKERS):
        return True
    return not _postgres_fast_reset_enabled()


def _postgres_schema_fingerprint(engine):
    """Capture schema and policy objects, and the recorded migration, whose mutation makes TRUNCATE reuse unsafe."""
    from sqlalchemy import text
    with engine.connect() as db:
        queries = (
            "SELECT c.relname, c.relkind, c.relrowsecurity, c.relforcerowsecurity, c.relacl "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=current_schema() AND c.relkind IN ('r','p','v','m','S') ORDER BY c.relname",
            "SELECT c.relname, a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull, "
            "pg_get_expr(ad.adbin,ad.adrelid) FROM pg_attribute a "
            "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "LEFT JOIN pg_attrdef ad ON ad.adrelid=a.attrelid AND ad.adnum=a.attnum "
            "WHERE n.nspname=current_schema() AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname,a.attnum",
            "SELECT c.relname, con.conname, con.contype, pg_get_constraintdef(con.oid) "
            "FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=current_schema() "
            "ORDER BY c.relname,con.conname",
            "SELECT tablename, policyname, permissive, array_to_string(roles,','), cmd, qual, with_check "
            "FROM pg_policies WHERE schemaname=current_schema() ORDER BY tablename,policyname",
            "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t "
            "JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=current_schema() AND NOT t.tgisinternal ORDER BY c.relname,t.tgname",
            "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname=current_schema() "
            "ORDER BY tablename,indexname",
            "SELECT p.proname, pg_get_function_identity_arguments(p.oid), pg_get_functiondef(p.oid) "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
            "WHERE n.nspname=current_schema() ORDER BY p.proname,p.oid",
            "SELECT schemaname, sequencename FROM pg_sequences WHERE schemaname=current_schema() ORDER BY sequencename",
            # TRUNCATE leaves these alone, and a migration can change nothing else.
            "SELECT version_num FROM alembic_version ORDER BY version_num",
            "SELECT obj_description(to_regclass('alembic_version'), 'pg_class')",
        )
        return tuple(tuple(tuple(row) for row in db.execute(text(query)).all()) for query in queries)


def _postgres_active_connections(engine):
    """Count connections other than the observer, after the harness engine was disposed."""
    from sqlalchemy import text
    with engine.connect() as db:
        return int(db.scalar(text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname=current_database() AND pid <> pg_backend_pid()")) or 0)


def _clear_postgres_process_caches():
    """Drop process-local answers before a reused database is handed to another test."""
    cleared = set()
    for module in tuple(sys.modules.values()):
        if module is None or not (getattr(module, '__name__', '').startswith(('apps.api', 'packages.domain', 'packages.contracts'))):
            continue
        for value in vars(module).values():
            clear = getattr(value, 'cache_clear', None)
            identity = id(value)
            if identity not in cleared and callable(clear):
                clear()
                cleared.add(identity)
    serialization = sys.modules.get('apps.api.serialization')
    if serialization is not None and hasattr(serialization, 'clear_workspace_json_cache'):
        serialization.clear_workspace_json_cache()


def _postgres_table_names(db):
    from sqlalchemy import text
    return tuple(db.scalars(text(
        "SELECT quote_ident(schemaname)||'.'||quote_ident(tablename) "
        "FROM pg_catalog.pg_tables WHERE schemaname=current_schema() AND tablename <> 'alembic_version' "
        "ORDER BY tablename")).all())


def _reset_postgres_planner_stats(engine, *, reset_cumulative=True):
    """Refresh/clear planner statistics on seeded or previously analyzed tables so reused DBs
    never inherit stale pg_statistic histograms or accumulated autovacuum counters."""
    from sqlalchemy import text
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as db:
        # PostgreSQL ANALYZE skips updating pg_statistic on empty tables, leaving stale column
        # histograms from prior tests behind TRUNCATE; clear empty tables' pg_statistic rows explicitly.
        if db.scalar(text(
                "SELECT has_table_privilege(current_user, 'pg_catalog.pg_statistic', 'DELETE')")):
            db.execute(text(
                "DELETE FROM pg_catalog.pg_statistic WHERE starelid IN ("
                "SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=current_schema() AND c.relkind IN ('r','p') "
                "AND c.relname <> 'alembic_version' AND pg_relation_size(c.oid) = 0)"))
        dirty = tuple(db.scalars(text(
            "SELECT quote_ident(n.nspname)||'.'||quote_ident(c.relname) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=current_schema() AND c.relkind IN ('r','p') "
            "AND c.relname <> 'alembic_version' "
            "AND (EXISTS (SELECT 1 FROM pg_statistic st WHERE st.starelid=c.oid) "
            "OR c.relpages > 0 OR c.reltuples > 0 OR pg_relation_size(c.oid) > 0) "
            "ORDER BY c.relname")).all())
        if dirty:
            db.execute(text('ANALYZE ' + ', '.join(dirty)))
        if reset_cumulative and db.scalar(text(
                "SELECT has_function_privilege(current_user, 'pg_catalog.pg_stat_reset()', 'EXECUTE')")):
            db.execute(text('SELECT pg_stat_force_next_flush()'))
            db.execute(text('SELECT pg_stat_reset()'))


def _reset_postgres_database(url, seed):
    """Empty a migrated fixture, reset every identity sequence, reseed its synthetic baseline, and reset planner stats."""
    from sqlalchemy import text
    if make_engine is None or transaction is None:
        _load_integration_dependencies()
    engine = make_engine(url)
    try:
        with engine.begin() as db:
            tables = _postgres_table_names(db)
            if tables:
                db.execute(text('TRUNCATE TABLE ' + ', '.join(tables) + ' RESTART IDENTITY CASCADE'))
        with transaction(engine, write=True) as db:
            reseeded = seed_demo(db, {role: TEST_PASSWORD for role in ROLES})
        _reset_postgres_planner_stats(engine)
        return reseeded
    finally:
        engine.dispose()
        _clear_postgres_process_caches()


class _PostgresFastDatabase:
    """One migrated database per worker, reused only while its schema and connections stay pristine."""
    def __init__(self, worker_url, template, url):
        self.worker_url = worker_url
        self.template_url, self.seed = template
        self.template_seed = copy.deepcopy(self.seed)
        self.url = url
        self._schema = None
        self._first = True
        self._unsafe = False

    @contextmanager
    def harness(self, node=None):
        if self._unsafe or _postgres_test_requests_clone(node):
            try:
                with _postgres_harness_context(
                        self.worker_url, (self.template_url, copy.deepcopy(self.template_seed))) as harness:
                    yield harness
            finally:
                _clear_postgres_process_caches()
            return

        harness = None
        ddl_seen = False
        engine = None
        try:
            try:
                if make_engine is None:
                    _load_integration_dependencies()
                if self._first:
                    self._first = False
                    engine = make_engine(self.url)
                    self._schema = _postgres_schema_fingerprint(engine)
                else:
                    engine = make_engine(self.url)
                    if _postgres_active_connections(engine):
                        raise RuntimeError('Reusable PostgreSQL fixture has active connections')
                    self.seed = _reset_postgres_database(self.url, self.seed)
                    if _postgres_schema_fingerprint(engine) != self._schema:
                        raise RuntimeError('Reusable PostgreSQL fixture schema changed')
            except BaseException:
                self._unsafe = True
                with _postgres_harness_context(
                        self.worker_url, (self.template_url, copy.deepcopy(self.template_seed))) as fallback_harness:
                    yield fallback_harness
                return
            engine.dispose()
            engine = None
            harness = Harness(self.url, self.seed)
            def notice_ddl(_conn, _cursor, statement, *_args):
                nonlocal ddl_seen
                ddl_seen = bool(re.match(r'\s*(?:CREATE|ALTER|DROP|GRANT|REVOKE|TRUNCATE|COMMENT)\b', statement, re.I))
            event.listen(harness.app.state.engine, 'before_cursor_execute', notice_ddl)
            yield harness
        finally:
            cleanup_error = None
            if harness is not None:
                try:
                    try:
                        for client in harness.clients.values():
                            client.close()
                    finally:
                        harness.app.state.engine.dispose()
                except BaseException as exc:
                    cleanup_error = exc
                    self._unsafe = True
            if engine is not None:
                try:
                    engine.dispose()
                except BaseException as exc:
                    cleanup_error = cleanup_error or exc
                    self._unsafe = True
            observer = None
            try:
                # `apps.api.db.make_engine` owns the engine options and intentionally exposes only its supported
                # settings.  These observer queries are read-only, so the default short-lived connection is enough.
                observer = make_engine(self.url)
                changed = ddl_seen or _postgres_active_connections(observer)
                if not changed:
                    changed = _postgres_schema_fingerprint(observer) != self._schema
                self._unsafe = self._unsafe or bool(changed)
            except BaseException as exc:
                cleanup_error = cleanup_error or exc
                self._unsafe = True
            finally:
                if observer is not None:
                    try:
                        observer.dispose()
                    except BaseException as exc:
                        cleanup_error = cleanup_error or exc
                        self._unsafe = True
                try:
                    _clear_postgres_process_caches()
                except BaseException as exc:
                    cleanup_error = cleanup_error or exc
                    self._unsafe = True
            if cleanup_error is not None:
                raise cleanup_error


@pytest.fixture(scope='session')
def postgres_fast_database(postgres_worker_url, postgres_template):
    """Provision one reusable clone per worker and drop it with the worker lifecycle."""
    from sqlalchemy.engine import make_url
    if not _postgres_fast_reset_enabled():
        database = _PostgresFastDatabase(postgres_worker_url, postgres_template, None)
        database._unsafe = True
        yield database
        return
    template_url, _seed = postgres_template
    template_name = make_url(template_url).database
    with postgres_database(postgres_worker_url, 'rota_test_' + uuid.uuid4().hex, template_name) as url:
        yield _PostgresFastDatabase(postgres_worker_url, postgres_template, make_url(url).update_query_dict(
            make_url(template_url).query).render_as_string(hide_password=False))


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """The xdist controller owns one seed until all workers have stopped."""
    if not os.getenv('TEST_POSTGRES_URL') or os.getenv('ROTA_ALLOW_DISPOSABLE_TEST_DB')!='yes' or os.getenv('ROTA_ENV')=='production':
        return
    config=node.config
    if not hasattr(config,'_rota_postgres_template'):
        stack=ExitStack()
        config.add_cleanup(stack.close)
        config._rota_postgres_template=stack.enter_context(postgres_template(disposable_postgres_url()))
    node.workerinput['rota_postgres_template']=config._rota_postgres_template


@pytest.fixture(scope="session",name="postgres_template")
def worker_postgres_template(postgres_worker_url,request):
    """Reuse the controller seed and keep only test databases private to each worker."""
    disposable_postgres_url()
    shared=getattr(request.config,'workerinput',{}).get('rota_postgres_template')
    if shared is None:
        with postgres_template(postgres_worker_url) as template:
            yield template
    else:
        template_url,seed=shared
        yield template_url,copy.deepcopy(seed)


def postgres_harness(postgres_worker_url, postgres_template):
    """Clone the migrated seed into a fresh database; locks and rows are private to each test."""
    from sqlalchemy.engine import make_url
    template_url,seed=postgres_template
    template=make_url(template_url)
    with _pg_lifecycle_timing('test_clone_lifetime'), postgres_database(
            postgres_worker_url, 'rota_test_' + uuid.uuid4().hex, template.database) as url:
        scoped_url=make_url(url).update_query_dict(template.query).render_as_string(hide_password=False)
        with _pg_lifecycle_timing('harness_engine_setup'):
            harness=Harness(scoped_url,seed)
        try:
            yield harness
        finally:
            try:
                with _pg_lifecycle_timing('harness_clients_close'):
                    for client in harness.clients.values():client.close()
            finally:
                with _pg_lifecycle_timing('harness_engine_dispose'):
                    harness.app.state.engine.dispose()


@contextmanager
def _postgres_harness_context(postgres_worker_url, postgres_template):
    """Adapt the legacy generator harness and context-managed test doubles to one cleanup boundary."""
    provision = postgres_harness(postgres_worker_url, postgres_template)
    if hasattr(provision, '__enter__'):
        with provision as harness:
            yield harness
        return
    try:
        yield next(provision)
    finally:
        next(provision, None)


@pytest.fixture
def pg(request, postgres_worker_url, postgres_template, postgres_fast_database):
    """Authorised disposable PostgreSQL harness shared by API and live-browser gates."""
    with postgres_fast_database.harness(request.node) as harness:
        yield harness


# The job running the suite (own runner or cloud pool) must not leak its identity into tests that compute a runner
# class or admission; tests that need these set them explicitly with monkeypatch.
RUNNER_IDENTITY_ENV = ('CI_CLOUD_POOL_JOB', 'CI_CLOUD_POOL_ENABLED', 'CI_CLOUD_QUEUE_ON_IDLE0', 'CI_RUNNER_LABELS', 'RUNNER_LABELS', 'RUNNER_NAME')


@pytest.fixture(autouse=True)
def release_fastapi_endpoint_caches():
    """FastAPI keeps up to 4096 endpoint callables in module-level LRU caches; each test app's closures would
    keep ~15 finished apps (engines, statement caches) alive per worker, so later tests pay for their GC scans.
    Framework-free unit selections never import FastAPI, so their teardown should not import it solely to clear empty caches."""
    yield
    if "fastapi.dependencies.models" not in sys.modules:
        return
    from fastapi.dependencies import models as dependency_models
    for name in ('_is_gen_callable_cached', '_is_async_gen_callable_cached', '_is_coroutine_callable_cached'):
        getattr(dependency_models, name).cache_clear()


@pytest.fixture(autouse=True)
def dropped_explanations():
    """An answer leaves out a finding's explanation that does not fit the contract, so readers keep the rest. In a test
    that is a fault. A test of the leaving-out itself reads this list, then clears it."""
    import logging
    from packages.contracts.schemas import explanation_drops_logged
    explanation_drops_logged.clear()  # each kind is logged once per process
    dropped, handler = [], logging.Handler()
    handler.emit = dropped.append
    log = logging.getLogger('rota.contracts')
    log.addHandler(handler)
    yield dropped
    log.removeHandler(handler)
    assert not dropped, [(r.part, r.cause_code, r.fields) for r in dropped]


@pytest.fixture(autouse=True)
def isolated_runner_identity(monkeypatch):
    for key in RUNNER_IDENTITY_ENV:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def isolate_email_delivery_accepted():
    """Process-local accepted email markers must not leak across tests after simulated rollbacks or crashes."""
    def _clear():
        module = sys.modules.get("apps.worker.email_delivery")
        if module is not None:
            module._ACCEPTED.clear()

    _clear()
    yield
    _clear()
