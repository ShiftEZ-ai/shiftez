"""One policy family held by a catalogue rule and rota-only or older rules: what the conflicts read says before an edit,
and the one governed version (rule.propose `consolidates`) that takes their place, through approval, retirement and Undo."""
import uuid
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from packages.domain.conditions import active_rules
from packages.domain.rule_catalogue_migration import Kept
from packages.domain.rule_family import as_applied, combine, family_of, periods_overlap, source_lines
from .governance_support import identity, second_department

START, END = '2026-10-04', '2026-10-11'
WEEK, REST = 'duties_per_week', 'rest_between_duties'


def line(value, key='max', **fields):
    return {'id': str(uuid.uuid4()), 'numbers': {key: {'value': value}}, **fields}


def person(ident):
    return {'conditions': [{'field': 'person_ids', 'values': [ident]}]}


def activate(h, policy, status=200, role='approver'):
    reply = h.command(role, 'policy.activate', {'reason': 'Independent review'}, policy['id'], policy['revision'], status=status)
    return reply['record'] if status == 200 else reply


def catalogue_rule(h, entry_id, lines, **fields):
    return activate(h, h.command('coordinator', 'rule.propose', {
        'catalogue_id': entry_id, 'expected_policy_id': None, 'expected_revision': None, 'lines': lines,
        'reason': 'Synthetic catalogue rule', **fields})['record'])


def conflicts(h, entry_id, version=1, role='coordinator', status=200):
    return h.get(role, f'/api/rules/catalogue/{entry_id}/conflicts?version={version}', status=status)


def consolidate(h, entry_id, found, status=200, role='coordinator', **fields):
    resolution = found['resolution']
    return h.command(role, 'rule.propose', {
        'catalogue_id': entry_id, 'catalogue_version': resolution['catalogue_version'],
        'expected_policy_id': resolution['expected_policy_id'], 'expected_revision': resolution['expected_revision'],
        'consolidates': resolution['consolidates'], 'reason': 'One version for this family', **fields}, status=status)


def policy_row(h, ident):
    with transaction(h.app.state.engine) as db:
        return record(db.get(m.Policy, ident))


def in_force(h, kind):
    """(policy id, number, from, to) of every checker copy of this kind in force, on the dates it applies."""
    with transaction(h.app.state.engine) as db:
        rows = [record(p) for p in db.query(m.Policy).filter(m.Policy.department_id == h.seed['department_id'], m.Policy.status == 'active')]
    field = {'max_duties': 'maximum', 'min_rest': 'hours'}[kind]
    return sorted((c['id'], c['definition']['rule'][field], str(c['starts_on']), str(c['ends_on']))
                  for c in active_rules(rows) if c['definition']['rule']['kind'] == kind)


@pytest.fixture
def rota(h):
    return h.workspace('Synthetic rota', START, END)


@pytest.fixture
def family(h, rota):
    """A catalogue cap for everyone, and a stricter one for everyone on one rota only."""
    current = catalogue_rule(h, WEEK, [line(5)])
    only = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, workspace_id=rota['id'])
    return current, only


def test_a_conflict_names_the_exact_versions_and_the_supported_resolution_before_editing(h, rota, family):
    current, only = family
    found = conflicts(h, WEEK)
    assert [(v['policy_id'], v['revision'], v['source'], v['workspace_name'], v['status']) for v in found['versions']] == [
        (current['id'], current['revision'], 'catalogue', None, 'active'),
        (only['id'], only['revision'], 'rota_only', rota['name'], 'active')]
    # A rota-only rule applies on its rota's dates, whatever its own say.
    assert (found['versions'][1]['effective_from'], found['versions'][1]['effective_to']) == (START, END)
    resolution = found['resolution']
    assert (resolution['action'], resolution['supported'], resolution['reason']) == ('consolidate', True, None)
    assert resolution['consolidates'] == [{'id': only['id'], 'revision': only['revision']}]
    assert [note['kind'] for note in resolution['notes']] == ['split']
    # Reading changes nothing.
    assert policy_row(h, only['id'])['status'] == policy_row(h, current['id'])['status'] == 'active'


