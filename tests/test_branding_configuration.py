"""Application presentation remains independent of identity and clinical generation inputs."""
import hashlib
import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from threading import Barrier
from types import SimpleNamespace
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
import pytest
from sqlalchemy import select
from apps.api import auth, models as m
from apps.api.db import transaction
from apps.api.services import branding
from packages.contracts import schemas as s
from packages.web_assets import asset_url
from .clock_support import freeze_clock


def test_application_permission_streams_and_stops_at_the_first_unowned_department(monkeypatch):
    """Department coverage no longer decides access. Only live installation grants are streamed."""
    monkeypatch.setattr(auth, 'now', lambda: datetime(2026, 10, 5, 23, tzinfo=timezone.utc))

    class Rows:
        closed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True

        def __iter__(self):
            yield SimpleNamespace(timezone='UTC', starts_on=date(2026, 10, 6), ends_on=None, revoked=False)
            yield SimpleNamespace(timezone='Etc/GMT-2', starts_on=date(2026, 10, 6), ends_on=None, revoked=False)
            pytest.fail('A live installation grant should stop the bounded read')

    rows = Rows()

    class Database:
        def execute(self, statement):
            assert statement.get_execution_options().get('stream_results')
            assert s.INSTALLATION_ADMIN_ROLE in statement.compile().params.values()
            return rows

    assert auth.has_installation_admin(Database(), str(uuid.uuid4()))
    assert rows.closed


def names(**changes):
    return {'app_name': 'Department rota', 'institution_name': 'Test institution',
            'reason': 'Choose application branding', **changes}


def raster(fmt='PNG', metadata=False):
    output = io.BytesIO()
    with Image.new('RGBA' if fmt != 'JPEG' else 'RGB', (4, 4), (20, 50, 70, 120) if fmt != 'JPEG' else (20, 50, 70)) as image:
        info = PngImagePlugin.PngInfo()
        info.add_text('private', 'Not part of the public logo')
        image.save(output, format=fmt, **({'pnginfo': info} if metadata else {}))
    return output.getvalue()


def upload(h, content=None, media_type='image/png', role='admin', status=200):
    response = h.client(role).post('/api/admin/branding/images', content=raster() if content is None else content,
                                   headers={'content-type': media_type})
    assert response.status_code == status, response.text
    return response.json()


@pytest.mark.usefixtures('branding_editor')
def test_public_default_and_saved_projection_are_minimal_and_independent_of_departments(h):
    with TestClient(h.app, base_url=h.settings.public_origin) as public:
        first = public.get('/api/branding')
        assert first.status_code == 200
        assert first.json() == {**public_defaults(), 'revision': 1}
        assert public.get('/api/admin/branding').status_code == 401
        assert public.get('/api/admin/branding/history').status_code == 401
        saved = h.command('admin', 'branding.update', names(), revision=1)
        assert saved['branding']['revision'] == 2 and saved['can_undo']
        assert public.get('/api/branding').json() == saved['branding']
        assert set(saved['branding']) == set(s.BRANDING_DEFAULTS) | {'revision'}
    me = h.get('admin', '/api/me')
    assert me['department']['name'] != 'Department rota'
    assert me['organisation']['name'] != 'Test institution'
    denied_roles = set(h.seed['identities']) - {'admin', *s.SYSTEM_ROLES}
    for role in (role for role in s.ROLE_NAMES if role in denied_roles):
        h.get(role, '/api/admin/branding', status=403)
        h.command(role, 'branding.update', names(), revision=2, status=403)
        upload(h, role=role, status=403)


@pytest.mark.usefixtures('branding_editor')
def test_branding_is_revision_guarded_audited_and_undoable_without_rewriting_history(h):
    h.command('admin', 'branding.update', names(), status=428)
    first = h.command('admin', 'branding.update', names(), revision=1)
    h.command('admin', 'branding.update', names(app_name='Stale change'), revision=1, status=409)
    h.command('admin', 'branding.update', names(), target=str(uuid.uuid4()), revision=2, status=422)
    before = h.get('admin', '/api/admin/branding/history')['versions']
    assert [v['object_revision'] for v in before] == [2, 1]
    assert before[0]['reason'] == names()['reason']
    assert h.get('admin', '/api/admin/branding/history?limit=1&offset=1')['versions'] == before[1:]
    undone = h.command('admin', 'branding.undo', {'reason': 'Undo application branding'}, revision=2)
    assert undone['branding'] == {**public_defaults(), 'revision': 3}
    assert h.get('admin', '/api/admin/branding/history')['versions'][1:] == before
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.like('branding.%'))))
        assert [e.action for e in events] == ['branding.update', 'branding.undo']
        assert all(e.reason and e.actor_id for e in events)
        assert not db.scalar(select(m.AuthConfiguration))
    assert first['settings'] == names_without_reason()


