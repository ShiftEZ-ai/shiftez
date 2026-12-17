"""Department offline duties copy TTL (`offline_duties_ttl_hours`) validation, /api/me exposure, Undo, audit and tenancy."""
import copy
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import fingerprint
from packages.contracts import schemas as s


def _base_payload(me, **extra):
    org, dept = me['organisation'], me['department']
    return {
        'department_name': dept['name'],
        'department_revision': dept['revision'],
        'organisation_name': org['name'],
        'timezone': org['timezone'],
        'week_start': org['week_start'],
        'reason': 'Update offline duties expiry window',
        **extra,
    }


def test_offline_duties_ttl_defaults_save_reload_audit_undo_and_preserves_inputs(h):
    workspace = h.workspace()
    me = h.get('admin', '/api/me')
    org, dept = me['organisation'], me['department']
    assert dept['offline_duties_ttl_hours'] == s.OFFLINE_DUTIES_TTL_HOURS_DEFAULT == 24

    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, dept['id'])
        department.display_settings = {'names_default': 'short', 'print_min_scale': 0.8}
        before = copy.deepcopy(department.display_settings)
        current = fingerprint(db, db.get(m.Workspace, workspace['id']))

    payload = _base_payload(me, offline_duties_ttl_hours=12)
    h.command('staff', 'department.settings', payload, dept['id'], org['revision'], status=403)
    h.command('admin', 'department.settings', payload, str(uuid.uuid4()), org['revision'], status=404)

    saved = h.command('admin', 'department.settings', payload, dept['id'], org['revision'])
    assert saved['department']['offline_duties_ttl_hours'] == 12
    assert saved['department']['display_settings'] == {**before, 'offline_duties_ttl_hours': 12}
    assert saved['previous']['offline_duties_ttl_hours'] == s.OFFLINE_DUTIES_TTL_HOURS_DEFAULT
    assert saved['organisation']['revision'] == org['revision']
    assert h.get('staff', '/api/me')['department']['offline_duties_ttl_hours'] == 12

    # Stale department revision is rejected.
    h.command('admin', 'department.settings', payload, dept['id'], org['revision'], status=409)

    # Omitting or passing None keeps the stored TTL unchanged.
    for omitted in ('omit', None):
        older = {k: v for k, v in payload.items() if k != 'offline_duties_ttl_hours'}
        older['department_revision'] = saved['department']['revision']
        if omitted is None:
            older['offline_duties_ttl_hours'] = None
        kept = h.command('admin', 'department.settings', older, dept['id'], org['revision'])
        assert kept['department']['offline_duties_ttl_hours'] == 12
        assert kept['department'] == saved['department']

    # Saving unrelated display settings retains offline_duties_ttl_hours.
    displayed = h.command('admin', 'department.display', {'reason': 'Change names default', 'names_default': 'code'},
                          dept['id'], saved['department']['revision'])
    assert displayed['department']['offline_duties_ttl_hours'] == 12
    assert displayed['department']['display_settings']['offline_duties_ttl_hours'] == 12

    # Setting 0 disables offline copies explicitly.
    disabled = h.command('admin', 'department.settings',
                         _base_payload({**me, 'department': displayed['department']}, offline_duties_ttl_hours=0),
                         dept['id'], org['revision'])
    assert disabled['department']['offline_duties_ttl_hours'] == 0
    assert disabled['previous']['offline_duties_ttl_hours'] == 12
    assert h.get('staff', '/api/me')['department']['offline_duties_ttl_hours'] == 0

    # Solver fingerprint stays intact and audit + display_settings_versions record the change.
    with transaction(h.app.state.engine) as db:
        assert fingerprint(db, db.get(m.Workspace, workspace['id'])) == current
        dept_history = list(db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == 'department_settings',
            m.DefinitionHistory.object_id == dept['id'],
        ).order_by(m.DefinitionHistory.created_at.desc())))
        assert dept_history and dept_history[0].snapshot['display_settings']['offline_duties_ttl_hours'] == 0
        display_versions = list(db.scalars(select(m.DisplaySettingsVersion).where(
            m.DisplaySettingsVersion.department_id == dept['id'],
        ).order_by(m.DisplaySettingsVersion.revision.desc())))
        assert any(v.definition.get('offline_duties_ttl_hours') == 12 for v in display_versions)

    # Undo restores the previous TTL (12 h).
    undo_payload = {**disabled['previous'], 'department_revision': disabled['department']['revision'],
                    'reason': 'Undo offline duties setting'}
    undone = h.command('admin', 'department.settings', undo_payload, dept['id'], org['revision'])
    assert undone['department']['offline_duties_ttl_hours'] == 12
    assert h.get('staff', '/api/me')['department']['offline_duties_ttl_hours'] == 12


@pytest.mark.parametrize('bad', [-1, 169, 1000, 12.5, True, False, '24'])
def test_offline_duties_ttl_rejects_out_of_range_and_non_integer_values(h, bad):
    me = h.get('admin', '/api/me')
    with pytest.raises(ValidationError):
        s.DepartmentSettingsInput.model_validate(_base_payload(me, offline_duties_ttl_hours=bad))
    h.command('admin', 'department.settings', _base_payload(me, offline_duties_ttl_hours=bad),
              me['department']['id'], me['organisation']['revision'], status=422)


@pytest.mark.parametrize('good', [0, 1, 24, 168])
def test_offline_duties_ttl_accepts_canonical_bounds(h, good):
    me = h.get('admin', '/api/me')
    parsed = s.DepartmentSettingsInput.model_validate(_base_payload(me, offline_duties_ttl_hours=good))
    assert parsed.offline_duties_ttl_hours == good


def test_offline_duties_ttl_is_isolated_per_department(h):
    me = h.get('admin', '/api/me')
    org, dept = me['organisation'], me['department']
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=org['id'], name='Other department (test)', weekend_days=[5, 6])
        db.add(other)
        db.flush()
        other_id = other.id
    saved = h.command('admin', 'department.settings', _base_payload(me, offline_duties_ttl_hours=6),
                      dept['id'], org['revision'])
    assert saved['department']['offline_duties_ttl_hours'] == 6
    h.command('admin', 'department.settings', _base_payload(me, offline_duties_ttl_hours=48),
              other_id, org['revision'], status=404)
    with transaction(h.app.state.engine) as db:
        other_row = db.get(m.Department, other_id)
        assert (other_row.display_settings or {}).get('offline_duties_ttl_hours') is None


@pytest.mark.parametrize('invalid', [True, -1, 169, '12', None])
def test_bad_stored_policy_does_not_enable_offline_copies(invalid):
    from apps.api.serialization import offline_duties_ttl_hours
    assert offline_duties_ttl_hours({'offline_duties_ttl_hours': invalid}) == 0
