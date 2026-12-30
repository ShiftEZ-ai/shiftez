"""Preferences writes all four bulk controls through the existing settings command."""
import pytest

from apps.api import models as m
from apps.api.auth import Actor, current_roles
from apps.api.db import transaction
from apps.api.services import access, bulk_settings
from packages.contracts import schemas as s


def settings_command(h, bulk_settings):
    me = h.get('admin', '/api/me')
    department, organisation = me['department'], me['organisation']
    return department, organisation, {'department_name': department['name'],
        'department_revision': department['revision'], 'organisation_name': organisation['name'],
        'timezone': organisation['timezone'], 'week_start': organisation['week_start'],
        'bulk_settings': bulk_settings, 'reason': 'Configure the department bulk controls'}


def test_department_settings_writes_all_four_bulk_limits_and_undoes_them(h):
    original = h.get('admin', '/api/bulk/settings')['settings']
    values = {'bulk_max_items': 120, 'bulk_direct_max': 12, 'bulk_staged_days': 9,
              'rate_bulk_preview_per_minute': 17}
    department, organisation, payload = settings_command(h, values)
    result = h.command('admin', 'department.settings', payload, department['id'], organisation['revision'])
    assert result['department']['bulk_settings'] == {**original, **values}
    assert h.get('admin', '/api/bulk/settings')['settings'] == {**original, **values}
    assert result['previous']['bulk_settings'] == original
    h.command('admin', 'department.settings', {**result['previous'], 'reason': 'Undo all four bulk controls'},
              department['id'], result['organisation']['revision'])
    assert h.get('admin', '/api/bulk/settings')['settings'] == original


@pytest.mark.parametrize('invalid', [
    {'bulk_max_items': 0}, {'bulk_direct_max': -1}, {'bulk_staged_days': 0},
    {'rate_bulk_preview_per_minute': -1}, {'bulk_max_items': 40, 'bulk_direct_max': 41},
])
def test_department_settings_validates_each_bulk_control_before_writing(h, invalid):
    original = h.get('admin', '/api/bulk/settings')['settings']
    department, organisation, payload = settings_command(h, {**original, **invalid})
    refused = h.command('admin', 'department.settings', payload, department['id'], organisation['revision'], status=422)
    assert refused['error']['code'] == 'SCHEMA_INVALID'
    assert h.get('admin', '/api/bulk/settings')['settings'] == original
    assert h.get('admin', '/api/me')['department']['revision'] == department['revision']


def test_department_settings_rejects_invalid_merged_bulk_limits_and_invalidates_cache(h):
    me = h.get('admin', '/api/me')
    department, organisation = me['department'], me['organisation']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, department['id']).bulk_settings = {
            'bulk_resolve_max': 500, 'bulk_max_items': 100, 'bulk_direct_max': 10}

    refused = h.command('admin', 'department.settings', {
        'department_name': department['name'], 'department_revision': department['revision'],
        'organisation_name': organisation['name'], 'timezone': organisation['timezone'],
        'week_start': organisation['week_start'], 'bulk_settings': {'bulk_max_items': 2000},
        'reason': 'Reject an invalid merged bulk limit'}, department['id'], organisation['revision'], status=422)
    assert refused['error']['code'] == 'SCHEMA_INVALID'
    assert h.get('admin', '/api/me')['department']['revision'] == department['revision']

    with transaction(h.app.state.engine, write=True) as db:
        identity = db.get(m.Identity, h.seed['identities']['admin'])
        current = db.get(m.Department, department['id'])
        org = db.get(m.Organisation, organisation['id'])
        current_actor = Actor(identity.id, current.id, org.id, identity.display_name,
                              current_roles(db, identity.id, current.id), identity.person_id, 'settings-test')
        assert bulk_settings.limits(db, current_actor, h.settings)['bulk_max_items'] == 100
        access.department_settings(db, current_actor, s.Command(kind='department.settings', target_id=current.id,
            expected_revision=org.revision, payload={
                'department_name': current.name, 'department_revision': current.revision,
                'organisation_name': org.name, 'timezone': org.timezone, 'week_start': org.week_start,
                'bulk_settings': {'bulk_max_items': 200}, 'reason': 'Update a valid bulk limit'}), h.settings)
        assert current.id not in db.info['bulk_settings_limits']
        assert bulk_settings.limits(db, current_actor, h.settings)['bulk_max_items'] == 200
