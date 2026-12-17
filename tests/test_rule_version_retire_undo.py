"""Retiring a revised rule and its Undo never leave an older, looser version in force (hard limit 1).

A Days in a row rule is approved as version A (rank line at most 5), revised to B (4) and then C (3). Retiring C brings
back B. Undo of that retirement (the page sends one policy.restore of C) retires B again and restores C in one step, or
changes nothing. A retire never brings back a version that a later approved version superseded."""
import uuid
from datetime import date

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import require
from .test_rule_catalogue_api import approve, propose

ENTRY = 'days_in_a_row'
UNDO = {'reason': 'Undo retirement'}


@pytest.fixture(autouse=True)
def provenance_writer(monkeypatch):
    """These tests prove the new history format (common.RULE_PROVENANCE_WRITER: off, writing the previous format, until
    its follow-up switches it on); a test of the previous format switches it off again."""
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', True)


def catalogue_on(h):
    dept = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {'rule_catalogue': True, 'reason': 'Rule catalogue trial'}, dept['id'], dept['revision'])


def in_force(h):
    """The version in force and its rank line's maximum."""
    rule = next(e for e in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if e['id'] == ENTRY)['rule']
    if not rule or rule['status'] != 'active':
        return None, None
    [rank] = [x for x in rule['definition']['rule']['lines'] if x.get('who')]
    return rule['id'], rank['numbers']['max']['value']


def versions(h):
    """A (rank at most 5), B (4) and C (3), each approved in turn; each approval retires the version before it."""
    catalogue_on(h)
    rank = {'id': str(uuid.uuid4()), 'who': {'match': 'all', 'conditions': [
        {'field': 'category_ids', 'op': 'any', 'values': [h.seed['category']]}]}}
    everyone = {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 6, 'level': 'mandatory'}}}

    def lines(limit):
        return [{**rank, 'numbers': {'max': {'value': limit, 'level': 'mandatory'}}}, everyone]

    made, current = [], None
    for limit in (5, 4, 3):
        check = h.client('coordinator').post(f'/api/rules/catalogue/{ENTRY}/check',
                                             json={'catalogue_version': 2, 'lines': lines(limit)})
        assert check.status_code == 200, check.text
        proposed = propose(h, ENTRY, lines(limit), catalogue_version=2, reason='Synthetic run limit',
                           acknowledged=[o['line_id'] for o in check.json()['overlaps']],
                           **({'policy_id': current['id'], 'revision': current['revision']} if current else {}))['record']
        current = approve(h, proposed)
        made.append(current)
        assert in_force(h) == (current['id'], limit)
    return made


def statuses(h, *rows):
    with transaction(h.app.state.engine) as db:
        return [db.get(m.Policy, row['id']).status for row in rows]


def retire_latest(h, c, b):
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    assert retired['restored_ids'] == [b['id']]
    assert in_force(h) == (b['id'], 4)
    return retired['record']


def test_undo_after_retiring_a_revised_rule_restores_exactly_the_retired_version(h):
    a, b, c = versions(h)
    retired = retire_latest(h, c, b)
    undone = h.command('approver', 'policy.restore', UNDO, retired['id'], retired['revision'])
    assert undone['restored_ids'] == [c['id']] and [r['id'] for r in undone['retired']] == [b['id']]
    assert in_force(h) == (c['id'], 3)
    assert statuses(h, a, b, c) == ['retired', 'retired', 'active']
    with transaction(h.app.state.engine) as db:
        [event] = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == c['id'],
                                                        m.AuditEvent.action == 'policy.restore')).all()
        assert event.reason == UNDO['reason']

        def reasons(row):
            return [x.reason for x in db.scalars(select(m.DefinitionHistory).where(
                m.DefinitionHistory.kind == 'policy', m.DefinitionHistory.object_id == row['id'])
                .order_by(m.DefinitionHistory.object_revision))]
        # B is retired again as C's activation retired it, so retiring C again brings B back; A never came back.
        assert reasons(b)[-1] == reasons(b)[-3] and reasons(b)[-3].startswith('Changed into ')
        assert not any(reason.startswith('Restored') for reason in reasons(a))
    # The same Undo again is refused and changes nothing.
    h.command('approver', 'policy.restore', UNDO, retired['id'], retired['revision'], status=409)
    assert in_force(h) == (c['id'], 3)
    # Retiring C again brings B back, as the first time.
    current = next(p for p in h.get('approver', '/api/policies?status=active')['policies'] if p['id'] == c['id'])
    retire_latest(h, current, b)


def test_a_refused_undo_of_a_retirement_changes_nothing(h, monkeypatch):
    from apps.api.services import policies
    a, b, c = versions(h)
    retired = retire_latest(h, c, b)

    def refuse(*_, **__):
        require(False, 'INTEGRITY_CONFLICT', 'Refused after the first change of the step', 409)
    monkeypatch.setattr(policies, 'bump_inputs', refuse)
    refused = h.command('approver', 'policy.restore', UNDO, retired['id'], retired['revision'], status=409)
    assert refused['error']['code'] == 'INTEGRITY_CONFLICT'
    # B's retirement in the same step was rolled back with it: B is still in force, never A.
    assert in_force(h) == (b['id'], 4)
    assert statuses(h, a, b, c) == ['retired', 'active', 'retired']


def test_a_retire_never_reactivates_a_superseded_version(h):
    a, b, c = versions(h)
    retire_latest(h, c, b)
    back = next(p for p in h.get('approver', '/api/policies?status=active')['policies'] if p['id'] == b['id'])
    # The ordinary retire the old Undo sent first: B was superseded by C, so A (rank at most 5) must not come back.
    reply = h.command('approver', 'policy.retire', UNDO, back['id'], back['revision'])
    assert reply['restored_ids'] == [] and reply['restored'] == []
    assert statuses(h, a, b, c) == ['retired', 'retired', 'retired']
    # C, the latest approved version, can still be restored on its own.
    retired = next(p for p in h.get('approver', '/api/policies?status=retired')['policies'] if p['id'] == c['id'])
    h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit'}, retired['id'], retired['revision'])
    assert in_force(h) == (c['id'], 3)


@pytest.mark.parametrize('retiring,replaced,superseded', [('c', 'b', False), ('b', 'a', True), ('b', None, False)])
def test_superseded_versions_is_the_one_reactivation_rule(h, retiring, replaced, superseded):
    from apps.api.services.policies import superseded_versions
    made = dict(zip('abc', versions(h)))
    with transaction(h.app.state.engine) as db:
        actor = type('Actor', (), {'department_id': db.get(m.Policy, made['a']['id']).department_id})()
        rows = {key: db.get(m.Policy, row['id']) for key, row in made.items()}
        before = {key: (row.status, row.revision) for key, row in rows.items()}
        old_ids = [made[replaced]['id']] if replaced else []
        assert superseded_versions(db, actor, rows[retiring], old_ids)[0] == (set(old_ids) if superseded else set())
        # A reader: nothing it reads changes.
        assert {key: (row.status, row.revision) for key, row in rows.items()} == before


def test_undo_of_a_bulk_restore_brings_back_the_version_it_retired(h):
    a, b, c = versions(h)
    retired = retire_latest(h, c, b)
    reason = {'reason': 'Back to the latest limit'}
    applied = h.command('approver', 'bulk.apply', {'item_kind': 'policy.restore', 'items': [
        {'target_id': retired['id'], 'expected_revision': retired['revision'], 'payload': reason}], **reason})
    assert in_force(h) == (c['id'], 3)
    # Its Undo retires C again, bringing back exactly B (one step), never leaving A, or nothing, in force.
    [item] = applied['undo']['payload']['items']
    assert (item['item_kind'], item['target_id']) == ('policy.retire', c['id'])
    assert [v['id'] for v in item['payload']['brings_back']] == [b['id']]
    h.command('approver', **applied['undo'])
    assert in_force(h) == (b['id'], 4)
    assert statuses(h, a, b, c) == ['retired', 'active', 'retired']
    # Review finding 3 (bulk): B is back because C's retirement brought it back, so restoring C again still works.
    again = h.command('approver', 'policy.restore', reason, c['id'], now(h, c)['revision'])
    assert [r['id'] for r in again['retired']] == [b['id']] and in_force(h) == (c['id'], 3)


def test_undo_of_a_retirement_needs_the_approvals_retiring_the_returned_version_needs(h):
    from .governance_support import identity
    from .test_policy_transition_approvals import settings
    a, b, c = versions(h)
    settings(h, 2)
    identity(h, 'second_approver', ['approver'])
    h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    retired = h.command('second_approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    assert retired['restored_ids'] == [b['id']] and in_force(h) == (b['id'], 4)
    first = h.command('approver', 'policy.restore', UNDO, c['id'], retired['record']['revision'])
    # One approval of two: nothing changed yet, B stays in force (never A, never nothing).
    assert not first['approval']['complete'] and in_force(h) == (b['id'], 4)
    done = h.command('second_approver', 'policy.restore', UNDO, c['id'], retired['record']['revision'])
    assert done['approval']['complete'] and [r['id'] for r in done['retired']] == [b['id']]
    assert in_force(h) == (c['id'], 3)
    assert statuses(h, a, b, c) == ['retired', 'retired', 'active']


def active_row(h, row):
    return next(p for p in h.get('approver', '/api/policies?status=active')['policies'] if p['id'] == row['id'])


def now(h, row):
    """The version as it is now, in force or retired."""
    return next(p for status in ('active', 'retired') for p in h.get('approver', f'/api/policies?status={status}')['policies']
                if p['id'] == row['id'])


def run(h, role, undo, status=200):
    """A served Undo, as the page sends it."""
    return h.command(role, undo['kind'], undo['payload'], undo.get('target_id'), undo.get('expected_revision'), status=status)


def revise(h, current, limit):
    """A new version of the version in force (rank at most `limit`), approved; it retires `current`."""
    rank = {'id': str(uuid.uuid4()), 'who': {'match': 'all', 'conditions': [
        {'field': 'category_ids', 'op': 'any', 'values': [h.seed['category']]}]},
        'numbers': {'max': {'value': limit, 'level': 'mandatory'}}}
    lines = [rank, {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 6, 'level': 'mandatory'}}}]
    check = h.client('coordinator').post(f'/api/rules/catalogue/{ENTRY}/check', json={'catalogue_version': 2, 'lines': lines})
    assert check.status_code == 200, check.text
    return approve(h, propose(h, ENTRY, lines, catalogue_version=2, reason='Synthetic run limit',
                              acknowledged=[o['line_id'] for o in check.json()['overlaps']],
                              policy_id=current['id'], revision=current['revision'])['record'])


def returned_and_revised(h):
    """A to B to C; C retired (B returns); B revised to D (rank at most 2). C was approved before D."""
    a, b, c = versions(h)
    retired_c = retire_latest(h, c, b)
    d = revise(h, active_row(h, b), 2)
    assert in_force(h) == (d['id'], 2)
    return a, b, c, d, retired_c


@pytest.mark.parametrize('reason', ['Back to the earlier limit', 'Undo activation'])
def test_retiring_a_revision_of_a_returned_version_brings_that_version_back(h, reason):
    # Review B1: C, approved earlier, replaced B before B came back; it does not supersede B now. Also the Undo of
    # D's activation (the page sends this retire), which must bring B back the same way.
    a, b, c, d, _ = returned_and_revised(h)
    reply = h.command('approver', 'policy.retire', {'reason': reason}, d['id'], d['revision'])
    assert reply['restored_ids'] == [b['id']]
    assert in_force(h) == (b['id'], 4)
    assert statuses(h, a, b, c, d) == ['retired', 'active', 'retired', 'retired']


def test_bulk_retire_of_a_revision_of_a_returned_version_and_its_undo(h):
    a, b, c, d, _ = returned_and_revised(h)
    reason = {'reason': 'Back to the earlier limit'}
    applied = h.command('approver', 'bulk.apply', {'item_kind': 'policy.retire', 'items': [
        {'target_id': d['id'], 'expected_revision': d['revision'], 'payload': reason}], **reason})
    assert in_force(h) == (b['id'], 4)
    h.command('approver', **applied['undo'])
    assert in_force(h) == (d['id'], 2)
    assert statuses(h, a, b, c, d) == ['retired', 'retired', 'retired', 'active']


def test_undo_of_an_older_retirement_after_a_newer_approval_changes_nothing(h):
    # B is in force because D's retirement brought it back, not C's: restoring C is not that Undo and is refused.
    a, b, c, d, retired_c = returned_and_revised(h)
    h.command('approver', 'policy.retire', {'reason': 'End the latest version'}, d['id'], d['revision'])
    assert in_force(h) == (b['id'], 4)
    refused = h.command('approver', 'policy.restore', UNDO, c['id'], retired_c['revision'], status=409)
    assert refused['error']['code'] == 'WORKFLOW_STATE'
    assert in_force(h) == (b['id'], 4)
    assert statuses(h, a, b, c, d) == ['retired', 'active', 'retired', 'retired']


def test_retirement_brings_back_is_the_one_decision(h):
    from apps.api.services.policies import retirement_brings_back
    a, b, c, d, _ = returned_and_revised(h)
    with transaction(h.app.state.engine) as db:
        actor = type('Actor', (), {'department_id': db.get(m.Policy, a['id']).department_id})()
        rows = {key: db.get(m.Policy, row['id']) for key, row in zip('abcd', (a, b, c, d))}
        before = {key: (row.status, row.revision) for key, row in rows.items()}
        assert [old.id for old, _ in retirement_brings_back(db, actor, rows['d'])] == [b['id']]
        assert retirement_brings_back(db, actor, rows['c']) == []  # B is in force, not retired
        assert {key: (row.status, row.revision) for key, row in rows.items()} == before


