"""Department conversion decisions bind a complete preview, with additive lifecycle evidence."""
import copy
import json
import uuid
import pytest

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot
from packages.contracts.rule_catalogue import catalogue_counts
from packages.domain.conditions import active_rules
from packages.domain.rule_lines import SCORING_DEFAULT_SOURCE
from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT


@pytest.mark.parametrize('placement', ['rule_settings', 'line_settings'])
def test_spread_evenly_proposal_with_tags_evaluates_and_generates(h, placement):
    assert_spread_proposal_evaluates_and_generates(h, placement, 'session')


@pytest.mark.parametrize('placement', ['rule_settings', 'line_settings'])
def test_calendar_week_spread_proposal_with_tags_evaluates_and_generates(h, placement):
    assert_spread_proposal_evaluates_and_generates(h, placement, 'calendar_week')


def assert_spread_proposal_evaluates_and_generates(h, placement, within):
    from packages.domain import cp_sat, generation
    from packages.domain.validation import evaluate

    workspace = h.workspace()
    h.shift(workspace, people=[])
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              change['id'], change['revision'])
    h.configure('tags', {'name': 'Synthetic team', 'labels': ['people']})
    settings = {'spread_evenly': {'holder': 'supervisors', 'within': within, 'mode': 'levelled'}}
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'spread_evenly', 'catalogue_version': 2,
        'settings': settings if placement == 'rule_settings' else {},
        'lines': [{'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 1, 'level': 'mandatory'}},
                   'settings': settings if placement == 'line_settings' else {}}],
        'reason': 'Keep supervision evenly distributed'})['record']
    stored = proposal['definition']['rule']
    if placement == 'line_settings':
        stored = stored['lines'][0]
    assert stored['settings']['spread_evenly']['within'] == within
    active = h.command('approver', 'policy.activate', {'reason': 'Independent spread review'},
                       proposal['id'], proposal['revision'])['record']
    data = h.snapshot(workspace)
    [spread] = [p for p in active_rules(data['policies'], context=data) if p['id'] == active['id']]
    assert spread['definition']['rule']['within'] == within
    original = copy.deepcopy(data)
    assert isinstance(evaluate(data)['valid'], bool)
    assert data == original
    solved = cp_sat.generate(data, 5, 1, deterministic=True)
    assert solved['status'] == 'candidate_feasible', solved
    assert solved['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, solved
    assert data == original
    greedy = generation.generate(data, time_budget_seconds=5)
    assert greedy['status'] == 'candidate_feasible', greedy
    assert data == original


@pytest.mark.parametrize('measure,period,dated', [
    ('session_units', {'kind': 'calendar_month'}, True),
    ('scheduled_hours', {'kind': 'rolling', 'days': 7}, False),
    ('duties', {'kind': 'calendar_week'}, False),
])
def test_typed_workload_check_dates_only_resolved_quota_lines(h, measure, period, dated):
    line_id = str(uuid.uuid4())
    response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={
        'catalogue_version': 2, 'lines': [{'id': line_id, 'measure': measure, 'period': period,
                                         'numbers': {'max': {'value': 5, 'level': 'mandatory'}}}]})
    assert response.status_code == 200, response.text
    found = response.json()
    assert found['issues'] == []
    if dated:
        start, end = found['dated'][line_id]
        assert start and end is None
    else:
        assert found['dated'] == {}


def test_workload_line_proration_settings_validate_and_survive_readback(h):
    line = {'id': str(uuid.uuid4()), 'measure': 'duties', 'period': {'kind': 'calendar_week'},
            'numbers': {'min': {'value': 2, 'level': 'mandatory'}}}
    for value in ([], [0, 0], [7], [True], ['1']):
        response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={
            'catalogue_version': 2, 'lines': [{**line, 'settings': {'block_quota': {'proration_weekdays': value}}}]})
        assert response.status_code == 200, response.text
        assert any('proration_weekdays' in issue['field'] for issue in response.json()['issues'])
    saved = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'lines': [{**line, 'settings': {'block_quota': {'proration_weekdays': [3, 0],
                                                       'proration_basis': 'eligible_duty_days'}}}],
        'reason': 'Align the minimum with scheduled duties'})['record']
    shown = next(row for row in h.get('coordinator', '/api/policies?status=proposed')['policies']
                 if row['id'] == saved['id'])
    [stored] = shown['definition']['rule']['lines']
    settings = stored['settings']['block_quota']
    assert settings['proration_weekdays'] == [0, 3]
    assert settings['proration_basis'] == 'eligible_duty_days'
    declined = h.command('coordinator', 'policy.decline', {'reason': 'Withdraw proposal with Undo'},
                         saved['id'], saved['revision'])['record']
    assert declined['status'] == 'retired'
    assert declined['definition']['rule']['lines'] == [stored]
    history = h.get('auditor', '/api/rules/catalogue/workload_limit/history?version=2')['policies']
    record = next(row for row in history if row['id'] == saved['id'])
    assert record['definition']['rule']['lines'] == [stored]
    restored = h.command('coordinator', 'policy.restore_proposal', {'reason': 'Undo the withdrawal'},
                         declined['id'], declined['revision'])['record']
    assert restored['status'] == 'proposed'
    assert restored['definition']['rule']['lines'] == [stored]


