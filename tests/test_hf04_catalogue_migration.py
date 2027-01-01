"""HF-04 regressions for tolerant, idempotent catalogue-v2 planning and #5475 grouping."""
import copy
import uuid

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
from .test_client_rule_proposals import LINE, screen  # noqa: F401
from .test_rule_catalogue_api import approve, propose
from .test_rule_catalogue_v2_api import preview, proposed
from .test_rule_simplification import production_families, quota, rule


def test_already_converted_v2_rows_are_skipped_without_a_blocker():
    source = rule('Already v2', {'kind': 'catalogue', 'id': 'allocation_order',
                                'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': []})

    plan = plan_v2([source], department_id='d')

    assert plan['blocked'] == []
    assert plan['skipped'][0]['classification'] == 'skipped_already_v2'


def test_orphaned_rota_only_source_is_a_structured_skip():
    workspace_id = 'deleted-workspace'
    source = rule('Deleted rota rule', {'kind': 'max_duties', 'maximum': 4}, workspace_id=workspace_id)

    plan = plan_v2([source], department_id='d', orphaned_workspaces={workspace_id})

    assert plan['blocked'] == []
    assert plan['skipped'][0]['classification'] == 'skipped_orphaned_workspace'
    assert plan['skipped'][0]['rule_id'] == source['id']


def test_quota_policy_and_dynamic_overtime_preserve_their_source_semantics():
    rows = production_families()
    overtime = copy.deepcopy(next(row for row in rows if 'overtime slot' in row['name']))
    overtime['definition']['scope'].pop('person_id', None)
    limit_ids = set(overtime['definition']['rule']['required_policy_ids'])
    rows = [row for row in rows if row['id'] in limit_ids]
    rows.append(overtime)
    quota_source = rule('Explicit quota', quota('2026-09-01', '2026-10-01', 6, 'maximum', 'duties'))
    rows.append(quota_source)

    plan = plan_v2(rows, department_id='d')
    after = after_snapshot({'policies': rows}, plan)

    assert plan['blocked'] == []
    assert any(fact['kind'] == 'overtime_offer' and fact['person_id'] is None
               for fact in plan['scheduling_facts'])
    assert any(line['settings'].get('block_quota')
               for target in plan['targets']
               for line in target['payload']['definition']['rule']['lines'])
    assert after['policies']