@pytest.mark.usefixtures('branding_editor')
def test_only_a_published_logo_is_kept_by_the_browser(h):
    image = upload(h)
    with TestClient(h.app, base_url=h.settings.public_origin) as public:
        staged = public.get(image['url'])
        assert staged.status_code == 404 and staged.headers['cache-control'] == 'no-store'  # readable once published
        h.command('admin', 'branding.update', names(emblem_image_id=image['image_id']), revision=1)
        shown = public.get(image['url'])
        assert shown.status_code == 200
        assert shown.headers['cache-control'] == 'public, max-age=31536000, immutable'
        # Which logo is current is asked afresh each time, so a new one shows at once.
        current = public.get('/api/branding')
        assert current.json()['emblem_url'] == image['url'] and current.headers['cache-control'] == 'no-store'


def names_without_reason():
    return {**s.BrandingSettings().model_dump(), **{k: v for k, v in names().items() if k != 'reason'}}


@pytest.mark.usefixtures('branding_editor')
def test_history_pages_newest_first_past_one_hundred_versions_with_tied_times(h, monkeypatch):
    # Every version shares one saved time, so only the server's tie-breaker (revision, then id) orders them.
    freeze_clock(monkeypatch, datetime(2026, 10, 3, 9, tzinfo=timezone.utc))
    for revision in range(1, 103):
        h.command('admin', 'branding.update', names(app_name=f'Name {revision}'), revision=revision)
    first = h.get('admin', '/api/admin/branding/history')
    assert len(first['versions']) == 100 and first['has_more']
    assert first['next_cursor'] == first['versions'][-1]['id']
    # A change saved between pages goes on top: the continuation neither repeats nor skips a version.
    h.command('admin', 'branding.update', names(app_name='Saved meanwhile'), revision=103)
    rest = h.get('admin', f"/api/admin/branding/history?before={first['next_cursor']}")
    assert not rest['has_more'] and rest['next_cursor'] is None
    assert [v['object_revision'] for v in first['versions'] + rest['versions']] == list(range(103, 0, -1))
    assert first['versions'][0]['snapshot']['data']['app_name'] == 'Name 102'
    assert h.get('admin', '/api/admin/branding/history?limit=1')['versions'][0]['object_revision'] == 104
    assert h.get('admin', '/api/admin/branding/history?limit=2&offset=1')['versions'] == first['versions'][:2]
    assert h.get('admin', f'/api/admin/branding/history?before={uuid.uuid4()}', status=422)['error']['code'] == 'INVALID_CURSOR'


@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.usefixtures('branding_editor')
def test_history_cursor_orders_tied_times_on_both_databases(h, monkeypatch):
    # A short history paged two at a time runs the cursor's row-value filter on each database, with one saved time.
    freeze_clock(monkeypatch, datetime(2026, 10, 3, 9, tzinfo=timezone.utc))
    for revision in range(1, 5):
        h.command('admin', 'branding.update', names(app_name=f'Name {revision}'), revision=revision)
    url = '/api/admin/branding/history?limit=2'

    def revisions(page):
        return [v['object_revision'] for v in page['versions']]

    first = h.get('admin', url)
    assert revisions(first) == [5, 4] and first['has_more'] and first['next_cursor'] == first['versions'][-1]['id']
    h.command('admin', 'branding.update', names(app_name='Saved meanwhile'), revision=5)
    second = h.get('admin', f"{url}&before={first['next_cursor']}")
    assert revisions(second) == [3, 2] and second['has_more'] and second['next_cursor'] == second['versions'][-1]['id']
    last = h.get('admin', f"{url}&before={second['next_cursor']}")
    assert revisions(last) == [1] and not last['has_more'] and last['next_cursor'] is None
    oldest = last['versions'][0]['id']
    assert h.get('admin', f'{url}&before={oldest}') == {'versions': [], 'has_more': False, 'next_cursor': None}
    assert revisions(h.get('admin', url)) == [6, 5]
    assert h.get('admin', f'{url}&before={uuid.uuid4()}', status=422)['error']['code'] == 'INVALID_CURSOR'
    h.get('admin', f'{url}&before=not-a-version', status=422)


