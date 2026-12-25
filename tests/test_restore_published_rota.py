"""Restoring an archived published rota follows the rule of Publish (issue 4840). It is in force again at once, so what
changed while no check counted its duties is solved first, or excused with a reason, and never passes silently."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .test_planning_groups_drafts import edit
from .test_archived_rota_days import archive, create, finished, kept, published, rotas  # noqa: F401

NIGHT = '2026-10-10T18:00:00+02:00', '2026-10-11T00:00:00+02:00'
DAY = '2026-10-11T06:00:00+02:00', '2026-10-11T10:00:00+02:00'


def effect(h, archived, role='coordinator', status=200):
    return h.get(role, f"/api/workspaces/{archived['id']}/restore-effect", status=status)


def restore(h, archived, status=200, reasons=()):
    return h.command('coordinator', 'workspace.restore', {'reason': 'Needed again', 'acknowledgements': [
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
    with transaction(h.app.state.engine) as db:
        return [row.event_key for row in db.scalars(select(m.Outbox).where(m.Outbox.kind == 'publication').order_by(m.Outbox.seq))
                if row.payload['publication_id'] == publication_id]


def archived_long_ago(h, archived):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, archived['id']).archived_at = m.now() - timedelta(hours=2)
        db.execute(m.Outbox.__table__.update().values(state='sent'))


def test_undoing_an_archive_at_once_is_one_press_and_tells_nobody(rotas):  # noqa: F811
    h = rotas
    publication = with_night(h)
    archived = archive(h, publication)
    found = effect(h, archived)
    assert found['unchanged'] is True and found['conflicts'] == []
    assert restore(h, archived)['workspace']['status'] == 'published'
    assert len(notices(h, publication['publication_id'])) == 1  # its own publication, nothing since


def test_restored_later_its_people_are_told_once(rotas):  # noqa: F811
    h = rotas
    publication = with_night(h)
    archived = archive(h, publication)
    archived_long_ago(h, archived)
    assert effect(h, archived)['conflicts'] == []
    restore(h, archived)
    first, again = notices(h, publication['publication_id'])
    assert first == 'publication:' + publication['publication_id'] and again.startswith(first + ':restored:')


@pytest.mark.parametrize('nights_only', [False, True])
def test_a_short_rest_with_a_rota_published_meanwhile_is_named_and_stops_restore(rotas, nights_only):  # noqa: F811
    h = rotas
    night = h.configure('assignment_types', {'name': 'Night duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy({'kind': 'min_rest', 'hours': 11}, {'assignment_type_ids': [night]} if nights_only else None)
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
    archived = archive(h, publication)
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
    # New to its people, who saw nothing while it was archived: the ordinary notice, not a list of changes.
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + done['publication_id']))
        assert event.payload['supersedes_id'] is None
    # The archived one is an earlier version now: restored, it is never a second rota in force.
    held = h.detail(archived)['workspace']
    assert restore(h, held)['workspace']['status'] == 'superseded'


def test_leave_approved_meanwhile_needs_a_reason_that_is_kept_with_person_and_duty(rotas):  # noqa: F811
    h = rotas
    person = h.seed['people'][0]
    archived = archive(h, with_night(h))
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'private_reason': 'Private note',
              'start': '2026-10-10T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00'})
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['code'], row['person_id']) == ('reason', 'UNAVAILABLE', person)
    assert 'Private note' not in str(row)
    refused = restore(h, archived, status=409)['error']
    assert refused['code'] == 'RESTORE_CONFLICTS' and 'Give a reason' in refused['message']
    assert restore(h, archived, reasons=[(row['key'], 'Agreed with the person')])['workspace']['archived_at'] is None
    with transaction(h.app.state.engine) as db:
        [event] = [row for row in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.restore'))
                   if (row.detail or {}).get('excused')]
        assert event.reason == 'Agreed with the person'
        assert event.detail['person_id'] == person and event.detail['shift_ids'] == [row['duties'][0]['shift_id']]


def leaves(h, person):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, person).active = False


def test_a_person_who_has_left_stops_restore_until_the_duty_is_solved(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, with_night(h))
    leaves(h, h.seed['people'][0])
    row = next(c for c in effect(h, archived)['conflicts'] if c['code'] == 'PERSON_INACTIVE')
    assert row['kind'] == 'solve' and row['what'] == 'No longer active here'
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'
    # The way out works for a person no edit could add any more: the draft opens with them on it, to be replaced.
    found = effect(h, archived)
    draft = create(h, found['starts_on'], found['ends_on'], replaces_publication_id=found['publication_id'])['workspace']
    assert len(h.detail(draft)['shifts'][0]['participants']) == 1


def test_a_rota_that_is_over_shows_its_conflicts_and_comes_back(rotas):  # noqa: F811
    h = rotas
    publication = finished(h)
    archived = archive(h, publication)
    archived_long_ago(h, archived)
    leaves(h, h.seed['people'][0])
    assert {c['kind'] for c in effect(h, archived)['conflicts']} == {'over'}
    assert restore(h, archived)['workspace']['archived_at'] is None
    assert len(notices(h, publication['publication_id'])) == 1  # nobody is told of duties that are over


def test_a_double_booking_with_another_department_is_found_without_naming_it(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, with_night(h))
    foreign = h.shift(h.workspace('Rota over there', '2026-10-11', '2026-10-18'), *DAY)['workspace']
    [duty] = h.detail(foreign)['shifts']
    coordinator = h.seed['identities']['coordinator']
    start, end = (datetime.fromisoformat(value) for value in NIGHT)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Department over there')
        db.add(other)
        db.flush()
        workspace = db.get(m.Workspace, foreign['id'])
        for row in (db.get(m.Shift, duty['id']), *db.scalars(select(m.Assignment).where(m.Assignment.shift_id == duty['id']))):
            row.start, row.end = start, end
        workspace.starts_on = start.date()
        db.flush()
        workspace.department_id, workspace.status = other.id, 'published'
        db.flush()
        db.add(m.Publication(department_id=other.id, workspace_id=workspace.id, sequence=1, starts_on=workspace.starts_on,
            ends_on=workspace.ends_on, published_by=coordinator, snapshot={'shifts': []}, validation={}, fingerprint='0' * 64))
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
    before = datetime.fromisoformat(NIGHT[0]) - timedelta(hours=1)

    def known():
        w = h.detail(draft)['workspace']
        checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check again'}, w['id'], w['revision'])
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).cover_alert_lead_hours = [2]
            db.flush()
            alerts = {check['publication_id'] for check in due_checks(db, before, 100)}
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