def test_history_can_read_effective_converted_sources_without_renaming_evidence(h):
    source = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    history = h.get('auditor', '/api/policies?status=retired&effective=true')
    stored = next(p for p in history['policies'] if p['id'] == source['id'])
    assert stored['status'] == 'retired'
    effective = history['effective'][source['id']]
    assert effective['id'] == source['id'] and effective['status'] == 'active'
    assert effective['definition']['rule'] == source['definition']['rule']
    path = '/api/policies?effective=true&policy_id=' + source['id']
    assert h.get('auditor', path) == {**history, 'policies': [stored], 'effective': {source['id']: effective}}
    empty = {**history, 'policies': [], 'effective': {}}
    assert h.get('auditor', path + '&offset=1') == {**empty, 'offset': 1}
    assert h.get('auditor', path + '&status=active') == empty
    assert h.get('auditor', '/api/policies?effective=true&policy_id=fact-1') == empty
    h.get('staff', path, status=403)
    assert 'effective' not in h.get('auditor', '/api/policies?status=retired')
    h.get('staff', '/api/policies?status=retired&effective=true', status=403)


def test_policy_filter_preserves_status_and_selects_before_paging(h):
    from .test_rule_templates import propose

    active = h.policy({'kind': 'min_rest', 'hours': 10})
    proposals = [propose(h, {'kind': 'min_rest', 'hours': n}) for n in (11, 12)]
    for status, policy in [('active', active), ('proposed', max(proposals, key=lambda p: p['id']))]:
        path = '/api/policies?status=' + status
        page = h.get('auditor', path)
        expected = next(p for p in page['policies'] if p['id'] == policy['id'])
        assert h.get('auditor', path + '&limit=1&policy_id=' + policy['id']) == {
            'policies': [expected], 'offset': 0, 'limit': 1, 'has_more': False}
        assert not h.get('auditor', '/api/policies?policy_id=' + policy['id'])['policies']


def preview(h, proof=True):
    return h.get('coordinator', '/api/rules/catalogue/migration?version=2&proof=' + str(proof).lower())


def proposed(h):
    plan = preview(h)
    assert not plan['blocked'] and plan['proof']['identical'], (plan['blocked'], plan['proof'])
    return h.command('coordinator', 'rule.migrate_to_catalogue', {
        'version': 2, 'plan_hash': plan['plan_hash'], 'reason': 'Review the whole department conversion'})['record']


def captured_snapshot(h, workspace):
    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, workspace['id']), mandatory_rules=False)


def test_one_proposal_keeps_sources_then_atomically_activates_and_undoes(h):
    source = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    w = h.workspace()
    h.shift(w)
    before = captured_snapshot(h, w)
    plan = preview(h)
    assert plan['proof']['identical'], plan['proof']
    change = proposed(h)
    summary = h.get('approver', '/api/rules/catalogue/conversions')['records'][0]
    assert summary['id'] == change['id'] and 'plan' not in summary and 'proof' not in summary
    assert h.get('auditor', '/api/rules/catalogue/conversions/' + change['id'])['record'] == change
    h.get('staff', '/api/rules/catalogue/conversions/' + change['id'], status=403)
    assert captured_snapshot(h, w)['policies'] == before['policies']
    h.command('coordinator', 'rule.catalogue.activate', {'reason': 'Cannot decide own proposal'},
              change['id'], change['revision'], status=403)
    active = h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent full review'},
                       change['id'], change['revision'])['record']
    after = captured_snapshot(h, w)
    from packages.domain.rule_lines import V2_RESOLVED_GUARDS

    def effective(data):
        rows = [{k: v for k, v in p.items() if k not in V2_RESOLVED_GUARDS}
                for p in active_rules(data['policies'], context=data)]
        return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))
    assert effective(before) == effective(after)
    with transaction(h.app.state.engine) as db:
        old = db.get(m.Policy, source['id'])
        assert old.status == 'retired' and old.definition == source['definition']
        assert len(list(db.scalars(select(m.CatalogueConversion)))) == 1
        assert list(db.scalars(select(m.RuleSourceBinding)))
    undone = h.command('approver', 'rule.catalogue.undo', {'reason': 'Restore predecessor representation'},
                       active['id'], active['revision'])['record']
    assert undone['status'] == 'retired'
    assert h.get('approver', '/api/rules/catalogue/conversions')['records'] == []
    assert h.get('auditor', '/api/rules/catalogue/conversions?include_history=true')['records'][0]['id'] == change['id']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, source['id']).status == 'active'
        assert list(db.scalars(select(m.RuleSourceBinding)))
        maintenance_id = db.scalar(select(m.Identity.id).where(
            m.Identity.issuer == MAINTENANCE_ISSUER, m.Identity.subject == MAINTENANCE_SUBJECT))
        assert maintenance_id
        retired_destinations = {p.id for p in db.scalars(select(m.Policy).where(m.Policy.kind == 'catalogue'))
            if not (p.source == SCORING_DEFAULT_SOURCE and p.created_by == maintenance_id == p.approved_by)}
        original_sources = {binding['source_policy_id'] for binding in active['plan']['bindings']}
        assert retired_destinations and original_sources
        assert all(db.get(m.Policy, ident).status == 'retired' for ident in retired_destinations)
        assert all(db.get(m.Policy, ident).status == 'active' for ident in original_sources)
    again = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Review a fresh conversion after rollback'}, again['id'], again['revision'])
    with transaction(h.app.state.engine) as db:
        assert {p.id for p in db.scalars(select(m.Policy).where(m.Policy.kind == 'catalogue', m.Policy.status == 'active'))}.isdisjoint(retired_destinations)
        assert all(db.get(m.Policy, ident).status == 'retired' for ident in retired_destinations)