@pytest.mark.usefixtures('branding_editor')
def test_two_simultaneous_updates_have_one_winner(h):
    client = h.client('admin')

    def save(name):
        return client.post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
            json={'kind': 'branding.update', 'expected_revision': 1, 'payload': names(app_name=name)}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, ['First edit', 'Other edit'])) == [200, 409]
    assert len(h.get('admin', '/api/admin/branding/history')['versions']) == 2


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('first_write', [False, True])
@pytest.mark.parametrize('same_fields', [False, True])
@pytest.mark.usefixtures('branding_editor')
def test_branding_revision_stays_install_wide_unique_across_departments_without_the_write_queue(h, first_write,
                                                                                              same_fields):
    """History is keyed per department, so the singleton row alone must refuse a second department's writer,
    even one saving the very same fields."""
    from concurrent.futures import Future
    from time import monotonic
    from sqlalchemy import text
    from apps.api.errors import Problem

    engine, wait = h.app.state.engine, 30
    postgres = engine.dialect.name == 'postgresql'
    if not first_write:
        h.command('admin', 'branding.update', names(), revision=1)
    revision = 1 if first_write else 2
    with transaction(engine, write=True) as db:
        org = m.Organisation(name='Another organisation', timezone='UTC')
        db.add(org)
        db.flush()
        other = m.Department(organisation_id=org.id, name='Another department')
        db.add(other)
        db.flush()
        other_department = other.id
    first_actor, second_actor = (
        auth.Actor(identity_id=h.seed['identities'][role], department_id=department, organisation_id='synthetic',
                   display_name='Fictional editor', roles=frozenset(s.PERMISSIONS['branding.configure']),
                   person_id=None, session_id='synthetic')
        for role, department in (('admin', h.seed['department_id']), ('operator', other_department)))

    def change(db, actor, name):
        branding.change(db, actor, s.Command(kind='branding.update', expected_revision=revision,
                                             payload=names(app_name=name)))

    second_pid = Future()

    def second():
        # serialize=False skips the install-wide write queue; only the branding row guards this race.
        with transaction(engine, write=True, serialize=False) as db:
            if postgres:
                second_pid.set_result(db.scalar(text('SELECT pg_backend_pid()')))
            try:
                change(db, second_actor, 'First department' if same_fields else 'Second department')
            except Problem as problem:
                return problem.status, problem.code, problem.details
            return 200, None, None

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(engine, write=True, serialize=False) as db:
            change(db, first_actor, 'First department')
            pending = pool.submit(second)
            if postgres:
                pid, deadline, blocked = second_pid.result(timeout=wait), monotonic() + wait, False
                while not blocked and not pending.done() and monotonic() < deadline:
                    blocked = db.scalar(text('SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))'), {'pid': pid})
                assert blocked, 'PostgreSQL did not report the first branding writer blocking the second'
        assert pending.result(timeout=wait) == (409, 'STALE_REVISION', {'current_revision': revision + 1})
    versions = h.get('operator', '/api/admin/branding/history')['versions']
    assert [(v['object_revision'], v['department_id']) for v in versions] == [
        (n, h.seed['department_id']) for n in range(revision + 1, 0, -1)]
    assert h.get('staff', '/api/branding')['app_name'] == 'First department'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.usefixtures('branding_editor')
def test_first_branding_write_reraises_integrity_errors_that_are_not_a_concurrent_first_write(h):
    from sqlalchemy.exc import IntegrityError

    actor = auth.Actor(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                       organisation_id='synthetic', display_name='Fictional editor',
                       roles=frozenset(s.PERMISSIONS['branding.configure']), person_id=None, session_id='synthetic')
    with pytest.raises(IntegrityError), transaction(h.app.state.engine, write=True) as db, db.no_autoflush:
        db.add(m.Organisation(name=None, timezone='UTC'))  # not the singleton key: never a stale revision
        branding.change(db, actor, s.Command(kind='branding.update', expected_revision=1, payload=names()))
    assert h.get('staff', '/api/branding') == {**public_defaults(), 'revision': 1}