def test_standalone_restore_undo_is_its_exact_inverse(h):
    # Review B2: a restore that retired the version its retirement had brought back returns its exact inverse; the
    # rule sheet sends it, so B applies again at the revision the restore left (never no version in force).
    a, b, c = versions(h)
    retired = retire_latest(h, c, b)
    restored = h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit'}, c['id'], retired['revision'])
    [left] = restored['retired']
    assert left['id'] == b['id'] and in_force(h) == (c['id'], 3)
    undo = restored['undo']
    # One retire of C at the revision the restore left, bringing back exactly B at the revision the restore left it.
    assert (undo['kind'], undo['target_id'], undo['expected_revision']) == ('policy.retire', c['id'], restored['record']['revision'])
    assert undo['payload']['brings_back'] == [{'id': b['id'], 'revision': left['revision']}]
    run(h, 'approver', undo)
    assert in_force(h) == (b['id'], 4)
    assert statuses(h, a, b, c) == ['retired', 'active', 'retired']
    # Used once: the same Undo again is refused and changes nothing.
    run(h, 'approver', undo, status=409)
    assert in_force(h) == (b['id'], 4)
    # Review finding 3: the Undo kept B's history naming C's retirement as what brought it back, so a fresh Restore of C
    # (at its new revision) retires B again and applies, as the first time; and its own Undo works the same way.
    again = h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit'}, c['id'], now(h, c)['revision'])
    assert [r['id'] for r in again['retired']] == [b['id']] and in_force(h) == (c['id'], 3)
    run(h, 'approver', again['undo'])
    assert in_force(h) == (b['id'], 4) and statuses(h, a, b, c) == ['retired', 'active', 'retired']


def test_a_restore_that_retired_nothing_keeps_the_sheet_undo(h):
    a, b, c = versions(h)
    retired = retire_latest(h, c, b)
    h.command('approver', 'policy.retire', {'reason': 'No limit for now'}, b['id'], active_row(h, b)['revision'])
    restored = h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit'}, c['id'], retired['revision'])
    assert restored['retired'] == [] and restored.get('undo') is None
    assert in_force(h) == (c['id'], 3)


def test_two_approval_standalone_restore_undo_waits_then_puts_back_the_version(h):
    from .governance_support import identity
    from .test_policy_transition_approvals import settings
    a, b, c = versions(h)
    settings(h, 2)
    identity(h, 'second_approver', ['approver'])
    for role in ('approver', 'second_approver'):
        retired = h.command(role, 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    for role in ('approver', 'second_approver'):
        restored = h.command(role, 'policy.restore', UNDO, c['id'], retired['record']['revision'])
    assert restored['approval']['complete'] and in_force(h) == (c['id'], 3)
    first = run(h, 'approver', restored['undo'])
    assert not first['approval']['complete'] and in_force(h) == (c['id'], 3)
    run(h, 'second_approver', restored['undo'])
    assert in_force(h) == (b['id'], 4)
    assert statuses(h, a, b, c) == ['retired', 'active', 'retired']


def test_undo_of_a_retirement_refuses_once_the_returned_version_changed(h):
    # Review finding 1: the Undo is bound to the versions the retire brought back, at the revisions it left them.
    a, b, c = versions(h)
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, c['id'], c['revision'])
    undo = retired['undo']
    assert (undo['kind'], undo['target_id']) == ('policy.restore', c['id'])
    assert undo['payload']['retiring'] == [{'id': b['id'], 'revision': retired['restored'][0]['revision']}]
    d = revise(h, active_row(h, b), 2)
    refused = run(h, 'approver', undo, status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW'
    assert in_force(h) == (d['id'], 2) and statuses(h, a, b, c, d) == ['retired', 'retired', 'retired', 'active']


def legacy_group(h):
    from .test_bulk_inverse_gates import generations
    return generations(h, 'legacy_group')


def replace(h, old, maximum):
    """A new version of a legacy rule (its own proposal, approved): it retires `old`."""
    proposed = h.command('coordinator', 'policy.create', {
        'name': old['name'], 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {**old['definition'], 'rule': {**old['definition']['rule'], 'maximum': maximum},
                       'replaces_id': old['id']}})['record']
    return approve(h, proposed)


def test_undo_of_a_group_retirement_refuses_once_a_returned_member_changed_and_a_fresh_restore_works(h):
    # Review finding 1: retire G (A and B come back); D replaces A. G's Undo refuses without changing B or G; a fresh
    # Restore of G (read again, confirmed again) retires B, the one version its retirement still holds in force.
    (a, b), g = legacy_group(h)
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    assert sorted(retired['restored_ids']) == sorted([a['id'], b['id']])
    d = replace(h, active_row(h, a), 3)
    refused = run(h, 'approver', retired['undo'], status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW'
    assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']
    plan = h.get('approver', f"/api/policies/{g['id']}/restoration")
    assert plan['active'] is True and [r['id'] for r in plan['retiring']] == [b['id']]
    shown = [{'id': r['id'], 'revision': r['revision']} for r in plan['retiring']]
    restored = h.command('approver', 'policy.restore', {'reason': 'One rule again', 'retiring': shown}, g['id'], now(h, g)['revision'])
    assert [r['id'] for r in restored['retired']] == [b['id']]
    assert statuses(h, a, b, g, d) == ['retired', 'retired', 'active', 'active']


def test_two_member_group_restore_and_retire_undo_are_admitted_under_the_bulk_limit(h):
    # Review finding 4: with the bulk limit at two, each Undo of a direct retire or restore of a two-member group is
    # one direct step (as the change it undoes), so it is admitted; the limit itself is unchanged.
    from .test_bulk_nested_limits import limits
    (a, b), g = legacy_group(h)
    limits(h, 2)
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    run(h, 'approver', retired['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], now(h, g)['revision'])
    restored = h.command('approver', 'policy.restore', {'reason': 'One rule again'}, g['id'], retired['record']['revision'])
    assert sorted(r['id'] for r in restored['retired']) == sorted([a['id'], b['id']])
    undo = restored['undo']
    assert undo['kind'] == 'policy.retire' and len(undo['payload']['brings_back']) == 2
    run(h, 'approver', undo)
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    # The limit still holds for a bulk change of three records: restoring G in bulk retires A and B again.
    refused = h.command('approver', 'bulk.apply', {'item_kind': 'policy.restore', 'items': [
        {'target_id': g['id'], 'expected_revision': now(h, g)['revision'], 'payload': {'reason': 'One rule again'}}],
        'reason': 'One rule again'}, status=(409, 422))
    assert refused['error']['code'] == 'BULK_ITEM_LIMIT'
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']


def statements(h, read, *rows):
    """How many SQL statements `read` runs (on fresh loads of `rows`), and the policies it loaded."""
    from sqlalchemy import event
    engine, seen = h.app.state.engine, []

    def count(*_):
        seen.append(1)
    with transaction(engine) as db:
        actor = type('Actor', (), {'department_id': h.seed['department_id']})()
        loaded = [db.get(m.Policy, row['id']) for row in rows]
        event.listen(engine, 'before_cursor_execute', count)
        try:
            read(db, actor, *loaded)
        finally:
            event.remove(engine, 'before_cursor_execute', count)
        return len(seen), {key[1][0] for key in db.identity_map.keys() if key[0] is m.Policy}


def test_retire_and_restore_reads_are_bounded(h):
    # Review finding 5: what a retire brings back, and what a restore retires again, is read in a fixed number of
    # statements whatever the number of versions (no read per version), and no unrelated rule of the kind is loaded.
    from apps.api.services.policies import restoration, retirement_brings_back
    unrelated = h.policy({'kind': 'max_duties', 'maximum': 7, 'window': 'week'}, scope={'person_ids': [h.seed['people'][2]]})
    (a, b), two = legacy_group(h)
    single = h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, scope={'person_ids': [h.seed['people'][2]]})
    one = approve(h, h.command('coordinator', 'policy.create', {
        'name': 'Synthetic one-rule group', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {**single['definition'], 'merged_ids': [single['id']]}})['record'])

    def back(db, actor, row):
        return retirement_brings_back(db, actor, row)

    def plan(db, actor, row):
        return restoration(db, actor, row)
    counts, loaded = {}, set()
    for name, group in (('two', two), ('one', one)):
        counts[name, 'back'], seen = statements(h, back, group)
        loaded |= seen
        h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, group['id'], group['revision'])
        counts[name, 'plan'], seen = statements(h, plan, now(h, group))
        loaded |= seen
    assert counts['two', 'back'] == counts['one', 'back'] <= 4 and counts['two', 'plan'] == counts['one', 'plan'] <= 4
    assert unrelated['id'] not in loaded
    assert statuses(h, a, b, two, single, one) == ['active', 'active', 'retired', 'active', 'retired']


def test_restore_after_the_redo_of_a_bulk_retirement_still_retires_the_returned_version(h):
    # Review finding 3 (bulk replay): a bulk retire of C, its Undo, and that Undo's Undo (the retire again, B back).
    # B is back as C's retirement brings it back (its history says so), so a fresh Restore of C retires B again.
    a, b, c = versions(h)
    reason = {'reason': 'Back to the earlier limit'}
    retired = h.command('approver', 'bulk.apply', {'item_kind': 'policy.retire', 'items': [
        {'target_id': c['id'], 'expected_revision': c['revision'], 'payload': reason}], **reason})
    undone = h.command('approver', **retired['undo'])
    assert in_force(h) == (c['id'], 3)
    h.command('approver', **undone['undo'])
    assert in_force(h) == (b['id'], 4) and statuses(h, a, b, c) == ['retired', 'active', 'retired']
    again = h.command('approver', 'policy.restore', {'reason': 'Back to the latest limit'}, c['id'], now(h, c)['revision'])
    assert [r['id'] for r in again['retired']] == [b['id']] and in_force(h) == (c['id'], 3)
    assert statuses(h, a, b, c) == ['retired', 'retired', 'active']


def grouped(h, enabled, group_enabled=True):
    """Legacy versions, each approved enabled or not (`enabled`: an inactive version is approved but does not apply to
    rotas), and the approved group (enabled or not) that replaced them all."""
    rule, people = {'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, h.seed['people']

    def made(name, active, scope, merged=()):
        return approve(h, h.command('coordinator', 'policy.create', {
            'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'active': active,
            'definition': {'rule': rule, 'scope': scope, 'merged_ids': list(merged)}})['record'])
    old = [made(f'Synthetic duty cap {n + 1}', on, {'person_ids': [people[n % len(people)]]}) for n, on in enumerate(enabled)]
    return old, made('Synthetic grouped duty cap', group_enabled, {}, [row['id'] for row in old])


@pytest.mark.parametrize('batched', [False, True])
def test_a_version_approved_in_a_batch_supersedes_a_returned_member_as_one_approved_alone_does(h, batched):
    # G23 review finding 1: retire G (A and B come back), then approve D replacing A, restore G (it retires B again)
    # and retire G again. D was approved after G, so that retire brings back B only, never A beside D, whether D's
    # approval is queued in the same bulk change as the restore and retire or committed by its own command first.
    from .test_bulk_inverse_gates import bulk_item
    (a, b), g = legacy_group(h)
    reason = {'reason': 'Separate the rules'}
    retired = h.command('approver', 'policy.retire', reason, g['id'], g['revision'])['record']
    d = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic newer group', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, 'merged_ids': [a['id']]}})['record']
    if batched:
        h.command('approver', 'bulk.apply', {**reason, 'items': [
            bulk_item('policy.activate', d), bulk_item('policy.restore', retired), bulk_item('policy.retire', retired)]})
    else:
        approve(h, d)
        h.command('approver', 'policy.restore', reason, retired['id'], retired['revision'])
        h.command('approver', 'policy.retire', reason, g['id'], now(h, g)['revision'])
    assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']


def test_approval_order_puts_unstored_approvals_after_stored_ones_in_the_order_written(h):
    # G23 review finding 1: an approval queued by a bulk change (or pending) is later than every stored one, and two of
    # them keep the order they were written in, as storing them does; history of another department, or not in force
    # (a proposal), orders nothing.
    from types import SimpleNamespace
    from apps.api.services.policies import _first_approved
    (a, b), g = legacy_group(h)
    dept, first, second, foreign = h.seed['department_id'], str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    def queued(object_id, status, department=dept):
        return ('policy', SimpleNamespace(id=object_id, department_id=department), 'Synthetic', {'status': status, 'revision': 1})
    with transaction(h.app.state.engine) as db:
        db.info['bulk'] = {'history': [queued(second, 'proposed'), queued(foreign, 'active', str(uuid.uuid4())),
                                       queued(first, 'active'), queued(second, 'active')]}
        try:
            order = _first_approved(db, SimpleNamespace(department_id=dept), [a['id'], g['id'], first, second, foreign])
        finally:
            db.info.pop('bulk')
    from apps.api.services.policies import approved_later
    assert foreign not in order
    for earlier, later in ((a['id'], g['id']), (g['id'], first), (first, second)):
        assert approved_later(order[later], order[earlier]) is True and approved_later(order[earlier], order[later]) is False


def reads(h, change):
    """The SELECTs `change` (one command) runs: all of them, and those of definition history."""
    from sqlalchemy import event
    engine, seen = h.app.state.engine, []

    def capture(_connection, _cursor, statement, *_):
        if statement.lstrip().upper().startswith('SELECT'):
            seen.append(statement)
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        change()
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    return len(seen), sum('definition_history' in statement.lower() for statement in seen)


def test_retire_and_restore_commands_read_in_a_fixed_number_of_statements(h):
    # G23 review findings 3 and 4: the retire of a group (each version comes back as approved before its retirement)
    # and its restore (each retired again: goal and fact guards, the proposers' identities, history) run as many SELECTs
    # in total, and of history, for five versions as for two. A one-version group first warms per-process caches.
    counts = {}
    for size in (1, 2, 5):
        old, g = grouped(h, [True] * size)
        counts[size, 'retire'] = reads(h, lambda: h.command(
            'approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision']))
        assert statuses(h, *old, g) == ['active'] * size + ['retired']
        retired = now(h, g)
        counts[size, 'restore'] = reads(h, lambda: h.command(
            'approver', 'policy.restore', {'reason': 'One rule again'}, retired['id'], retired['revision']))
        assert statuses(h, *old, g) == ['retired'] * size + ['active']
    assert counts[2, 'retire'] == counts[5, 'retire'] and counts[2, 'restore'] == counts[5, 'restore'], counts


def cross_kind_replacement(h, a):
    """D, of another kind (a weekly hours limit), replaces A (it lists A: activating it retires A)."""
    return h.command('coordinator', 'policy.create', {
        'name': 'Synthetic hours limit', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'max_hours', 'hours': 50, 'window': 'week'}, 'merged_ids': [a['id']]}})['record']