def test_an_older_department_rule_conflicts_too_and_an_unrelated_family_does_not(h):
    current = catalogue_rule(h, WEEK, [line(5)])
    older = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, {'person_id': h.seed['people'][0]})
    h.policy({'kind': 'max_hours', 'hours': 40, 'window': 'week'})
    found = conflicts(h, WEEK)
    assert [(v['policy_id'], v['source']) for v in found['versions']] == [(current['id'], 'catalogue'), (older['id'], 'legacy')]
    assert conflicts(h, 'hours_per_week') == {**conflicts(h, 'hours_per_week'), 'versions': [], 'resolution': None}
    assert conflicts(h, 'not_a_rule', status=404)['error']['code'] == 'NOT_FOUND'


def test_an_ordinary_proposal_says_what_would_still_apply_beside_it(h, family):
    current, only = family
    reply = h.command('coordinator', 'rule.propose', {'catalogue_id': WEEK, 'expected_policy_id': current['id'],
        'expected_revision': current['revision'], 'lines': [line(4)], 'reason': 'Only the catalogue rule'})
    assert [v['policy_id'] for v in reply['family_conflicts']] == [only['id']]
    assert conflicts(h, WEEK)['resolution']['reason'] == 'a proposal for its catalogue entry is waiting for approval'


def test_one_approval_leaves_one_version_on_every_date(h, family):
    current, only = family
    assert len(in_force(h, 'max_duties')) == 2
    reply = consolidate(h, WEEK, conflicts(h, WEEK))
    proposal = reply['record']
    assert reply['family_conflicts'] == []
    assert proposal['definition']['merged_ids'] == [current['id'], only['id']]
    # Nothing changes until another person approves it.
    assert {policy_row(h, i)['status'] for i in (current['id'], only['id'])} == {'active'}
    applied = activate(h, proposal)
    assert [row[1:] for row in sorted(in_force(h, 'max_duties'), key=lambda row: row[2])] == [
        (5, applied['starts_on'], START), (3, START, END), (5, END, 'None')]
    assert {row[0] for row in in_force(h, 'max_duties')} == {applied['id']}
    assert conflicts(h, WEEK)['versions'] == []
    assert {policy_row(h, i)['status'] for i in (current['id'], only['id'])} == {'retired'}


def test_history_is_kept_and_retiring_or_restoring_the_version_moves_both_sources_together(h, family):
    current, only = family
    before = {ident: policy_row(h, ident)['definition'] for ident in (current['id'], only['id'])}
    applied = activate(h, consolidate(h, WEEK, conflicts(h, WEEK))['record'])
    with transaction(h.app.state.engine) as db:
        for ident in before:
            versions = list(db.query(m.DefinitionHistory).filter_by(kind='policy', object_id=ident)
                            .order_by(m.DefinitionHistory.object_revision))
            assert [row.snapshot['status'] for row in versions] == ['proposed', 'active', 'retired']
            assert versions[-1].reason == f"Grouped into {applied['name']}: Independent review"
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to separate rules'}, applied['id'], applied['revision'])
    assert set(retired['restored_ids']) == set(before)
    for ident, definition in before.items():
        assert policy_row(h, ident)['status'] == 'active' and policy_row(h, ident)['definition'] == definition
    assert len(conflicts(h, WEEK)['versions']) == 2
    again = h.command('approver', 'policy.restore', {'reason': 'One version after all', 'retiring': [
        {'id': row['id'], 'revision': row['revision']} for row in retired['restored']]}, applied['id'], retired['record']['revision'])
    assert again['record']['status'] == 'active'
    assert {policy_row(h, ident)['status'] for ident in before} == {'retired'}
    assert {row[0] for row in in_force(h, 'max_duties')} == {applied['id']}


