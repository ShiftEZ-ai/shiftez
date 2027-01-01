"""Paste mappings are inert, typed suggestions. Only explicit sharing crosses accounts."""
from datetime import date
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401

TABLE = 'paste-change-people'
PATH = '/api/table-views?table=' + TABLE
MATCH = {'field': 0, 'use': 'match'}
VALUE = {'field': 1, 'use': 'value'}


def mapping(roles, columns=None):
    return {'table_key': TABLE, 'name': 'a' * 64, 'scope': 'personal',
            'definition': {'paste': {'columns': columns or [MATCH, VALUE, None], 'roles': roles}}}


@pytest.mark.parametrize('invalid', [
    {'name': 'Fictional clipboard text'}, {'scope': 'department'}, {'table_key': 'people'},
    {'table_key': 'paste-change-unknown'}, {'table_key': 'paste-add-people'}, {'definition': {}},
])
def test_reserved_layout_and_personal_scope(invalid):
    with pytest.raises(ValidationError):
        s.TableViewInput.model_validate({**mapping(['coordinator']), **invalid})


@pytest.mark.parametrize('columns', [
    [MATCH, MATCH, VALUE], [MATCH], [VALUE], [None], [MATCH, {**VALUE, 'field': -1}],
    [MATCH, {**VALUE, 'field': '1'}], [MATCH, {**VALUE, 'sample': 'Synthetic cell'}],
    [MATCH, VALUE, *([None] * (s.BULK_LIMITS['paste_columns'] - 1))],
])
def test_mapping_rejects_ambiguous_or_untyped_columns(columns):
    with pytest.raises(ValidationError):
        s.TableViewInput.model_validate(mapping(['coordinator'], columns))


def test_paste_never_keeps_filters_or_raw_paste_content():
    payload = mapping(['coordinator'], [VALUE])
    payload['table_key'] = 'paste-add-people'
    assert s.TableViewInput.model_validate(payload).definition.paste.columns[0].field == 1
    payload['definition']['q'] = 'Synthetic clipboard text'
    with pytest.raises(ValidationError):
        s.TableViewInput.model_validate(payload)


def test_same_layout_in_another_department_or_organisation_stays_separate(tenants):
    h, owner, other, sibling = tenants
    roles = h.get('coordinator', '/api/me')['roles']
    payload = mapping(roles)
    # One owner in two departments, and an independent owner in a different organisation.
    with transaction(owner, write=True) as db:
        adjacent = m.TableView(department_id=sibling['id'], owner_id=h.seed['identities']['coordinator'], **payload)
        db.add(adjacent)
        db.flush()
        sibling_id = adjacent.id
    local = h.command('coordinator', 'table_view.create', payload)['view']
    peer = OTHER + 'coordinator'
    separate = h.command(peer, 'table_view.create', mapping(h.get(peer, '/api/me')['roles']))['view']
    assert h.get('coordinator', PATH)['views'] == [local]
    assert h.get(peer, PATH)['views'] == [separate]
    for foreign in [sibling_id, separate['id']]:
        h.command('coordinator', 'table_view.delete', {}, foreign, 1, status=404)
    assert h.get(peer, PATH)['views'] == [separate]