@pytest.mark.parametrize('grant', ['missing', 'revoked', 'expired', 'future', 'current'])
@pytest.mark.parametrize('elsewhere', ['department', 'organisation'])
@pytest.mark.usefixtures('branding_editor')
def test_all_application_departments_require_current_admin_and_no_second_organisation(h, grant, elsewhere, monkeypatch):
    """A current grant in another department of the same organisation edits the shared name and logo. One in another
    organisation does not count here, and that organisation's existence leaves them to the operator."""
    # The signed-in department is already on October 4, while the other grant's department is on October 3.
    freeze_clock(monkeypatch, datetime(2026, 10, 3, 22, tzinfo=timezone.utc))
    client = h.client('admin')
    actor_id = h.get('admin', '/api/me')['identity_id']
    original = h.command('admin', 'branding.update', names(), revision=1, key='branding-scope-replay')
    with transaction(h.app.state.engine, write=True) as db:
        initial = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == actor_id,
                            m.RoleBinding.role == s.INSTALLATION_ADMIN_ROLE))
        initial.revoked = True
        org = db.get(m.Organisation, h.seed['organisation_id'])
        if elsewhere == 'organisation':
            org = m.Organisation(name='Another organisation', timezone='UTC')
            db.add(org)
            db.flush()
        dept = m.Department(organisation_id=org.id, name='Another department')
        db.add(dept)
        db.flush()
        if grant != 'missing':
            today = m.now().astimezone(ZoneInfo(org.timezone)).date()
            db.add(m.RoleBinding(department_id=dept.id, identity_id=actor_id, role=s.INSTALLATION_ADMIN_ROLE,
                starts_on=today + timedelta(days=1) if grant == 'future' else today - timedelta(days=2),
                ends_on={'expired': today, 'current': today + timedelta(days=1)}.get(grant),
                revoked=grant == 'revoked'))
    allowed = grant == 'current' and elsewhere == 'department'
    assert (s.INSTALLATION_ADMIN_ROLE in h.get('admin', '/api/me')['roles']) is allowed
    assert h.get('admin', '/api/admin/branding')['can_edit'] is allowed
    h.get('admin', '/api/admin/branding/history', status=200 if allowed else 403)
    h.command('admin', 'branding.update', names(), revision=1, key='branding-scope-replay', status=200 if allowed else 403)
    h.command('admin', 'branding.update', names(app_name='Second name'), revision=2, status=200 if allowed else 403)
    upload(h, status=200 if allowed else 403)
    if not allowed:
        assert h.get('staff', '/api/branding') == original['branding']
        assert client.post('/api/commands', json={'kind': 'branding.undo', 'expected_revision': 2,
            'payload': {'reason': 'Undo from a scoped administrator'}},
            headers={'idempotency-key': str(uuid.uuid4())}).status_code == 403


@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.usefixtures('branding_editor')
def test_operator_edits_branding_after_department_creation(h):
    from .test_department_create import name_test_administrators, payload, token

    name_test_administrators(h)
    original = h.get('staff', '/api/branding')
    spec = payload(h, first_admin_identity_id=h.seed['identities']['coordinator'])
    assert h.get('admin', '/api/admin/branding')['can_edit']
    h.command('operator', 'department.create', spec, expected_fingerprint=token(h, spec))
    assert h.get('admin', '/api/admin/branding')['can_edit']

    status = h.get('operator', '/api/admin/branding')
    assert status['can_edit'] and not status['can_undo']
    image = upload(h, role='operator')
    change = names(emblem_image_id=image['image_id'])
    revision = status['branding']['revision']
    saved = h.command('operator', 'branding.update', change, revision=revision, key='operator-branding')
    assert saved['can_edit'] and saved['can_undo']
    assert saved['branding']['emblem_url'] == image['url']
    replayed = h.command('operator', 'branding.update', change, revision=revision, key='operator-branding')
    assert replayed == saved
    assert h.get('admin', '/api/admin/branding')['branding'] == saved['branding']
    assert h.command('operator', 'branding.update', change, revision=revision, status=409)['error']['code'] == 'STALE_REVISION'
    assert h.get('operator', '/api/admin/branding/history')['versions'][0]['actor_id'] == h.seed['identities']['operator']
    undone = h.command('operator', 'branding.undo', {'reason': 'Restore shared branding'}, revision=revision + 1)
    assert undone['branding'] == {**original, 'revision': revision + 2}

    image = upload(h)
    saved = h.command('admin', 'branding.update', names(emblem_image_id=image['image_id']), revision=revision + 2)
    assert saved['branding']['emblem_url'] == image['url']
    original_name = h.command('admin', 'branding.undo', {'reason': 'Restore shared branding'}, revision=revision + 3)
    assert original_name['branding'] == {**original, 'revision': revision + 4}


