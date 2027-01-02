"""One calendar fact drives scheduling and policy checks on both database engines."""
from copy import deepcopy
from datetime import date

import pytest
from sqlalchemy import select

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


def test_none_only_rule_line_admission_rejects_foreign_and_unknown_references(h):
    from types import SimpleNamespace

    from apps.api.errors import Problem
    from apps.api.services.policies import policy_references

    grant_branding_editor(h)
    own_cal = h.command('admin', CREATE, BASE)['record']
    own_set = h.configure('date_sets', {'name': 'Own dates', 'entries': [
        {'name': 'Day', 'first_day': '2026-10-04', 'last_day': '2026-10-04'}]})['record']
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name='Synthetic foreign organisation')
        db.add(other_org)
        db.flush()
        other_org_dept = m.Department(organisation_id=other_org.id, name='Synthetic foreign department')
        sibling_dept = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic sibling department')
        db.add_all([other_org_dept, sibling_dept])
        db.flush()
        foreign_set = m.DateSet(department_id=other_org_dept.id, name='Foreign dates', entries=[], active=True)
        sibling_set = m.DateSet(department_id=sibling_dept.id, name='Sibling dates', entries=[], active=True)
        foreign_cal = calendar(h.seed, organisation_id=other_org.id, slug='foreign')
        sibling_cal = calendar(h.seed, organisation_id=h.seed['organisation_id'], department_id=sibling_dept.id, slug='sibling')
        db.add_all([foreign_set, sibling_set, foreign_cal, sibling_cal])
        db.flush()
        foreign_set_id, sibling_set_id = foreign_set.id, sibling_set.id
        foreign_cal_id, sibling_cal_id = foreign_cal.id, sibling_cal.id
    unknown_id = m.uid()
    base_line = line(starts_on='2026-10-04', numbers={'max': {'value': 2}}, settings={'block_quota': {'metric': 'duties'}})

    def suppression(**extra):
        return line(starts_on='2026-10-04', numbers={'max': {'value': None}},
                    settings={'block_quota': {'metric': 'duties'}}, **extra)

    bad_kwargs = [
        {'include_date_set_ids': [foreign_set_id]},
        {'include_date_set_ids': [sibling_set_id]},
        {'include_date_set_ids': [unknown_id]},
        {'exclude_date_set_ids': [foreign_set_id]},
        {'exclude_date_set_ids': [sibling_set_id]},
        {'exclude_date_set_ids': [unknown_id]},
        {'accounting_calendar_id': foreign_cal_id},
        {'accounting_calendar_id': sibling_cal_id},
        {'accounting_calendar_id': unknown_id},
    ]

    # 1. rule.propose must reject cross-tenant/sibling/unknown references even on None-only or off lines.
    for kwargs in bad_kwargs:
        expected_status = 404 if 'accounting_calendar_id' in kwargs else (404, 422)
        h.command('coordinator', 'rule.propose', {
            'catalogue_id': 'other_counts_per_period', 'on': False, 'reason': 'Bad suppression reference',
            'lines': [suppression(**kwargs)]}, status=expected_status)
        h.command('coordinator', 'rule.propose', {
            'catalogue_id': 'other_counts_per_period', 'reason': 'Bad suppression reference',
            'lines': [base_line, suppression(**kwargs)]}, status=expected_status)

    # 2. policy_references on a CatalogueRule must reject the same None-only references.
    actor = SimpleNamespace(organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'],
                            identity_id=h.seed['identities']['coordinator'], roles={'coordinator'})
    with transaction(h.app.state.engine) as db:
        for kwargs in bad_kwargs:
            defn = s.PolicyDefinition.model_validate({
                'rule': {'kind': 'catalogue', 'id': 'other_counts_per_period',
                         'lines': [base_line, suppression(**kwargs)]}})
            with pytest.raises(Problem) as exc:
                policy_references(db, actor, defn)
            assert exc.value.status == 404
        ok_defn = s.PolicyDefinition.model_validate({
            'rule': {'kind': 'catalogue', 'id': 'other_counts_per_period',
                     'lines': [base_line, suppression(include_date_set_ids=[own_set['id']],
                                                      accounting_calendar_id=own_cal['id'])]}})
        policy_references(db, actor, ok_defn)

    # 3. SchedulingFact admission must reject cross-tenant/sibling/unknown references on None-only lines.
    person_id = h.seed['people'][0]
    for kwargs in bad_kwargs:
        h.command('coordinator', 'person.workload.propose', {
            'kind': 'workload', 'person_id': person_id, 'catalogue_id': 'workload_limit',
            'catalogue_version': 2, 'on': False,
            'reason': 'Bad personal suppression reference', 'line': suppression(**kwargs)}, status=404)

    # Control: valid own-tenant references succeed on None-only suppression lines.
    ok_rule = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'other_counts_per_period', 'reason': 'Valid suppression reference',
        'lines': [base_line, suppression(include_date_set_ids=[own_set['id']],
                                         exclude_date_set_ids=[own_set['id']],
                                         accounting_calendar_id=own_cal['id'])]})['record']
    assert ok_rule['status'] == 'proposed'
    ok_fact = h.command('coordinator', 'person.workload.propose', {
        'kind': 'workload', 'person_id': person_id, 'catalogue_id': 'workload_limit',
        'catalogue_version': 2, 'on': False,
        'reason': 'Valid personal suppression reference',
        'line': suppression(include_date_set_ids=[own_set['id']], accounting_calendar_id=own_cal['id'])})['fact']
    assert ok_fact['status'] == 'proposed'