def test_personal_mapping_roundtrip_conflicts_roles_and_forget(h):
    roles = h.get('coordinator', '/api/me')['roles']
    payload = mapping(roles)
    ordinary = {'table_key': 'people', 'definition': {}, 'name': 'Saved view'}
    assert h.command('coordinator', 'table_view.create', ordinary, expected_fingerprint='a' * 64,
                     status=422)['error']['code'] == 'UNSUPPORTED_PRECONDITION'
    assert h.command('coordinator', 'table_view.create', payload, expected_fingerprint='a' * 64,
                     status=409)['error']['code'] == 'STALE_PREVIEW'
    key = str(uuid4())
    view = h.command('coordinator', 'table_view.create', payload, key=key)['view']
    assert h.command('coordinator', 'table_view.create', payload, key=key)['view'] == view
    assert h.get('coordinator', PATH)['views'] == [view]
    assert view['definition']['paste'] == payload['definition']['paste']
    assert not h.get('admin', PATH)['views']
    h.command('admin', 'table_view.delete', {}, view['id'], view['revision'], status=404)
    h.command('coordinator', 'table_view.create', payload, status=409)
    h.command('coordinator', 'table_view.create', {**payload, 'scope': 'department'}, status=422)
    assert not h.get('coordinator', '/api/table-views?table=paste-add-people')['views']
    changed = mapping(roles, [MATCH, None, VALUE])
    second = h.command('coordinator', 'table_view.update', changed, view['id'], view['revision'])['view']
    assert second['definition']['paste'] == changed['definition']['paste']
    h.command('coordinator', 'table_view.delete', {}, view['id'], view['revision'], status=409)
    h.command('coordinator', 'table_view.delete', {}, view['id'], second['revision'])
    assert not h.get('coordinator', PATH)['views']

    # A role change in the same department invalidates the suggestion, even with the same client session.
    view = h.command('coordinator', 'table_view.create', payload)['view']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['coordinator'], department_id=h.seed['department_id'],
                             role='auditor', starts_on=date(2020, 1, 1)))
    assert set(h.get('coordinator', '/api/me')['roles']) == {*roles, 'auditor'}
    assert not h.get('coordinator', PATH)['views']
    h.command('coordinator', 'table_view.update', changed, view['id'], view['revision'], status=404)
    h.command('coordinator', 'table_view.create', payload, key=key, status=404)
    h.command('coordinator', 'table_view.create', payload, status=409)


@pytest.mark.parametrize('changed_roles', [False, True])
def test_full_personal_list_can_replace_only_the_confirmed_oldest_layout(h, changed_roles):
    from datetime import UTC, datetime
    from sqlalchemy import select
    from apps.api.services.table_views import LIMIT

    roles = h.get('coordinator', '/api/me')['roles']
    owner = h.seed['identities']['coordinator']
    department = h.seed['department_id']
    names = [f'{i:064x}' for i in range(LIMIT)]
    oldest_id = str(uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        for i, name in enumerate(names):
            db.add(m.TableView(id=oldest_id if not i else str(uuid4()), department_id=department, owner_id=owner,
                               created_at=datetime(2020, 1, 1, 0, i, tzinfo=UTC),
                               **{**mapping(roles), 'name': name}))
        if changed_roles:
            db.add(m.RoleBinding(identity_id=owner, department_id=department,
                                 role='auditor', starts_on=date(2020, 1, 1)))
    other = h.command('admin', 'table_view.create', mapping(h.get('admin', '/api/me')['roles']))['view']
    payload = mapping(h.get('coordinator', '/api/me')['roles'])

    def stored():
        with transaction(h.app.state.engine) as db:
            return sorted(db.scalars(select(m.TableView.name).where(
                m.TableView.department_id == department, m.TableView.owner_id == owner, m.TableView.table_key == TABLE)))

    views = h.get('coordinator', PATH)['views']
    assert len(views) == (0 if changed_roles else LIMIT)
    error = h.command('coordinator', 'table_view.create', payload, status=409)['error']
    assert error['code'] == 'PASTE_MAPPING_LIMIT'
    assert set(error['details']) == {'expected_fingerprint'}
    assert stored() == names
    confirmation = error['details']
    if not changed_roles:
        oldest = next(v for v in views if v['name'] == names[0])
        h.command('coordinator', 'table_view.update', {**payload, 'name': oldest['name']}, oldest['id'], oldest['revision'])
        changed = h.command('coordinator', 'table_view.create', payload, status=409, **confirmation)['error']
        assert changed['code'] == 'PASTE_MAPPING_LIMIT' and changed['details'] != confirmation
        assert stored() == names
        confirmation = changed['details']
    key = str(uuid4())
    result = h.command('coordinator', 'table_view.create', payload, key=key, **confirmation)
    assert result['previous_view'] is None
    assert h.command('coordinator', 'table_view.create', payload, key=key, **confirmation) == result
    if changed_roles:
        assert h.get('coordinator', PATH)['views'] == [result['view']]
    stale = h.command('coordinator', 'table_view.create', {**payload, 'name': 'b' * 64}, status=409, **confirmation)
    assert stale['error']['code'] == 'PASTE_MAPPING_LIMIT'
    assert stored() == [*names[1:], payload['name']]
    assert_replacement_audit(h, oldest_id, result)
    assert h.get('admin', PATH)['views'] == [other]


def test_tag_impact_does_not_match_personal_mapping_values(h):
    h.command('coordinator', 'table_view.create', mapping(h.get('coordinator', '/api/me')['roles']))
    tag = h.configure('tags', {'name': 'value', 'labels': ['people']})['record']
    preview = h.client('admin').post(f"/api/tags/{tag['id']}/preview",
                                     json={'add': [{'kind': 'people', 'id': h.seed['people'][0]}]})
    assert preview.status_code == 200
    assert preview.json()['saved_views'] == []


def department(me, *, table=TABLE, columns=None, layout='b' * 64):
    from apps.api.snapshots import snapshot_hash
    name = snapshot_hash([me['organisation']['id'], me['department']['id'], table, layout, sorted(me['roles'])])
    return {'table_key': table, 'name': name, 'scope': 'department',
            'definition': {'paste': {'layout': layout, 'columns': columns or [MATCH, VALUE, None]}}}


@pytest.mark.parametrize('extra', [{'layout': 'Raw heading'}, {'roles': ['coordinator']},
                                    {'people': ['Synthetic']}, {'choices': ['Synthetic']}, {'cells': ['Synthetic']}])
def test_shared_mapping_has_no_free_text_or_roles(extra):
    payload = mapping(['coordinator'])
    payload['scope'] = 'department'
    payload['definition']['paste'] = {'layout': 'b' * 64, 'columns': [MATCH, VALUE], **extra}
    with pytest.raises(ValidationError):
        s.TableViewInput.model_validate(payload)


def grant(h, who, role):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities'][who], department_id=h.seed['department_id'],
                             role=role, starts_on=date(2020, 1, 1)))