def test_stale_inputs_decline_and_idempotency(h):
    h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    plan = preview(h)
    payload = {'version': 2, 'plan_hash': plan['plan_hash'], 'reason': 'One department review'}
    first = h.command('coordinator', 'rule.migrate_to_catalogue', payload, key='catalogue-v2-one-review')
    assert h.command('coordinator', 'rule.migrate_to_catalogue', payload, key='catalogue-v2-one-review') == first
    h.command('coordinator', 'rule.migrate_to_catalogue', payload, status=409)
    change = first['record']
    h.workspace('A new input invalidates the exact proof')
    refused = h.command('approver', 'rule.catalogue.activate', {'reason': 'Stale review'},
                        change['id'], change['revision'], status=409)
    assert refused['error']['code'] == 'STALE_INPUTS'
    declined = h.command('approver', 'rule.catalogue.decline', {'reason': 'Preview changed sources again'},
                         change['id'], change['revision'])['record']
    assert declined['status'] == 'declined'


def test_alternate_login_of_proposer_cannot_approve(h):
    h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    change = proposed(h)
    with transaction(h.app.state.engine, write=True) as db:
        for role in ('coordinator', 'approver'):
            db.get(m.Identity, h.seed['identities'][role]).person_id = h.seed['people'][0]
    denied = h.command('approver', 'rule.catalogue.activate', {'reason': 'Same person another login'},
                       change['id'], change['revision'], status=403)
    assert denied['error']['code'] == 'SELF_APPROVAL'


def test_v2_authorable_metadata_and_expiry_filter(h):
    page = h.get('auditor', '/api/rules/catalogue?version=2')
    assert page['catalogue_counts'] == {**catalogue_counts(), 'in_force': 1,
                                       'lines': len(page['entries'][0]['rule']['definition']['rule']['lines'])}
    assert page['catalogue_counts']['authorable'] == len(page['authorable_entries']) == catalogue_counts()['authorable']
    assert [entry['id'] for entry in page['entries']] == ['fair_share']
    assert all(e['id'] not in {'overtime_offers', 'duties_per_month', 'keep_off'} for e in page['authorable_entries'])
    h.get('staff', '/api/rules/catalogue/migration?version=2', status=403)


def test_v2_migration_preview_exposes_source_census_and_retained_audit_refs(h):
    source = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    plan = h.get('coordinator', '/api/rules/catalogue/migration?version=2&proof=false&details=true')
    row = next(item for item in plan['census']['sources'] if item['source_policy_id'] == source['id'])
    assert row['source_revision'] == source['revision']
    assert row['source_hash'] and row['audit_refs']['definition_history_ids']
    line = next(item for item in plan['census']['lines'] if item['source_policy_id'] == source['id'])
    assert line['source_line_id'] in row['line_ids'] and line['line_hash']
    assert plan['catalogue_counts'] == catalogue_counts()


def test_v2_current_projection_uses_selected_day_and_keeps_history(h):
    import uuid
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Review the seeded department conversion'},
        conversion['id'], conversion['revision'])
    rule = h.command('coordinator', 'rule.propose', {'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'lines': [{'id': str(uuid.uuid4()), 'measure': 'duties', 'period': {'kind': 'calendar_week'},
                   'ends_on': '2026-10-10', 'numbers': {'max': {'value': 3}}}],
        'reason': 'Synthetic dated workload limit'})['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent dated review'}, rule['id'], rule['revision'])
    current = h.get('auditor', '/api/rules/catalogue?version=2&day=2026-10-09')
    assert {entry['id'] for entry in current['entries']} == {'fair_share', 'workload_limit'}
    assert current['day'] == '2026-10-09'
    workload = next(entry for entry in current['entries'] if entry['id'] == 'workload_limit')
    assert workload['rule']['definition']['rule']['lines'][0]['measure'] == 'duties'
    assert [entry['id'] for entry in h.get('auditor', '/api/rules/catalogue?version=2&day=2026-10-10')['entries']] == ['fair_share']
    retained = h.get('auditor', '/api/rules/catalogue?version=2&day=2026-10-10&include_hidden=true')
    assert next(e for e in retained['entries'] if e['id'] == 'workload_limit')['rule']['definition']['rule']['lines']