@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.usefixtures('branding_editor')
def test_installation_admin_grants_are_explicit_audited_and_keep_a_live_holder(h):
    role = s.INSTALLATION_ADMIN_ROLE
    reason = {'reason': 'Transfer installation administration'}
    admin_id = h.seed['identities']['admin']
    coordinator_id = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine) as db:
        first = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == admin_id, m.RoleBinding.role == role))
        first_id, first_revision = first.id, first.revision
        ends_on = auth._local_today(db, h.seed['department_id']) + timedelta(days=30)
    day = '2020-01-01'
    h.command('admin', 'role.grant', {'identity_id': coordinator_id, 'role': 'admin', 'starts_on': day, **reason})
    first_revoke = h.command('operator', 'role.revoke', reason, first_id, first_revision, status=409)
    assert first_revoke['error']['code'] == 'LAST_INSTALLATION_ADMIN'
    grant = {'identity_id': coordinator_id, 'role': role, 'starts_on': day, **reason}
    h.command('coordinator', 'role.grant', grant, status=403)
    h.command('coordinator', 'role.revoke', reason, first_id, first_revision, status=403)

    h.command('operator', 'role.grant', {**grant, 'identity_id': h.seed['identities']['staff'],
        'ends_on': ends_on.isoformat()})
    assert h.get('staff', '/api/admin/branding')['can_edit']
    assert h.command('operator', 'role.revoke', reason, first_id, first_revision, status=409)[
        'error']['code'] == 'LAST_INSTALLATION_ADMIN'

    second = h.command('operator', 'role.grant', grant)['record']
    assert h.get('coordinator', '/api/admin/branding')['can_edit']
    h.command('coordinator', 'role.revoke', reason, first_id, first_revision)
    assert not h.get('admin', '/api/admin/branding')['can_edit']
    denied = h.command('coordinator', 'role.revoke', reason, second['id'], second['revision'], status=409)
    assert denied['error']['code'] == 'LAST_INSTALLATION_ADMIN'

    third = h.command('coordinator', 'role.grant', {**grant, 'identity_id': admin_id})['record']
    h.command('operator', 'role.revoke', reason, second['id'], second['revision'])
    assert h.get('admin', '/api/admin/branding')['can_edit']
    assert not h.get('coordinator', '/api/admin/branding')['can_edit']
    with transaction(h.app.state.engine) as db:
        events = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action.in_(('role.grant', 'role.revoke')),
            m.AuditEvent.target_id.in_([first_id, second['id'], third['id']]))).all()
        assert {(e.action, e.target_id, e.actor_id) for e in events} == {
            ('role.grant', second['id'], h.seed['identities']['operator']),
            ('role.revoke', first_id, coordinator_id),
            ('role.grant', third['id'], coordinator_id),
            ('role.revoke', second['id'], h.seed['identities']['operator']),
        }
        assert {event.reason for event in events} == {reason['reason']}


def test_disabling_the_last_installation_admin_is_refused(h):
    identity_id = h.seed['identities']['staff']
    reason = {'reason': 'Transfer installation administration'}
    h.command('operator', 'role.grant', {'identity_id': identity_id, 'role': s.INSTALLATION_ADMIN_ROLE,
        'starts_on': '2020-01-01', **reason})
    with transaction(h.app.state.engine) as db:
        ends_on = auth._local_today(db, h.seed['department_id']) + timedelta(days=30)
    h.command('operator', 'role.grant', {'identity_id': h.seed['identities']['admin'],
        'role': s.INSTALLATION_ADMIN_ROLE, 'starts_on': '2020-01-01',
        'ends_on': ends_on.isoformat(), **reason})

    refused = h.command('admin', 'identity.disable', reason, identity_id, 1, status=409)

    assert refused['error']['code'] == 'LAST_INSTALLATION_ADMIN'
    assert h.get('staff', '/api/admin/branding')['can_edit']