def test_two_editors_share_correct_and_remove_without_overwriting_personal(h):
    grant(h, 'coordinator', 'approver')
    grant(h, 'approver', 'coordinator')
    me = h.get('coordinator', '/api/me')
    peer = h.get('approver', '/api/me')
    assert set(me['roles']) == set(peer['roles'])
    payload = department(me)
    key = str(uuid4())
    shared = h.command('coordinator', 'table_view.create', payload, key=key)['view']
    assert h.command('coordinator', 'table_view.create', payload, key=key)['view'] == shared
    assert shared['definition']['paste'] == payload['definition']['paste']
    assert 'owner_id' not in shared
    assert h.get('approver', PATH)['views'] == [shared]
    h.command('approver', 'table_view.create', payload, status=409)
    own = {**mapping(sorted(peer['roles'])), 'name': payload['name']}
    personal = h.command('approver', 'table_view.create', own)['view']
    assert {v['id'] for v in h.get('approver', PATH)['views']} == {personal['id'], shared['id']}
    assert h.get('coordinator', PATH)['views'] == [shared]
    h.command('approver', 'table_view.update', payload, personal['id'], 1, status=409)
    h.command('approver', 'table_view.update', own, shared['id'], 1, status=409)
    changed = department(peer, columns=[MATCH, None, VALUE])
    second = h.command('approver', 'table_view.update', changed, shared['id'], 1)['view']
    assert second['definition']['paste'] == changed['definition']['paste']
    assert h.get('coordinator', PATH)['views'] == [second]
    h.command('coordinator', 'table_view.update', payload, shared['id'], 1, status=409)
    h.command('coordinator', 'table_view.delete', {}, shared['id'], 1, status=409)
    h.command('coordinator', 'table_view.delete', {}, shared['id'], second['revision'])
    assert h.get('approver', PATH)['views'] == [personal]


def test_department_mapping_rechecks_collection_scope_roles_and_receipts(h):
    me = h.get('coordinator', '/api/me')
    payload = department(me)
    key = str(uuid4())
    view = h.command('coordinator', 'table_view.create', payload, key=key)['view']
    h.get('staff', PATH, status=403)
    h.command('approver', 'table_view.create', department(h.get('approver', '/api/me')), status=403)
    h.command('approver', 'table_view.delete', {}, view['id'], 1, status=403)
    restricted = 'paste-change-identities'
    h.command('coordinator', 'table_view.create', department(me, table=restricted), status=403)
    h.get('coordinator', '/api/table-views?table=' + restricted, status=403)
    h.command('coordinator', 'table_view.set_default', {'table_key': TABLE, 'view_id': view['id']}, status=422)
    grant(h, 'coordinator', 'auditor')
    assert not h.get('coordinator', PATH)['views']
    h.command('coordinator', 'table_view.delete', {}, view['id'], 1, status=404)
    h.command('coordinator', 'table_view.update', payload, view['id'], 1, status=404)
    h.command('coordinator', 'table_view.create', payload, status=409)
    h.command('coordinator', 'table_view.create', payload, key=key, status=404)
    h.get('coordinator', '/api/commands/' + key, status=404)