@pytest.mark.parametrize('batched', [False, True])
def test_a_version_of_another_kind_supersedes_a_returned_member(h, batched):
    # G23 review finding 1 (second round): G(A, B) retired, A and B back; D of another kind replaces A. Restoring G
    # then retiring G brings back B only, never A beside D, whether D was approved alone or in the same bulk change.
    from .test_bulk_inverse_gates import bulk_item
    (a, b), g = legacy_group(h)
    reason = {'reason': 'Separate the rules'}
    retired = h.command('approver', 'policy.retire', reason, g['id'], g['revision'])['record']
    d = cross_kind_replacement(h, a)
    if batched:
        h.command('approver', 'bulk.apply', {**reason, 'items': [
            bulk_item('policy.activate', d), bulk_item('policy.restore', retired), bulk_item('policy.retire', retired)]})
    else:
        approve(h, d)
        assert statuses(h, a, d) == ['retired', 'active']
        h.command('approver', 'policy.restore', reason, retired['id'], retired['revision'])
        h.command('approver', 'policy.retire', reason, g['id'], now(h, g)['revision'])
    assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']


def test_another_departments_version_never_supersedes_a_returned_member(h):
    # Tenant scope: a version in another department that lists A (a forged reference) supersedes nothing here.
    from .governance_support import second_department
    (a, b), g = legacy_group(h)
    other = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        actor = h.seed['identities']['approver']
        row = m.Policy(department_id=other, name='Synthetic foreign limit', kind='max_hours', status='active', active=True,
                       owner='Test', source='Constructed fixture', created_by=actor, approved_by=actor,
                       starts_on=date(2020, 1, 1),
                       definition={'rule': {'kind': 'max_hours', 'hours': 50, 'window': 'week'}, 'merged_ids': [a['id']]})
        db.add(row)
        db.flush()
        db.add(m.DefinitionHistory(department_id=other, kind='policy', object_id=row.id, object_revision=row.revision,
                                   snapshot={'status': 'active', 'active': True, 'revision': row.revision},
                                   actor_id=actor, reason='Synthetic foreign approval'))
    retired = h.command('approver', 'policy.retire', {'reason': 'Separate the rules'}, g['id'], g['revision'])
    assert sorted(retired['restored_ids']) == sorted([a['id'], b['id']])


@pytest.mark.parametrize('batched', [False, True])
def test_a_replacement_approved_just_before_the_retire_supersedes_without_a_flush(h, batched):
    # G23 review finding 1 (third round): G(A, B) in force; D replaces A (already grouped, so retired); G retired at
    # once after, with no restore (and so no flush) between. Whether D's approval is queued in the same bulk change or
    # stored by its own command, D was approved after G: the retire brings back B only, never A beside D.
    from .test_bulk_inverse_gates import bulk_item
    (a, b), g = legacy_group(h)
    d = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic newer group', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, 'merged_ids': [a['id']]}})['record']
    reason = {'reason': 'Separate the rules'}
    if batched:
        h.command('approver', 'bulk.apply', {**reason, 'items': [bulk_item('policy.activate', d), bulk_item('policy.retire', g)]})
    else:
        approve(h, d)
        h.command('approver', 'policy.retire', reason, g['id'], g['revision'])
    assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']


def first_approval(db, h, row):
    return db.scalars(select(m.DefinitionHistory).where(
        m.DefinitionHistory.department_id == h.seed['department_id'], m.DefinitionHistory.kind == 'policy',
        m.DefinitionHistory.object_id == row['id']).order_by(m.DefinitionHistory.object_revision)).all()


def legacy_history(monkeypatch, *fields, frozen=True):
    """History written from here on as it was stored before `fields` were recorded (no such fields), at one frozen
    time unless not `frozen`: built before it is stored, never changed after (stored history is immutable)."""
    from sqlalchemy import event
    from .clock_support import freeze_clock
    if frozen:
        freeze_clock(monkeypatch)

    def strip(_mapper, _connection, row):
        row.snapshot = {key: value for key, value in row.snapshot.items() if key not in fields}
    event.listen(m.DefinitionHistory, 'before_insert', strip)
    return lambda: event.remove(m.DefinitionHistory, 'before_insert', strip)


def test_approvals_stamped_alike_refuse_rather_than_guess_their_order(h, monkeypatch):
    # G23 review finding 2: G(A, B) in force and D (replacing A) approved, both recorded without a place in the order
    # of writes (as approvals stored before it was recorded) and stored at the very same time. Which came first cannot
    # be told: the retire (and its confirmation) refuses, changing nothing, rather than bring A back beside D or leave
    # it out by an arbitrary tie-break.
    stop = legacy_history(monkeypatch, 'approval_order')
    try:
        (a, b), g = legacy_group(h)
        d = approve(h, h.command('coordinator', 'policy.create', {
            'name': 'Synthetic newer group', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {'rule': {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, 'merged_ids': [a['id']]}})['record'])
    finally:
        stop()
    with transaction(h.app.state.engine) as db:
        stamps = {row.created_at for policy in (g, d) for row in first_approval(db, h, policy)
                  if row.snapshot.get('status') == 'active' and 'approval_order' not in row.snapshot}
    assert len(stamps) == 1
    assert h.get('approver', f"/api/policies/{g['id']}/retirement", status=409)['error']['code'] == 'APPROVAL_ORDER_UNKNOWN'
    refused = h.command('approver', 'policy.retire', {'reason': 'Separate the rules'}, g['id'], g['revision'], status=409)
    assert refused['error']['code'] == 'APPROVAL_ORDER_UNKNOWN'
    assert statuses(h, a, b, g, d) == ['retired', 'retired', 'active', 'active']


def test_a_batch_orders_its_approvals_the_same_once_stored(h):
    # G23 review finding 2: G (grouping A and B) and then D (replacing A) approved in one bulk change. Retired in that
    # same change, G brings back B only; retired after the change is stored, the same (each stored approval keeps its
    # place in the department's order of writes).
    from .test_bulk_inverse_gates import bulk_item

    def setup():
        originals = [h.policy({'kind': 'max_duties', 'maximum': n, 'window': 'week'}, scope={'person_ids': [person]})
                     for n, person in zip((5, 4), h.seed['people'])]

        def proposal(name, merged, maximum):
            return h.command('coordinator', 'policy.create', {
                'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
                'definition': {'rule': {'kind': 'max_duties', 'maximum': maximum, 'window': 'week'},
                               'merged_ids': [row['id'] for row in merged]}})['record']
        return originals, proposal('Synthetic group', originals, 4), proposal('Synthetic newer group', originals[:1], 3)
    reason = {'reason': 'Separate the rules'}
    (a, b), g, d = setup()
    h.command('approver', 'bulk.apply', {**reason, 'items': [
        bulk_item('policy.activate', g), bulk_item('policy.activate', d), bulk_item('policy.retire', g)]})
    queued = statuses(h, a, b, g, d)
    (a2, b2), g2, d2 = setup()
    h.command('approver', 'bulk.apply', {**reason, 'items': [bulk_item('policy.activate', g2), bulk_item('policy.activate', d2)]})
    with transaction(h.app.state.engine) as db:
        orders = [next(row.snapshot['approval_order'] for row in first_approval(db, h, row)
                       if row.snapshot.get('status') == 'active') for row in (g2, d2)]
    assert orders[0] < orders[1]
    h.command('approver', 'policy.retire', reason, g2['id'], now(h, g2)['revision'])
    assert queued == statuses(h, a2, b2, g2, d2) == ['retired', 'active', 'retired', 'active']


def test_a_restore_vote_binds_the_revisions_it_retires_again(h, monkeypatch):
    # G23 review finding 3: a restore needing two approvals binds each vote to the versions it retires again at their
    # revisions. A member at a new revision (confirmed afresh) needs fresh votes: the earlier one is not reused.
    from apps.api.services import policies
    from .governance_support import identity
    from .test_policy_transition_approvals import settings
    settings(h, 2)
    identity(h, 'second_approver', ['approver'])
    (a, b), g = legacy_group(h)
    reason = {'reason': 'Back to the separate rules'}
    h.command('approver', 'policy.retire', reason, g['id'], g['revision'])
    h.command('second_approver', 'policy.retire', reason, g['id'], g['revision'])
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    retired = now(h, g)
    shown = sorted(({'id': row['id'], 'revision': now(h, row)['revision']} for row in (a, b)), key=lambda r: r['id'])
    first = h.command('approver', 'policy.restore', {'reason': 'One rule again', 'retiring': shown}, g['id'], retired['revision'])
    assert first['approval']['complete'] is False
    real = policies.brought_back_by_retirement

    def changed(db, actor, policy, *read, shown=None):
        rows = real(db, actor, policy, *read, shown=shown)
        for old, _ in rows:
            old.revision += 1  # the member changed since the first vote
        return rows
    monkeypatch.setattr(policies, 'brought_back_by_retirement', changed)
    fresh = [{**row, 'revision': row['revision'] + 1} for row in shown]
    second = h.command('second_approver', 'policy.restore', {'reason': 'One rule again', 'retiring': fresh},
                       g['id'], retired['revision'])
    assert second['approval']['complete'] is False and statuses(h, a, b, g) == ['active', 'active', 'retired']


def catalogue_group(h, size):
    """`size` catalogue versions (one per entry), grouped by a legacy rule G that replaced them all."""
    from .test_rule_catalogue_conflicts import approve as approve_version, line, most, propose as propose_version
    entries = ('duties_per_week', 'duties_per_month', 'hours_per_week', 'hours_per_period', 'duties_per_period')
    old = [approve_version(h, propose_version(h, entry, [line(numbers=most(6))])['record']) for entry in entries[:size]]
    return old, approve(h, h.command('coordinator', 'policy.create', {
        'name': f'Synthetic catalogue group {size}', 'owner': 'Test', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'},
                                                  'merged_ids': [row['id'] for row in old]}})['record'])


def dated_group(h, size):
    """`size` legacy versions each scoped to its own date set, and the group G that replaced them all."""
    from .test_date_sets_api import date_set
    old = []
    for n in range(size):
        dates = date_set(h, name=f'Synthetic dates {uuid.uuid4().hex[:8]}')
        condition = {'field': 'date_set_ids', 'values': [dates['id']], 'entry_names': ['Public holiday']}
        old.append(h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, {'conditions': {'conditions': [condition]}}))
    return old, approve(h, h.command('coordinator', 'policy.create', {
        'name': f'Synthetic dated group {size}', 'owner': 'Test', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'max_duties', 'maximum': 4, 'window': 'week'},
                                                  'merged_ids': [row['id'] for row in old]}})['record'])


@pytest.mark.parametrize('shape', ['dated', 'catalogue'])
def test_dated_and_catalogue_groups_retire_and_restore_in_a_fixed_number_of_reads(h, shape):
    # G23 review finding 5: date-set references and catalogue seed lines are read once for the whole group, so the
    # retire and the restore of a group run as many SELECTs in total for four versions as for two (a one-version
    # group warms per-process caches first).
    make = dated_group if shape == 'dated' else catalogue_group
    counts = {}
    for size in (1, 2, 4):
        old, g = make(h, size)
        counts[size, 'retire'] = reads(h, lambda: h.command(
            'approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision']))
        assert statuses(h, *old, g) == ['active'] * size + ['retired']
        retired = now(h, g)
        counts[size, 'restore'] = reads(h, lambda: h.command(
            'approver', 'policy.restore', {'reason': 'One rule again'}, retired['id'], retired['revision']))
        assert statuses(h, *old, g) == ['retired'] * size + ['active']
    assert counts[2, 'retire'] == counts[4, 'retire'] and counts[2, 'restore'] == counts[4, 'restore'], counts


@pytest.mark.parametrize('clock', ['frozen', 'backwards'])
def test_approval_order_holds_whatever_the_clock_says(h, monkeypatch, clock):
    # G23 review finding 1 (fourth round): a bulk change approves G (retiring A and B); then D (replacing A) is approved
    # on its own, with the clock frozen (or set back before G's approval). D was still approved after G: retiring G
    # brings back B only, never A beside D.
    from datetime import timedelta
    from .clock_support import freeze_clock
    from .test_bulk_inverse_gates import bulk_item
    moment = freeze_clock(monkeypatch)
    originals = [h.policy({'kind': 'max_duties', 'maximum': n, 'window': 'week'}, scope={'person_ids': [person]})
                 for n, person in zip((5, 4), h.seed['people'])]
    a, b = originals

    def proposal(name, merged, maximum):
        return h.command('coordinator', 'policy.create', {
            'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {'rule': {'kind': 'max_duties', 'maximum': maximum, 'window': 'week'},
                           'merged_ids': [row['id'] for row in merged]}})['record']
    g, d = proposal('Synthetic group', originals, 4), proposal('Synthetic newer group', [a], 3)
    h.command('approver', 'bulk.apply', {'reason': 'Group the rules', 'items': [bulk_item('policy.activate', g)]})
    if clock == 'backwards':
        freeze_clock(monkeypatch, moment - timedelta(seconds=1))
    approve(h, d)
    h.command('approver', 'policy.retire', {'reason': 'Separate the rules'}, g['id'], now(h, g)['revision'])
    assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']


@pytest.mark.parametrize('change', ['inactive', 'deleted', 'entry_removed'])
def test_a_retire_bringing_back_a_version_whose_date_set_went_away_changes_nothing(h, change):
    # G23 review finding 2 (fourth round): the date sets a group's versions name are read once, and the checks still
    # refuse a set switched off or deleted (date_set.delete switches it off) or an entry it no longer has: the retire
    # changes nothing.
    from apps.api.services.date_sets import date_conditions
    old, g = dated_group(h, 3)
    with transaction(h.app.state.engine, write=True) as db:
        [condition] = date_conditions(db.get(m.Policy, old[1]['id']).definition)
        row = db.get(m.DateSet, condition['values'][0])
        if change == 'entry_removed':
            row.entries = []
        else:
            row.active = False
    code = 'DATE_SET_ENTRY_NAMES' if change == 'entry_removed' else 'DATE_SET_INACTIVE'
    # Its confirmation refuses alike (G23 review finding 3, seventh round): one plan for both, decided before any vote.
    assert h.get('approver', f"/api/policies/{g['id']}/retirement", status=422)['error']['code'] == code
    reply = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'],
                      status=422)
    assert reply['error']['code'] == code
    assert statuses(h, *old, g) == ['retired'] * 3 + ['active'] and now(h, g)['revision'] == g['revision']