def test_person_workload_rules_card_and_expanded_copies_with_named_calendar_quota(h):
    from packages.domain.rule_groups import expanded, expanded_copies

    grant_branding_editor(h)
    default = h.command('admin', CREATE, BASE)['record']
    override = h.command('admin', CREATE, {
        **FIXED, 'department_id': h.seed['department_id'], 'effective_to': '2026-10-09'})['record']
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'other_counts_per_period', 'reason': 'Named calendar quota',
        'lines': [line(accounting_calendar_id=default['id'], starts_on='2026-10-04',
                       numbers={'max': {'value': 2}}, settings={'block_quota': {'metric': 'duties'}})]})['record']
    quota = h.command('approver', 'policy.activate', {'reason': 'Approve named calendar quota'},
                      proposal['id'], proposal['revision'])['record']
    person_id = h.seed['people'][0]

    workload = h.get('coordinator', f'/api/people/{person_id}/workload?on=2026-10-05')
    assert workload['person_id'] == person_id
    assert any(quota['id'] in {row['policy_id'] for row in period['quotas']} for period in workload['periods'])

    card = h.get('coordinator', f'/api/people/{person_id}/card')
    assert card['person']['id'] == person_id

    applies_day = h.get('coordinator', f'/api/policies/applies?person_id={person_id}&day=2026-10-05')
    assert quota['id'] in {row['policy_id'] for row in applies_day['rules'] if row['applies']}

    applies_week = h.get('coordinator', f'/api/policies/applies?person_id={person_id}&day=2026-10-05&days=7')
    assert len(applies_week['days']) == 7
    assert any(quota['id'] in {row['policy_id'] for row in day['lines'] if row['state'] == 'holds'}
               for day in applies_week['days'])

    calendars = {default['id']: default, override['id']: override}
    copies = active_rules([quota])
    by_copies = expanded_copies(copies, accounting_calendars=calendars, organisation_id=h.seed['organisation_id'])
    by_policies = expanded([quota], accounting_calendars=calendars, organisation_id=h.seed['organisation_id'])
    assert by_copies == by_policies
    windows = [span for spans in by_copies.values() for span in spans]
    assert ('2026-10-04', '2026-10-06') in windows
    assert ('2026-10-06', '2026-10-09') in windows
    assert ('2026-10-09', '2026-11-01') in windows


def test_safety_date_sets_recheck_strictest_merge(h):
    from apps.api.workspace_baselines import _strictest_policy
    from packages.domain.conditions import safety_scope_uses_changes

    ds_a, ds_b, ds_other = m.uid(), m.uid(), m.uid()
    include_line = line(include_date_set_ids=[ds_a], numbers={'min': {'value': 10}})
    exclude_line = line(exclude_date_set_ids=[ds_a], numbers={'min': {'value': 12}})
    safety_def = {
        'rule': {
            'kind': 'catalogue', 'id': 'rest_between_duties', 'catalogue_version': 1, 'on': True,
            'lines': [include_line, {**exclude_line, 'exclude_date_set_ids': [ds_b]}],
        }
    }
    assert safety_scope_uses_changes(safety_def, {'date_sets': {ds_a}}) is True
    assert safety_scope_uses_changes(safety_def, {'date_sets': {ds_b}}) is True
    assert safety_scope_uses_changes(safety_def, {'date_sets': {ds_other}}) is False

    frozen = {
        'id': m.uid(), 'revision': 1, 'status': 'active', 'active': True,
        'definition': {
            'rule': {
                'kind': 'catalogue', 'id': 'rest_between_duties', 'catalogue_version': 1, 'on': True,
                'lines': [deepcopy(include_line), deepcopy(exclude_line)],
            }
        },
    }
    live = deepcopy(frozen)
    live['revision'] = 2
    live['definition']['rule']['lines'][0]['numbers']['min']['value'] = 8   # looser than 10 -> keep 10
    live['definition']['rule']['lines'][1]['numbers']['min']['value'] = 14  # stricter than 12 -> tighten to 14
    merged = _strictest_policy(frozen, live, 'catalogue')
    assert len(merged) == 1
    merged_lines = merged[0]['definition']['rule']['lines']
    assert merged_lines[0]['include_date_set_ids'] == [ds_a]
    assert merged_lines[0]['numbers']['min']['value'] == 10
    assert merged_lines[1]['exclude_date_set_ids'] == [ds_a]
    assert merged_lines[1]['numbers']['min']['value'] == 14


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


@pytest.mark.parametrize('with_quota', [False, True])
def test_catalogue_preview_captures_accounting_calendars(h, with_quota):
    grant_branding_editor(h)
    default = h.command('admin', CREATE, BASE)['record']
    if with_quota:
        proposal = h.command('coordinator', 'rule.propose', {
            'catalogue_id': 'other_counts_per_period', 'reason': 'Preview with accounting calendar',
            'lines': [line(accounting_calendar_id=default['id'], starts_on='2026-10-04',
                           numbers={'max': {'value': 2}}, settings={'block_quota': {'metric': 'duties'}})]})['record']
        h.command('approver', 'policy.activate', {'reason': 'Approve preview quota'},
                  proposal['id'], proposal['revision'])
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
