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