def test_date_sets_named_by_many_versions_are_read_once_and_held_through_the_checks(h):
    # G23 review finding 2 (fourth round): the one read keeps its rows until the checks finish, so the checks read no
    # date set again (the session's identity map holds loaded rows only while something refers to them).
    import gc
    from sqlalchemy import event
    from apps.api.auth import authenticate
    from apps.api.services.date_sets import check_policy_references_many
    old, _ = dated_group(h, 4)
    seen = []

    def capture(_connection, _cursor, statement, *_):
        if statement.lstrip().upper().startswith('SELECT') and 'date_sets' in statement.lower():
            seen.append(statement)
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, h.client('approver').cookies['rota_session'])
        definitions = [db.get(m.Policy, row['id']).definition for row in old]
        gc.collect()
        event.listen(h.app.state.engine, 'before_cursor_execute', capture)
        try:
            held = check_policy_references_many(db, actor, definitions)
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', capture)
    assert len(seen) == 1 and len(held) == 4, seen


@pytest.mark.parametrize('outside', [False, True])
def test_undo_of_a_bulk_restore_then_retire_of_a_group_rebases_only_its_own_changes(h, outside):
    # G23 review finding 3 (fourth round): G retired, A and B back in force. One bulk change restores G (retiring A and
    # B again) and retires it (bringing them back). Its Undo names A and B at the revisions the change left them and
    # advances them only past its own earlier steps, so it applies; once another session changed A after the change,
    # the Undo refuses and changes nothing.
    from .test_bulk_inverse_gates import bulk_item
    (a, b), g = legacy_group(h)
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    retired = now(h, g)
    applied = h.command('approver', 'bulk.apply', {'reason': 'Try the group again', 'items': [
        bulk_item('policy.restore', retired, {'reason': 'One rule again'}),
        bulk_item('policy.retire', retired, {'reason': 'Back to the separate rules'})]})
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    undo = applied['undo']
    named = [ref for item in undo['payload']['items'] for field in ('brings_back', 'retiring')
             for ref in item['payload'].get(field) or []]
    assert named and all(ref['revision'] == now(h, ref)['revision'] for ref in named)
    if outside:
        h.command('approver', 'policy.retire', {'reason': 'Another session'}, a['id'], now(h, a)['revision'])
        before = [now(h, row) for row in (a, b, g)]
        refused = h.command('approver', undo['kind'], undo['payload'], status=409)
        assert refused['error']['code'] in {'STALE_REVISION', 'STALE_PREVIEW'}
        assert [now(h, row) for row in (a, b, g)] == before
        return
    h.command('approver', undo['kind'], undo['payload'])
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']


def test_a_restore_that_retires_a_safety_version_again_records_its_signers(h):
    # G23 review finding 5 (fourth round): G (grouping A, a restriction, and B) retired brings A and B back; restoring G
    # retires A again with two independent approvals. Both signers are recorded as having retired A, so neither may
    # then approve a weaker safety rule alone; an approver who signed nothing is not.
    from .governance_support import identity
    from apps.api.services import independence
    from apps.api.services.policies import _own_retired_safety_rules
    person = h.seed['people'][0]

    def made(name, rule, scope, merged=()):
        return approve(h, h.command('coordinator', 'policy.create', {
            'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {'rule': rule, 'scope': scope, 'severity': 'mandatory', 'merged_ids': list(merged)}})['record'])
    a = made('Synthetic restriction', {'kind': 'restriction'}, {'person_id': person})
    b = made('Synthetic duty cap', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, {'person_ids': [person]})
    g = made('Synthetic group', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, {}, [a['id'], b['id']])
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    identity(h, 'second_approver', ['approver'])
    identity(h, 'bystander', ['approver'])
    for role in ('approver', 'second_approver'):
        reply = h.command(role, 'policy.restore', {'reason': 'One rule again'}, g['id'], now(h, g)['revision'])
    assert reply['approval']['complete'] and statuses(h, a, b, g) == ['retired', 'retired', 'active']
    with transaction(h.app.state.engine) as db:
        actor = type('Actor', (), {'department_id': h.seed['department_id']})()
        day = independence.today(db, actor.department_id)

        def retired_by(name):
            return [row['id'] for row in _own_retired_safety_rules(db, actor, h.seed['identities'][name], day)]
        assert retired_by('approver') == [a['id']] and retired_by('second_approver') == [a['id']]
        assert retired_by('bystander') == []


def test_a_version_never_comes_back_beside_the_version_it_replaced(h):
    # G23 review finding 4 (fourth round): D replaces A (its new version). D retired and A back in force, restoring D
    # would leave both in force: its confirmation, its preview and the restore itself refuse alike, changing nothing.
    a = h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'})
    d = replace(h, a, 4)
    assert statuses(h, a, d) == ['retired', 'active']
    h.command('approver', 'policy.retire', {'reason': 'Back to the earlier limit'}, d['id'], now(h, d)['revision'])
    if statuses(h, a)[0] != 'active':
        h.command('approver', 'policy.restore', {'reason': 'Back to the earlier limit'}, a['id'], now(h, a)['revision'])
    assert statuses(h, a, d) == ['active', 'retired']
    for path in ('restoration', 'impact'):
        refused = h.get('approver', f"/api/policies/{d['id']}/{path}", status=409)
        assert refused['error']['code'] == 'WORKFLOW_STATE' and a['name'] in refused['error']['message']
    before = [now(h, row) for row in (a, d)]
    refused = h.command('approver', 'policy.restore', {'reason': 'Newer limit again'}, d['id'], now(h, d)['revision'],
                        status=409)
    assert refused['error']['code'] == 'WORKFLOW_STATE'
    assert [now(h, row) for row in (a, d)] == before


def two_people_rules(h):
    return [h.policy({'kind': 'max_duties', 'maximum': n, 'window': 'week'}, scope={'person_ids': [person]})
            for n, person in zip((5, 4), h.seed['people'])]


def grouping(h, name, merged, maximum):
    """A proposal grouping `merged` (not yet approved)."""
    return h.command('coordinator', 'policy.create', {
        'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'max_duties', 'maximum': maximum, 'window': 'week'},
                       'merged_ids': [row['id'] for row in merged]}})['record']


@pytest.mark.parametrize('vehicle', ['stored', 'one_bulk_change'])
@pytest.mark.parametrize('order', ['group_first', 'replacement_first', 'group_retired_first'])
def test_a_version_comes_back_only_for_the_rule_that_retired_it_and_never_beside_its_owner(h, order, vehicle):
    # G23 review finding 1 (fifth round): G groups A and B; D (grouping A alone) is approved while A is already retired
    # (group_first), or retires A before G is approved (replacement_first). Retiring D while G is in force never brings
    # A back beside G, and once G is retired too (group_retired_first) D's retirement does not bring back A, which G
    # retired. Approved and retired in one bulk change (queued history) or one after the other (stored), alike; the
    # retirement's confirmation says the same.
    from .test_bulk_inverse_gates import bulk_item
    a, b = two_people_rules(h)
    g, d = grouping(h, 'Synthetic group', [a, b], 4), grouping(h, 'Synthetic newer version', [a], 3)
    first, last = (d, g) if order == 'replacement_first' else (g, d)
    first = approve(h, first)
    reason, separate = {'reason': 'Back to the earlier rules'}, {'reason': 'Back to the separate rules'}
    if vehicle == 'stored':
        last = approve(h, last)
        if order == 'group_retired_first':
            h.command('approver', 'policy.retire', separate, g['id'], now(h, g)['revision'])
            assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']
        assert h.get('approver', f"/api/policies/{d['id']}/retirement")['brings_back'] == []
        retired = h.command('approver', 'policy.retire', reason, d['id'], now(h, d)['revision'])
        assert retired['restored_ids'] == []
    else:
        # The approval and both retirements in one bulk change: each later item reads the history the earlier ones
        # queued, not stored.
        items = [bulk_item('policy.activate', last, {'reason': 'Independent review'})]
        if order == 'group_retired_first':
            items.append(bulk_item('policy.retire', now(h, g), separate))
        items.append(bulk_item('policy.retire', now(h, d) if last is g else last, reason))
        h.command('approver', 'bulk.apply', {'reason': 'Approve and retire', 'items': items})
    expected = 'retired' if order == 'group_retired_first' else 'active'
    assert statuses(h, a, b, g, d) == ['retired', 'active' if order == 'group_retired_first' else 'retired', expected, 'retired']


def test_a_restore_in_a_bulk_change_sees_a_replacement_approved_earlier_in_it(h):
    # G23 review finding 2 (fifth round): the restore reads only the rules it depends on, including those this bulk
    # change approved before it (not yet stored): restoring A after approving D (which groups A) is refused, changing
    # nothing.
    from .test_bulk_inverse_gates import bulk_item
    a, b = two_people_rules(h)
    h.command('approver', 'policy.retire', {'reason': 'Ended for the test'}, a['id'], a['revision'])
    d = grouping(h, 'Synthetic newer version', [a], 3)
    refused = h.command('approver', 'bulk.apply', {'reason': 'Approve and restore', 'items': [
        bulk_item('policy.activate', d, {'reason': 'Independent review'}),
        bulk_item('policy.restore', now(h, a), {'reason': 'Back again'})]}, status=409)
    assert refused['error']['code'] == 'WORKFLOW_STATE' and d['name'] in refused['error']['message']
    assert statuses(h, a, b, d) == ['retired', 'active', 'proposed']


@pytest.mark.parametrize('command', ['policy.retire', 'policy.restore'])
@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
@pytest.mark.parametrize('refs', ['valid_and_empty', 'missing_revision', 'stale'])
def test_the_versions_a_retire_or_restore_names_are_validated_whole(h, command, vehicle, refs):
    # G23 review finding 3 (fifth round): the versions a retire brings back (or a restore retires again) are validated as
    # one list before any is used: a valid one beside {} or one without its revision is a validation error (never a
    # crash, nor the valid part taken alone); one at a revision another session left is refused. Nothing changes.
    from .test_bulk_inverse_gates import bulk_item
    (a, b), g = legacy_group(h)
    if command == 'policy.restore':
        h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    field = 'brings_back' if command == 'policy.retire' else 'retiring'
    current = now(h, a)
    named = {'valid_and_empty': [{'id': a['id'], 'revision': current['revision']}, {}],
             'missing_revision': [{'id': a['id']}],
             'stale': [{'id': a['id'], 'revision': current['revision'] + 5},
                       {'id': b['id'], 'revision': now(h, b)['revision']}]}[refs]
    payload = {'reason': 'Synthetic change', field: named}
    before = [now(h, row) for row in (a, b, g)]
    status = 409 if refs == 'stale' else 422
    if vehicle == 'bulk':
        refused = h.command('approver', 'bulk.apply', {'reason': 'Synthetic change',
                                                       'items': [bulk_item(command, now(h, g), payload)]}, status=status)
    else:
        refused = h.command('approver', command, payload, g['id'], now(h, g)['revision'], status=status)
    assert refused['error']['code'] == ('STALE_PREVIEW' if refs == 'stale' else 'SCHEMA_INVALID')
    assert [now(h, row) for row in (a, b, g)] == before


@pytest.mark.parametrize('signed', [True, False])
def test_a_signer_of_a_restore_that_retired_a_safety_rule_cannot_approve_a_weaker_one_alone(h, monkeypatch, signed):
    # G23 review finding (fifth round): G groups A (at least 10 hours' rest) and B; G retired brings them back. A person
    # with audited self-approval signs the restore of G (retiring A again, two approvals): a weaker rest rule they then
    # propose cannot be approved by themselves; one who did not sign is not held to it.
    from packages.domain.time import aware
    from .clock_support import freeze_clock
    from .governance_support import identity
    # The grant is in force on the department's day (as test_retire_then_propose_cannot_self_approve_a_weaker_rule).
    freeze_clock(monkeypatch, aware("2026-10-04T00:00:00+02:00"))
    person = h.seed['people'][1]
    author = identity(h, 'new_author', ['coordinator', 'approver'], person=person)
    identity(h, 'second_approver', ['approver'])
    h.command('admin', 'self_approval.grant', {'identity_id': author, 'actions': ['rule.activate'],
                                               'starts_on': '2026-10-01', 'reason': 'Temporary review cover'})

    def made(name, rule, merged=()):
        return approve(h, h.command('coordinator', 'policy.create', {
            'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {'rule': rule, 'scope': {}, 'severity': 'mandatory', 'merged_ids': list(merged)}})['record'])
    a = made('Synthetic rest', {'kind': 'min_rest', 'hours': 10})
    b = made('Synthetic duty cap', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'})
    g = made('Synthetic group', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, [a['id'], b['id']])
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    for role in ('new_author' if signed else 'approver', 'second_approver'):
        reply = h.command(role, 'policy.restore', {'reason': 'One rule again'}, g['id'], now(h, g)['revision'])
    assert reply['approval']['complete'] and statuses(h, a, b, g) == ['retired', 'retired', 'active']
    weaker = h.command('new_author', 'policy.create', {
        'name': 'Synthetic shorter rest', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'min_rest', 'hours': 8}, 'scope': {}, 'severity': 'mandatory'}})['record']
    attempted = h.command('new_author', 'policy.activate', {'reason': 'Self-approved'}, weaker['id'], weaker['revision'],
                          status=403 if signed else 200)
    if signed:
        assert attempted['error']['code'] == 'SELF_APPROVAL' and 'weakens a safety rule' in attempted['error']['message']
        assert statuses(h, weaker) == ['proposed']
    else:
        assert attempted['record']['status'] == 'active'


def test_a_legacy_retirement_claimed_by_two_rules_is_never_guessed(h, monkeypatch):
    # G23 review finding 1 (sixth round): history stored before retirements recorded the rule that made them. G groups A
    # and B; D (grouping A alone) is approved later. Retiring G brings back B only (D superseded A). Retiring D then
    # cannot tell from A's history whether D retired it (G did): the retire and its confirmation refuse, changing
    # nothing, rather than bring A back.
    a, b = two_people_rules(h)
    stop = legacy_history(monkeypatch, 'retired_by', frozen=False)
    try:
        g = approve(h, grouping(h, 'Synthetic group', [a, b], 4))
        d = approve(h, grouping(h, 'Synthetic newer version', [a], 3))
    finally:
        stop()
    h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], now(h, g)['revision'])
    assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']
    assert h.get('approver', f"/api/policies/{d['id']}/retirement", status=409)['error']['code'] == 'RETIREMENT_OWNER_UNKNOWN'
    refused = h.command('approver', 'policy.retire', {'reason': 'Back to the earlier rules'}, d['id'],
                        now(h, d)['revision'], status=409)
    assert refused['error']['code'] == 'RETIREMENT_OWNER_UNKNOWN' and a['name'] in refused['error']['message']
    assert statuses(h, a, b, g, d) == ['retired', 'active', 'retired', 'active']


@pytest.mark.parametrize('tampered', [False, True])
def test_a_bulk_undo_keeps_which_rule_retired_each_version(h, tampered):
    # G23 review finding 1 (sixth round): a bulk retire of G brings A and B back; its Undo retires them again and
    # restores G. Their history records G as the rule that retired them (from their own history, whatever the Undo's
    # payload says), so retiring G again brings both back.
    from .test_bulk_inverse_gates import bulk_item
    (a, b), g = legacy_group(h)
    retired = h.command('approver', 'bulk.apply', {'reason': 'Back to the separate rules',
                                                   'items': [bulk_item('policy.retire', g)]})
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    undo = retired['undo']['payload']
    if tampered:
        for item in undo['items']:
            item['payload']['retired_by'] = a['id']
    reply = h.command('approver', 'bulk.apply', undo, status=(200, 409, 422) if tampered else 200)
    if 'error' in reply:
        assert statuses(h, a, b, g) == ['active', 'active', 'retired']
        return
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    with transaction(h.app.state.engine) as db:
        assert [db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == 'policy', m.DefinitionHistory.object_id == row['id'])
            .order_by(m.DefinitionHistory.object_revision.desc())).first().snapshot.get('retired_by')
            for row in (a, b)] == [g['id'], g['id']]
    again = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], now(h, g)['revision'])
    assert sorted(again['restored_ids']) == sorted([a['id'], b['id']])


