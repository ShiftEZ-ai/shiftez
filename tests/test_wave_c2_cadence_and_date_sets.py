"""One calendar fact drives scheduling and policy checks on both database engines."""

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .conftest import grant_branding_editor
from .test_accounting_calendars_migration import calendar

pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)],
                                     indirect=True)
BASE = dict(slug='period', label='Default period', kind='calendar_month', timezone='UTC',
            week_start=0, planning_cadence='calendar_month', effective_from='2026-01-01')
FIXED = {**BASE, 'kind': 'fixed_cycle', 'planning_cadence': 'custom', 'cycle_days': 4,
         'anchor_on': '2026-10-02', 'effective_from': '2026-10-04'}
CREATE = 'accounting_calendar.create'
UPDATE = 'accounting_calendar.update'
PATH = '/api/accounting-calendars'


def test_effective_calendars_and_isolation(h):
    h.command('admin', CREATE, BASE, status=403)
    grant_branding_editor(h)
    h.command('admin', CREATE, BASE, target=m.uid(), status=422)
    h.command('admin', CREATE, BASE, revision=1, status=422)
    default = h.command('admin', CREATE, BASE)['record']
    with transaction(h.app.state.engine) as db:
        targets = db.scalars(select(m.AuditEvent.target_id).where(
            m.AuditEvent.department_id == h.seed['department_id'], m.AuditEvent.action == CREATE))
        assert targets.one() == default['id']
    local = {**FIXED, 'department_id': h.seed['department_id']}
    override = h.command('admin', CREATE, local)['record']
    h.command('admin', CREATE, local, status=409)
    h.command('staff', CREATE, local, status=403)
    h.get('staff', PATH, status=403)
    h.command('admin', CREATE, {**local, 'timezone': 'Invalid/Zone'}, status=422)
    for missing in ('anchor_on', 'cycle_days'):
        h.command('admin', CREATE, {**local, missing: None}, status=422)
    bounded = {**local, 'effective_to': '2026-11-01'}
    saved = h.command('admin', UPDATE, bounded, override['id'], override['revision'])['record']
    assert saved['revision'] == 2
    h.command('admin', UPDATE, bounded, override['id'], override['revision'], status=409)
    future = h.command('admin', CREATE, {**local, 'effective_from': '2026-11-01', 'cycle_days': 7})['record']
    for day, wanted in [('2026-10-03', default), ('2026-10-04', saved), ('2026-11-01', future)]:
        found = h.get('coordinator', f'{PATH}/effective?slug=period&day={day}')
        assert s.AccountingCalendarRecord.model_validate(found) == s.AccountingCalendarRecord.model_validate(wanted)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Organisation(name='Synthetic second organisation')
        db.add(other)
        db.flush()
        foreign = calendar(h.seed, organisation_id=other.id)
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
    assert {row['id'] for row in h.get('admin', PATH)} == {default['id'], saved['id'], future['id']}
    h.command('admin', UPDATE, BASE, foreign_id, 1, status=404)
    h.command('admin', CREATE, {**BASE, 'slug': 'other', 'payroll_calendar_id': foreign_id}, status=404)
    h.command('admin', CREATE, {**BASE, 'department_id': m.uid()}, status=404)


def test_drift_scoping(h):
    from apps.api.workspace_baselines import _refresh_drift_inputs

    # P1: _refresh_drift_inputs keeps org-wide and own-department calendars, excluding sibling departments.
    grant_branding_editor(h)
    org_cal = h.command('admin', CREATE, BASE)['record']
    own_cal = h.command('admin', CREATE, {**FIXED, 'department_id': h.seed['department_id']})['record']
    with transaction(h.app.state.engine, write=True) as db:
        sibling = m.Department(organisation_id=h.seed['organisation_id'], name='Drift sibling department')
        db.add(sibling)
        db.flush()
        sibling_cal = calendar(h.seed, organisation_id=h.seed['organisation_id'], department_id=sibling.id, slug='sibling-drift')
        db.add(sibling_cal)
        db.flush()
        sibling_cal_id = sibling_cal.id
    workspace = h.workspace()
    with transaction(h.app.state.engine) as db:
        ws_row = db.get(m.Workspace, workspace['id'])
        drift_inputs, _, _ = _refresh_drift_inputs(db, ws_row, h.seed['organisation_id'])
    loaded_ids = set(drift_inputs['accounting_calendars'])
    assert org_cal['id'] in loaded_ids
    assert own_cal['id'] in loaded_ids
    assert sibling_cal_id not in loaded_ids


def test_catalogue_preview_captures_accounting_calendars(h):
    grant_branding_editor(h)
    h.command('admin', CREATE, BASE)
    h.shift(h.workspace('Calendar preview rota'))
    category = h.get('admin', '/api/catalogues')['categories'][0]
    preview = h.client('admin').post('/api/catalogue/preview', json={
        'kind': 'catalogue.update', 'target_id': category['id'], 'expected_revision': category['revision'],
        'payload': {'catalogue': 'categories',
                    'value': {'name': category['name'], 'starts_on': category['starts_on'], 'ends_on': '2026-10-06'},
                    'reason': 'Preview with accounting calendar'},
    })
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body['preview'] is True and body['committed'] is False and body['contract'] == 'catalogue-impact-v1'
