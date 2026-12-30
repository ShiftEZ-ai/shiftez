"""HF-04 regressions for tolerant, idempotent catalogue-v2 planning."""
import copy

from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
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