@pytest.mark.parametrize('case', ['plain', 'intervening', 'unrelated_owner', 'legacy', 'queued'])
def test_retiring_a_new_version_of_a_group_brings_back_what_its_lineage_retired(h, monkeypatch, case):
    # G23 review finding 2 (sixth round): H is a new version of G (its lines, a new name, replaces G). G retired A and
    # B, H retired G. Retiring H brings back A and B (H's lineage, G, retired them), but not one another rule in force
    # replaced (approved after H, or before G), and alike for history stored before retirements recorded their rule
    # and for H approved and retired in one bulk change. G stays retired.
    from .test_bulk_inverse_gates import bulk_item
    a, b = two_people_rules(h)
    if case == 'unrelated_owner':
        approve(h, grouping(h, 'Synthetic earlier owner', [a], 5))
    stop = legacy_history(monkeypatch, 'retired_by', frozen=False) if case == 'legacy' else (lambda: None)
    try:
        g = approve(h, grouping(h, 'Synthetic group', [a, b], 4))
        proposed = h.command('coordinator', 'policy.create', {
            'name': 'Synthetic renamed group', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {**g['definition'], 'rule': {**g['definition']['rule'], 'maximum': 3}, 'replaces_id': g['id']}})['record']
        reason = {'reason': 'Back to the separate rules'}
        if case == 'queued':
            h.command('approver', 'bulk.apply', {'reason': 'Approve and retire', 'items': [
                bulk_item('policy.activate', proposed, {'reason': 'Independent review'}),
                bulk_item('policy.retire', proposed, reason)]})
        else:
            renamed = approve(h, proposed)
            assert statuses(h, a, b, g, renamed) == ['retired', 'retired', 'retired', 'active']
    finally:
        stop()
    if case == 'intervening':
        approve(h, grouping(h, 'Synthetic later owner', [a], 3))
    if case != 'queued':
        returning = 'BA' if case in ('intervening', 'unrelated_owner') else 'AB'
        expected = sorted(row['id'] for row in (a, b) if row is b or returning == 'AB')
        assert sorted(row['id'] for row in h.get('approver', f"/api/policies/{renamed['id']}/retirement")['brings_back']) == expected
        retired = h.command('approver', 'policy.retire', reason, renamed['id'], now(h, renamed)['revision'])
        assert sorted(retired['restored_ids']) == expected
    a_back = case not in ('intervening', 'unrelated_owner')
    assert statuses(h, a, b, g, proposed) == ['active' if a_back else 'retired', 'active', 'retired', 'retired']


def test_a_restore_whose_date_set_is_switched_off_is_refused_by_its_confirmation_and_preview(h):
    # G23 review finding 3 (sixth round): a rule naming a date set is retired and the set switched off. Its restore,
    # the restore's confirmation and its impact preview refuse alike (DATE_SET_INACTIVE), changing nothing.
    from .test_date_sets_api import date_set
    dates = date_set(h, name='Synthetic restore dates')
    condition = {'field': 'date_set_ids', 'values': [dates['id']], 'entry_names': ['Public holiday']}
    row = h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, {'conditions': {'conditions': [condition]}})
    retired = h.command('approver', 'policy.retire', {'reason': 'Ended for the test'}, row['id'], row['revision'])['record']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.DateSet, dates['id']).active = False
    for path in ('restoration', 'impact'):
        assert h.get('approver', f"/api/policies/{row['id']}/{path}", status=422)['error']['code'] == 'DATE_SET_INACTIVE'
    refused = h.command('approver', 'policy.restore', {'reason': 'Back again'}, row['id'], retired['revision'], status=422)
    assert refused['error']['code'] == 'DATE_SET_INACTIVE' and statuses(h, row) == ['retired']


def new_version(h, g, name, maximum, **definition):
    """A proposal for a new version of `g` (its lines, as the page copies them, and `maximum`)."""
    return h.command('coordinator', 'policy.create', {
        'name': name, 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {**g['definition'], 'rule': {**g['definition']['rule'], 'maximum': maximum}, 'replaces_id': g['id'],
                       **definition}})['record']


def transition_votes(h, row):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(func.count()).select_from(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == 'policy_transition_approval', m.DefinitionHistory.object_id == row['id']))


@pytest.mark.parametrize('writer', [True, False])
@pytest.mark.parametrize('blocked', [False, True])
@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
def test_undo_of_approving_a_new_version_of_a_group_puts_back_the_group_alone_or_nothing(h, monkeypatch, vehicle,
                                                                                          blocked, writer):
    check_group_activation_undo(h, monkeypatch, vehicle, blocked, writer, renamed=False)


@pytest.mark.parametrize('writer', [True, False])
@pytest.mark.parametrize('blocked', [False, True])
@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
def test_undo_of_approving_a_renamed_group_restores_the_group_alone_or_nothing(h, monkeypatch, vehicle, blocked, writer):
    check_group_activation_undo(h, monkeypatch, vehicle, blocked, writer, renamed=True)


def check_group_activation_undo(h, monkeypatch, vehicle, blocked, writer, *, renamed):
    # H replaces G keeping its grouped ids. Undo retires H and restores G alone, or leaves everything unchanged
    # on conflict. A rename distinguishes their legacy approvals. Matching names remain ambiguous without an owner.
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)
    g = approve(h, grouping(h, 'Synthetic group', [a, b], 4))
    proposed = new_version(h, g, 'Synthetic renamed group' if renamed else g['name'], 3)
    if vehicle == 'direct':
        activated = h.command('approver', 'policy.activate', {'reason': 'Independent review'}, proposed['id'],
                              proposed['revision'])
    else:
        activated = h.command('approver', 'bulk.apply', {'reason': 'Approve', 'items': [
            bulk_item('policy.activate', proposed, {'reason': 'Independent review'})]})
    assert activated['undo']['kind'] == 'bulk.apply'
    assert statuses(h, a, b, g, proposed) == ['retired', 'retired', 'retired', 'active']
    if blocked:
        new_version(h, now(h, g), 'Synthetic other version', 2, merged_ids=[])
    before = [now(h, row) for row in (a, b, g, proposed)]
    reply = h.command('approver', 'bulk.apply', activated['undo']['payload'],
                      status=200 if (writer or renamed) and not blocked else 409)
    if (writer or renamed) and not blocked:
        assert statuses(h, a, b, g, proposed) == ['retired', 'retired', 'active', 'retired']
        assert [now(h, row)['revision'] for row in (a, b)] == [row['revision'] for row in before[:2]]
        return
    assert reply['error']['code'] == ('WORKFLOW_STATE' if writer or renamed else 'RETIREMENT_OWNER_UNKNOWN')
    assert [now(h, row) for row in (a, b, g, proposed)] == before


@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
@pytest.mark.parametrize('reason', ['Changed into another arrangement', 'Grouped into Synthetic group: by hand'])
def test_a_retirement_by_hand_never_reads_as_one_a_grouping_made(h, vehicle, reason):
    # G23 review finding 2 (seventh round): the reasons an activation writes when it retires the versions it groups or
    # changes are its own. A retirement by hand giving one is refused, changing nothing.
    from .test_bulk_inverse_gates import bulk_item
    a, _ = two_people_rules(h)
    if vehicle == 'direct':
        refused = h.command('approver', 'policy.retire', {'reason': reason}, a['id'], a['revision'], status=422)
    else:
        refused = h.command('approver', 'bulk.apply', {'reason': reason, 'items': [
            bulk_item('policy.retire', a, {'reason': 'Tidy up'})]}, status=(409, 422))
    assert refused['error']['code'] == 'RESERVED_REASON'
    assert statuses(h, a) == ['active'] and now(h, a)['revision'] == a['revision']


def last_history(h, row):
    with transaction(h.app.state.engine) as db:
        return db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == 'policy', m.DefinitionHistory.object_id == row['id'])
            .order_by(m.DefinitionHistory.object_revision.desc())).first()


@pytest.mark.parametrize('size', [1, 2])
@pytest.mark.parametrize('reason,untrimmed', [('', False), ('', True), ('Independent review', False)])
def test_legacy_activation_undo_restores_exact_duty_limits_and_history(h, monkeypatch, size, reason, untrimmed):
    from apps.api.services import common, policies
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    members = two_people_rules(h)[:size]
    proposal = grouping(h, 'Duty limits', members, 3)
    with monkeypatch.context() as patch:
        if untrimmed:
            patch.setattr(policies, 'history_reason', lambda text: text[:500])
        owner = h.command('approver', 'policy.activate', {'reason': reason}, proposal['id'], proposal['revision'])['record']
    prefix = 'Changed into' if size == 1 else 'Grouped into'
    expected = f'{prefix} Duty limits: {reason}'
    for member in members:
        retirement = last_history(h, member)
        assert retirement.reason == (expected if untrimmed else expected.rstrip())
        assert 'retired_by' not in retirement.snapshot
    assert statuses(h, *members, owner) == ['retired'] * size + ['active']
    # The page undoes a single activation with this retire (api.ts, activationUndo).
    undone = h.command('approver', 'policy.retire', {'reason': 'Undo activation'}, owner['id'], owner['revision'])
    assert undone['restored_ids'] == [row['id'] for row in members]
    assert statuses(h, *members, owner) == ['active'] * size + ['retired']
    for member in members:
        restored = last_history(h, member)
        assert restored.snapshot['active'] and restored.snapshot['status'] == 'active'
        assert restored.reason == 'Restored because Duty limits was retired: Undo activation'
        assert active_row(h, member)['definition'] == member['definition']
    with transaction(h.app.state.engine) as db:
        events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == owner['id'],
            m.AuditEvent.action.in_(['policy.activate', 'policy.retire'])))
        assert {event.action: event.reason for event in events} == {'policy.activate': reason, 'policy.retire': 'Undo activation'}


def test_blank_approval_undo_restores_mandatory_rest_in_the_schedule(h, monkeypatch):
    from apps.api.services import common
    from packages.domain.conditions import active_rules
    from .governance_support import retirement_vote
    from .test_rule_catalogue_api import line
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    kind = 'rest_after_duty_run'
    settings = {'assignment_type_ids': [h.seed['type']], 'run_days': 2}
    rest = line(numbers={'min': {'value': 12, 'level': 'mandatory'}}, settings={kind: settings})
    old = approve(h, propose(h, kind, [rest], catalogue_version=2)['record'])
    changed = {**rest, 'numbers': {'min': {'value': 14, 'level': 'mandatory'}}}
    new = propose(h, kind, [changed], catalogue_version=2, policy_id=old['id'], revision=old['revision'])['record']
    h.command('coordinator', 'policy.activate', {}, new['id'], new['revision'], status=403)
    owner = h.command('approver', 'policy.activate', {}, new['id'], new['revision'])['record']
    pending = h.command('approver', 'policy.retire', {'reason': 'Undo activation'}, owner['id'], owner['revision'])
    assert not pending['approval']['complete'] and statuses(h, old, owner) == ['retired', 'active']
    assert retirement_vote(h, owner, 'Undo activation')['approval']['complete']
    assert statuses(h, old, owner) == ['active', 'retired']
    [effective] = [p for p in active_rules(h.snapshot(h.workspace())) if p['id'] in (old['id'], owner['id'])]
    assert effective['id'] == old['id'] and effective['definition']['severity'] == 'mandatory'
    assert effective['definition']['rule'] == {'kind': kind, **settings, 'hours': 12}


