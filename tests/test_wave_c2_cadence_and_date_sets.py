"""One calendar fact drives scheduling and policy checks on both database engines."""
from copy import deepcopy
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.accounting_calendars import resolve_rule_accounting_calendar
from packages.domain.conditions import active_rules, conditions_match
from packages.domain.quotas import applicable_policies
from .conftest import grant_branding_editor
from .test_accounting_calendars_migration import calendar
from .test_resources_calendars import update
from .test_rule_catalogue_guard import catalogue, line
from .test_series_reconciliation import template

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
    default = h.command('admin', CREATE, BASE)['record']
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


def test_rule_quota_windows_follow_named_calendar_and_keep_inline_compatibility(h):
    grant_branding_editor(h)
    default = h.command('admin', CREATE, BASE)['record']
    h.command('admin', CREATE, {**FIXED, 'department_id': h.seed['department_id'], 'effective_to': '2026-10-09'})
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'other_counts_per_period', 'reason': 'Count by period',
        'lines': [line(accounting_calendar_id=default['id'], starts_on='2026-10-04', numbers={'max': {'value': 2}},
                       settings={'block_quota': {'metric': 'duties'}})]})['record']
    quota = h.command('approver', 'policy.activate', {'reason': 'Review period count'},
                      proposal['id'], proposal['revision'])['record']
    workspace = h.workspace()
    snapshot = h.snapshot(workspace)
    assert quota['id'] in {row['id'] for row in snapshot['policies']}
    snapshot['policies'] = [quota]
    before = deepcopy(quota)
    windows = [p['definition']['rule'] for p in applicable_policies(snapshot)]
    assert [(r['starts_on'], r['ends_on']) for r in windows] == [
        ('2026-10-04', '2026-10-06'), ('2026-10-06', '2026-10-09'), ('2026-10-09', '2026-11-01')]
    assert quota == before
    later = {**snapshot, 'workspace': {**snapshot['workspace'], 'starts_on': '2027-11-01', 'ends_on': '2027-12-01'}}
    assert [(p['definition']['rule']['starts_on'], p['definition']['rule']['ends_on'])
            for p in applicable_policies(later)] == [('2027-11-01', '2027-12-01')]
    legacy = {'kind': 'block_quota', 'window_alignment': 'fixed', 'window_days': 4, 'window_anchor_on': '2026-10-02'}
    resolved = resolve_rule_accounting_calendar(legacy, None, h.seed['organisation_id'],
                                                h.seed['department_id'], date(2026, 10, 4))
    assert resolved.window_for_day('2026-10-04') == (date(2026, 10, 2), date(2026, 10, 6))
    with pytest.raises(ValueError, match='Unknown accounting calendar'):
        applicable_policies({**snapshot, 'accounting_calendars': {}})


def test_one_set_drives_expansion_and_both_rule_predicates(h):
    special = h.configure('date_sets', {'name': 'Special coverage', 'entries': [
        {'name': 'Event', 'first_day': '2026-10-04', 'last_day': '2026-10-04'}]})['record']
    override = {'date_set_id': special['id'], 'label': 'Event', 'windows': []}
    opening = h.configure('operating_calendars', {'name': 'Opening', 'starts_on': '2026-01-01',
        'definition': {'timezone': 'UTC', 'overrides': [override]}})['record']
    service = next(row for row in h.get('admin', '/api/catalogues')['services'] if row['id'] == h.seed['services'][0])
    update(h, 'services', service, calendar_id=opening['id'])
    series = template(h, days=(6, 0))
    workspace = h.workspace()
    expanded = h.command('coordinator', 'series.expand', {'workspace_id': workspace['id'], 'series_id': series['id']},
                         revision=workspace['revision'])['workspace']
    assert [row['occurrence_on'] for row in h.detail(expanded)['shifts']] == ['2026-10-05']
    data = h.snapshot(expanded)
    protection = catalogue('protected_time', line(exclude_date_set_ids=[special['id']], numbers={'apply': {}}))
    surge = catalogue('people_per_session', line(include_date_set_ids=[special['id']], numbers={'min': {'value': 2}}))
    for policy in (protection, surge):
        policy['department_id'] = h.seed['department_id']
        policy['definition'] = s.PolicyDefinition.model_validate(policy['definition']).model_dump(mode='json')
    data['policies'] = [protection, surge]
    before = deepcopy(data)
    copies = active_rules(data)
    assert len(copies) == 2
    for day, wanted in [('04', surge), ('05', protection)]:
        shift = {'start': f'2026-10-{day}T08:00:00Z'}
        assert [p['id'] for p in copies if conditions_match(
            data, p['definition']['scope']['conditions'], None, shift, None, None)] == [wanted['id']]
    assert data == before
    with pytest.raises(ValueError, match='Unknown date_set_id'):
        conditions_match({**data, 'date_sets': {}}, copies[0]['definition']['scope']['conditions'], None, shift, None, None)
    override['windows'] = [{'start_time': '00:00', 'end_time': '01:00'}]
    update(h, 'operating_calendars', opening, definition={**opening['definition'], 'overrides': [override]})
    created = h.command('coordinator', 'workspace.create', {'name': 'Reduced opening', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'series_ids': [series['id']]})['workspace']
    assert [row['occurrence_on'] for row in h.detail(created)['shifts']] == ['2026-10-05']