def test_disabling_an_installation_admin_requires_installation_authority(h):
    role = s.INSTALLATION_ADMIN_ROLE
    reason = {'reason': 'Transfer installation administration'}
    grant = {'role': role, 'starts_on': '2020-01-01', **reason}
    staff, coordinator, admin = (h.seed['identities'][name] for name in ('staff', 'coordinator', 'admin'))
    for identity_id in (staff, coordinator):
        h.command('operator', 'role.grant', {**grant, 'identity_id': identity_id})

    error = h.command('admin', 'identity.disable', reason, staff, 1, status=403)['error']
    assert error['code'] == 'FORBIDDEN'
    assert s.ROLE_LABELS[role] in error['message']
    assert h.get('staff', '/api/admin/branding')['can_edit']

    h.command('operator', 'role.grant', {**grant, 'identity_id': admin})
    assert h.command('admin', 'identity.disable', reason, staff, 1)['record']['disabled']


@pytest.mark.usefixtures('branding_editor')
def test_pending_managed_account_has_no_installation_authority_in_its_department(h):
    admin_id = h.seed['identities']['admin']
    assert h.get('admin', '/api/admin/branding')['can_edit']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Account(identity_id=admin_id, username='pending.setup', email='pending.setup@example.test'))
    assert not h.get('admin', '/api/admin/branding')['can_edit']


def test_concurrent_revoke_and_disable_preserve_installation_admin(pg):
    h = pg
    role = s.INSTALLATION_ADMIN_ROLE
    reason = {'reason': 'Transfer installation administration'}
    staff, coordinator = (h.seed['identities'][name] for name in ('staff', 'coordinator'))
    grant = h.command('operator', 'role.grant', {'identity_id': staff, 'role': role,
        'starts_on': '2020-01-01', **reason})['record']
    h.command('operator', 'role.grant', {'identity_id': coordinator, 'role': role,
        'starts_on': '2020-01-01', **reason})
    with transaction(h.app.state.engine) as db:
        ends_on = auth._local_today(db, h.seed['department_id']) + timedelta(days=30)
    h.command('operator', 'role.grant', {'identity_id': h.seed['identities']['admin'], 'role': role,
        'starts_on': '2020-01-01', 'ends_on': ends_on.isoformat(), **reason})
    h.client('operator')
    h.client('admin')
    ready = Barrier(2)

    def change(actor, kind, target, revision):
        ready.wait(timeout=10)
        return h.command(actor, kind, reason, target, revision, status=(200, 409))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            pool.submit(change, 'operator', 'role.revoke', grant['id'], grant['revision']),
            pool.submit(change, 'admin', 'identity.disable', coordinator, 1),
        ]
        failures = [error['code'] for result in results if (error := result.result().get('error'))]
    assert failures == ['LAST_INSTALLATION_ADMIN']
    with transaction(h.app.state.engine) as db:
        assert auth.has_installation_admin(db)


@pytest.mark.usefixtures('branding_editor')
def test_upload_audits_the_first_writer_and_only_the_sanitised_digest(h):
    content = raster(metadata=True)
    response = h.client('admin').post('/api/admin/branding/images', content=content,
        headers={'content-type': 'image/png', 'x-trace-id': 'branding-upload', 'user-agent': 'synthetic-editor'})
    assert response.status_code == 200, response.text
    image = response.json()
    assert upload(h, role='operator') == image  # Same pixels without the private metadata.
    assert h.client('staff').get(image['url']).status_code == 404
    with transaction(h.app.state.engine) as db:
        stored = db.scalars(select(m.BrandingImage)).one()
        assert stored.id == image['image_id'] and stored.content != content
        assert hashlib.sha256(stored.content).hexdigest() == image['sha256']
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'branding.image_upload')).one()
        assert event.organisation_id == h.seed['organisation_id']
        assert event.department_id == h.seed['department_id']
        assert event.actor_id == h.seed['identities']['admin']
        assert event.impersonator_id is None and event.support_grant_id is None
        assert event.target_type == 'branding' and event.target_id == stored.id
        assert event.outcome == 'success' and event.schema_version == 1
        assert event.request_id == event.correlation_id == response.headers['x-correlation-id']
        assert event.trace_id == 'branding-upload' and event.user_agent == 'synthetic-editor'
        assert event.reason == 'Upload a branding image'
        assert event.detail == {'sha256': image['sha256']}
        assert event.before_summary is None and event.after_summary is None


