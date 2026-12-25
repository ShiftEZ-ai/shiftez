"""A command run on the host names what it changed, so an open page reads it: without a scope nothing is announced."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import live, models as m
from apps.api.db import transaction
from apps.api.services.jobs import create_job
from apps.api.services.policies import activate_policies, duplicate_groups, group_rules, policy_transition
from apps.api.settings import Settings
from scripts import catalogue_rules, group_rules as grouping, repair_rule_definitions, system_command
from .test_repair_rule_definitions import dirty
from .test_rule_catalogue_guard import legacy_rules
from .test_rule_simplification import quota
from .test_rule_templates import activate, propose

REASON = 'Synthetic host change'


@pytest.fixture
def heard(h, monkeypatch):
    """The scopes announced to the department since last asked, delivered after the commit."""
    monkeypatch.setenv('ROTA_GENERATION_ENGINE', 'legacy')  # no worker here to check the rotas before an activation
    announced = []
    deliver = live.changed

    def changed(topic, **change):
        if topic == h.seed['department_id']:
            announced.append(change['scope'])
        deliver(topic, **change)
    monkeypatch.setattr(live, 'changed', changed)

    def since():
        scopes = set(announced)
        announced.clear()
        return scopes
    return since


def args(**given):
    return SimpleNamespace(**{'department': None, 'only': [], 'reason': REASON, 'only_reason': None, 'solve': False, 'no_model': True, 'name': [],
                              'acknowledge_unresolved': True, 'json': False, 'changes': False, 'no_calendar': False, 'eligibility': False,
                              'propose': False, 'activate': False, 'undo': False, **given})


def acting(h, tool, who, run):
    with transaction(h.app.state.engine, write=True) as db:
        return run(db, tool.actor_for(db, h.seed['identities'][who]))


def test_grouping_rules_on_the_host_announces_the_rules(h, heard):
    for n, person in enumerate(h.seed['people'][:2]):
        activate(h, propose(h, quota('2026-10-04', '2026-10-18', 1, 'maximum', 'duties', window_alignment='calendar_week'), {'person_id': person},
                            name=f'{("Residents", "Rotators")[n]} weekly duty ceiling', starts_on='2026-10-04', ends_on='2026-10-18'))
    heard()
    acting(h, grouping, 'coordinator', lambda db, actor: grouping.propose(db, actor, duplicate_groups(db, actor), args(), group_rules))
    assert heard() == {'rules'}
    grouping.activate(h.app.state.engine, args(who=h.seed['identities']['approver']), create_job, activate_policies, policy_transition, Settings)
    assert heard() == {'rules'}
    acting(h, grouping, 'approver', lambda db, actor: grouping.undo(db, actor, args(only_reason=REASON), policy_transition))
    assert heard() == {'rules'}


def test_moving_rules_into_the_catalogue_on_the_host_announces_the_rules(h, heard):
    legacy_rules(h)
    heard()
    acting(h, catalogue_rules, 'coordinator', lambda db, actor: catalogue_rules.preview(db, actor, args()))
    assert heard() == set()  # a look changes nothing
    acting(h, catalogue_rules, 'coordinator', lambda db, actor: catalogue_rules.preview(db, actor, args(propose=True)))
    assert heard() == {'rules'}
    catalogue_rules.activate(h.app.state.engine, args(who=h.seed['identities']['approver']))
    assert heard() == {'rules'}
    acting(h, catalogue_rules, 'approver', lambda db, actor: catalogue_rules.undo(db, actor, args()))
    assert heard() == {'rules'}


def test_a_reviewed_department_conversion_on_the_host_announces_the_rules(h, heard, monkeypatch):
    monkeypatch.setattr('apps.api.commands.dispatch', lambda *_: {'message': 'Synthetic reply'})
    acting(h, catalogue_rules, 'coordinator', lambda db, actor: catalogue_rules._v2_command(
        db, actor, {'kind': 'rule.migrate_to_catalogue', 'payload': {'version': 2, 'reason': REASON, 'plan_hash': 'a' * 64}}))
    assert heard() == {'rules'}


def test_removing_private_rule_metadata_on_the_host_announces_the_rules(h, heard):
    dirty(h, h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}))
    heard()

    def repaired(**given):
        return repair_rule_definitions.run(h.app.state.engine, h.seed['identities']['admin'], h.seed['department_id'], **given)['count']
    assert repaired() == 1 and heard() == set()  # a look changes nothing
    assert repaired(apply=True, reason=REASON) == 1 and heard() == {'rules'}
    assert repaired(apply=True, reason=REASON) == 0 and heard() == set()  # nothing left to repair


def test_a_maintenance_command_announces_what_it_changed_and_no_more(h, heard):
    service = h.get('coordinator', '/api/catalogues')['services'][0]

    def run(kind, payload, target=None, revision=None):
        with transaction(h.app.state.engine, write=True) as db:
            return system_command.apply(db, system_command.maintenance_identity(db, m, select), db.get(m.Department, h.seed['department_id']),
                                        [{'kind': kind, 'payload': payload, 'target_id': target, 'expected_revision': revision}], 'synthetic-host-run', h.settings)[0]
    rule = activate(h, propose(h, {'kind': 'max_duties', 'maximum': 3, 'window': 'week', 'window_days': 7}, {'service_ids': [service['id']]},
                               name='Synthetic weekly limit', starts_on='2026-10-04', ends_on='2026-10-18'))
    heard()
    run('policy.retire', {'reason': REASON}, rule['id'], rule['revision'])
    assert heard() == {'rules'}


def test_opening_and_ending_clinic_permissions_on_the_host_announces_the_people(h, heard, monkeypatch):
    row = SimpleNamespace(id='row', revision=1)
    monkeypatch.setattr('apps.api.services.catalogue.eligibility_gaps', lambda *_: [{'id': 'row', 'revision': 1, 'ends_on': '2026-10-01'}])
    monkeypatch.setattr('apps.api.services.catalogue.extend_eligibility', lambda *_: None)
    monkeypatch.setattr('apps.api.services.catalogue.end_relationship', lambda *_: None)
    monkeypatch.setattr(grouping, 'gap_lines', lambda *_: '')
    monkeypatch.setattr(grouping, 'opened_permissions', lambda *_: [(row, '2026-10-01')])
    acting(h, grouping, 'credentialer', lambda db, actor: grouping.open_eligibility(db, actor, args()))
    assert heard() == {'people', 'catalogue'}
    acting(h, grouping, 'credentialer', lambda db, actor: grouping.undo(db, actor, args(eligibility=True), policy_transition))
    assert heard() == {'people', 'catalogue'}
