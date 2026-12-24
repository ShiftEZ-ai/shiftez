"""Whoever can publish a rota is told which rules changed since its review, and which rules in force its check does not use."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import approved_rules
from .governance_support import identity
from .test_mandatory_rule_after_draft import BOTH, FRIDAY, SATURDAY, step
from .test_rule_catalogue_api import approve, line, propose
from .test_rule_family_consolidation import activate, catalogue_rule, conflicts, consolidate, line as family_line

SAME = {'state': 'same', 'changed': [], 'not_checked': []}
LIMIT = {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}


def weekly_limit(h, maximum=1, previous=None):
    """An advisory rule from the rule catalogue, or a new version of it."""
    row = line(numbers={'max': {'value': maximum, 'level': 'medium'}})
    version = {'policy_id': previous['id'], 'revision': previous['revision']} if previous else {}
    return approve(h, propose(h, 'duties_per_week', [row], **version)['record'])


def fair_share(h, people):
    row = line(who={'conditions': [{'field': 'person_ids', 'values': people}]}, numbers={'apply': {'value': None, 'level': 'medium'}},
               settings={'balance_goal': {'metric': 'duties', 'period': 'rota', 'share_by': 'equal'}})
    return approve(h, propose(h, 'fair_share', [row])['record'])


def replacement(h, rule, **numbers):
    """A new version of a rule from an "Add rule" form."""
    definition = rule['definition']
    saved = h.command('coordinator', 'policy.create', {'name': rule['name'], 'owner': 'Synthetic owner', 'source': 'Synthetic source',
        'starts_on': '2020-01-01', 'definition': {**{key: definition[key] for key in ('scope', 'severity', 'exception_allowed')},
                                                  'rule': {**definition['rule'], **numbers}, 'replaces_id': rule['id']}})['record']
    return h.command('approver', 'policy.activate', {'reason': 'Independent review'}, saved['id'], saved['revision'])['record']


def draft(h):
    rota = h.workspace()
    for day in (FRIDAY, SATURDAY):
        rota = h.shift(rota, *day)['workspace']
    return rota


def approved(h, rota=None):
    rota = rota or draft(h)
    step(h, rota, 'submit', status=200)
    return step(h, rota, 'approve', 'approver', status=200)['workspace']


def told(h, rota, role='coordinator'):
    """What the page and the Publish dialog read; both are the same."""
    path = f"/api/workspaces/{rota['id']}"
    whole, compact = h.get(role, path).get('rule_changes'), h.get(role, path + '?view=compact').get('rule_changes')
    assert whole == compact
    return whole


def audited(h, rota):
    with transaction(h.app.state.engine) as db:
        entry = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.publish', m.AuditEvent.target_id == rota['id']))
        return entry.detail.get('rule_changes')


def published(h, rota):
    """Publish. (what the audit log keeps of the rules, the reply and its stored receipt as text): one form without names in all."""
    reply = step(h, rota, 'publish', status=200)
    with transaction(h.app.state.engine) as db:
        [receipt] = db.scalars(select(m.CommandReceipt.result).where(m.CommandReceipt.command_kind == 'workspace.publish')).all()
    entry = audited(h, rota)
    assert reply['rule_changes'] == receipt['rule_changes'] == entry
    return entry, json.dumps([reply, receipt])


def names(found, key):
    return [(row['name'], row['change']) if key == 'changed' else row['name'] for row in (found or {}).get(key, [])]


@BOTH
def test_rules_changed_since_the_approval_are_named_and_recorded(h, monkeypatch):
    kept, gone = (h.policy({'kind': 'run_length', 'maximum': days}, severity='advisory') for days in (5, 6))
    weekly = weekly_limit(h, 5)
    rota = approved(h)
    # Nothing changed: nothing is said, and no second look at the rota's inputs is needed.
    with monkeypatch.context() as patch:
        patch.setattr(approved_rules, 'domain_snapshot', lambda *_, **__: pytest.fail('read the inputs again'))
        assert told(h, rota) == SAME
    weekly_limit(h, 1, weekly)
    fair_share(h, h.seed['people'][:2])
    h.command('approver', 'policy.retire', {'reason': 'Synthetic retirement'}, gone['id'], gone['revision'])
    found = told(h, rota)
    assert names(found, 'changed') == [('Duties per week', 'changed'), ('Fair share', 'changed'), (gone['name'], 'removed')]
    assert names(found, 'not_checked') == [] and kept['name'] not in str(found)
    assert told(h, rota, 'approver') == found
    entry, _ = published(h, rota)
    assert found['state'] == 'changed' and entry == {'state': 'changed', 'changed': [{key: row[key] for key in ('id', 'revision', 'change')} for row in found['changed']]}


@BOTH
def test_rules_the_check_does_not_use_are_named_however_old_they_are(h):
    rota = draft(h)
    # Added after the draft and before the approval, in the forms "Add a rule for this person" and "Add a rule for Fridays".
    person = h.policy(LIMIT, {'person_id': h.seed['people'][0]}, severity='advisory')
    fridays = h.policy(LIMIT, {'weekdays': [4]}, severity='advisory')
    approved(h, rota)
    found = told(h, rota)
    assert names(found, 'changed') == [] and names(found, 'not_checked') == sorted([person['name'], fridays['name']])
    # A new version is named once, under the name people know it by.
    replacement(h, person, maximum=2)
    assert names(told(h, rota), 'changed') == []
    assert names(told(h, rota), 'not_checked') == sorted([person['name'], fridays['name']])
    # Taken in, they are part of the check and nothing is said.
    step(h, rota, 'reopen', status=200)
    h.refresh_draft_baseline(h.detail(rota)['workspace'])
    step(h, rota, 'submit', status=200)
    assert told(h, rota) == SAME


@BOTH
def test_only_rules_that_reach_this_rota_count_and_a_new_name_is_no_change(h):
    rule = h.policy({'kind': 'run_length', 'maximum': 6}, severity='advisory')
    rota, other = draft(h), h.workspace('Synthetic other rota', '2026-11-01', '2026-11-08')
    approved(h, rota)
    h.policy(LIMIT, severity='advisory', workspace_id=other['id'])
    later = h.command('coordinator', 'policy.create', {'name': 'Synthetic later rule', 'owner': 'Synthetic owner', 'source': 'Synthetic source',
        'starts_on': '2026-10-11', 'definition': {'rule': LIMIT, 'scope': {}, 'severity': 'advisory', 'exception_allowed': False}})['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent review'}, later['id'], later['revision'])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, rule['id']).name = 'Synthetic new name'
    assert told(h, rota) == SAME


@BOTH
def test_who_is_told_and_when(h):
    rota = approved(h)
    h.policy(LIMIT, severity='advisory')
    for role in ('programme_lead', 'auditor'):
        if role not in h.seed['identities']:
            identity(h, role, [role])
        assert told(h, rota, role) is None
    assert told(h, rota)['state'] == told(h, rota, 'admin')['state'] == 'changed'
    # A change that asks for a new approval has its own words, and these lines are left out.
    h.policy({'kind': 'max_duties', 'maximum': 9, 'window': 'week'})
    assert h.get('coordinator', f"/api/workspaces/{rota['id']}")['review_progress']['stale_inputs']
    assert told(h, rota) is None
    step(h, rota, 'reopen', status=200)
    assert told(h, rota) is None


def test_names_are_only_for_those_who_may_read_rules(h, monkeypatch):
    rota = approved(h)
    weekly_limit(h)
    monkeypatch.setattr(approved_rules, 'can_read_rules', lambda _actor: False)
    assert told(h, rota) == {'state': 'changed', 'changed': [{'id': None, 'revision': None, 'name': None, 'change': 'added'}], 'not_checked': []}


@BOTH
def test_the_audit_log_holds_a_rule_added_while_the_dialog_was_open(h):
    rota = approved(h)
    weekly_limit(h)
    opened = told(h, rota)
    late = h.policy({**LIMIT, 'maximum': 2}, {'person_id': h.seed['people'][0]}, severity='advisory')
    entry, kept = published(h, rota)
    assert opened['not_checked'] == [] and [row['id'] for row in entry['not_checked']] == [late['id']]
    assert late['id'] in kept and late['name'] not in kept  # it can name a person, and the rota's own check never used it
    # An operator reads the log and not the rules: they get the rule's version, never its name, which can name a person.
    if 'operator' not in h.seed['identities']:
        identity(h, 'operator', ['operator'])
    assert h.client('operator').get('/api/policies').status_code == 403
    log = h.client('operator').get('/api/audit')
    assert log.status_code == 200 and late['id'] in log.text and late['name'] not in log.text


GOAL = {'kind': 'balance_goal', 'metric': 'hours'}


@BOTH
@pytest.mark.parametrize('kind', ['person', 'days', 'goal', 'new number', 'removed'])
def test_taking_in_the_department_changes_settles_every_kind(h, kind):
    """What the second line tells the coordinator to do works for each rule it can name."""
    scope = {'person': {'person_id': h.seed['people'][0]}, 'days': {'weekdays': [4]}}.get(kind, {})
    before = h.policy(LIMIT, severity='advisory') if kind in ('new number', 'removed') else None
    rota = draft(h)
    if kind == 'removed':
        h.command('approver', 'policy.retire', {'reason': 'Synthetic retirement'}, before['id'], before['revision'])
    else:
        rule = replacement(h, before, maximum=2) if before else h.policy(GOAL if kind == 'goal' else LIMIT, scope, severity='advisory')
    approved(h, rota)
    assert names(told(h, rota), 'not_checked') == ([] if kind == 'removed' else [rule['name']])
    step(h, rota, 'reopen', status=200)
    h.refresh_draft_baseline(h.detail(rota)['workspace'])
    approved(h, rota)
    assert told(h, rota) == SAME


@BOTH
def test_a_publication_without_a_change_says_so_in_the_audit_log(h):
    rota = approved(h)
    assert told(h, rota) == SAME
    assert published(h, rota)[0] == {'state': 'same'}


def without_time(_db, rota):
    rota.status, rota.submitted_at = 'submitted', None


def unreadable_version(db, rota):
    rule = db.scalar(select(m.Policy).where(m.Policy.department_id == rota.department_id, m.Policy.status == 'active'))
    # The submission's own time: after the rule's last version however quickly the two followed, and before the approval.
    db.add(m.DefinitionHistory(department_id=rota.department_id, kind='policy', object_id=rule.id, object_revision=rule.revision + 1,
                               actor_id=rota.created_by, reason='Synthetic unreadable version', created_at=rota.submitted_at,
                               snapshot={'id': rule.id, 'status': 'active', 'definition': None}))


def stored(change):
    def edit(_db, rota):
        check = json.loads(json.dumps(rota.validation))
        rota.validation = change(check)
    return edit


def sources(value):
    return stored(lambda check: {**check, 'fix_list_context': {**check['fix_list_context'], 'sources': value}})


def edited(change):
    """The stored list of rules after `change` of its entries {(id, line, slot): entry}, written back as a check writes it."""
    def edit(check):
        entries = change({tuple(json.loads(key)): entry for key, entry in check['fix_list_context']['sources'].items()})
        return {**check, 'fix_list_context': {**check['fix_list_context'], 'sources': {
            key if isinstance(key, str) else json.dumps(key): entry for key, entry in entries.items()}}}
    return stored(edit)


NOT_KNOWN = {
    'a rule that does not exist': edited(lambda rows: {**rows, (str(uuid4()), None, None): next(iter(rows.values()))}),
    'half a list': edited(lambda rows: {key: row for key, row in rows.items() if key[0] != min(rows)[0]}),
    'an empty list': sources({}), 'empty entries': edited(lambda rows: dict.fromkeys(rows, {})),
    'an entry of an unknown source': edited(lambda rows: {key: {**row, 'source_kind': 'later'} for key, row in rows.items()}),
    'a number for a rule': edited(lambda rows: {**rows, (5, None, None): next(iter(rows.values()))}),
    'a number for a key': edited(lambda rows: {**rows, '5': next(iter(rows.values()))}),
    'a list for a rule': edited(lambda rows: {**rows, '[["x"], null, null]': next(iter(rows.values()))}),
    'an object for a key': edited(lambda rows: {**rows, '{}': next(iter(rows.values()))}),
    'a short key': edited(lambda rows: {(key[0],): row for key, row in rows.items()}),
    'no list': stored(lambda check: {key: value for key, value in check.items() if key != 'fix_list_context'}),
    'an empty place': sources(None), 'another shape': sources(['rule']), 'unreadable keys': sources({'rule': {}}),
    'keys of another shape': sources({'"rule"': {}}), 'a version that cannot be read': unreadable_version, 'no time of the review': without_time}


@BOTH
@pytest.mark.parametrize('missing', NOT_KNOWN)
def test_what_cannot_be_compared_is_never_told_as_no_change(h, missing):
    weekly = weekly_limit(h, 5)
    h.policy({'kind': 'run_length', 'maximum': 6}, severity='advisory')
    rota = approved(h)
    assert told(h, rota) == SAME
    with transaction(h.app.state.engine, write=True) as db:
        NOT_KNOWN[missing](db, db.get(m.Workspace, rota['id']))
    assert told(h, rota) == {**SAME, 'state': 'unknown'}
    if missing in ('no list', 'unreadable keys'):
        # A change that is known is still named, and Publish, which makes a new check, compares with that one.
        weekly_limit(h, 1, weekly)
        found = told(h, rota)
        assert found['state'] == 'unknown' and names(found, 'changed') == [('Duties per week', 'changed')]
        assert published(h, rota)[0]['state'] == 'changed'


LATER = {'kind': {'kind': 'synthetic_later_kind'}, 'catalogue entry': {'id': 'synthetic_later_entry'}, 'catalogue version': {'catalogue_version': 99}}


@BOTH
@pytest.mark.parametrize('when', ['now', 'at the approval'])
@pytest.mark.parametrize('part', LATER)
def test_a_rule_of_the_check_that_this_release_does_not_know_is_not_compared(h, part, when):
    weekly = weekly_limit(h, 5)
    rota = approved(h)
    with transaction(h.app.state.engine, write=True) as db:
        row, submitted = db.get(m.Policy, weekly['id']), db.get(m.Workspace, rota['id']).submitted_at
        later = {**row.definition, 'rule': {**row.definition['rule'], **LATER[part]}}
        versions = [(row.revision + 1, later, m.now())] if when == 'now' else [
            # After the rule's own version, however quickly the submission followed it, and before the approval.
            (row.revision + 1, later, submitted), (row.revision + 2, row.definition, m.now())]
        for revision, definition, at in versions:
            db.add(m.DefinitionHistory(department_id=row.department_id, kind='policy', object_id=row.id, object_revision=revision, created_at=at,
                actor_id=h.seed['identities']['coordinator'], reason='Synthetic later release', snapshot={**weekly, 'revision': revision, 'definition': definition}))
    found = told(h, rota)
    assert found['state'] == 'unknown' and names(found, 'changed') == [('Duties per week', 'changed')] and found['not_checked'] == []


@BOTH
def test_a_rule_the_draft_kept_and_a_personal_limit_are_part_of_a_whole_list(h):
    """Two kinds of id that no rule in force has, then or now."""
    retired = h.policy({'kind': 'run_length', 'maximum': 6}, severity='advisory')
    limit = h.command('coordinator', 'person.workload.propose', {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2,
        'person_id': h.seed['people'][0], 'reason': 'Synthetic limit',
        'line': line(numbers={'max': {'value': 6, 'level': 'mandatory'}}, settings={'max_duties': {'window': 'week'}})})['fact']
    h.command('approver', 'person.workload.activate', {'reason': 'Independent review'}, limit['id'], limit['revision'])
    rota = draft(h)
    h.command('approver', 'policy.retire', {'reason': 'Synthetic retirement'}, retired['id'], retired['revision'])
    approved(h, rota)
    with transaction(h.app.state.engine) as db:
        listed = {json.loads(key)[0] for key in db.get(m.Workspace, rota['id']).validation['fix_list_context']['sources']}
    assert {retired['id'], limit['id']} <= listed
    assert told(h, rota) == SAME


@BOTH
def test_a_rule_added_between_the_draft_and_submit_is_part_of_the_check(h):
    rota = draft(h)
    weekly_limit(h, 5)
    approved(h, rota)
    assert told(h, rota) == SAME


@BOTH
def test_rules_combined_into_one_read_as_one_change(h):
    rota = draft(h)
    current = catalogue_rule(h, 'duties_per_week', [family_line(5)])
    only = h.policy({'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, workspace_id=rota['id'])
    approved(h, rota)
    assert told(h, rota) == SAME
    combined = activate(h, consolidate(h, 'duties_per_week', conflicts(h, 'duties_per_week'))['record'])
    assert set(combined['definition']['merged_ids']) == {current['id'], only['id']}
    with transaction(h.app.state.engine) as db:
        found = approved_rules.compare(db, db.get(m.Workspace, rota['id']))
    assert found == {'state': 'changed', 'not_checked': [], 'changed': [
        {'id': combined['id'], 'revision': combined['revision'], 'name': combined['name'], 'change': 'changed'}]}


@BOTH
def test_a_rule_switched_off_for_this_rota_is_not_offered_again(h):
    rule = h.policy({'kind': 'run_length', 'maximum': 6}, severity='advisory')
    rota = draft(h)
    h.command('coordinator', 'workspace.rule_adjust', {'policy_id': rule['id'], 'mode': 'off', 'reason': 'Synthetic reason'},
              rota['id'], h.detail(rota)['workspace']['revision'])
    step(h, rota, 'submit', status=200)
    assert told(h, rota) == SAME


@BOTH
def test_a_rule_of_a_later_release_is_named_and_the_comparison_is_not_known(h):
    rota = approved(h)
    later = h.policy(LIMIT, severity='advisory')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, later['id'])
        row.definition = {**row.definition, 'rule': {'kind': 'synthetic_later_kind'}}
        db.add(m.DefinitionHistory(department_id=row.department_id, kind='policy', object_id=row.id, object_revision=row.revision + 1,
            actor_id=h.seed['identities']['coordinator'], reason='Synthetic later release',
            snapshot={**later, 'revision': row.revision + 1, 'definition': row.definition}))
    found = told(h, rota)
    assert found['state'] == 'unknown' and names(found, 'changed') == [(later['name'], 'added')] and found['not_checked'] == []


@BOTH
def test_of_two_people_who_publish_at_once_one_does_and_the_log_holds_the_rules_once(h):
    rota = approved(h)
    added = weekly_limit(h)
    now = h.detail(rota)['workspace']
    people = ('coordinator', 'approver')
    for role in people:
        h.client(role)
    start = Barrier(len(people))

    def publish(role):
        start.wait(30)
        return h.client(role).post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
            'kind': 'workspace.publish', 'payload': {'reason': 'Synthetic publication'}, 'target_id': now['id'], 'expected_revision': now['revision']})
    with ThreadPoolExecutor(len(people)) as pool:
        replies = list(pool.map(publish, people))
    assert sorted(reply.status_code for reply in replies) == [200, 409], [reply.text for reply in replies]
    with transaction(h.app.state.engine) as db:
        entries = db.scalars(select(m.AuditEvent.detail).where(m.AuditEvent.action == 'workspace.publish')).all()
    assert [[row['id'] for row in entry['rule_changes']['changed']] for entry in entries] == [[added['id']]]


@BOTH
def test_the_number_of_statements_does_not_grow_with_the_number_of_rules(h):
    rota = approved(h)
    first = h.policy(LIMIT, {'weekdays': [4]}, severity='advisory')

    def more(count):
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, first['id'])
            version = db.scalar(select(m.DefinitionHistory).where(m.DefinitionHistory.object_id == row.id).order_by(m.DefinitionHistory.object_revision.desc()))
            fields = lambda source, skip: {c.key: getattr(source, c.key) for c in source.__table__.columns if c.key not in skip}
            for _ in range(count):
                ident = m.uid()
                db.add(m.Policy(**fields(row, {'id', 'seq'}), id=ident))
                db.add(m.DefinitionHistory(**{**fields(version, {'id', 'seq'}), 'object_id': ident, 'snapshot': {**version.snapshot, 'id': ident}}))

    def cost():
        statements = []
        note = lambda _connection, _cursor, statement, *_: statements.append(statement)
        event.listen(h.app.state.engine, 'before_cursor_execute', note)
        try:
            with transaction(h.app.state.engine) as db:
                found = approved_rules.compare(db, db.get(m.Workspace, rota['id']))
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', note)
        return len(statements), len(found['not_checked'])
    more(4)
    few, named = cost()
    assert named == 5
    more(495)
    assert cost() == (few, 500)