@pytest.mark.parametrize('fmt,media_type', [('PNG', 'image/png'), ('JPEG', 'image/jpeg'), ('WEBP', 'image/webp')])
@pytest.mark.usefixtures('branding_editor')
def test_raster_uploads_strip_metadata_keep_local_refs_and_preserve_history_assets(h, fmt, media_type):
    image = upload(h, raster(fmt, metadata=fmt == 'PNG'), media_type)
    assert upload(h, raster(fmt, metadata=fmt == 'PNG'), media_type) == image
    assert h.client('staff').get(image['url']).status_code == 404  # staging does not publish
    settings = names(emblem_image_id=image['image_id'], wordmark_image_id=image['image_id'],
        emblem_alt='Department emblem')
    saved = h.command('admin', 'branding.update', settings, revision=1)
    stale = h.command('admin', 'branding.update', settings, revision=1, status=409)
    assert stale['error']['code'] == 'STALE_REVISION'
    assert saved['branding']['emblem_url'] == saved['branding']['wordmark_url'] == image['url']
    response = h.client('staff').get(image['url'])
    assert response.status_code == 200 and response.headers['content-type'] == 'image/png'
    with Image.open(io.BytesIO(response.content)) as clean:
        assert clean.size == (4, 4) and not clean.info and not clean.getexif()
        if fmt == 'PNG':
            assert clean.getpixel((0, 0))[3] == 120
    kept = h.command('admin', 'branding.update', names(app_name='Renamed'), revision=2)
    assert kept['settings']['emblem_image_id'] == image['image_id']
    assert kept['settings']['emblem_alt'] == 'Department emblem'
    reset = h.command('admin', 'branding.update', names(emblem_image_id=None, wordmark_image_id=None), revision=3)
    assert reset['branding']['emblem_url'] == public_defaults()['emblem_url']
    assert reset['branding']['wordmark_url'] == s.BRANDING_DEFAULTS['wordmark_url']
    restored = h.command('admin', 'branding.undo', {'reason': 'Restore previous emblem'}, revision=4)
    assert restored['branding']['emblem_url'] == restored['branding']['wordmark_url'] == image['url']
    assert h.client('staff').get(image['url']).status_code == 200
    histories = h.get('admin', '/api/admin/branding/history')['versions']
    assert all('content' not in v['snapshot'] for v in histories)
    assert 'image_id' not in h.get('staff', '/api/branding')


@pytest.mark.usefixtures('branding_editor')
def test_upload_and_update_boundaries_reject_unsafe_or_missing_assets(h, monkeypatch):
    upload(h, role='staff', status=403)
    upload(h, b'<svg onload="alert(1)"/>', 'image/svg+xml', status=415)
    upload(h, b'<svg onload="alert(1)"/>', status=422)
    upload(h, b'not an image', status=422)
    upload(h, raster(), 'image/jpeg', status=422)
    upload(h, raster()[:40], status=422)
    output = io.BytesIO()
    with Image.new('RGBA', (4, 4), 'red') as first, Image.new('RGBA', (4, 4), 'blue') as second:
        first.save(output, format='PNG', save_all=True, append_images=[second])
    upload(h, output.getvalue(), status=422)
    h.command('admin', 'branding.update', names(emblem_image_id=str(uuid.uuid4())), revision=1, status=404)
    h.command('admin', 'branding.update', names(wordmark_image_id='https://example.test/logo.png'), revision=1, status=422)
    h.command('admin', 'branding.update', names(app_name=' '), revision=1, status=422)
    client = h.client('admin')
    assert client.post('/api/admin/branding/images', content=raster(),
        headers={'content-type': 'image/png', 'x-csrf-token': 'invalid'}).status_code == 403
    assert client.post('/api/admin/branding/images', content=b'x' * (h.settings.max_body_bytes + 1),
        headers={'content-type': 'image/png'}).status_code == 413
    monkeypatch.setattr(branding, 'MAX_IMAGE_PIXELS', 15)
    upload(h, status=413)
    monkeypatch.setattr(branding, 'MAX_IMAGE_PIXELS', 16_000_000)
    monkeypatch.setattr(branding, 'MAX_FILE_BYTES', 2)
    upload(h, status=413)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.BrandingImage.id)) is None
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'branding.image_upload')) is None


def public_defaults():
    return {**s.BRANDING_DEFAULTS, 'emblem_url': asset_url(s.BRANDING_DEFAULTS['emblem_url'])}