@pytest.mark.parametrize('reason,untrimmed', [('', False), ('', True), ('Independent review', False)])
def test_legacy_replacement_keeps_the_group_lineage(h, monkeypatch, reason, untrimmed):
    from apps.api.services import common, policies
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    members = two_people_rules(h)
    group = approve(h, grouping(h, 'Duty limits', members, 4))
    proposal = new_version(h, group, 'Revised limits', 3)
    with monkeypatch.context() as patch:
        if untrimmed:
            patch.setattr(policies, 'history_reason', lambda text: text[:500])
        activated = h.command('approver', 'policy.activate', {'reason': reason}, proposal['id'], proposal['revision'])
    shown = h.get('approver', f"/api/policies/{proposal['id']}/retirement")['brings_back']
    assert {row['id'] for row in shown} == {row['id'] for row in members}
    # An activation Undo is narrower than retiring the whole lineage.
    run(h, 'approver', activated['undo'])
    assert statuses(h, *members, group, proposal) == ['retired', 'retired', 'active', 'retired']


@pytest.mark.parametrize('replacement', [False, True])
def test_blank_retirement_label_needs_the_activation_transition(h, monkeypatch, replacement):
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    members = two_people_rules(h)
    proposal = grouping(h, 'Duty limits', members, 4)
    if replacement:
        proposal = new_version(h, approve(h, proposal), 'Revised limits', 3)
    stop = legacy_history(monkeypatch, 'approval_transition', frozen=False)
    try:
        owner = h.command('approver', 'policy.activate', {}, proposal['id'], proposal['revision'])['record']
    finally:
        stop()
    refused = h.command('approver', 'policy.retire', {'reason': 'Undo activation'}, owner['id'], owner['revision'], status=409)
    assert refused['error']['code'] == 'RETIREMENT_OWNER_UNKNOWN'
    assert statuses(h, *members, owner) == ['retired', 'retired', 'active']


@pytest.mark.parametrize('writer', [True, False])
def test_a_retirement_by_hand_records_no_rule_and_a_stored_look_alike_is_never_taken_for_one(h, monkeypatch, writer):
    # G23 review finding 2 (seventh round): a retirement by hand records that no rule retired it (retired_by None),
    # distinct from history stored before retirements recorded their rule (no such field); the previous format (writer
    # off) records nothing new. History stored by hand earlier with a reason that looks like a grouping's ("Changed into
    # another arrangement") is never taken for one: G, grouping A and B after A was retired so, brings back only B.
    from sqlalchemy import event
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)
    by_hand = h.command('approver', 'policy.retire', {'reason': 'No longer needed'}, b['id'], b['revision'])['record']
    snapshot = last_history(h, by_hand).snapshot
    assert ('retired_by' in snapshot, snapshot.get('retired_by')) == ((True, None) if writer else (False, None))
    h.command('approver', 'policy.restore', {'reason': 'Needed again'}, b['id'], by_hand['revision'])

    def look_alike(_mapper, _connection, row):
        if row.object_id == a['id'] and row.snapshot.get('status') == 'retired':
            row.snapshot = {key: value for key, value in row.snapshot.items() if key != 'retired_by'}
            row.reason = 'Changed into another arrangement'
    event.listen(m.DefinitionHistory, 'before_insert', look_alike)
    try:
        h.command('approver', 'policy.retire', {'reason': 'Ended for the test'}, a['id'], a['revision'])
    finally:
        event.remove(m.DefinitionHistory, 'before_insert', look_alike)
    assert last_history(h, a).reason == 'Changed into another arrangement'
    g = approve(h, grouping(h, 'another arrangement', [a, b], 4))
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    assert [row['id'] for row in h.get('approver', f"/api/policies/{g['id']}/retirement")['brings_back']] == [b['id']]
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    assert retired['restored_ids'] == [b['id']] and statuses(h, a, b, g) == ['retired', 'active', 'retired']


def goal_group(h, *, bulk=False):
    """A balance goal A, grouped into G (approved: A retired), and G retired (A in force again)."""
    spec = {'kind': 'balance_goal', 'metric': 'hours', 'aim': 'target', 'amount': 10,
            'period': 'custom', 'starts_on': '2026-01-01', 'ends_on': '2027-12-31'}
    a = h.policy(spec, severity='advisory')
    g = approve(h, h.command('coordinator', 'policy.create', {
        'name': 'Synthetic grouped goal', 'owner': 'Test', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': spec, 'severity': 'advisory', 'merged_ids': [a['id']]}})['record'])
    if bulk:
        from .test_bulk_inverse_gates import bulk_item
        change = h.command('approver', 'bulk.apply', {'reason': 'Back to the separate goal',
                                                       'items': [bulk_item('policy.retire', g)]})
        return spec, a, change
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the separate goal'}, g['id'], g['revision'])
    assert retired['restored_ids'] == [a['id']]
    return spec, a, retired['record']


@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
def test_a_restore_retiring_a_returned_goal_with_personal_targets_is_refused_before_any_vote(h, vehicle):
    # G23 review finding 3 (seventh round): restoring G would retire again the balance goal its retirement brought back;
    # a personal target now depends on that goal. The restore's confirmation, its preview and the restore itself refuse
    # alike (GOAL_HAS_PERSONAL_TARGETS) before any vote is recorded, changing nothing.
    from .governance_support import identity
    from .test_bulk_inverse_gates import bulk_item
    from .test_policy_transition_approvals import settings
    spec, a, g = goal_group(h)
    current = now(h, a)
    add_personal_target(h, spec, a, current)
    settings(h, 2)
    identity(h, 'second_approver', ['approver'])
    for path in ('restoration', 'impact'):
        assert h.get('approver', f"/api/policies/{g['id']}/{path}", status=409)['error']['code'] == 'GOAL_HAS_PERSONAL_TARGETS'
    payload = {'reason': 'One goal again', 'retiring': [{'id': a['id'], 'revision': current['revision']}]}
    if vehicle == 'direct':
        refused = h.command('approver', 'policy.restore', payload, g['id'], g['revision'], status=409)
    else:
        refused = h.command('approver', 'bulk.apply', {'reason': 'One goal again', 'items': [
            bulk_item('policy.restore', g, payload)]}, status=409)
    assert refused['error']['code'] == 'GOAL_HAS_PERSONAL_TARGETS'
    assert transition_votes(h, g) == 0 and statuses(h, a, g) == ['active', 'retired']
    assert now(h, a)['revision'] == current['revision'] and now(h, g)['revision'] == g['revision']


def add_personal_target(h, spec, a, current):
    from .test_scheduling_facts_api import decide
    decide(h, h.command('coordinator', 'person.workload.propose', {
        'kind': 'target', 'person_id': h.seed['people'][0], 'catalogue_id': 'fair_share',
        'goal_ref': {'policy_id': a['id'], 'revision': current['revision']},
        'line': {'id': str(uuid.uuid4()), 'numbers': {'target': {'value': 7, 'level': 'medium'}},
                 'settings': {'balance_goal': {key: value for key, value in spec.items() if key not in ('kind', 'amount')}}},
        'reason': 'Synthetic personal share'})['fact'])


def test_retiring_a_new_version_reads_its_lineage_in_the_same_statements_whatever_its_depth(h):
    # G23 review finding 4 (seventh round): what retiring a new version brings back reads its earlier versions in a fixed
    # number of statements, however many versions came before (H replacing G, or H2 replacing H1 replacing G).
    from apps.api.services.policies import retirement_brings_back

    def chain(depth):
        a, b = two_people_rules(h)
        head = approve(h, grouping(h, f'Synthetic group {depth}', [a, b], 4))
        for n in range(depth):
            head = approve(h, new_version(h, now(h, head), f'Synthetic version {depth}.{n}', 3 - n))
        return sorted([a['id'], b['id']]), head
    counts = {}
    for depth in (1, 2):
        expected, head = chain(depth)
        counts[depth], _ = statements(h, lambda db, actor, row: retirement_brings_back(db, actor, row), head)
        assert sorted(r['id'] for r in h.get('approver', f"/api/policies/{head['id']}/retirement")['brings_back']) == expected
    assert counts[1] == counts[2], counts


def test_the_previous_history_and_undo_formats_are_written_until_the_writer_is_switched_on(h, monkeypatch):
    # G23 review finding 5 (seventh round), DELIVERY.md § Rollback-safe stored formats: reader first. With the writer off
    # (the default) history and Undo payloads are written in the previous format only, which the previous release reads:
    # no rule recorded on a retirement, no approval order, no versions named in an Undo. A group's retirement and its
    # Undo work as before; a restore alone, which only the new format can tell retires the versions in force again, is
    # refused as before, changing nothing.
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    a, b = two_people_rules(h)
    g = approve(h, grouping(h, 'Synthetic group', [a, b], 4))
    retired = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], g['revision'])
    assert sorted(retired['restored_ids']) == sorted([a['id'], b['id']])
    undo = retired['undo']
    assert undo['kind'] == 'bulk.apply'
    assert all(set(item['payload']) <= {'reason', 'retirement_reason', 'retirement_votes'} for item in undo['payload']['items'])
    before = [now(h, row) for row in (a, b, g)]
    refused = h.command('approver', 'policy.restore', {'reason': 'One rule again'}, g['id'], now(h, g)['revision'], status=409)
    assert refused['error']['code'] == 'WORKFLOW_STATE' and [now(h, row) for row in (a, b, g)] == before
    h.command('approver', 'bulk.apply', undo['payload'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    again = h.command('approver', 'policy.retire', {'reason': 'Back to the separate rules'}, g['id'], now(h, g)['revision'])
    assert sorted(again['restored_ids']) == sorted([a['id'], b['id']])
    with transaction(h.app.state.engine) as db:
        rows = db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.kind == 'policy', m.DefinitionHistory.object_id.in_([a['id'], b['id'], g['id']]))).all()
        assert len(rows) >= 9 and not any(set(common.RULE_PROVENANCE_FIELDS) & set(row.snapshot) for row in rows)
        assert all(not set(item['payload']) - {'reason', 'retirement_reason', 'retirement_votes'}
                   for receipt in db.scalars(select(m.CommandReceipt).where(m.CommandReceipt.department_id == h.seed['department_id']))
                   for item in ((receipt.result or {}).get('undo') or {}).get('payload', {}).get('items', [])
                   if str(item.get('item_kind')).startswith('policy.'))


@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
@pytest.mark.parametrize('undo_writer', [False, True])
def test_restore_after_writer_rollback_has_an_atomic_inverse(h, monkeypatch, vehicle, undo_writer):
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    (a, b), g = legacy_group(h)
    retired = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])['record']
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    reason = {'reason': 'Together again'}
    if vehicle == 'direct':
        def restore():
            return h.command('approver', 'policy.restore', reason, g['id'], retired['revision'], key='restore-after-rollback')
        restored = restore()
        assert restore() == restored
    else:
        restored = h.command('approver', 'bulk.apply', {**reason, 'items': [bulk_item('policy.restore', retired)]})
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.CommandReceipt, restored['receipt_id']).result
        if vehicle == 'direct':
            assert 'undo' not in stored and 'retired' not in stored
        else:
            for alias in ('items', 'rows'):
                assert all('retired' not in part for item in stored[alias] for part in item['results'])
            assert all(set(item['payload']) <= {'reason', 'retirement_reason'} for item in stored['undo']['payload']['items'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    assert all('retired_by' not in last_history(h, row).snapshot for row in (a, b))
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', undo_writer)
    undone = run(h, 'approver', restored['undo'])
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    # Redo, then the next retirement: the group still owns the versions the redo retired again.
    run(h, 'approver', undone['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    again = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], now(h, g)['revision'])
    assert set(again['restored_ids']) == {a['id'], b['id']}
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']


@pytest.mark.parametrize('writer', [False, True])
@pytest.mark.parametrize('approval_reason', ['Independent review', 'by hand', ''])
def test_exact_legacy_manual_reason_does_not_transfer_ownership(h, monkeypatch, writer, approval_reason):
    from sqlalchemy import event
    from apps.api.services import common
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)

    def manual(_mapper, _connection, row):
        if row.object_id == a['id'] and row.snapshot.get('status') == 'retired':
            row.snapshot = {key: value for key, value in row.snapshot.items() if key != 'retired_by'}
            row.reason = 'Grouped into Synthetic group: by hand' if approval_reason else 'Grouped into Synthetic group:'
    event.listen(m.DefinitionHistory, 'before_insert', manual)
    try:
        h.command('approver', 'policy.retire', {'reason': 'By hand'}, a['id'], a['revision'])
    finally:
        event.remove(m.DefinitionHistory, 'before_insert', manual)
    proposal = grouping(h, 'Synthetic group', [a, b], 4)
    g = h.command('approver', 'policy.activate', {'reason': approval_reason}, proposal['id'], proposal['revision'])['record']
    assert [row['id'] for row in h.get('approver', f"/api/policies/{g['id']}/retirement")['brings_back']] == [b['id']]
    retired = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])
    assert retired['restored_ids'] == [b['id']] and statuses(h, a, b, g) == ['retired', 'active', 'retired']


@pytest.mark.parametrize('writer', [False, True])
@pytest.mark.parametrize('conflict', ['proposal', 'personal_target'])
def test_governed_undo_refuses_before_recording_any_vote(h, monkeypatch, writer, conflict):
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    from .test_policy_transition_approvals import settings
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    if conflict == 'personal_target':
        spec, a, change = goal_group(h, bulk=True)
        add_personal_target(h, spec, a, now(h, a))
        code = 'GOAL_HAS_PERSONAL_TARGETS'
    else:
        (a, b), g = legacy_group(h)
        change = h.command('approver', 'bulk.apply', {'reason': 'Separate rules', 'items': [bulk_item('policy.retire', g)]})
        new_version(h, now(h, g), 'Synthetic other version', 2, merged_ids=[])
        code = 'WORKFLOW_STATE'
    settings(h, 2)
    rows = [{'id': item['target_id']} for item in change['undo']['payload']['items']]
    before = [now(h, row) for row in rows]
    refused = run(h, 'approver', change['undo'], status=409)
    assert refused['error']['code'] == code
    assert [now(h, row) for row in rows] == before
    assert all(transition_votes(h, row) == 0 for row in rows)


@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
def test_writer_activation_preserves_legacy_group_retirements_on_undo(h, monkeypatch, vehicle):
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    (a, b), g = legacy_group(h)
    if vehicle == 'direct':
        change = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])
    else:
        change = h.command('approver', 'bulk.apply', {'reason': 'Separate rules', 'items': [bulk_item('policy.retire', g)]})
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', True)
    run(h, 'approver', change['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    for row in (a, b):
        assert 'retired_by' not in last_history(h, row).snapshot
    again = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], now(h, g)['revision'])
    assert sorted(again['restored_ids']) == sorted([a['id'], b['id']])