def test_disabled_and_historical_sources_are_not_retired_by_conversion(h):
    source = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    old = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'day'})
    h.command('approver', 'policy.retire', {'reason': 'Ended original'}, old['id'], old['revision'])
    with transaction(h.app.state.engine) as db:
        retained = copy.deepcopy(db.get(m.Policy, old['id']).definition)
        revision = db.get(m.Policy, old['id']).revision
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent review'}, change['id'], change['revision'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, source['id']).status == 'retired'
        assert db.get(m.Policy, old['id']).definition == retained and db.get(m.Policy, old['id']).revision == revision
        bound = set(db.scalars(select(m.RuleSourceBinding.source_policy_id).where(
            m.RuleSourceBinding.migration_proposal_id == change['id'])))
        assert source['id'] in bound and old['id'] not in bound

    # A mixed page expands bindings, but the ordinary retired rule alone takes the unbound projection.
    path = '/api/policies?status=retired&effective=true'
    history = h.get('auditor', path)
    originals = {p['id']: p for p in history['policies']}
    for ident, status in ((source['id'], 'active'), (old['id'], 'retired')):
        original, effective = originals[ident], history['effective'][ident]
        assert original['status'] == 'retired' and original['approved_by_name']
        assert effective['id'] == ident and effective['status'] == status
        assert h.get('auditor', path + '&policy_id=' + ident) == {
            **history, 'policies': [original], 'effective': {ident: effective}}


def test_converted_source_still_accepts_exception_and_rota_adjustment(h):
    source = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, exception=True)
    w = h.workspace()
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent review'}, change['id'], change['revision'])
    denied = h.command('approver', 'policy.restore', {'reason': 'Do not reactivate a converted predecessor'},
                       source['id'], source['revision'] + 1, status=409)
    assert denied['error']['code'] == 'WORKFLOW_STATE'
    exc = h.command('coordinator', 'exception.create', {'policy_id': source['id'], 'person_id': h.seed['people'][0],
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'reason': 'Explicit converted rule exception'})['record']
    assert exc['policy_revision'] == source['revision']
    h.command('approver', 'exception.approve', {'reason': 'Independent exception review'}, exc['id'], exc['revision'])
    adjusted = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': source['id'], 'mode': 'set',
        'amount': 2, 'reason': 'Reviewed rota workload adjustment'}, w['id'], w['revision'])['workspace']
    assert adjusted['rule_adjustments'][0]['policy_revision'] == source['revision']
    assert any(p['id'] == source['id'] and p['definition']['rule']['maximum'] == 2
               for p in active_rules(h.snapshot(adjusted)))


def test_converted_person_target_override_preserves_source_revision(h):
    source = h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'target', 'amount': 3,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'prorate_department_days': True},
        {'person_id': h.seed['people'][0]}, severity='advisory')
    w = h.workspace()
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent review'}, change['id'], change['revision'])
    adjusted = h.command('coordinator', 'workspace.target_override', {'policy_id': source['id'],
        'person_id': h.seed['people'][0], 'amount': 2, 'reason': 'Reviewed rota target'}, w['id'], w['revision'])['workspace']
    assert adjusted['target_overrides'][0]['policy_revision'] == source['revision']
    report = h.lifecycle(adjusted, 'validate')['workspace']['validation']['quota_report']
    assert any(row['policy_id'] == source['id'] and row['amount'] == 2 for row in report['rows'])
    workload = h.get('coordinator', f"/api/people/{h.seed['people'][0]}/workload?on=2026-10-06&workspace_id={adjusted['id']}")
    period = next(p for p in workload['periods'] if p['key'] == 'this_rota')
    assert any(row['policy_id'] == source['id'] and row['amount'] == 2 for row in period['quotas'])


def test_entry_authoring_cannot_bypass_department_conversion_or_downgrade_it(h):
    source = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    payload = {'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'lines': [], 'reason': 'No partial conversion'}
    assert h.command('coordinator', 'rule.propose', payload, status=409)['error']['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent department review'}, change['id'], change['revision'])
    assert h.command('coordinator', 'rule.propose', {**payload, 'catalogue_id': 'duties_per_week', 'catalogue_version': 1},
                     status=409)['error']['code'] == 'USE_CATALOGUE_V2'
    assert h.command('coordinator', 'policy.create', {k: source[k] for k in ('name', 'owner', 'source', 'starts_on', 'definition')},
                     status=409)['error']['code'] == 'USE_CATALOGUE_V2'


def test_converted_destination_preview_reports_impact_by_original_source_id(h):
    source = h.policy({'kind': 'max_duties', 'maximum': 9, 'window': 'week'})
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent department review'}, change['id'], change['revision'])
    w = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[h.seed['people'][0]])
    current = h.get('coordinator', '/api/rules/catalogue/workload_limit/detail?version=2')['entry']['rule']
    lines = copy.deepcopy(current['definition']['rule']['lines'])
    lines[0]['numbers']['max']['value'] = 1
    changed = h.command('coordinator', 'rule.propose', {'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'expected_policy_id': current['id'], 'expected_revision': current['revision'], 'lines': lines,
        'reason': 'Reviewed tighter shared limit'})['record']
    result = h.get('approver', f"/api/policies/{changed['id']}/impact")
    assert any(f['rule_id'] == source['id'] for impact in result['impact'] for f in impact['findings'])
    result = h.command('approver', 'policy.activate', {'reason': 'Independent tighter limit review'}, changed['id'], changed['revision'])
    assert result['record']['status'] == 'active' and result['impact'] == []