def test_a_current_catalogue_rule_takes_over_a_rota_only_rule(h, rota):
    """The version-2 activation accepted only the version before, so this proposal could never be approved."""
    current = catalogue_rule(h, 'workload_limit', [line(5, measure='duties', period={'kind': 'calendar_week'})], catalogue_version=2)
    only = h.policy({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, {'person_id': h.seed['people'][0]}, workspace_id=rota['id'])
    found = conflicts(h, 'workload_limit', 2)
    assert found['resolution']['supported'], found
    applied = activate(h, consolidate(h, 'workload_limit', found)['record'])
    assert applied['definition']['rule']['catalogue_version'] == 2
    assert policy_row(h, only['id'])['status'] == policy_row(h, current['id'])['status'] == 'retired'
    assert conflicts(h, 'workload_limit', 2)['versions'] == []
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to separate rules'}, applied['id'], applied['revision'])
    assert set(retired['restored_ids']) == {current['id'], only['id']}


def test_a_source_that_changed_or_left_the_family_is_refused(h, family):
    current, only = family
    found = conflicts(h, WEEK)
    other = h.policy({'kind': 'max_hours', 'hours': 40, 'window': 'week'})
    stale = consolidate(h, WEEK, found, 409, consolidates=[{'id': only['id'], 'revision': only['revision'] + 1}])
    assert stale['error']['code'] == 'STALE_REVISION'
    foreign = consolidate(h, WEEK, found, 409, consolidates=[{'id': other['id'], 'revision': other['revision']}])
    assert foreign['error']['code'] == 'CONSOLIDATION_UNSUPPORTED' and foreign['error']['details'] == {'policy_ids': [other['id']]}
    assert consolidate(h, WEEK, found, 422, on=False)['error']['code'] == 'CONSOLIDATION_OFF'
    proposal = consolidate(h, WEEK, found)['record']
    h.command('approver', 'policy.retire', {'reason': 'No longer needed'}, only['id'], only['revision'])
    assert activate(h, proposal, 409)['error']['code'] == 'STALE_REVISION'
    assert policy_row(h, current['id'])['status'] == 'active'


def test_a_safety_number_is_never_weakened_and_never_split(h, rota):
    current = catalogue_rule(h, REST, [line(11, 'min')])
    only = h.policy({'kind': 'min_rest', 'hours': 12}, workspace_id=rota['id'])
    found = conflicts(h, REST)
    assert [note['kind'] for note in found['resolution']['notes']] == ['strictest']
    assert all(version['safety'] for version in found['versions'])
    # Lines that keep only the weaker number are refused, naming the rule they would weaken; nothing is stored.
    weaker = consolidate(h, REST, found, 422, lines=current['definition']['rule']['lines'])
    assert weaker['error']['code'] == 'CONSOLIDATION_WEAKENS_SAFETY'
    assert weaker['error']['details'] == {'policy_ids': [only['id']]}
    # So are lines that drop the catalogue rule's own number.
    dropped = consolidate(h, REST, found, 422, lines=[line(12, 'min', starts_on=START, ends_on=END)])
    assert dropped['error']['details'] == {'policy_ids': [current['id']]}
    assert conflicts(h, REST) == found
    applied = activate(h, consolidate(h, REST, found)['record'])
    assert [row[:2] for row in in_force(h, 'min_rest')] == [(applied['id'], 12)]


def test_a_weaker_safety_copy_adds_nothing(h, rota):
    current = catalogue_rule(h, REST, [line(11, 'min')])
    h.policy({'kind': 'min_rest', 'hours': 10}, workspace_id=rota['id'])
    found = conflicts(h, REST)
    assert [note['kind'] for note in found['resolution']['notes']] == ['covered'] and not found['resolution']['changed_lines']
    applied = activate(h, consolidate(h, REST, found)['record'])
    assert applied['definition']['rule']['lines'] == current['definition']['rule']['lines']


def test_the_proposer_cannot_approve_and_other_roles_cannot_propose(h, family):
    found = conflicts(h, WEEK)
    assert consolidate(h, WEEK, found, 403, role='auditor')['error']['code'] == 'FORBIDDEN'
    assert conflicts(h, WEEK, role='auditor')['versions'] == found['versions']
    conflicts(h, WEEK, role='staff', status=403)


def test_another_department_neither_sees_nor_takes_over_a_rule(h, family):
    current, only = family
    department = second_department(h)
    identity(h, 'separate-coordinator', ['coordinator'], department=department)
    assert conflicts(h, WEEK, role='separate-coordinator')['versions'] == []
    refused = h.command('separate-coordinator', 'rule.propose', {'catalogue_id': WEEK, 'expected_policy_id': None,
        'expected_revision': None, 'lines': [line(9)], 'consolidates': [{'id': only['id'], 'revision': only['revision']}],
        'reason': 'Not theirs'}, status=404)
    assert refused['error']['code'] == 'NOT_FOUND'
    assert policy_row(h, only['id']) == only


def test_a_rule_a_rota_adjusts_says_why_it_stays(h, rota, family):
    _, only = family
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, rota['id']).rule_adjustments = [{'policy_id': only['id'], 'enabled': False}]
    found = conflicts(h, WEEK)
    assert found['versions'][1]['reason_code'] == 'rota_adjustment' and not found['resolution']['supported']
    refused = consolidate(h, WEEK, found, 409, consolidates=[{'id': only['id'], 'revision': only['revision']}])
    assert refused['error']['details']['versions'] == [found['versions'][1]]