def test_department_mapping_rejects_layout_copied_across_tenants(tenants):
    h, _, _, _ = tenants
    payload = department(h.get('coordinator', '/api/me'))
    view = h.command('coordinator', 'table_view.create', payload)['view']
    peer = OTHER + 'coordinator'
    assert not h.get(peer, PATH)['views']
    h.command(peer, 'table_view.create', payload, status=409)
    h.command(peer, 'table_view.delete', {}, view['id'], 1, status=404)
    assert h.get('coordinator', PATH)['views'] == [view]


@pytest.mark.postgres
def test_two_department_writers_cannot_duplicate_or_overwrite_a_layout(pg):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.orm import Session

    from apps.api.auth import Actor
    from apps.api.errors import Problem
    from apps.api.services.table_views import view_command

    from .governance_support import identity

    me = pg.get('coordinator', '/api/me')
    owners = [me['identity_id'], identity(pg, 'other-editor', me['roles'])]
    actors = [Actor(owner, me['department']['id'], me['organisation']['id'], 'Synthetic editor',
                    frozenset(me['roles']), None, 'synthetic-session') for owner in owners]
    start = Barrier(2)

    def write(actor, command):
        try:
            # Independent transactions exercise the saved-view lock. Hold the same initial revision
            # in both identity maps so reading the revision before locking would lose a correction.
            with Session(pg.app.state.engine) as db, db.begin():
                if command.target_id:
                    original = db.get(m.TableView, command.target_id)
                    assert original.revision == 1
                start.wait(timeout=20)
                view_command(db, actor, command)
            return 'saved'
        except Problem as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        for action in ('create', 'update'):
            target = {}
            if action == 'update':
                view, = pg.get('coordinator', PATH)['views']
                target = {'target_id': view['id'], 'expected_revision': view['revision']}
            commands = [s.Command(kind='table_view.' + action, payload=department(me, columns=columns), **target)
                        for columns in ([MATCH, VALUE, None], [MATCH, None, VALUE])]
            assert sorted(pool.map(write, actors, commands, timeout=30)) == ['STALE_REVISION', 'saved']
    final, = pg.get('coordinator', PATH)['views']
    assert final['revision'] == 2


def test_department_capacity_only_replaces_the_confirmed_writers_own_shared_layout(h, monkeypatch):
    from apps.api.services import table_views

    monkeypatch.setattr(table_views, 'DEPARTMENT_LIMIT', 2)
    me = h.get('coordinator', '/api/me')
    other = h.get('admin', '/api/me')
    kept = h.command('admin', 'table_view.create', department(other))['view']
    old = h.command('coordinator', 'table_view.create', department(me))['view']
    personal = h.command('coordinator', 'table_view.create', mapping(me['roles']))['view']
    grant(h, 'approver', 'coordinator')
    peer = h.get('approver', '/api/me')
    assert h.command('approver', 'table_view.create', department(peer), status=409)['error']['code'] == 'SAVED_VIEW_LIMIT'
    grant(h, 'coordinator', 'auditor')
    payload = department(h.get('coordinator', '/api/me'))
    error = h.command('coordinator', 'table_view.create', payload, status=409)['error']
    assert error['code'] == 'PASTE_MAPPING_LIMIT'
    assert set(error['details']) == {'expected_fingerprint'}
    assert not h.get('coordinator', PATH)['views']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.TableView, old['id']) is not None
    result = h.command('coordinator', 'table_view.create', payload, **error['details'])
    assert result['previous_view'] is None
    assert h.get('coordinator', PATH)['views'] == [result['view']]
    assert h.get('admin', PATH)['views'] == [kept]
    assert_replacement_audit(h, old['id'], result)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.TableView, old['id']) is None
        assert db.get(m.TableView, personal['id']) is not None