@pytest.mark.parametrize('stale', [False, True])
def test_legacy_direct_group_undo_fits_a_two_item_limit(h, monkeypatch, stale):
    from apps.api.services import common
    from .test_bulk_nested_limits import limits
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    (a, b), g = legacy_group(h)
    limits(h, 2)
    change = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])
    assert change['undo']['kind'] == 'policy.restore'
    with transaction(h.app.state.engine) as db:
        assert 'undo' not in db.get(m.CommandReceipt, change['receipt_id']).result
    if stale:
        replace(h, now(h, a), 3)
        before = [now(h, row) for row in (a, b, g)]
        refused = run(h, 'approver', change['undo'], status=409)
        assert refused['error']['code'] == 'STALE_PREVIEW'
        assert [now(h, row) for row in (a, b, g)] == before
    else:
        restored = run(h, 'approver', change['undo'])
        assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
        run(h, 'approver', restored['undo'])
        assert statuses(h, a, b, g) == ['active', 'active', 'retired']


def test_bulk_retire_uses_ordinary_batch_reason_over_an_item_reason(h):
    from .test_bulk_inverse_gates import bulk_item
    a, _ = two_people_rules(h)
    h.command('approver', 'bulk.apply', {'reason': 'Tidy up', 'items': [
        bulk_item('policy.retire', a, {'reason': 'Grouped into Synthetic group: by hand'})]})
    assert statuses(h, a) == ['retired'] and last_history(h, a).reason == 'Tidy up'


@pytest.mark.parametrize('writer', [False, True])
def test_mixed_undo_cannot_partly_retire_returned_rules_while_waiting_for_votes(h, monkeypatch, writer):
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a = h.policy({'kind': 'min_rest', 'hours': 10})
    b = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    g = approve(h, grouping(h, 'Synthetic group', [a, b], 4))
    unrelated = grouping(h, 'Synthetic other proposal', [], 3)
    changed = h.command('approver', 'bulk.apply', {'reason': 'Separate rules and decline proposal', 'items': [
        bulk_item('policy.retire', g), bulk_item('policy.decline', unrelated)]})
    rows = (a, b, g, unrelated)
    assert statuses(h, *rows) == ['active', 'active', 'retired', 'retired']
    before = [now(h, row) for row in rows]
    refused = run(h, 'approver', changed['undo'], status=409)
    assert refused['error']['code'] == 'BULK_UNDO_UNAVAILABLE'
    assert statuses(h, *rows) == ['active', 'active', 'retired', 'retired']
    assert [now(h, row) for row in rows] == before
    assert all(transition_votes(h, row) == 0 for row in rows)


@pytest.mark.parametrize('kind,field', [('policy.retire', 'brings_back'), ('policy.restore', 'retiring')])
@pytest.mark.parametrize('writer', [False, True])
def test_staging_never_discards_or_writes_an_unreadable_rule_guard(h, monkeypatch, kind, field, writer):
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    (a, b), g = legacy_group(h)
    if kind == 'policy.restore':
        g = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])['record']
    # Even an empty confirmation is a guard. Neither a stale revision nor an empty list may be discarded.
    shown = [] if kind == 'policy.retire' else [{'id': a['id'], 'revision': a['revision']}]
    body = {'reason': 'Apply confirmed decision', 'items': [bulk_item(kind, g, {field: shown})]}
    staged = h.command('approver', 'bulk.stage', {'payload': body}, status=200 if writer else 409)
    if writer:
        assert staged['staged']['payload']['items'][0]['payload'][field] == shown
    else:
        assert staged['error']['code'] == 'BULK_STAGE_UNAVAILABLE'
        with transaction(h.app.state.engine) as db:
            assert not db.scalar(select(m.BulkStaged.id).where(m.BulkStaged.department_id == h.seed['department_id']))
    before = [now(h, row) for row in (a, b, g)]
    refused = h.command('approver', 'bulk.apply', body, status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW'
    assert [now(h, row) for row in (a, b, g)] == before


def test_legacy_direct_undo_uses_encoded_bulk_size_for_long_reasons(h, monkeypatch):
    from apps.api.services import bulk, common
    from .test_bulk_nested_limits import limits
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    a, b = two_people_rules(h)
    proposal = grouping(h, 'Synthetic group', [a, b], 4)
    g = h.command('approver', 'policy.activate', {'reason': 'Long review ' + 'é' * 470},
                  proposal['id'], proposal['revision'])['record']
    limits(h, 3)
    monkeypatch.setattr(bulk, 'BULK_PAYLOAD_BYTES', 2000)
    changed = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])
    assert changed['undo']['kind'] == 'policy.restore'
    assert len(changed['restored']) == 2
    refused = h.command('approver', 'bulk.apply', {'reason': 'Long review ' + 'é' * 470, 'items': [
        {'item_kind': 'policy.restore', 'target_id': g['id'], 'expected_revision': changed['record']['revision']}]}, status=413)
    assert refused['error']['code'] == 'BULK_PAYLOAD_LIMIT'
    run(h, 'approver', changed['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']


def test_ordinary_bulk_retire_and_restore_is_not_proof_of_group_ownership(h, monkeypatch):
    from sqlalchemy import event
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    a, b = two_people_rules(h)
    proposal = grouping(h, 'Synthetic group', [a, b], 4)
    g = h.command('approver', 'policy.activate', {'reason': 'by hand'}, proposal['id'], proposal['revision'])['record']
    h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])

    def legacy_manual(_mapper, _connection, row):
        if row.object_id == a['id'] and row.snapshot.get('status') == 'retired':
            row.reason = 'Grouped into Synthetic group: by hand'
    event.listen(m.DefinitionHistory, 'before_insert', legacy_manual)
    try:
        h.command('approver', 'bulk.apply', {'reason': 'By hand', 'undo_of': None, 'items': [
            bulk_item('policy.retire', now(h, a)), bulk_item('policy.retire', now(h, b)),
            bulk_item('policy.restore', now(h, g))]})
    finally:
        event.remove(m.DefinitionHistory, 'before_insert', legacy_manual)
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    assert h.get('approver', f"/api/policies/{g['id']}/retirement")['brings_back'] == []
    retired = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], now(h, g)['revision'])
    assert retired['restored_ids'] == [] and statuses(h, a, b, g) == ['retired'] * 3


@pytest.mark.parametrize('writer', [False, True])
def test_retiring_group_refuses_a_returning_members_active_predecessor_before_voting(h, monkeypatch, writer):
    from apps.api.services import common
    from .test_bulk import preview
    from .test_bulk_inverse_gates import bulk_item
    from .test_policy_transition_approvals import settings
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, other = two_people_rules(h)
    b = replace(h, a, 3)
    group = approve(h, grouping(h, 'Synthetic group', [b, other], 4))
    h.command('approver', 'policy.restore', {'reason': 'Earlier rule needed'}, a['id'], now(h, a)['revision'])
    assert statuses(h, a, b, other, group) == ['active', 'retired', 'retired', 'active']
    settings(h, 2)
    before = [now(h, row) for row in (a, b, other, group)]
    reason = {'reason': 'Separate the rules'}
    body = {**reason, 'items': [bulk_item('policy.retire', group)]}
    refused = h.get('approver', f"/api/policies/{group['id']}/retirement", status=409)
    assert refused['error']['code'] == 'WORKFLOW_STATE' and a['name'] in refused['error']['message']
    assert preview(h, 'approver', body)['items'][0]['issues'][0]['code'] == 'WORKFLOW_STATE'
    direct = h.command('approver', 'policy.retire', reason, group['id'], group['revision'], status=409)
    batched = h.command('approver', 'bulk.apply', body, status=409)
    assert direct['error']['code'] == batched['error']['code'] == 'WORKFLOW_STATE'
    assert [now(h, row) for row in (a, b, other, group)] == before
    assert transition_votes(h, group) == 0


@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
@pytest.mark.parametrize('form', ['defaults', 'fingerprint', 'redo'])
def test_equivalent_legacy_undo_keeps_ownership_on_the_next_retirement(h, monkeypatch, vehicle, form):
    from apps.api.services import common
    from .test_bulk import preview
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    (a, b), g = legacy_group(h)
    reason = {'reason': 'Separate rules'}
    if vehicle == 'direct':
        changed = h.command('approver', 'policy.retire', reason, g['id'], g['revision'])
    else:
        changed = h.command('approver', 'bulk.apply', {**reason, 'items': [bulk_item('policy.retire', g)]})
    if form == 'redo':
        undone = run(h, 'approver', changed['undo'])
        changed = run(h, 'approver', undone['undo'])
        assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    undo = changed['undo']['payload']
    fingerprint = None
    if form == 'defaults':
        undo = {**undo, 'common': {}}
    else:
        fingerprint = preview(h, 'approver', undo)['expected_fingerprint']
        assert fingerprint
    h.command('approver', 'bulk.apply', undo, expected_fingerprint=fingerprint)
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    shown = h.get('approver', f"/api/policies/{g['id']}/retirement")['brings_back']
    refs = [{'id': row['id'], 'revision': row['revision']} for row in shown]
    assert {ref['id'] for ref in refs} == {a['id'], b['id']}
    again = h.command('approver', 'policy.retire', {**reason, 'brings_back': refs}, g['id'], now(h, g)['revision'])
    assert set(again['restored_ids']) == {a['id'], b['id']}
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']


@pytest.mark.parametrize('writer', [False, True])
@pytest.mark.parametrize('kind,field', [('policy.retire', 'brings_back'), ('policy.restore', 'retiring')])
def test_staged_rule_field_changes_keep_the_guard_or_refuse(h, monkeypatch, writer, kind, field):
    from apps.api.services import common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    (a, b), g = legacy_group(h)
    if kind == 'policy.restore':
        g = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], g['revision'])['record']
    before = [now(h, row) for row in (a, b, g)]
    for inherited in (False, True):
        item = bulk_item(kind, g)
        body = {'reason': 'Confirmed rule change', 'items': [item]}
        (body if inherited else item)['changes'] = [{'field': field, 'value': []}]
        result = h.command('approver', 'bulk.stage', {'payload': body}, status=200 if writer else 409)
        if writer:
            saved = result['staged']['payload']
            [change] = (saved if inherited else saved['items'][0])['changes']
            assert change['field'] == field and change['value'] == []
            refused = h.command('approver', 'bulk.apply', body, status=409)
            assert refused['error']['code'] == 'STALE_PREVIEW'
        else:
            assert result['error']['code'] == 'BULK_STAGE_UNAVAILABLE'
            with transaction(h.app.state.engine) as db:
                assert not db.scalar(select(m.BulkStaged.id).where(m.BulkStaged.department_id == h.seed['department_id']))
    assert [now(h, row) for row in (a, b, g)] == before


@pytest.mark.parametrize('writer', [False, True])
@pytest.mark.parametrize('limit', ['items', 'bytes'])
def test_replacement_activation_refuses_an_unusable_inverse_atomically(h, monkeypatch, writer, limit):
    from apps.api.services import bulk, common
    from .test_bulk_inverse_gates import bulk_item
    from .test_bulk_nested_limits import counts, limits
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, _ = two_people_rules(h)
    b = new_version(h, a, 'Synthetic replacement', 3)
    reason = {'reason': 'Review replacement'}
    body = {**reason, 'items': [bulk_item('policy.activate', b)]}
    if limit == 'items':
        limits(h, 1)
        status, code = 422, 'BULK_ITEM_LIMIT'
    else:
        monkeypatch.setattr(bulk, 'BULK_PAYLOAD_BYTES', 260)
        assert bulk._payload_fits(body)
        status, code = 413, 'BULK_PAYLOAD_LIMIT'
    before = counts(h)
    direct = h.command('approver', 'policy.activate', reason, b['id'], b['revision'], status=status)
    assert direct['error']['code'] == code and counts(h) == before
    batched = h.command('approver', 'bulk.apply', body, status=status)
    assert batched['error']['code'] == code and counts(h) == before
    assert statuses(h, a, b) == ['active', 'proposed']
    assert now(h, a)['revision'] == a['revision']


@pytest.mark.parametrize('writer', [False, True])
def test_long_approval_reasons_cannot_produce_an_oversized_bulk_inverse(h, monkeypatch, writer):
    from apps.api.services import bulk, common
    from .test_bulk_inverse_gates import bulk_item
    from .test_bulk_nested_limits import counts
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)
    proposed = grouping(h, 'Synthetic group', [a, b], 4)
    g = h.command('approver', 'policy.activate', {'reason': 'Review ' + 'é' * 470},
                  proposed['id'], proposed['revision'])['record']
    monkeypatch.setattr(bulk, 'BULK_PAYLOAD_BYTES', 2000)
    reason = {'reason': 'Separate rules'}
    body = {**reason, 'items': [bulk_item('policy.retire', g)]}
    assert bulk._payload_fits(body)
    before = counts(h)
    refused = h.command('approver', 'bulk.apply', body, status=413)
    assert refused['error']['code'] == 'BULK_PAYLOAD_LIMIT' and counts(h) == before
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    changed = h.command('approver', 'policy.retire', reason, g['id'], g['revision'])
    assert changed['undo']['kind'] == 'policy.restore'
    run(h, 'approver', changed['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']


@pytest.mark.parametrize('writer', [False, True])
def test_direct_activation_counts_implicit_returns_in_its_bulk_undo(h, monkeypatch, writer):
    from apps.api.services import common
    from .test_bulk_nested_limits import counts, limits
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)
    group = grouping(h, 'Synthetic group', [a, b], 4)
    other = grouping(h, 'Synthetic other rule', [], 3)
    decision = {'reason': 'Review together', 'items': [
        {'policy_id': rule['id'], 'expected_revision': rule['revision']} for rule in (group, other)]}
    limits(h, 2)
    before = counts(h)
    refused = h.command('approver', 'policy.activate_many', decision, status=422)
    assert refused['error']['code'] == 'BULK_ITEM_LIMIT' and counts(h) == before
    assert statuses(h, a, b, group, other) == ['active', 'active', 'proposed', 'proposed']
    limits(h, 4)
    activated = h.command('approver', 'policy.activate_many', decision)
    run(h, 'approver', activated['undo'])
    assert statuses(h, a, b, group, other) == ['active', 'active', 'retired', 'retired']