def test_conversion_undo_preserves_later_native_target_goal_reference(h):
    import uuid
    from tests.test_scheduling_facts_api import decide
    source = h.policy({'kind': 'balance_goal', 'metric': 'hours', 'aim': 'target', 'amount': 10}, severity='advisory')
    change = proposed(h)
    active = h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent department review'}, change['id'], change['revision'])['record']
    target = h.command('coordinator', 'person.workload.propose', {'kind': 'target', 'person_id': h.seed['people'][0],
        'catalogue_id': 'fair_share', 'goal_ref': {'policy_id': source['id'], 'revision': source['revision']},
        'line': {'id': str(uuid.uuid4()), 'numbers': {'target': {'value': 7, 'level': 'medium'}},
                 'settings': {'balance_goal': {'metric': 'hours', 'aim': 'target'}}},
        'reason': 'A later personal amount uses the retained source goal'})['fact']
    decide(h, target)
    assert h.command('approver', 'rule.catalogue.undo', {'reason': 'Would stale the personal goal reference'},
        active['id'], active['revision'], status=409)['error']['code'] == 'GOAL_HAS_PERSONAL_TARGETS'
    assert h.get('coordinator', f"/api/rules/catalogue/conversions/{active['id']}")['record']['status'] == 'active'


@pytest.mark.postgres
def test_postgres_atomic_activation_undo_and_retained_evidence(pg):
    test_one_proposal_keeps_sources_then_atomically_activates_and_undoes(pg)


@pytest.mark.postgres
def test_postgres_stale_proof_and_single_proposal(pg):
    test_stale_inputs_decline_and_idempotency(pg)


@pytest.mark.parametrize('mixed', [False, True])
def test_active_common_entry_preserves_its_approved_catalogue_version(h, mixed):
    from .test_rule_catalogue_api import approve, entry, propose
    line = {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 5, 'level': 'mandatory'}}}
    current = approve(h, propose(h, 'days_in_a_row', [line], catalogue_version=2)['record'])
    if mixed:
        h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
        assert h.get('coordinator', '/api/me')['catalogue_version'] == 1
        assert entry(h, 'days_in_a_row')['catalogue_version'] == 2
    args = {'policy_id': current['id'], 'revision': current['revision']}
    line['numbers']['max']['value'] = 4
    denied = propose(h, 'days_in_a_row', [line], **args, catalogue_version=1, status=409)
    assert denied['error']['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    assert entry(h, 'days_in_a_row')['rule']['id'] == current['id']
    pending = propose(h, 'days_in_a_row', [line], **args)['record']
    assert pending['definition']['rule']['catalogue_version'] == 2
    approved = approve(h, pending)
    assert approved['definition']['rule']['catalogue_version'] == 2
    if mixed:
        legacy = approve(h, propose(h, 'duties_per_week', [line], catalogue_version=1)['record'])
        assert entry(h, 'duties_per_week')['rule']['id'] == legacy['id']
        updated = approve(h, propose(h, 'duties_per_week', [line], policy_id=legacy['id'],
                                      revision=legacy['revision'])['record'])
        assert updated['definition']['rule'].get('catalogue_version', 1) == 1


def test_mixed_department_reviews_native_lines_without_converting(h):
    from .test_rule_catalogue_api import approve, entry, propose
    allocation = {'id': str(uuid.uuid4()), 'numbers': {'session_priority': {'value': 10, 'level': 'medium'}},
                  'settings': {'allocation_preference': {'trainee_place': 1}}}
    original = approve(h, propose(h, 'allocation_order', [allocation], catalogue_version=2)['record'])
    legacy = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    w = h.workspace()
    protection = h.policy({'kind': 'restriction'}, workspace_id=w['id'])
    assert h.get('coordinator', '/api/me')['catalogue_version'] == 1
    spread = {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 0, 'level': 'mandatory'}},
              'settings': {'spread_evenly': {'within': 'calendar_week'}}}
    assert preview(h, proof=False)['blocked']
    # The mixed department cannot author arbitrary v2 entries while conversion is blocked.
    denied = propose(h, 'workload_limit', [], catalogue_version=2, status=409)
    assert denied['error']['code'] == 'DEPARTMENT_CONVERSION_REQUIRED'
    assert entry(h, 'spread_evenly')['catalogue_version'] == 2
    h.command('staff', 'rule.propose', {'catalogue_id': 'spread_evenly', 'catalogue_version': 2,
        'lines': [spread], 'reason': 'Separate authority required'}, status=403)
    pending = propose(h, 'spread_evenly', [spread], catalogue_version=2)['record']
    propose(h, 'spread_evenly', [spread], catalogue_version=2, status=409)
    h.command('coordinator', 'policy.activate', {'reason': 'Same proposer'}, pending['id'], pending['revision'], status=403)
    assert entry(h, 'spread_evenly')['proposed']['id'] == pending['id']
    denied = h.command('approver', 'policy.activate', {'reason': 'Cannot displace the existing order',
        'replaces_ids': [original['id']]}, pending['id'], pending['revision'], status=409)
    assert denied['error']['code'] == 'REPLACEMENT_KIND'
    approved = approve(h, pending)
    assert entry(h, 'spread_evenly')['rule']['id'] == approved['id']
    assert entry(h, 'allocation_order')['catalogue_version'] == 2
    assert entry(h, 'allocation_order')['rule']['id'] == original['id']
    assert h.get('coordinator', '/api/me')['catalogue_version'] == 1
    before = original['definition']['rule']
    args = {'policy_id': original['id'], 'revision': original['revision']}
    propose(h, 'allocation_order', [allocation], **args, catalogue_version=1, status=409)
    changed = copy.deepcopy(before['lines'])
    changed[0]['settings']['allocation_preference']['trainee_place'] = 2
    next_rule = approve(h, propose(h, 'allocation_order', changed, **args, catalogue_version=2)['record'])
    assert next_rule['definition']['merged_ids'] == [original['id']]
    assert entry(h, 'allocation_order')['rule']['definition']['rule']['lines'][0]['settings'] == changed[0]['settings']
    assert propose(h, 'allocation_order', changed, **args, catalogue_version=2, status=409)['error']['code'] == 'STALE_REVISION'
    restored = h.command('approver', 'policy.retire', {'reason': 'Undo the reviewed change'},
                         next_rule['id'], next_rule['revision'])
    assert restored['restored_ids'] == [original['id']]
    assert entry(h, 'allocation_order')['rule']['definition']['rule'] == before
    assert preview(h, proof=False)['blocked']
    with transaction(h.app.state.engine) as db:
        for source in (legacy, protection, approved):
            row = db.get(m.Policy, source['id'])
            assert (row.status, row.revision, row.definition) == ('active', source['revision'], source['definition'])
    current = entry(h, 'allocation_order')['rule']
    stale = propose(h, 'allocation_order', changed, policy_id=current['id'], revision=current['revision'],
                    catalogue_version=2)['record']
    h.command('approver', 'policy.retire', {'reason': 'Original retired during review'}, current['id'], current['revision'])
    denied = h.command('approver', 'policy.activate', {'reason': 'Cannot revive an obsolete proposal'},
                       stale['id'], stale['revision'], status=409)
    assert denied['error']['code'] == 'STALE_REVISION'


