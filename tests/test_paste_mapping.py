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
    with transaction(h.app.state.engine, write=True) as db:
        for i, name in enumerate(names):
            db.add(m.TableView(department_id=department, owner_id=owner,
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
    assert h.get('admin', PATH)['views'] == [other]


def test_tag_impact_does_not_match_personal_mapping_values(h):
    h.command('coordinator', 'table_view.create', mapping(h.get('coordinator', '/api/me')['roles']))
    tag = h.configure('tags', {'name': 'value', 'labels': ['people']})['record']
    preview = h.client('admin').post(f"/api/tags/{tag['id']}/preview",
                                     json={'add': [{'kind': 'people', 'id': h.seed['people'][0]}]})
    assert preview.status_code == 200
    assert preview.json()['saved_views'] == []