def test_an_archived_rota_takes_its_own_rules_out_of_the_family(h, rota, family):
    with transaction(h.app.state.engine, write=True) as db:
        from datetime import datetime, timezone
        db.get(m.Workspace, rota['id']).archived_at = datetime(2026, 9, 1, tzinfo=timezone.utc)
    assert conflicts(h, WEEK)['versions'] == []


def test_a_private_rotas_rule_stays_out_of_a_department_proposal(h, rota, family):
    from apps.api.auth import authenticate
    from apps.api.services.workspace_access import append_access
    current, only = family
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, h.client('coordinator').cookies.get('rota_session'), settings=h.settings)
        append_access(db, actor, db.get(m.Workspace, rota['id']), 'private', 'sandbox', 'Synthetic private draft')
    found = conflicts(h, WEEK)  # its own planner still sees the conflict, and why it stays
    assert found['versions'][1]['reason_code'] == 'private_rota' and not found['resolution']['supported']
    refused = consolidate(h, WEEK, found, 409, consolidates=[{'id': only['id'], 'revision': only['revision']}])
    assert refused['error']['code'] == 'CONSOLIDATION_UNSUPPORTED'
    identity(h, 'other_coordinator', ['coordinator'])
    for role in ('other_coordinator', 'approver'):
        assert conflicts(h, WEEK, role=role)['versions'] == []


def test_a_source_the_catalogue_rules_dates_do_not_cover_stays(h, family):
    current, only = family
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, current['id']).ends_on = date(2026, 10, 8)
    found = conflicts(h, WEEK)
    assert found['versions'][1]['reason_code'] == 'outside_catalogue_dates' and not found['resolution']['supported']


# ---- the pure part ----

def primitive(rule, **fields):
    return {'id': str(uuid.uuid4()), 'revision': 1, 'name': 'Synthetic rule', 'kind': rule['kind'], 'status': 'active', 'active': True,
            'department_id': 'department', 'starts_on': '2026-01-01', 'ends_on': None,
            'definition': {'rule': rule, 'scope': fields.pop('scope', {}), 'severity': fields.pop('severity', 'mandatory')}, **fields}


def test_a_family_is_the_catalogue_entry_of_each_version():
    cap = primitive({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    assert (family_of(cap), family_of(cap, 2)) == (WEEK, 'workload_limit')
    offer = primitive({'kind': 'catalogue', 'id': 'overtime_offers', 'lines': []})
    assert (family_of(offer), family_of(offer, 2)) == ('overtime_offers', None)


@pytest.mark.parametrize('a, b, shared', [
    ((None, None), ('2026-01-01', None), True), (('2026-01-01', '2026-02-01'), ('2026-02-01', None), False),
    (('2026-02-01', None), ('2026-01-01', '2026-02-02'), True), ((date(2026, 1, 1), date(2026, 1, 2)), ('2026-01-01', '2026-01-02'), True)])
def test_periods_that_only_touch_do_not_overlap(a, b, shared):
    assert periods_overlap(a, b) is periods_overlap(b, a) is shared


def test_a_source_is_read_on_its_rotas_dates_without_changing_it():
    cap = primitive({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})
    cap['definition']['workspace_id'] = 'rota'
    applied = as_applied(cap, {'starts_on': START, 'ends_on': END})
    [made] = source_lines(applied, WEEK)
    assert (made['starts_on'], made['ends_on'], made['numbers']['max']['value']) == (START, END, 3)
    assert cap['definition']['workspace_id'] == 'rota' and cap['ends_on'] is None


def test_an_advisory_copy_of_a_safety_rule_waits_for_review():
    with pytest.raises(Kept) as refused:
        source_lines(primitive({'kind': 'min_rest', 'hours': 11}, severity='advisory'), REST)
    assert refused.value.code == 'safety_review'


def test_numbers_of_different_strength_are_left_for_someone_to_choose():
    rule = {'kind': 'catalogue', 'id': WEEK, 'lines': [line(5)]}
    kept = [dict(row) for row in rule['lines']]
    preference = {**line(3), 'numbers': {'max': {'value': 3, 'level': 'high'}}}
    lines, notes = combine(rule, [preference])
    assert [row['id'] for row in lines] == [kept[0]['id'], preference['id']] and [note['kind'] for note in notes] == ['same_line']
    assert rule['lines'] == kept