def test_legacy_allocation_order_cannot_be_replaced_by_a_native_entry(h):
    from .test_rule_catalogue_api import approve, entry, propose
    line = {'id': str(uuid.uuid4()), 'numbers': {'session_priority': {'value': 10, 'level': 'medium'}}}
    legacy = approve(h, propose(h, 'allocation_order', [line],
                                settings={'allocation_preference': {'priority': 0}})['record'])
    assert entry(h, 'allocation_order')['catalogue_version'] == 1
    assert not preview(h, proof=False)['blocked']
    propose(h, 'spread_evenly', [{'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 1}}}],
            catalogue_version=2, status=409)
    propose(h, 'allocation_order', [line], policy_id=legacy['id'], revision=legacy['revision'],
            catalogue_version=2, status=409)
    assert entry(h, 'allocation_order')['rule']['id'] == legacy['id']


def test_rota_spread_review_is_local_and_publication_is_unchanged(h, monkeypatch):
    from packages.contracts import schemas
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', True)
    h.publish(h.shift(h.workspace('Published'))['workspace'])
    w = h.workspace('Selected rota', '2026-10-11', '2026-10-18')
    other = h.workspace('Another draft', w['starts_on'], w['ends_on'])

    def unchanged_records():
        with transaction(h.app.state.engine) as db:
            publication = db.scalar(select(m.Publication))
            draft = db.get(m.Workspace, other['id'])
            return publication.snapshot, publication.validation, publication.fingerprint, draft.revision, draft.rule_adjustments

    before = unchanged_records()
    payload = {'name': 'Weekly spread', 'owner': 'Coordinator', 'source': 'Reviewed rota adjustment',
               'starts_on': w['starts_on'], 'ends_on': w['ends_on'],
               'definition': {'workspace_id': w['id'], 'scope': {'weekdays': [1, 3]}, 'severity': 'advisory',
                              'strength': 'high', 'rule': {'kind': 'spread_evenly', 'maximum_gap': 0},
                              'per_person': [{'person_id': h.seed['people'][0], 'amount': 2,
                                  'settings': {'holder': 'supervisors', 'within': 'calendar_week', 'mode': 'maximum_gap'}}],
                              'listed_only': True}}
    check = h.client('coordinator').post('/api/policies/check', json={'definition': payload['definition']})
    assert check.status_code == 200 and check.json()['compatible']
    pending = h.command('coordinator', 'policy.create', payload)['record']
    from .test_rule_catalogue_api import approve
    rule = approve(h, pending)
    [resolved] = [p for p in active_rules(h.snapshot(w)) if p['id'] == rule['id']]
    assert resolved['definition']['rule'] == {'kind': 'spread_evenly', 'holder': 'supervisors',
        'within': 'calendar_week', 'mode': 'maximum_gap', 'maximum_gap': 2}
    assert resolved['definition']['scope']['weekdays'] == [1, 3]
    assert resolved['definition']['severity'] == 'advisory' and resolved['definition']['strength'] == 'high'
    assert not any(p['id'] == rule['id'] for p in active_rules(h.snapshot(other)))
    assert unchanged_records() == before


def test_pending_native_rule_stays_reviewable_and_starts_if_last_native_rule_retires(h):
    from .governance_support import retire_rule
    from .test_rule_catalogue_api import approve, entry, propose
    order = approve(h, propose(h, 'allocation_order', [], catalogue_version=2, on=False)['record'])
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    pending = propose(h, 'spread_evenly', [{'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 1}}}],
                      catalogue_version=2)['record']
    h.command('approver', 'policy.retire', {'reason': 'Remove last native rule'}, order['id'], order['revision'])
    assert entry(h, 'spread_evenly')['proposed']['id'] == pending['id']
    # A waiting rule blocks the conversion as much as an active one, so approving it takes nothing away.
    assert [row['reason_code'] for row in preview(h, proof=False)['blocked']] == ['pending_proposals']
    rule = approve(h, pending)
    assert entry(h, 'spread_evenly')['rule']['id'] == rule['id']
    converted_preview = preview(h, proof=False)
    assert converted_preview['blocked'] == []
    assert [row['classification'] for row in converted_preview['skipped']] == ['skipped_already_v2']
    retire_rule(h, rule, 'Convert the department instead')
    assert not preview(h, proof=False)['blocked']


def test_strict_weekly_rounds_checked_proposed_independently_approved_and_reopened(h, monkeypatch):
    from packages.contracts import schemas
    monkeypatch.setattr(schemas, 'SUPERVISION_WRITES', True)
    from .test_rule_catalogue_api import approve, propose

    department = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {'rule_catalogue': True, 'reason': 'Enable catalogue fixture'},
              department['id'], department['revision'])

    line = {'id': str(uuid.uuid4()), 'numbers': {'session_priority': {'value': 10, 'level': 'mandatory'}},
            'settings': {'allocation_preference': {'strict_weekly_group': 2}}}
    root = '/api/rules/catalogue'
    person_id = h.seed['people'][0]
    for selector in ({'supervisor_ids': [person_id]}, {'supervisor_relationship': 'mentor'},
                     {'supervisor_conditions': {'conditions': [{'field': 'person_ids', 'values': [person_id]}]}}):
        bad = copy.deepcopy(line)
        bad['settings']['allocation_preference'].update(selector)
        response = h.client('coordinator').post(root + '/allocation_order/check',
                                                json={'catalogue_version': 2, 'lines': [bad]})
        assert response.status_code == 200 and response.json()['issues'], response.text
        propose(h, 'allocation_order', [bad], catalogue_version=2, status=422)
    response = h.client('coordinator').post(root + '/allocation_order/check',
                                            json={'catalogue_version': 2, 'lines': [line]})
    assert response.status_code == 200 and not response.json()['issues'], response.text
    waiting = propose(h, 'allocation_order', [line], catalogue_version=2)['record']
    h.command('coordinator', 'policy.activate', {'reason': 'Same proposer'},
              waiting['id'], waiting['revision'], status=403)
    live = approve(h, waiting)
    entry = next(e for e in h.get('coordinator', root + '?version=2')['entries'] if e['id'] == 'allocation_order')
    assert entry['rule']['id'] == live['id']
    [saved] = entry['rule']['definition']['rule']['lines']
    assert saved['settings'] == line['settings'] and saved['numbers'] == line['numbers']
    [resolved] = active_rules([live])
    assert resolved['definition']['rule']['strict_weekly_group'] == 2
    assert resolved['definition']['severity'] == 'mandatory'


def test_reader_stage_preserves_legacy_spread_and_refuses_new_writes(h, monkeypatch):
    from packages.contracts import schemas
    from .test_rule_catalogue_api import propose, approve
    assert not schemas.SUPERVISION_WRITES and not h.get('coordinator', '/api/me')['supervision_writes']
    w = h.workspace()
    spread = {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'calendar_week',
              'mode': 'maximum_gap', 'maximum_gap': 2}
    payload = {'name': 'Weekly spread', 'owner': 'Coordinator', 'source': 'Reviewed rota adjustment',
               'starts_on': w['starts_on'], 'ends_on': w['ends_on'],
               'definition': {'workspace_id': w['id'], 'severity': 'advisory', 'rule': spread}}
    old = approve(h, h.command('coordinator', 'policy.create', payload)['record'])
    assert old['definition']['rule'] == spread
    assert schemas.SpreadEvenly.model_validate(old['definition']['rule']).model_dump(mode='json') == spread
    for setting in ({'holder': 'supervisors'}, {'within': 'calendar_week'}, {'mode': 'maximum_gap'}, {'mode': 'levelled'}):
        line = {'person_id': h.seed['people'][0], 'amount': 1, 'settings': setting}
        adjusted = {**payload, 'definition': {**payload['definition'], 'listed_only': True, 'per_person': [line]}}
        denied = h.command('coordinator', 'policy.create', adjusted, status=409)
        assert denied['error']['code'] == 'SUPERVISION_READ_ONLY'
    h.command('approver', 'policy.retire', {'reason': 'Retire legacy spread before checking v2 catalogue'},
              old['id'], old['revision'])
    strict = {'id': str(uuid.uuid4()), 'numbers': {'session_priority': {'value': 10, 'level': 'mandatory'}},
              'settings': {'allocation_preference': {'strict_weekly_group': 2}}}
    denied = propose(h, 'allocation_order', [strict], catalogue_version=2, status=409)
    assert denied['error']['code'] == 'SUPERVISION_READ_ONLY'
    with monkeypatch.context() as future:
        future.setattr(schemas, 'SUPERVISION_WRITES', True)
        pending = propose(h, 'allocation_order', [strict], catalogue_version=2)['record']
    denied = h.command('approver', 'policy.activate', {'reason': 'Reader stage'}, pending['id'],
                       pending['revision'], status=409)
    assert denied['error']['code'] == 'SUPERVISION_READ_ONLY'
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Policy, pending['id'])
        assert row.status == 'proposed' and row.definition == pending['definition']
    with monkeypatch.context() as future:
        future.setattr(schemas, 'SUPERVISION_WRITES', True)
        live = approve(h, pending)
    plain = {**strict, 'numbers': {'session_priority': {'value': 10, 'level': 'medium'}}, 'settings': {}}
    denied = propose(h, 'allocation_order', [plain], policy_id=live['id'], revision=live['revision'],
                     catalogue_version=2, status=409)
    assert denied['error']['code'] == 'SUPERVISION_READ_ONLY'
    refused = h.command('approver', 'policy.retire', {'reason': 'Undo activation'}, live['id'], live['revision'], status=409)
    assert refused['error']['code'] == 'SUPERVISION_READ_ONLY'
    with transaction(h.app.state.engine) as db:
        retained = db.get(m.Policy, live['id'])
        assert retained.status == 'active' and retained.definition == live['definition']


def test_stale_common_catalogue_predecessor_does_not_reactivate(h):
    from .test_rule_catalogue_api import approve, propose
    line = {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 4, 'level': 'mandatory'}}}
    current = approve(h, propose(h, 'days_in_a_row', [line], catalogue_version=2)['record'])
    h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    line['numbers']['max']['value'] = 5
    pending = propose(h, 'days_in_a_row', [line], policy_id=current['id'], revision=current['revision'])['record']
    h.command('approver', 'policy.retire', {'reason': 'Retire the reviewed predecessor'}, current['id'], current['revision'])
    denied = h.command('approver', 'policy.activate', {'reason': 'Cannot restore the stale predecessor'},
                       pending['id'], pending['revision'], status=409)
    assert denied['error']['code'] == 'STALE_REVISION'


