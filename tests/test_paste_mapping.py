"""Personal paste mappings are inert, typed saved views, isolated even from department administrators."""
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


def department(me, *, table=TABLE, columns=None):
    from apps.api.snapshots import snapshot_hash
    layout = 'b' * 64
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
