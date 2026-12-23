"""A safety rule removed after a draft was made: the refusal says how to go on, and that way works."""
from datetime import date


from apps.api import models as m
from apps.api.db import transaction
from .governance_support import retire_rule
from .test_mandatory_rule_after_draft import BOTH, FRIDAY, SATURDAY, add_rule, must_fix, step


def kept_values(h, rota):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Workspace, rota['id']).input_entries


def inputs(h, rota):
    return h.get('coordinator', f"/api/workspaces/{rota['id']}/inputs")


def command(h, rota, kind, status=200, **payload):
    revision = h.detail(rota)['workspace']['revision']
    return h.command('coordinator', kind, {'reason': 'Synthetic reason', **payload}, rota['id'], revision, status=status)


def take_in(h, rota, status):
    found = h.get('coordinator', f"/api/workspaces/{rota['id']}/baseline/refresh-preview")
    return command(h, rota, 'workspace.baseline.refresh.apply', status, expected_comparison_hash=found['comparison_hash'],
                   expected_baseline_hash=found['baseline_hash'], decisions={})


def use_all(h, rota, status=200):
    found = inputs(h, rota)
    return command(h, rota, 'workspace.input.use_all_defaults', status, baseline_hash=found['baseline_hash'],
                   comparison_hash=found['comparison_hash'])


def prepared(h):
    """A draft that breaks a rest rule; then the rule is removed and an advisory rule is added, which the
    coordinator keeps out of this rota."""
    rest = add_rule(h, 'person', {})
    rota = h.workspace()
    for day in (FRIDAY, SATURDAY):
        rota = h.shift(rota, *day)['workspace']
    added = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, severity='advisory')
    retire_rule(h, rest, 'Synthetic retirement')
    found = inputs(h, rota)
    command(h, rota, 'workspace.input.keep', items=[f"policies.{added['id']}"],
            comparison_hash=next(row['comparison_hash'] for row in found['items'] if row['item'] == f"policies.{added['id']}"))
    return rota, rest, added


@BOTH
def test_use_all_defaults_takes_in_the_removal_and_every_other_change(h):
    rota, rest, added = prepared(h)
    assert 'MIN_REST' in must_fix(h, rota) and kept_values(h, rota)
    refused = take_in(h, rota, 409)['error']
    assert refused['code'] == 'SAFETY_RULE' and refused['details'] == {'items': [f"policies.{rest['id']}"]}
    assert 'Use all defaults' in refused['message'] and 'clears the values kept for this rota' in refused['message']
    use_all(h, rota)
    # As the words say: the removal, the other change, and the value kept for this rota is gone.
    assert must_fix(h, rota) == set() and not kept_values(h, rota)
    assert not [row for row in inputs(h, rota)['items'] if row['default_changed'] or row['differs_from_default']]
    step(h, rota, 'validate', status=200)
    assert added['id'] in str(h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list"))
    step(h, rota, 'submit', status=200)


@BOTH
def test_where_the_department_asks_for_approval_a_new_draft_is_the_way(h):
    rota, rest, _ = prepared(h)
    approver = h.seed['identities']['approver']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.DepartmentDraftSettings(department_id=h.seed['department_id'], revision=1, status='active',
            safety_use_default='needs_approval', actor_id=approver, proposed_by=approver, approved_by=approver,
            approved_at=m.now(), starts_on=date(2020, 1, 1), reason='Synthetic approval'))
    for refused in (take_in(h, rota, 409), use_all(h, rota, 409)):
        assert refused['error']['code'] == 'SAFETY_RULE' and 'copy this rota into a new draft' in refused['error']['message']
        assert 'Use all defaults' not in refused['error']['message']
    assert 'MIN_REST' in must_fix(h, rota)
    source = h.detail(rota)
    copied = h.command('coordinator', 'workspace.create', {'name': 'Synthetic copy', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'source_workspace_id': rota['id'], 'source_revision': source['workspace']['revision'], 'copy_people': True})['workspace']
    people = [[seat['person_id'] for seat in shift['participants']] for shift in source['shifts']]
    assert [[seat['person_id'] for seat in shift['participants']] for shift in h.detail(copied)['shifts']] == people and any(people)
    assert must_fix(h, copied) == set()