@pytest.mark.parametrize('batch', [True, False])
def test_catalogue_entry_identity_is_atomic_across_versions(h, batch):
    from .test_rule_catalogue_api import approve, propose
    approve(h, propose(h, 'days_in_a_row', [], catalogue_version=2, on=False)['record'])
    h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    pending = propose(h, 'allocation_order', [], catalogue_version=2, on=False)['record']
    # Model a retained concurrent legacy proposal or activation that predates
    # the one-waiting-proposal check. Exercise the real approval writer.
    with transaction(h.app.state.engine, write=True) as db:
        original = db.get(m.Policy, pending['id'])
        definition = copy.deepcopy(original.definition)
        definition['rule']['catalogue_version'] = 1
        legacy = m.Policy(**{k: getattr(original, k) for k in ('department_id', 'created_by', 'kind', 'name',
                          'owner', 'source', 'starts_on', 'ends_on', 'active')},
                          status='proposed' if batch else 'active', definition=definition)
        if batch:
            # Waiting-entry uniqueness prevents creating the second proposal
            # through the API. Also test the pre-flush combined approval guard.
            from types import SimpleNamespace
            from apps.api.errors import Problem
            from apps.api.services.policies import _require_catalogue_predecessors
            actor = SimpleNamespace(department_id=original.department_id)
            decision = SimpleNamespace(replaces_ids=[])
            with pytest.raises(Problem) as rejected:
                _require_catalogue_predecessors(db, actor, [(original, None), (legacy, None)], [decision, decision])
            assert rejected.value.code == 'STALE_REVISION'
            assert original.status == 'proposed'
            return
        db.add(legacy)
        db.flush()
        other = legacy.id
    reply = h.command('approver', 'policy.activate', {'reason': 'Reject changed catalogue identity'},
                      pending['id'], pending['revision'], status=409)
    assert reply['error']['code'] == 'STALE_REVISION'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, pending['id']).status == 'proposed'
        assert db.get(m.Policy, other).status == 'active'