def assert_replacement_audit(h, removed_id, result):
    from sqlalchemy import select

    new_id = result['view']['id']
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == new_id,
                           m.AuditEvent.department_id == h.seed['department_id'])).one()
        assert event.detail['changes'] == [{'field': 'paste_layout_id', 'before': removed_id, 'after': new_id}]


def test_full_department_without_accessible_layouts_needs_admin_confirmation(h):
    from datetime import UTC, datetime, timedelta
    from apps.api.services.table_views import DEPARTMENT_LIMIT

    creator = h.get('coordinator', '/api/me')
    oldest_id = str(uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        for i in range(DEPARTMENT_LIMIT):
            payload = department(creator, layout=f'{i:064x}')
            db.add(m.TableView(id=oldest_id if not i else str(uuid4()), department_id=h.seed['department_id'],
                               owner_id=creator['identity_id'], created_at=datetime(2020, 1, 1, tzinfo=UTC)
                               + timedelta(minutes=i), **payload))
    grant(h, 'approver', 'coordinator')
    peer = department(h.get('approver', '/api/me'))
    assert not h.get('approver', PATH)['views']
    assert h.command('approver', 'table_view.create', peer, status=409)['error']['code'] == 'SAVED_VIEW_LIMIT'
    assert not h.get('admin', PATH)['views']
    payload = department(h.get('admin', '/api/me'))
    offer = h.command('admin', 'table_view.create', payload, status=409)['error']
    assert offer['code'] == 'PASTE_DEPARTMENT_LIMIT'
    assert set(offer['details']) == {'expected_fingerprint'}
    h.command('approver', 'table_view.create', peer, status=409, **offer['details'])
    assert len(h.get('coordinator', PATH)['views']) == DEPARTMENT_LIMIT
    h.command('coordinator', 'table_view.update', department(creator, layout='0' * 64), oldest_id, 1)
    fresh = h.command('admin', 'table_view.create', payload, status=409, **offer['details'])['error']
    assert fresh['code'] == 'PASTE_DEPARTMENT_LIMIT' and fresh['details'] != offer['details']
    assert len(h.get('coordinator', PATH)['views']) == DEPARTMENT_LIMIT
    result = h.command('admin', 'table_view.create', payload, **fresh['details'])
    assert result['previous_view'] is None
    assert h.get('admin', PATH)['views'] == [result['view']]
    remaining = h.get('coordinator', PATH)['views']
    assert len(remaining) == DEPARTMENT_LIMIT - 1 and all(v['id'] != oldest_id for v in remaining)
    assert_replacement_audit(h, oldest_id, result)


def test_undo_department_removal_preserves_writer_from_private_receipt(h, monkeypatch):
    from apps.api.services import table_views

    monkeypatch.setattr(table_views, 'DEPARTMENT_LIMIT', 1)
    grant(h, 'coordinator', 'approver')
    grant(h, 'approver', 'coordinator')
    me = h.get('coordinator', '/api/me')
    original = h.command('coordinator', 'table_view.create', department(me))['view']
    key = str(uuid4())
    deletion = h.command('approver', 'table_view.delete', {}, original['id'], 1, key=key)
    assert h.committed('approver', key) == deletion
    restore = deletion['previous_view']
    assert 'owner_id' not in restore and '_paste_owner' not in deletion
    h.command('approver', 'table_view.create', {**restore, 'owner_id': me['identity_id']}, status=422)
    changed = department(me, columns=[MATCH, None, VALUE])
    h.command('approver', 'table_view.create', {**restore, **changed}, status=409)
    other = h.command('coordinator', 'table_view.create', department(me, layout='f' * 64))['view']
    assert h.command('approver', 'table_view.create', restore, status=409)['error']['code'] == 'SAVED_VIEW_LIMIT'
    h.command('coordinator', 'table_view.delete', {}, other['id'], 1)
    restored = h.command('approver', 'table_view.create', restore)['view']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.TableView, restored['id']).owner_id == me['identity_id']
    h.command('coordinator', 'table_view.delete', {}, restored['id'], 1)
    h.command('approver', 'table_view.create', restore, status=409)
    h.command('coordinator', 'table_view.create', restore, status=404)
    assert not h.get('coordinator', PATH)['views']