@pytest.mark.parametrize('stored', ['stripped', 'legacy_trailing_space'])
@pytest.mark.parametrize('form', ['undo', 'redo'])
def test_a_cut_batch_reason_ending_in_a_space_keeps_ownership_through_undo(h, monkeypatch, stored, form):
    # G23 review d9ea5792 finding 1: the Undo reason is cut to fit; a cut before a space must not break the match
    # between the stored Undo reason and the one submission validates (stripped), for new and stored receipts.
    from apps.api.services import bulk, common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    if stored == 'legacy_trailing_space':
        monkeypatch.setattr(bulk, '_undo_reason', lambda reason: 'Undo: ' + reason[:490])
    (a, b), g = legacy_group(h)
    reason = 'x' * 489 + ' y'
    changed = h.command('approver', 'bulk.apply', {'reason': reason, 'items': [bulk_item('policy.retire', g)]})
    assert changed['undo']['payload']['reason'] == 'Undo: ' + 'x' * 489 + ('' if stored == 'stripped' else ' ')
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    if form == 'redo':
        undone = run(h, 'approver', changed['undo'])
        changed = run(h, 'approver', undone['undo'])
        assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    run(h, 'approver', changed['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    shown = h.get('approver', f"/api/policies/{g['id']}/retirement")['brings_back']
    assert {row['id'] for row in shown} == {a['id'], b['id']}
    again = h.command('approver', 'policy.retire', {'reason': 'Separate rules'}, g['id'], now(h, g)['revision'])
    assert set(again['restored_ids']) == {a['id'], b['id']}
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']


@pytest.mark.parametrize('writer', [False, True])
@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
def test_grouped_activation_refuses_when_its_undo_could_not_serve_its_own_inverse(h, monkeypatch, writer, vehicle):
    # G23 review d9ea5792 finding 3: applying the Undo of a grouped activation brings the members back, so its own
    # inverse retires them again at their long retirement reasons. That must fit too, or the activation changes nothing.
    from apps.api.services import bulk, common
    from .test_bulk_inverse_gates import bulk_item
    from .test_bulk_nested_limits import counts
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)
    group = grouping(h, 'Synthetic group', [a, b], 4)
    other = grouping(h, 'Synthetic other rule', [], 3)
    monkeypatch.setattr(bulk, 'BULK_PAYLOAD_BYTES', 2000)

    def activate(reason, status=200):
        if vehicle == 'direct':
            return h.command('approver', 'policy.activate_many', {'reason': reason, 'items': [
                {'policy_id': rule['id'], 'expected_revision': rule['revision']} for rule in (group, other)]}, status=status)
        body = {'reason': reason, 'items': [bulk_item('policy.activate', rule) for rule in (group, other)]}
        assert bulk._payload_fits(body)
        return h.command('approver', 'bulk.apply', body, status=status)
    checked, check = [], bulk._bulk_undo

    def spy(payload, maximum, **options):
        checked.append((payload, options.get('redo')))
        return check(payload, maximum, **options)
    monkeypatch.setattr(bulk, '_bulk_undo', spy)
    before = counts(h)
    # JSON escapes each é as six bytes: the bulk request and its own Undo fit, only the Undo's inverse does not.
    refused = activate('Review ' + 'é' * (470 if vehicle == 'direct' else 60), status=413)
    assert refused['error']['code'] == 'BULK_PAYLOAD_LIMIT' and counts(h) == before
    [(undo, redo)] = checked
    assert bulk._payload_fits(undo) and redo and not bulk._payload_fits({**undo, 'items': redo})
    monkeypatch.setattr(bulk, '_bulk_undo', check)
    assert statuses(h, a, b, group, other) == ['active', 'active', 'proposed', 'proposed']
    activated = activate('Review together')
    assert statuses(h, a, b, group, other) == ['retired', 'retired', 'active', 'active']
    undone = run(h, 'approver', activated['undo'])
    assert statuses(h, a, b, group, other) == ['active', 'active', 'retired', 'retired']
    assert undone['undo']['payload']['items']
    run(h, 'approver', undone['undo'])
    assert statuses(h, a, b, group, other) == ['retired', 'retired', 'active', 'active']


@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
@pytest.mark.parametrize('stored', ['stripped', 'legacy_trailing_space'])
def test_a_cut_grouping_reason_ending_in_a_space_keeps_ownership_through_undo(h, monkeypatch, vehicle, stored):
    # G23 review of d5988e2d, blocking 1: "Grouped into <name>: <approval reason>" is cut to 500 characters. A cut
    # before a space must still match the reason an Undo writes back (validated, so stripped), for new and stored rows.
    from apps.api.services import common, policies
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    a, b = two_people_rules(h)
    proposal = grouping(h, 'Synthetic group', [a, b], 4)
    approval = 'a' * 469 + ' b'
    assert len('Grouped into Synthetic group: ' + approval[:470]) == 500 and approval[469] == ' '
    with monkeypatch.context() as patch:
        if stored == 'legacy_trailing_space':
            patch.setattr(policies, 'history_reason', lambda text: text[:500])
        g = h.command('approver', 'policy.activate', {'reason': approval}, proposal['id'], proposal['revision'])['record']
    assert last_history(h, a).reason.endswith(' ') == (stored == 'legacy_trailing_space')
    reason = {'reason': 'Separate rules'}
    if vehicle == 'direct':
        changed = h.command('approver', 'policy.retire', reason, g['id'], g['revision'])
    else:
        changed = h.command('approver', 'bulk.apply', {**reason, 'items': [bulk_item('policy.retire', g)]})
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    run(h, 'approver', changed['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    shown = h.get('approver', f"/api/policies/{g['id']}/retirement")['brings_back']
    assert {row['id'] for row in shown} == {a['id'], b['id']}
    again = h.command('approver', 'policy.retire', reason, g['id'], now(h, g)['revision'])
    assert set(again['restored_ids']) == {a['id'], b['id']}
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']


@pytest.mark.parametrize('writer', [False, True])
def test_the_predicted_inverse_of_an_activation_undo_bounds_the_one_it_serves(h, monkeypatch, writer):
    # G23 review of d5988e2d, blocking 2: dispatch writes the Undo's own reason on each item of its inverse. With a
    # 490-character non-ASCII batch reason the prediction must not undercount the escaped bytes of the served inverse.
    import json
    from apps.api.serialization import json_value
    from apps.api.services import bulk, common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)
    group = grouping(h, 'Synthetic group', [a, b], 4)
    other = grouping(h, 'Synthetic other rule', [], 3)
    checked, check = [], bulk._bulk_undo

    def spy(payload, maximum, **options):
        checked.append((payload, options.get('redo')))
        return check(payload, maximum, **options)
    monkeypatch.setattr(bulk, '_bulk_undo', spy)

    def size(value):
        return len(json.dumps(json_value(value), separators=(',', ':')).encode())
    reason = 'Review ' + 'é' * 483
    assert len(reason) == 490
    activated = h.command('approver', 'bulk.apply', {'reason': reason, 'items': [
        bulk_item('policy.activate', rule) for rule in (group, other)]})
    [(undo, redo)] = checked
    assert redo and activated['undo']['kind'] == 'bulk.apply'
    predicted = {'items': redo, 'resolutions': {}, 'undo_of': undo['undo_of'], 'reason': bulk._undo_reason(undo['reason'])}
    undone = run(h, 'approver', activated['undo'])
    assert statuses(h, a, b, group, other) == ['active', 'active', 'retired', 'retired']
    served = checked[-1][0]
    assert undone['undo']['kind'] == 'bulk.apply' and size(served['items']) <= size(predicted['items'])
    # In the previous format each served item carries the Undo's own reason, as predicted.
    assert writer or all(item['payload']['reason'] == undo['reason'] for item in served['items'])
    run(h, 'approver', undone['undo'])
    assert statuses(h, a, b, group, other) == ['retired', 'retired', 'active', 'active']


@pytest.mark.parametrize('vehicle', ['direct', 'bulk'])
def test_a_legacy_cut_grouping_reason_keeps_ownership_through_undo_redo_undo(h, monkeypatch, vehicle):
    # G23 review of 695d99f6, blocking 1: a stored grouping reason keeps the space its cut left. Each Undo writes it
    # back stripped, so every step of Retire, Undo, Redo, Undo and Retire compares it without that space.
    from apps.api.services import common, policies
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', False)
    a, b = two_people_rules(h)
    proposal = grouping(h, 'Synthetic group', [a, b], 4)
    with monkeypatch.context() as patch:
        patch.setattr(policies, 'history_reason', lambda text: text[:500])
        g = h.command('approver', 'policy.activate', {'reason': 'a' * 469 + ' b'}, proposal['id'],
                      proposal['revision'])['record']
    assert last_history(h, a).reason.endswith(' ')
    reason = {'reason': 'Separate rules'}
    if vehicle == 'direct':
        changed = h.command('approver', 'policy.retire', reason, g['id'], g['revision'])
    else:
        changed = h.command('approver', 'bulk.apply', {**reason, 'items': [bulk_item('policy.retire', g)]})
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    undone = run(h, 'approver', changed['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    redone = run(h, 'approver', undone['undo'])
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']
    run(h, 'approver', redone['undo'])
    assert statuses(h, a, b, g) == ['retired', 'retired', 'active']
    shown = h.get('approver', f"/api/policies/{g['id']}/retirement")['brings_back']
    assert {row['id'] for row in shown} == {a['id'], b['id']}
    again = h.command('approver', 'policy.retire', reason, g['id'], now(h, g)['revision'])
    assert set(again['restored_ids']) == {a['id'], b['id']}
    assert statuses(h, a, b, g) == ['active', 'active', 'retired']


@pytest.mark.parametrize('writer', [False, True])
def test_a_mixed_activation_and_decline_undo_predicts_the_inverse_it_serves(h, monkeypatch, writer):
    # G23 review of 695d99f6, blocking 2: in a batch that also declines a proposal, the decline's Undo is served back
    # as a decline carrying the Undo's reason; the prediction must bound that too.
    import json
    from apps.api.serialization import json_value
    from apps.api.services import bulk, common
    from .test_bulk_inverse_gates import bulk_item
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', writer)
    a, b = two_people_rules(h)
    group = grouping(h, 'Synthetic group', [a, b], 4)
    declined = grouping(h, 'Synthetic declined rule', [], 3)
    checked, check = [], bulk._bulk_undo

    def spy(payload, maximum, **options):
        checked.append((payload, options.get('redo')))
        return check(payload, maximum, **options)
    monkeypatch.setattr(bulk, '_bulk_undo', spy)

    def size(value):
        return len(json.dumps(json_value(value), separators=(',', ':')).encode())
    reason = 'Review ' + 'é' * 483
    changed = h.command('approver', 'bulk.apply', {'reason': reason, 'items': [
        bulk_item('policy.activate', group), bulk_item('policy.decline', declined)]})
    assert statuses(h, a, b, group, declined) == ['retired', 'retired', 'active', 'retired']
    [(_, redo)] = checked
    assert redo and 'policy.decline' in {item['item_kind'] for item in redo}
    undone = run(h, 'approver', changed['undo'])
    assert statuses(h, a, b, group, declined) == ['active', 'active', 'retired', 'proposed']
    served = checked[-1][0]
    assert undone['undo']['kind'] == 'bulk.apply' and size(served['items']) <= size(redo)
    # The Redo restores a grouping beside another change, which needs its own review: refused, changing nothing.
    refused = run(h, 'approver', undone['undo'], status=409)
    assert refused['error']['code'] == 'BULK_UNDO_UNAVAILABLE'
    assert statuses(h, a, b, group, declined) == ['active', 'active', 'retired', 'proposed']


def test_an_activation_undo_beside_an_unpredictable_inverse_is_refused_before_any_change(h):
    # G23 review of 695d99f6, blocking 2: the inverse of other kinds is known only once it runs, so an Undo that also
    # brings grouped versions back cannot be bounded beside one; it is refused rather than served unusable.
    from apps.api.errors import Problem
    from apps.api.services import bulk
    a, b = two_people_rules(h)
    g = approve(h, grouping(h, 'Synthetic group', [a, b], 4))
    with transaction(h.app.state.engine) as db:
        actor = type('Actor', (), {'department_id': h.seed['department_id']})()
        db.info['_input_changes'] = {('policies', a['id']): {}, ('policies', b['id']): {}}
        retire = {'item_kind': 'policy.retire', 'target_id': g['id'], 'expected_revision': g['revision'],
                  'payload': {'reason': 'Undo'}}
        proposal = {'item_kind': 'policy.restore_proposal', 'target_id': a['id'], 'expected_revision': 1,
                    'payload': {'reason': 'Undo'}}
        redo = bulk._redo_items(db, actor, [retire, proposal], 'Undo: x')
        assert [item['item_kind'] for item in redo] == ['policy.retire', 'policy.retire', 'policy.restore', 'policy.decline']
        other = {'item_kind': 'catalogue.update', 'target_id': a['id'], 'expected_revision': 1,
                 'payload': {'catalogue': 'locations', 'reason': 'Undo'}}
        with pytest.raises(Problem) as refused:
            bulk._redo_items(db, actor, [retire, other], 'Undo: x')
        assert refused.value.code == 'BULK_UNDO_MIXED'