def test_converted_department_rules_keep_catalogue_id_and_question_group_and_restore_on_undo(screen, h):  # noqa: F811
    """#5475: after Simplify rules, active converted rules stay in their real question groups, not 'Not in force'."""
    h.policy({'kind': 'min_rest', 'hours': 11})
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    h.policy({'kind': 'minimum_cover', 'minimum': 1})
    before_explained = h.get('coordinator', '/api/rules-explained?group_by=question')

    change = proposed(h)
    activated = h.command('approver', 'rule.catalogue.activate', {'reason': 'Simplify rules'},
                          change['id'], change['revision'])['record']

    explained = h.get('coordinator', '/api/rules-explained?group_by=question')
    by_catalogue = {r['catalogue_id']: r for r in explained['rules'] if r.get('catalogue_id')}
    assert by_catalogue['people_per_session']['question_group'] == 'staffing'
    assert by_catalogue['workload_limit']['question_group'] == 'workload_group'
    assert by_catalogue['duty_spacing']['question_group'] == 'workload_group'
    assert all(r['catalogue_id'] is not None for r in explained['rules'])

    assert h.get('coordinator', '/api/me')['catalogue_version'] == 2
    catalogue = h.get('coordinator', '/api/rules/catalogue?version=2')
    grouped = screen(LINE + r"""
ctx.me.catalogue_version=given.catalogue.catalogue_version;
ctx.catalogues.policies=given.policies;
const {rulesDatabase}=await mod('rules_tree.js');
rulesDatabase(ctx,main,given.catalogue,{parts:[],openTag(){},navigate(){},openSheet(){}},false,async()=>{},given.explained);
await settle();
const sections=[...main.querySelectorAll('section.rt-q')].map(s=>({
  heading:s.querySelector('h3')?.textContent?.trim()||'',
  rules:[...s.querySelectorAll('button.rt-rule-link')].map(b=>b.textContent.trim()),
}));
done(sections);
""", 'coordinator', catalogue=catalogue, explained=explained,
        policies=h.get('coordinator', '/api/catalogues?include=policies')['policies'])

    by_heading = {section['heading']: section['rules'] for section in grouped}
    not_in_force = set(by_heading.get('Not in force', ()))
    other_active = set(by_heading.get('Other active rules', ()))
    for rule_name in ('People per session', 'Workload limit', 'Rest between duties'):
        assert rule_name not in not_in_force, by_heading
        assert rule_name not in other_active, by_heading
    assert 'People per session' in by_heading.get('B Staffing in each session', ())
    assert 'Workload limit' in by_heading.get('E Workload limits for ranks/groups', ())
    assert 'Rest between duties' in by_heading.get('E Workload limits for ranks/groups', ())

    # Undo restores the exact pre-conversion explanation projection.
    h.command('approver', 'rule.catalogue.undo', {'reason': 'Undo conversion'},
              activated['id'], activated['revision'])
    assert h.get('coordinator', '/api/me')['catalogue_version'] == 1
    after_undo = h.get('coordinator', '/api/rules-explained?group_by=question')
    assert [(r['catalogue_id'], r['question_group']) for r in after_undo['rules']] == [
        (r['catalogue_id'], r['question_group']) for r in before_explained['rules']]


def test_same_target_v2_and_v1_safety_rules_merge_without_conflict_or_relaxation(h):
    """An active v2 safety rule and an older v1 rule for the same target merge cleanly with all safety lines kept."""
    v2_line = {'id': str(uuid.uuid4()), 'numbers': {'min': {'value': 11, 'level': 'mandatory'}}}
    waiting = propose(h, 'duty_spacing', [v2_line], catalogue_version=2)['record']
    v1_line = {'id': str(uuid.uuid4()), 'numbers': {'min': {'value': 8, 'level': 'mandatory'}}}
    approve(h, propose(h, 'rest_between_duties', [v1_line])['record'])
    h.command('approver', 'policy.activate', {'reason': 'Approve v2 rest'}, waiting['id'], waiting['revision'])

    plan = preview(h, proof=False)
    assert plan['blocked'] == []
    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Merge v1 and v2'},
              change['id'], change['revision'])

    assert h.get('coordinator', '/api/me')['catalogue_version'] == 2
    cat = h.get('coordinator', '/api/rules/catalogue?version=2')
    assert cat['catalogue_version'] == 2
    spacing = next(e['rule'] for e in cat['entries'] if e['id'] == 'duty_spacing')
    mins = sorted(line['numbers']['min']['value'] for line in spacing['definition']['rule']['lines'])
    levels = {line['numbers']['min']['level'] for line in spacing['definition']['rule']['lines']}
    assert mins == [8, 11]
    assert levels == {'mandatory'}


def test_archived_workspace_rota_only_policy_is_retired_cleanly_on_conversion(h):
    """Orphaned rota-only rules belonging to archived workspaces do not block migration and are retired cleanly."""
    rota = h.workspace('Archived draft')
    orphan = h.policy({'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, workspace_id=rota['id'])
    h.policy({'kind': 'min_rest', 'hours': 11})
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, rota['id']).archived_at = m.now()

    plan = preview(h, proof=False)
    assert plan['blocked'] == []
    assert any(row['rule_id'] == orphan['id'] and row['classification'] == 'skipped_orphaned_workspace'
               for row in plan['skipped'])

    change = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Convert with archived orphan'},
              change['id'], change['revision'])
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Policy, orphan['id'])
        assert (stored.status, stored.active) == ('retired', False)
