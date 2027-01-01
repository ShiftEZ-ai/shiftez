"""Restoring an archived published rota follows the rule of Publish (issue 4840). It is in force again at once, so what
changed while no check counted its duties is solved first, or excused with a reason, and never passes silently. A reason is
enough only from somebody who could approve their own rota alone: Restore is no way round the second person."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import json_value
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS
from packages.domain.time import aware
from .governance_support import identity, retire_rule
from .test_planning_groups_drafts import edit
from .test_archived_rota_withdrawn import deliver
from .test_archived_rota_days import archive, create, finished, kept, published, rotas  # noqa: F401

NIGHT = '2026-10-10T18:00:00+02:00', '2026-10-11T00:00:00+02:00'
DAY = '2026-10-11T06:00:00+02:00', '2026-10-11T10:00:00+02:00'


def effect(h, archived, role='coordinator', status=200):
    return h.get(role, f"/api/workspaces/{archived['id']}/restore-effect", status=status)


def restore(h, archived, status=200, reasons=(), role='coordinator'):
    return h.command(role, 'workspace.restore', {'reason': 'Needed again', 'acknowledgements': [
        {'cause_id': key, 'reason': reason} for key, reason in reasons]}, archived['id'], archived['revision'], status=status)


def with_night(h, typ=None):
    """The October rota, 4–10 October, with a night on its last day."""
    w = h.workspace('October rota')
    return h.publish(h.shift(w, *NIGHT, typ=typ)['workspace'])


def next_rota(h, people=None):
    """Published while the October rota is archived: a day duty in the morning after its last night."""
    w = h.workspace('Next rota', '2026-10-11', '2026-10-18')
    return h.publish(h.shift(w, *DAY, people=people)['workspace'])


def notices(h, publication_id):
    """The notices of a publication that were or will be sent."""
    with transaction(h.app.state.engine) as db:
        return [row.event_key for row in db.scalars(select(m.Outbox).where(m.Outbox.kind == 'publication').order_by(m.Outbox.seq))
                if row.payload['publication_id'] == publication_id and row.state != 'superseded']


def archived_long_ago(h, archived):
    """Two hours ago, and the worker has sent everything since."""
    deliver(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, archived['id']).archived_at = m.now() - timedelta(hours=2)


def test_undoing_an_archive_at_once_is_one_press_and_tells_nobody(rotas):  # noqa: F811
    h = rotas
    publication = with_night(h)
    archived = archive(h, publication)
    found = effect(h, archived)
    assert found['unchanged'] is True and found['conflicts'] == []
    assert restore(h, archived)['workspace']['status'] == 'published'
    assert len(notices(h, publication['publication_id'])) == 1  # its own publication, nothing since


def test_restored_later_whoever_was_told_of_the_withdrawal_is_told_once(rotas):  # noqa: F811
    h = rotas
    publication = with_night(h)
    deliver(h)
    archived = archive(h, publication)
    archived_long_ago(h, archived)
    assert effect(h, archived)['conflicts'] == []
    restore(h, archived)
    first, gone, again = notices(h, publication['publication_id'])
    assert first == 'publication:' + publication['publication_id'] and gone.startswith(first + ':withdrawn:')
    assert again.startswith(first + ':restored:')


@pytest.mark.parametrize('nights_only', [False, True])
def test_a_short_rest_with_a_rota_published_meanwhile_is_named_and_stops_restore(rotas, nights_only):  # noqa: F811
    h = rotas
    night = h.configure('assignment_types', {'name': 'Night duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy({'kind': 'min_rest', 'hours': 11}, {'assignment_type_id': night} if nights_only else None)
    archived = archive(h, with_night(h, night))
    later = next_rota(h)
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['code'], row['what'], row['person_id']) == (
        'solve', 'MIN_REST', '6 h of rest, 11 h needed', h.seed['people'][0])
    assert [(d['rota'], d['restored']) for d in row['duties']] == [('October rota', True), ('Next rota', False)]
    refused = restore(h, archived, status=409)['error']
    assert refused['code'] == 'RESTORE_CONFLICTS' and refused['details']['conflicts'] == [row]
    assert 'change the later rota, or change this one before it comes back' in refused['message']
    # A reason never excuses rest.
    assert restore(h, archived, status=409, reasons=[(row['key'], 'We need everybody')])['error']['code'] == 'RESTORE_CONFLICTS'
    assert h.detail(archived)['workspace']['archived_at']

    # Way out 1: the later rota gives the duty to somebody else.
    change = h.workspace('Next rota', '2026-10-11', '2026-10-18', base=later['publication_id'])
    [duty] = h.detail(change)['shifts']
    change = edit(h, change, duty, [{'person_id': h.seed['people'][1], 'start': duty['start'], 'end': duty['end']}])['workspace']
    h.publish(change)
    assert effect(h, archived)['conflicts'] == []
    assert restore(h, archived)['workspace']['archived_at'] is None


def test_the_rota_can_be_changed_before_it_comes_back_and_takes_the_place_of_the_archived_one(rotas):  # noqa: F811
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 11})
    publication = with_night(h)
    pid = publication['publication_id']
    deliver(h)
    archived = archive(h, publication)
    deliver(h)
    next_rota(h)
    draft = create(h, '2026-10-04', '2026-10-11', name='October rota', replaces_publication_id=pid)['workspace']
    assert kept(h, workspace_id=draft['id']) == []
    [duty] = h.detail(draft)['shifts']
    assert [p['person_id'] for p in duty['participants']] == [h.seed['people'][0]]
    # It is checked as a whole, so the short rest stops it like any other draft.
    draft = h.detail(draft)['workspace']
    assert h.lifecycle(draft, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    draft = edit(h, draft, duty, [{'person_id': h.seed['people'][1], 'start': duty['start'], 'end': duty['end']}])['workspace']
    done = h.publish(draft)
    rows = {p['id']: p for p in h.get('coordinator', '/api/publications')['publications']}
    assert rows[done['publication_id']]['current'] and rows[done['publication_id']]['supersedes_id'] == pid
    assert rows[pid]['current'] is False
    # Whoever had the duty was told that it is gone, so only the one who has it now hears something.
    deliver(h)
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + done['publication_id']))
        assert {pid: (len(c['removed']), len(c['added'])) for pid, c in event.payload['person_changes'].items()} == {h.seed['people'][1]: (0, 1)}
    # The archived one is an earlier version now and never a second rota in force.
    held = h.detail(archived)['workspace']
    assert held['allowed_actions'] == []
    refused = restore(h, held, status=409)['error']
    assert refused['code'] == 'ARCHIVED_DAYS_TAKEN' and '“October rota” was published for all of its days' in refused['message']


def on_leave(h, person, start='2026-10-10', end='2026-10-11'):
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'private_reason': 'Private note',
              'start': start + 'T00:00:00+02:00', 'end': end + 'T00:00:00+02:00'})


def accepted(h, draft, reason):
    """Published by a planner and an approver, with a reason for everything that a reason may admit."""
    w = h.detail(draft)['workspace']
    causes = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")['causes']
    sent = h.command('coordinator', 'workspace.submit', {'reason': 'Ready', 'acknowledgements': [
        {'cause_id': cause['id'], 'reason': reason} for cause in causes if cause['acknowledgeable']]}, w['id'], w['revision'])
    kinds = {'acknowledged_gap': 'gap', 'target_override': 'adjustment'}
    seen = h.command('approver', 'workspace.approve', {'reason': 'Reviewed', 'decisions': [
        {'item_id': item['id'], 'kind': kinds[item['kind']], 'accept': True, 'reason': reason} for item in sent['review_items']]},
        w['id'], sent['workspace']['revision'])['workspace']
    return h.lifecycle(seen, 'publish')


def may_approve_own_work(h, name='planner_and_approver', roles=('coordinator', 'approver')):
    """Somebody with these roles and the permission to approve their own rotas."""
    ident = identity(h, name, list(roles))
    h.command('admin', 'self_approval.grant', {'identity_id': ident, 'actions': ['rota.approve'], 'starts_on': '2026-01-01',
              'ends_on': '2027-01-01', 'reason': 'One planner this year'})
    return name


def excused(h):
    with transaction(h.app.state.engine) as db:
        return [(row.reason, row.detail) for row in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.restore'))
                if (row.detail or {}).get('excused')]


def test_leave_approved_meanwhile_needs_a_second_person_through_the_draft(rotas):  # noqa: F811
    h = rotas
    person = h.seed['people'][0]
    archived = archive(h, with_night(h))
    on_leave(h, person)
    found = effect(h, archived)
    [row] = found['conflicts']
    assert (row['kind'], row['code'], row['person_id'], found['alone']) == ('reason', 'UNAVAILABLE', person, False)
    assert row['what'] == 'On approved leave or away'
    assert 'Private note' not in str(found)
    # A reason alone is no way round the second person.
    for reasons in ((), [(row['key'], 'Agreed with the person')]):
        refused = restore(h, archived, status=409, reasons=reasons)['error']
        assert refused['code'] == 'RESTORE_CONFLICTS' and 'A second person has to approve this' in refused['message']
        # The way that a draft takes: a reason is not asked for somebody who is on the duty already.
        assert 'Take the person off the duty and put them on again with the reason, or give it to somebody else.' in refused['message']
    assert excused(h) == [] and h.detail(archived)['workspace']['archived_at']
    # The draft: the same person with a reason, then somebody else's approval. As in every draft, a reason is taken when
    # somebody is put on a duty, so they are taken off it first.
    draft = create(h, found['starts_on'], found['ends_on'], replaces_publication_id=found['publication_id'])['workspace']
    [duty] = h.detail(draft)['shifts']
    off = edit(h, draft, duty, [])['workspace']
    draft = edit(h, off, h.detail(off)['shifts'][0], duty['participants'], override_reason='Agreed with the person')['workspace']
    done = accepted(h, draft, 'Agreed with the person')
    rows = {p['id']: p for p in h.get('coordinator', '/api/publications')['publications']}
    assert rows[done['publication_id']]['current'] and not rows[found['publication_id']]['current']


def test_who_may_approve_their_own_work_restores_with_a_reason_kept_with_person_and_duty(rotas):  # noqa: F811
    h = rotas
    person, role = h.seed['people'][0], may_approve_own_work(h)
    archived = archive(h, with_night(h))
    on_leave(h, person)
    found = effect(h, archived, role)
    [row] = found['conflicts']
    assert found['alone'] is True and row['kind'] == 'reason'
    assert 'Give a reason' in restore(h, archived, status=409, role=role)['error']['message']
    restored = restore(h, archived, role=role, reasons=[(row['key'], 'Agreed with the person')])['workspace']
    assert restored['archived_at'] is None
    [(reason, detail)] = excused(h)
    assert reason == 'Agreed with the person'
    assert detail['person_id'] == person and detail['shift_ids'] == [row['duties'][0]['shift_id']]
    # Marked as their own decision, and told to approvers and auditors, as at Approve.
    with transaction(h.app.state.engine) as db:
        marks = [e.detail['self_approved'] for e in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.restore'))
                 if (e.detail or {}).get('self_approved')]
        assert [[mark['action'] for mark in used] for used in marks] == [['rota.approve']]
        assert len(list(db.scalars(select(m.Outbox).where(m.Outbox.kind == 'self_approval')))) == 1


def test_each_restore_reason_shares_the_approved_command_audit_context(rotas):  # noqa: F811
    h = rotas
    role = may_approve_own_work(h)
    people = h.seed['people'][:2]
    workspace = h.shift(h.workspace('October rota'), *NIGHT, people=people)['workspace']
    [duty] = h.detail(workspace)['shifts']
    archived = archive(h, h.publish(workspace))
    for person in people:
        on_leave(h, person)
    first, second = effect(h, archived, role)['conflicts']
    assert {first['person_id'], second['person_id']} == set(people)
    reasons = [(first['key'], 'First agreement'), (second['key'], 'Second agreement')]
    # A refusal on the last reason must roll back the first reason and its self-approval.
    refused = restore(h, archived, status=422, role=role, reasons=[reasons[0], (second['key'], 'Routine update')])
    assert refused['error']['code'] == 'SELF_APPROVAL_REASON'
    assert excused(h) == []

    h.client(role).headers['x-trace-id'] = 'restore-two-reasons'
    reply = restore(h, archived, role=role, reasons=reasons)
    assert reply['workspace']['status'] == 'published'
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.restore')))
        [command] = [row for row in events if row.detail.get('receipt_id') == reply['receipt_id']]
        assert command.reason == 'Needed again'
        assert [mark['action'] for mark in command.detail['self_approved']] == ['rota.approve']
        assert len(list(db.scalars(select(m.Outbox).where(m.Outbox.kind == 'self_approval')))) == 1
        assert len(events) == 3
        assert {row.reason: row.detail for row in events if row is not command} == {
            reason: {'excused': 'UNAVAILABLE', 'person_id': conflict['person_id'], 'rule_id': conflict['rule_id'],
                     'shift_ids': [duty['id']]}
            for conflict, (_, reason) in zip((first, second), reasons, strict=True)
        }
        assert command.correlation_id
        for row in events:
            assert row.organisation_id == h.seed['organisation_id']
            assert row.department_id == h.seed['department_id']
            assert row.actor_id == h.seed['identities'][role]
            assert (row.target_type, row.target_id) == ('workspace', archived['id'])
            assert (row.schema_version, row.outcome) == (1, 'success')
            assert row.request_id == row.correlation_id == command.correlation_id
            assert row.trace_id == 'restore-two-reasons'
            assert row.before_summary is row.after_summary is None


def test_the_permission_alone_never_replaces_a_seat_it_could_not_fill_at_approve(h):
    # Without an approver's role they could not approve the draft either.
    planner = may_approve_own_work(h, 'planner_only', ['coordinator'])
    both = may_approve_own_work(h)
    archived = archive(h, with_night(h))
    on_leave(h, h.seed['people'][0])
    assert (effect(h, archived, planner)['alone'], effect(h, archived, both)['alone']) == (False, True)
    # Two approvals: nobody fills both seats.
    route = h.command('admin', 'review_route.create', {'name': 'Two approvals', 'purpose': 'rota', 'starts_on': '2020-01-01',
        'definition': {'steps': [{'key': 'clinical', 'label': 'Two approvals', 'approvals_required': 2}]}, 'reason': 'Two people'})['route']
    h.command('approver', 'review_route.activate', {'reason': 'Two people'}, route['id'], route['revision'])
    found = effect(h, archived, both)
    assert found['alone'] is False
    refused = restore(h, archived, status=409, role=both, reasons=[(c['key'], 'Agreed') for c in found['conflicts']])
    assert 'A second person has to approve this' in refused['error']['message']


def test_the_permission_never_excuses_a_short_rest(h):
    h.policy({'kind': 'min_rest', 'hours': 11})
    role = may_approve_own_work(h)
    archived = archive(h, with_night(h))
    next_rota(h)
    [row] = effect(h, archived, role)['conflicts']
    assert row['kind'] == 'solve'
    refused = restore(h, archived, status=409, role=role, reasons=[(row['key'], 'We need everybody')])['error']
    assert 'Solve this first' in refused['message']


def test_advice_is_shown_and_asks_for_nothing(rotas):  # noqa: F811
    h = rotas
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling'}, severity='advisory')
    archived = archive(h, with_night(h))
    next_rota(h)
    found = effect(h, archived)
    assert found['conflicts'] == [] and found['alone'] is False
    assert (h.seed['people'][0], 'MAX_DUTIES') in {(row['person_id'], row['code']) for row in found['advice']}
    assert restore(h, archived)['workspace']['archived_at'] is None
    assert excused(h) == []


def leaves(h, person):
    """The planner marks the person as no longer active, with the ordinary command."""
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Person, person)
        name, revision = row.display_name, row.revision
    h.configure('people', {'display_name': name, 'active': False}, person, revision, role='coordinator')


def test_a_person_who_has_left_stops_restore_until_the_duty_is_solved(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, with_night(h))
    leaves(h, h.seed['people'][0])
    # One line in plain words: that the session is short of a person now follows from it and is not said again.
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['what'], row['person_id']) == ('solve', 'No longer active here', h.seed['people'][0])
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'
    # The way out works for a person no edit could add any more: the draft opens with them on it, to be replaced.
    found = effect(h, archived)
    draft = create(h, found['starts_on'], found['ends_on'], replaces_publication_id=found['publication_id'])['workspace']
    assert len(h.detail(draft)['shifts'][0]['participants']) == 1


@pytest.mark.parametrize('ended, said', [(m.Membership, 'No longer in this department'), (m.Eligibility, 'Not cleared for this duty')],
                         ids=['membership', 'service'])
def test_a_person_who_may_not_do_the_duty_any_more_is_named_in_plain_words(rotas, ended, said):  # noqa: F811
    h = rotas
    archived = archive(h, with_night(h))
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(ended).where(ended.person_id == h.seed['people'][0])):
            row.ends_on = datetime(2026, 10, 5).date()
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['what'], row['person_id']) == ('solve', said, h.seed['people'][0])
    assert restore(h, archived, status=409)['error']['message'].startswith(f"{row['person']} · {said}. ")


def test_a_session_that_is_short_of_more_people_than_those_named_says_so_too(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, with_night(h))
    leaves(h, h.seed['people'][0])
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    assert {c['code'] for c in effect(h, archived)['conflicts']} == {'NOT_ELIGIBLE', 'SCOPED_COVERAGE_GAP'}


def test_a_rota_that_is_over_shows_its_conflicts_and_comes_back(rotas):  # noqa: F811
    h = rotas
    publication = finished(h)
    archived = archive(h, publication)
    archived_long_ago(h, archived)
    leaves(h, h.seed['people'][0])
    assert effect(h, archived)['conflicts'] == []  # Gone from today on: the night before was worked by somebody who was here.
    on_leave(h, h.seed['people'][0], '2026-10-02', '2026-10-03')
    assert [(c['kind'], c['code']) for c in effect(h, archived)['conflicts']] == [('over', 'UNAVAILABLE')]
    assert restore(h, archived)['workspace']['archived_at'] is None
    # Nobody is told of duties that are over: its own notice, then the archive's, which names nobody.
    assert not any(':restored:' in key or ':announced:' in key for key in notices(h, publication['publication_id']))


def second_place(h):
    """Another department of the organisation that plans for itself, with the same catalogue and people as the first."""
    kinds = m.Category, m.Service, m.LocationType, m.Location, m.AssignmentType, m.Membership, m.Eligibility
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Department over there')
        db.add(other)
        db.flush()
        rows = [row for cls in kinds for row in db.scalars(select(cls).where(cls.department_id == h.seed['department_id']))]
        new = {row.id: m.uid() for row in rows} | {h.seed['department_id']: other.id}
        for row in rows:
            values = {}
            for column in type(row).__table__.columns:
                value = getattr(row, column.key)
                if isinstance(value, (dict, list)):
                    text = json.dumps(value)
                    for old, own in new.items():
                        text = text.replace(old, own)
                    value = json.loads(text)
                values[column.key] = new.get(value, value) if isinstance(value, str) else value
            values.pop('seq', None)
            db.add(type(row)(**values))
            db.flush()
        department = other.id
    for role in ('coordinator', 'approver'):
        identity(h, role + '_there', [role], department=department)
    return {key: new[h.seed[key]] if isinstance(h.seed[key], str) else [new[ident] for ident in h.seed[key]]
            for key in ('type', 'locations', 'services')}


@pytest.mark.parametrize('made', ['before', 'later'])
def test_a_double_booking_with_another_department_is_found_without_naming_it(rotas, made):  # noqa: F811
    """Published over there while this rota is archived, with that department's own commands. `made`: whether that department
    was there already when this rota was published."""
    h = rotas
    there = second_place(h) if made == 'before' else None
    publication = with_night(h)
    there = there or second_place(h)
    archived = archive(h, publication)
    assert effect(h, archived)['unchanged'] is True
    w = h.command('coordinator_there', 'workspace.create', {'name': 'Rota over there', 'starts_on': '2026-10-10', 'ends_on': '2026-10-18'})['workspace']
    start, end = NIGHT
    w = h.command('coordinator_there', 'shift.create', {'workspace_id': w['id'], 'assignment_type_id': there['type'],
        'location_id': there['locations'][0], 'service_ids': [there['services'][0]], 'start': start, 'end': end, 'attributes': {},
        'participants': [{'person_id': h.seed['people'][0], 'start': start, 'end': end}]}, w['id'], w['revision'], hydrate_validation=False)['workspace']
    for action, role in (('submit', 'coordinator_there'), ('approve', 'approver_there'), ('publish', 'coordinator_there')):
        w = h.command(role, 'workspace.' + action, {'reason': 'Planned over there'}, w['id'], w['revision'], hydrate_validation=False)['workspace']
    found = effect(h, archived)
    row = next(c for c in found['conflicts'] if c['code'] == 'TIME_OVERLAP')
    assert row['kind'] == 'solve' and row['what'] == 'Double booking'
    assert sorted(d.get('outside', False) for d in row['duties']) == [False, True]
    assert 'over there' not in str(found)
    refused = restore(h, archived, status=409)
    assert 'over there' not in str(refused)


def test_a_rota_published_between_the_preview_and_the_press_is_still_found(rotas):  # noqa: F811
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 11})
    archived = archive(h, with_night(h))
    assert effect(h, archived)['conflicts'] == []
    next_rota(h)
    refused = restore(h, archived, status=409)['error']
    assert [c['code'] for c in refused['details']['conflicts']] == ['MIN_REST']


def test_after_restore_checks_cover_alerts_and_drafts_know_the_rota_again(rotas):  # noqa: F811
    from apps.worker.cover_alerts import due_checks
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 11})
    publication = with_night(h)
    archived = archive(h, publication)
    draft = h.shift(create(h, '2026-10-11', '2026-10-18')['workspace'], *DAY)['workspace']
    before = datetime.fromisoformat(NIGHT[0]).astimezone(timezone.utc) - timedelta(hours=1)

    def known():
        w = h.detail(draft)['workspace']
        checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check again'}, w['id'], w['revision'])
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).cover_alert_lead_hours = [2]
            db.flush()
            alerts = {check['publication_id'] for check in due_checks(db, h.seed['organisation_id'], before, 100)}
        return 'MIN_REST' in {f['code'] for f in checked['validation']['findings']}, publication['publication_id'] in alerts
    assert known() == (False, False)
    found = effect(h, archived)
    # A draft never stops Restore: its own check finds the short rest. It is named.
    assert found['conflicts'] == [] and [row['name'] for row in found['drafts']] == ['Planned again']
    restore(h, archived)
    assert known() == (True, True)
    assert h.get('coordinator', f"/api/workspaces/{draft['id']}/fix-list")['summary']['must'] >= 1


def test_only_who_may_restore_sees_what_would_come_into_conflict(h):
    archived = archive(h, with_night(h))
    effect(h, archived, 'staff', status=403)
    effect(h, archived, 'approver', status=403)


def duties(h, name, start, end, *rows):
    """A published rota of one person: (day, from, to, type)."""
    w = h.workspace(name, start, end)
    for day, a, b, *typ in rows:
        w = h.shift(w, f'2026-{day}T{a}:00+02:00', f'2026-{day}T{b}:00+02:00', typ=typ[0] if typ else None)['workspace']
    return h.publish(w)


def not_worked(h, publication):
    w = h.detail(publication['workspace'])['workspace']
    return h.command('coordinator', 'workspace.archive', {'reason': 'Only a trial', 'worked': False}, w['id'], w['revision'])['workspace']


WEEK = [pytest.param({'kind': 'max_hours', 'hours': 20, 'window': 'rolling'}, 'MAX_HOURS', id='hours'),
        pytest.param({'kind': 'max_consecutive_days', 'maximum': 5}, 'CONSECUTIVE_DAYS', id='days')]
RUNNING = [(day, '08:00', '12:00') for day in ('09-30', '10-01', '10-02', '10-03', '10-04')]  # it is 3 October, 09:00


@pytest.mark.parametrize('earlier_one', [False, True], ids=['running rota restored', 'earlier rota restored'])
@pytest.mark.parametrize('rule, code', WEEK)
def test_a_limit_broken_by_duties_still_to_come_is_never_over(rotas, rule, code, earlier_one):  # noqa: F811
    """The check hangs a limit on the first duty in the rota, which has long ended: what counts is what is still to come."""
    h = rotas
    h.policy(rule)
    if earlier_one:  # the later duties are in the other rota
        archived = not_worked(h, duties(h, 'Earlier rota', '2026-09-28', '2026-09-30', ('09-29', '08:00', '12:00')))
        duties(h, 'Running rota', '2026-09-30', '2026-10-11', *RUNNING)
    else:
        archived = archive(h, duties(h, 'Running rota', '2026-09-30', '2026-10-11', *RUNNING))
        duties(h, 'Earlier rota', '2026-09-28', '2026-09-30', ('09-29', '08:00', '12:00'))
    [row] = effect(h, archived)['conflicts']
    assert row['code'] == code and row['kind'] in ('solve', 'reason')
    # Named are the duties that can still be changed: the running one and the next.
    assert [(d['start'][:10], d['rota']) for d in row['duties']] == [('2026-10-03', 'Running rota'), ('2026-10-04', 'Running rota')]
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'
    assert h.detail(archived)['workspace']['archived_at']


@pytest.mark.parametrize('rule, code', WEEK)
def test_a_limit_broken_by_worked_duties_alone_is_over_while_its_week_still_runs(rotas, rule, code):  # noqa: F811
    h = rotas
    other = h.configure('assignment_types', {'name': 'Other duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy(rule, {'assignment_type_id': h.seed['type']})
    worked = [*RUNNING[:3], ('10-03', '04:00', '08:00')]
    # Tomorrow's duty is of a type this limit does not count.
    archived = not_worked(h, duties(h, 'Running rota', '2026-09-30', '2026-10-11', *worked, ('10-04', '08:00', '12:00', other)))
    duties(h, 'Earlier rota', '2026-09-28', '2026-09-30', ('09-28', '08:00', '12:00'), ('09-29', '08:00', '12:00'))
    assert {(c['code'], c['kind']) for c in effect(h, archived)['conflicts']} == {(code, 'over')}
    assert restore(h, archived)['workspace']['archived_at'] is None


def test_a_limit_added_meanwhile_leaves_the_rota_as_published_and_a_safety_rule_does_not(rotas):  # noqa: F811
    """A published rota keeps the limits it was published with; only safety rules reach it later. Restored, it is the same."""
    h = rotas
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-05', '08:00', '12:00'), ('10-06', '08:00', '12:00')))
    h.policy({'kind': 'max_consecutive_days', 'maximum': 1})
    found = effect(h, archived)
    assert (found['unchanged'], found['conflicts'], found['advice']) == (False, [], [])
    archived = archive(h, restore(h, archived))
    h.policy({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [h.seed['type']], 'maximum': 1})
    assert {(c['code'], c['kind']) for c in effect(h, archived)['conflicts']} == {('CONSECUTIVE_DUTY_DAYS', 'solve')}
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'


def test_a_limit_that_only_the_neighbouring_rota_was_published_with_stops_restore(rotas):  # noqa: F811
    """The rota that comes back never had this limit, so its own check says nothing: only the check of its neighbour does."""
    h = rotas
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-09', '08:00', '12:00'), ('10-10', '08:00', '12:00')))
    h.policy({'kind': 'max_consecutive_days', 'maximum': 2})
    duties(h, 'Next rota', '2026-10-11', '2026-10-18', ('10-11', '08:00', '12:00'))
    [row] = effect(h, archived)['conflicts']
    assert row['code'] == 'CONSECUTIVE_DAYS' and {d['rota'] for d in row['duties']} == {'October rota', 'Next rota'}
    assert restore(h, archived, status=409)['error']['details']['conflicts'] == [row]
    assert h.detail(archived)['workspace']['archived_at']


def test_a_duty_type_that_needs_more_people_today_stops_restore(rotas):  # noqa: F811
    h = rotas
    typ = {'name': 'Night team', 'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 1}]}}
    made = h.configure('assignment_types', typ)['record']
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-05', '08:00', '12:00', made['id'])))
    h.configure('assignment_types', {**typ, 'definition': {'requirements': [{'minimum': 2}]}}, made['id'], made['revision'])
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['code']) == ('solve', 'COVERAGE_GAP') and row['what'].startswith("Today's requirement:")
    assert restore(h, archived, status=409)['error']['details']['conflicts'] == [row]


def edited(h, old, rule):
    """The rule as an edit leaves it: a new record in place of the old one."""
    new = h.command('coordinator', 'policy.create', {'name': old['name'], 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': old['starts_on'], 'definition': {'rule': rule, 'scope': {}, 'severity': 'mandatory', 'replaces_id': old['id']}})['record']
    return h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'}, new['id'], new['revision'])['record']


def test_a_safety_rule_made_stricter_meanwhile_stops_restore(rotas):  # noqa: F811
    h = rotas
    rule = h.policy({'kind': 'min_rest', 'hours': 6})
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-05', '08:00', '16:00'), ('10-06', '00:00', '04:00')))
    edited(h, rule, {'kind': 'min_rest', 'hours': 11})
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['what']) == ('solve', '8 h of rest, 11 h needed')
    assert restore(h, archived, status=409)['error']['details']['conflicts'] == [row]


@pytest.mark.parametrize('maximum, stopped', [(1, True), (3, False)], ids=['stricter', 'milder'])
def test_for_a_safety_rule_with_a_maximum_the_lower_number_is_the_stricter_one(rotas, maximum, stopped):  # noqa: F811
    h = rotas
    limit = {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [h.seed['type']]}
    rule = h.policy({**limit, 'maximum': 2})
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-05', '08:00', '12:00'), ('10-06', '08:00', '12:00')))
    edited(h, rule, {**limit, 'maximum': maximum})
    if not stopped:  # The third day in a row, in a rota published under the milder rule.
        duties(h, 'Next rota', '2026-10-11', '2026-10-18', ('10-12', '08:00', '12:00'))
    found = effect(h, archived)
    assert found['unchanged'] is False and {(c['code'], c['kind']) for c in found['conflicts']} == (
        {('CONSECUTIVE_DUTY_DAYS', 'solve')} if stopped else set())
    restore(h, archived, status=409 if stopped else 200)


@pytest.mark.parametrize('now', ['milder', 'retired'])
def test_a_safety_rule_made_milder_or_retired_meanwhile_does_not_stop_restore(rotas, now):  # noqa: F811
    """A rota published meanwhile kept to the rule of its day, which asks for less."""
    h = rotas
    rule = h.policy({'kind': 'min_rest', 'hours': 11})
    archived = archive(h, with_night(h))
    if now == 'milder':
        edited(h, rule, {'kind': 'min_rest', 'hours': 6})
    else:
        retire_rule(h, rule, 'No longer needed')
    next_rota(h)  # six hours after the night
    found = effect(h, archived)
    assert (found['unchanged'], found['conflicts']) == (False, [])
    assert restore(h, archived)['workspace']['archived_at'] is None


def test_a_new_safety_rule_broken_only_by_worked_duties_does_not_stop_restore(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, duties(h, 'Running rota', '2026-09-28', '2026-10-11', ('09-29', '08:00', '16:00'), ('09-30', '00:00', '04:00'),
                                 ('10-07', '08:00', '12:00')))
    h.policy({'kind': 'min_rest', 'hours': 11})
    assert [(c['code'], c['kind']) for c in effect(h, archived)['conflicts']] == [('MIN_REST', 'over')]
    assert restore(h, archived)['workspace']['archived_at'] is None


def test_a_stricter_safety_rule_beside_the_old_one_stops_restore(rotas):  # noqa: F811
    """The milder rule it was published with stays active: it does not answer for the new one."""
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 4})
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-05', '08:00', '18:00'), ('10-06', '00:00', '04:00')))
    assert effect(h, archived)['conflicts'] == []
    h.policy({'kind': 'min_rest', 'hours': 11})
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['what'], len(row['duties'])) == ('solve', '6 h of rest, 11 h needed', 2)
    assert restore(h, archived, status=409)['error']['details']['conflicts'] == [row]


@pytest.mark.parametrize('later_one', [False, True], ids=['earlier rota restored', 'later rota restored'])
def test_a_safety_rule_newer_than_both_rotas_is_checked_between_them(rotas, later_one):  # noqa: F811
    h = rotas
    earlier, later = with_night(h), next_rota(h)
    archived, other = archive(h, later if later_one else earlier), (earlier if later_one else later)['workspace']
    assert effect(h, archived)['conflicts'] == []
    h.policy({'kind': 'min_rest', 'hours': 11})
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['what']) == ('solve', '6 h of rest, 11 h needed')
    starts = [(aware(datetime.fromisoformat(d['start'])), d['rota']) for d in row['duties']]
    assert starts == [(datetime.fromisoformat(NIGHT[0]), 'October rota'), (datetime.fromisoformat(DAY[0]), 'Next rota')]
    assert restore(h, archived, status=409)['error']['details']['conflicts'] == [row]
    # Each side finds it by itself: the rota that comes back, and the one that stayed in force.
    assert on_each_side(h, archived, other) == [{'MIN_REST'}, {'MIN_REST'}]


def safety_case(h, kind):
    """For a kind of safety rule: (a strict rule, a milder one, the duties that keep only to the milder one, what the check
    calls it). A duty is (day, from, to, type, people)."""
    a, b, c = h.seed['people']
    typ, other = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id'] for name in ('Safety duty', 'Safety duty after'))
    run = {'assignment_type_ids': [typ]}
    morning = (5, '08:00', '12:00', typ, [a])
    if kind == 'supervision_limit':
        h.command('coordinator', 'membership.create', {'person_id': b, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
        taught = h.configure('assignment_types', {'name': 'Taught duty', 'starts_on': '2020-01-01', 'definition': {
            'requirements': [{'minimum': 1}], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 2, 'require_pairing': True}}})['record']['id']
        with_trainee = [{'person_id': a, 'participation': 'supervisor'}, {'person_id': b, 'participation': 'trainee', 'supervisor_person_id': a}]
        return {'mode': 'capacity', 'maximum': 0}, {'mode': 'capacity', 'maximum': 1}, [(5, '08:00', '12:00', taught, with_trainee)], \
            'SUPERVISOR_SCOPED_CAPACITY'
    if kind == 'handover_overlap':  # Both duties at one place.
        ward = h.configure('locations', {'name': 'Transfer room', 'starts_on': '2020-01-01', 'location_type_id': h.seed['location_type'],
                                         'capacity': 4})['record']['id']
        h.seed['locations'] = [ward, ward]
    handover = {'service_id': h.seed['services'][0], 'from_type_id': typ, 'from_start': '08:00', 'to_type_id': other, 'to_start': '14:00'}
    return {
        'restriction': ({'weekdays': [0]}, {'weekdays': [5]}, [morning], 'RESTRICTION'),
        'min_rest': ({'hours': 11}, {'hours': 6}, [(5, '08:00', '16:00', typ, [a]), (6, '00:00', '04:00', typ, [a])], 'MIN_REST'),
        'forbidden_transition': ({'from_type_ids': [typ], 'to_type_ids': [other]}, {'from_type_ids': [other], 'to_type_ids': [typ]},
                                 [morning, (6, '08:00', '12:00', other, [a])], 'FORBIDDEN_TRANSITION'),
        'max_consecutive_duty_days': ({**run, 'maximum': 1}, {**run, 'maximum': 2},
                                      [morning, (6, '08:00', '12:00', typ, [a])], 'CONSECUTIVE_DUTY_DAYS'),
        'rest_after_duty_run': ({**run, 'run_days': 2, 'hours': 48}, {**run, 'run_days': 2, 'hours': 24},
                                [morning, (6, '08:00', '12:00', typ, [a]), (8, '08:00', '12:00', typ, [a])], 'REST_AFTER_DUTY_RUN'),
        'minimum_cover': ({'minimum': 2}, {'minimum': 1}, [morning], 'SCOPED_COVERAGE_GAP'),
        'maximum_participants': ({'maximum': 1}, {'maximum': 2}, [(5, '08:00', '12:00', typ, [a, b])], 'SCOPED_PARTICIPANT_LIMIT'),
        'team_lead_requirement': ({'minimum': 1}, {'maximum': 1}, [morning], 'LEAD_GAP'),
        'handover_overlap': ({**handover, 'minutes': 180}, {**handover, 'minutes': 60},
                             [(5, '08:00', '16:00', typ, [a]), (5, '14:00', '20:00', other, [c])], 'HANDOVER_OVERLAP'),
    }[kind]


def safety_rule(h, kind, settings, old=None):
    """An active rule of this kind, new or as an edit of `old` leaves it. Some kinds are only made in the rule catalogue."""
    if kind not in ('team_lead_requirement', 'handover_overlap'):
        rule = {'kind': kind, **settings}
        return edited(h, old, rule) if old else h.policy(rule)
    from .test_rule_catalogue_api import approve, line, propose
    amounts = {name: settings[key] for name, key in (('min', 'minimum'), ('max', 'maximum'), ('min', 'minutes')) if key in settings}
    new = line(numbers={name: {'value': value, 'level': 'mandatory'} for name, value in amounts.items()},
               **({'settings': {kind: {key: value for key, value in settings.items() if key != 'minutes'}}} if 'minutes' in settings else {}))
    return approve(h, propose(h, 'team_leads' if kind == 'team_lead_requirement' else kind, [new],
                              **({'catalogue_version': 2} if kind == 'handover_overlap' else {}),
                              **({'policy_id': old['id'], 'revision': old['revision']} if old else {}))['record'])


def safety_rota(h, name, start, duties, later=0):
    """A draft of a week with these duties, `later` days after the days they name."""
    w = h.workspace(name, start, str(datetime.fromisoformat(start).date() + timedelta(days=7)))
    for n, (day, a, b, typ, people) in enumerate(duties):
        begin, end = (f'2026-10-{day + later:02}T{at}:00+02:00' for at in (a, b))
        people = [{'start': begin, 'end': end, **(p if isinstance(p, dict) else {'person_id': p})} for p in people]
        w = h.shift(w, begin, end, typ=typ, people=people, location=n % 2)['workspace']
    return w


def errors_of(h, draft):
    """What an ordinary draft with these duties is checked for now."""
    from apps.api.snapshots import domain_snapshot
    from packages.domain.validation import evaluate
    with transaction(h.app.state.engine) as db:
        found = evaluate(domain_snapshot(db, db.get(m.Workspace, draft['id'])))['findings']
    return {f['code'] for f in found if f['severity'] == 'error'}


@pytest.mark.parametrize('kind', sorted(ALWAYS_MANDATORY_KINDS))
def test_every_safety_rule_of_today_and_no_older_one_is_checked_at_restore(rotas, kind):  # noqa: F811
    """Added, made milder, made stricter and ended while the rota is archived, each time compared with the same duties in an
    ordinary draft. A healthy rota comes back without a word, also beside a published one with the same duties a week later:
    what that one breaks by itself does not come from this one."""
    h = rotas
    strict, mild, rows, code = safety_case(h, kind)
    archived = archive(h, h.publish(safety_rota(h, 'October rota', '2026-10-04', rows)))
    h.publish(safety_rota(h, 'Next rota', '2026-10-11', rows, later=7))
    draft = safety_rota(h, 'The same as a draft', '2026-10-04', rows)

    def stopped():
        found = effect(h, archived)
        assert found['unchanged'] is False and {(c['code'], c['kind']) for c in found['conflicts']} == {(code, 'solve')}
        assert {d['rota'] for c in found['conflicts'] for d in c['duties']} == {'October rota'}
        # Cover that only falls short because somebody named does not count is not said a second time.
        assert {code} <= errors_of(h, draft) <= {code, 'COVERAGE_GAP'}
        assert restore(h, archived, status=409)['error']['details']['conflicts'] == found['conflicts']

    def healthy():
        found = effect(h, archived)
        assert (found['unchanged'], found['conflicts'], found['advice'], errors_of(h, draft)) == (False, [], [], set())
        back = restore(h, archived)
        assert back['workspace']['archived_at'] is None
        return archive(h, back)
    rule = safety_rule(h, kind, strict)
    stopped()
    rule = safety_rule(h, kind, mild, rule)
    archived = healthy()
    rule = safety_rule(h, kind, strict, rule)
    stopped()
    retire_rule(h, rule, 'No longer needed')
    healthy()


def on_each_side(h, archived, other):
    """What Restore finds from the rota that comes back, and from its published neighbour, each by itself."""
    from apps.api.services import restore_check
    with transaction(h.app.state.engine) as db:
        mine, theirs = (db.get(m.Workspace, w['id']) for w in (archived, other))
        publication = db.scalar(select(m.Publication).where(m.Publication.workspace_id == archived['id']))
        found = restore_check.own_findings(db, mine, publication)[0], restore_check.neighbour_findings(db, mine, theirs)[0]
    return [{f['code'] for f in side} for side in found]


@pytest.mark.parametrize('later_one', [False, True], ids=['earlier rota restored', 'later rota restored'])
@pytest.mark.parametrize('kind', ['min_rest', 'forbidden_transition', 'max_consecutive_duty_days', 'rest_after_duty_run'])
def test_between_two_rotas_both_sides_follow_the_safety_rule_of_today(rotas, kind, later_one):  # noqa: F811
    """The kinds that look from one duty to the next. Both rotas were published with the strict rule, each clean by itself,
    before it ended, came anew and was made milder. Each time Restore says what an ordinary draft with the same duties says."""
    h = rotas
    strict, mild, rows, code = safety_case(h, kind)
    shift = 10 - rows[-2][0]  # The earlier rota ends with its last duty on 10 October; the other one begins after it.
    sides = [('October rota', '2026-10-04', rows[:-1]), ('Next rota', '2026-10-11', rows[-1:])]
    mine, theirs = reversed(sides) if later_one else sides
    rule = safety_rule(h, kind, strict)
    archived = archive(h, h.publish(safety_rota(h, *mine, later=shift)))
    other = h.publish(safety_rota(h, *theirs, later=shift))['workspace']

    def says(expected):
        # Made now: a draft keeps an ended rule until it is brought up to date with the rules.
        draft = safety_rota(h, 'The same as a draft', *mine[1:], later=shift)
        found = effect(h, archived)
        assert found['unchanged'] is False and [(c['code'], c['kind']) for c in found['conflicts']] == [(code, 'solve') for code in expected]
        assert (errors_of(h, draft), on_each_side(h, archived, other)) == (expected, [expected, expected])
        for conflict in found['conflicts']:
            assert {d['rota'] for d in conflict['duties']} == {'October rota', 'Next rota'}
        assert found['advice'] == []
    says({code})
    retire_rule(h, rule, 'No longer needed')
    says(set())
    rule = safety_rule(h, kind, strict)
    says({code})
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'
    safety_rule(h, kind, mild, rule)
    says(set())
    assert restore(h, archived)['workspace']['archived_at'] is None


@pytest.mark.parametrize('later_one', [False, True], ids=['earlier rota restored', 'later rota restored'])
@pytest.mark.parametrize('named', ['the restored rota', 'its neighbour'])
def test_a_rest_named_for_one_place_holds_beside_a_rota_at_another_place(rotas, named, later_one):  # noqa: F811
    """The limit names the place of one of the two duties only, and came after both rotas were published. Restore says what
    an ordinary draft with the same duties says, once, whichever of the two rotas holds the named duty."""
    h = rotas
    person = h.seed['people'][0]
    here, there = h.seed['locations'][:2]
    unused = h.configure('locations', {'name': 'Unused room', 'starts_on': '2020-01-01', 'location_type_id': h.seed['location_type'],
                                       'capacity': 4})['record']['id']
    sides = [('October rota', '2026-10-04', '2026-10-10T14:00:00+02:00', '2026-10-10T22:00:00+02:00'),
             ('Next rota', '2026-10-11', '2026-10-11T04:00:00+02:00', '2026-10-11T08:00:00+02:00')]
    mine, theirs = reversed(sides) if later_one else sides

    def draft_of(name, side, location):
        _, start, begin, end = side
        w = h.workspace(name, start, str(datetime.fromisoformat(start).date() + timedelta(days=7)))
        return h.shift(w, begin, end, people=[person], location=location)['workspace']
    archived = archive(h, h.publish(draft_of(mine[0], mine, 0)))
    other = h.publish(draft_of(theirs[0], theirs, 1))['workspace']

    def says(expected):
        draft = draft_of('The same as a draft', mine, 0)  # Made now: a draft keeps an ended rule until it is brought up to date.
        found = effect(h, archived)
        assert found['unchanged'] is False and [(c['code'], c['kind']) for c in found['conflicts']] == [(code, 'solve') for code in expected]
        assert (errors_of(h, draft), on_each_side(h, archived, other)) == (expected, [expected, expected])
        return found['conflicts']
    h.policy({'kind': 'min_rest', 'hours': 11}, {'location_id': unused})
    says(set())
    rule = h.policy({'kind': 'min_rest', 'hours': 11}, {'location_id': here if named == 'the restored rota' else there})
    [row] = says({'MIN_REST'})
    assert row['what'] == '6 h of rest, 11 h needed' and [d['rota'] for d in row['duties']] == ['October rota', 'Next rota']
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'
    retire_rule(h, rule, 'No longer needed')
    says(set())
    assert restore(h, archived)['workspace']['archived_at'] is None


@pytest.mark.parametrize('kind', sorted(ALWAYS_MANDATORY_KINDS))
def test_the_safety_rules_a_rota_was_published_with_give_way_to_those_of_today(kind):
    """Both ways: a stricter one it was published with does not stop it either. Its other rules stay."""
    from apps.api.workspace_baselines import with_safety_rules
    from .test_generated_rota_safety import SAFETY_RULES, policy
    then, now = (policy(name, {'kind': kind, **SAFETY_RULES[kind]}) for name in ('then', 'now'))
    ordinary, advice = policy('days', {'kind': 'max_consecutive_days', 'maximum': 3}), policy('duties', {'kind': 'max_duties', 'maximum': 7}, severity='advisory')
    newer = policy('later', {'kind': 'max_consecutive_days', 'maximum': 1})
    assert with_safety_rules([then, ordinary, advice], [now, newer]) == [ordinary, advice, now]
    assert with_safety_rules([then, ordinary, advice], [newer]) == [ordinary, advice]
    assert with_safety_rules([ordinary], [then]) == [ordinary, then]


def test_a_safety_number_of_the_rule_catalogue_is_read_as_it_is_today(rotas):  # noqa: F811
    """As planners make rules now: made stricter in Rules, it stops Restore; made milder again, it does not."""
    from .test_rule_catalogue_api import approve, line, propose
    h = rotas

    def rest_of(hours, rule=None):
        return approve(h, propose(h, 'rest_between_duties', [line(numbers={'min': {'value': hours, 'level': 'mandatory'}})],
                                  **({'policy_id': rule['id'], 'revision': rule['revision']} if rule else {}))['record'])
    rule = rest_of(4)
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-05', '08:00', '18:00'), ('10-06', '00:00', '04:00')))
    rule = rest_of(11, rule)
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['what']) == ('solve', '6 h of rest, 11 h needed')
    rest_of(5, rule)
    assert effect(h, archived)['conflicts'] == []
    assert restore(h, archived)['workspace']['archived_at'] is None


@pytest.mark.parametrize('minimum, stopped', [(2, False), (3, True)], ids=['same number', 'more people'])
def test_a_gap_accepted_when_it_was_published_stays_accepted_when_its_rule_is_edited(rotas, minimum, stopped):  # noqa: F811
    """Submit accepts no missing person under a mandatory rule any more. A rota that an earlier version published with one
    keeps it in its stored check, which never changes: it is stored here as that version did, while the rota is published."""
    from apps.api.snapshots import domain_snapshot
    from packages.domain.validation import evaluate
    from .test_generated_rota_safety import policy
    h = rotas
    draft = h.shift(h.workspace('October rota'), *NIGHT)['workspace']
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, draft['id']))
        rule = {**policy('the rule then', {'kind': 'minimum_cover', 'minimum': 2}), 'department_id': data['department']['id']}
        old = evaluate({**data, 'policies': [*data['policies'], rule]})
    assert [f['code'] for f in old['findings'] if f['severity'] == 'error'] == ['SCOPED_COVERAGE_GAP']

    def as_then(mapper, connection, publication):
        publication.validation = json_value(old)
    event.listen(m.Publication, 'before_insert', as_then)
    try:
        published_then = h.publish(draft)
    finally:
        event.remove(m.Publication, 'before_insert', as_then)
    archived = archive(h, published_then)
    h.policy({'kind': 'minimum_cover', 'minimum': minimum})  # An edit makes a new record in place of the old one.
    found = effect(h, archived)
    assert found['unchanged'] is False and [c['kind'] for c in found['conflicts']] == ['solve'] * stopped
    restore(h, archived, status=409 if stopped else 200)


def test_a_rota_comes_back_where_a_goal_a_quota_and_a_sharing_rule_find_something(rotas):  # noqa: F811
    """Their findings can lack a session, a person or an end. None of them is a reason to fail."""
    h = rotas
    a, b = h.seed['people'][:2]
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'period': 'month'}, severity='advisory')
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties', 'comparison': 'target',
              'amount': 9}, {'person_id': a}, severity='advisory')
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties', 'comparison': 'maximum',
              'amount': 1}, {'person_id': b}, severity='advisory')
    h.policy({'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'calendar_week', 'mode': 'levelled', 'maximum_gap': 1},
             severity='advisory')
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', *((f'10-0{n}', '08:00', '12:00') for n in (4, 5, 6))))
    duties(h, 'Next rota', '2026-10-11', '2026-10-18', *((f'10-{n}', '08:00', '12:00') for n in (11, 12, 13)))
    found = effect(h, archived)
    assert found['unchanged'] is False and found['conflicts'] == []
    assert restore(h, archived)['workspace']['archived_at'] is None


@pytest.mark.parametrize('without', [('shift_id',), ('shift_id', 'end'), ('shift_id', 'start', 'end'), ('shift_id', 'person_id'),
                                     ('shift_id', 'person_id', 'start', 'end'), ('person_id', 'end'), ('detail',), ('start',)])
@pytest.mark.parametrize('kind', ['solve', 'reason', 'advice'])
def test_every_shape_of_finding_is_answered(h, monkeypatch, without, kind):
    """Whatever a rule leaves out, Restore answers, and a finding with no end in sight is never called over."""
    from apps.api.services import restore_check
    archived = archive(h, with_night(h))
    h.policy({'kind': 'max_consecutive_days', 'maximum': 9})  # something changed, so it is looked at
    own = restore_check.own_findings

    def one(db, workspace, publication):
        *_, data = own(db, workspace, publication)
        [duty] = [s for s in data['shifts'] if s['workspace_id'] == workspace.id]
        finding = {'code': 'SYNTHETIC', 'severity': 'error', 'message': 'Synthetic finding', 'rule_id': None, 'shift_id': duty['id'],
                   'person_id': duty['participants'][0]['person_id'], 'start': duty['start'], 'end': duty['end'], 'detail': {}}
        finding.update(dict.fromkeys(without))
        return *([finding] if kind == name else [] for name in ('solve', 'reason', 'advice')), data
    monkeypatch.setattr(restore_check, 'own_findings', one)
    found = effect(h, archived)
    [row] = found['advice'] if kind == 'advice' else found['conflicts']
    assert row['kind'] == kind and row['what'] == 'Synthetic finding'
