"""Draft-only reversal of automatic absence closures, using the recorded change as proof."""
import json
import uuid

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from tests.test_absence_closure_automation import _absence_policy, _series_with_type, _zero_min_type
from tests.test_closure_proposal import PRIVATE, changes
from tests.test_series_reconciliation import materialise


def leave(h, person, start='2026-10-04T00:00:00+02:00', end='2026-10-11T00:00:00+02:00'):
    return h.command('coordinator', 'availability.record', {
        'person_id': person, 'kind': 'recorded_leave', 'start': start, 'end': end,
        'leave_type': 'Annual leave', 'private_reason': PRIVATE,
    })['record']


def clear(h, row):
    h.command('coordinator', 'availability.retract', {'reason': 'Cancelled synthetic leave'},
              row['id'], row['revision'])


def reconcile(h, w, *, key=None, **window):
    return h.command('coordinator', 'workspace.reconcile_closures', {'workspace_id': w['id'], **window},
                     w['id'], w['revision'], key=key)


def auto_closed(h, *, people=None):
    people = people or h.seed['people'][:1]
    template = _series_with_type(h, 'Usual Monday clinic', 0, people, 0, type_id=_zero_min_type(h))
    _absence_policy(h, auto_close=True)
    leaves = [leave(h, pid) for pid in people]
    w = materialise(h, template)
    [closed] = h.detail(w)['shifts']
    assert closed['auto_closed'] and closed['cancelled'] and closed['series_modified']
    return w, closed, leaves


def test_omitted_series_restores_closed_during_leave_then_reopens(h):
    from tests.test_date_set_calendars import date_set, opening
    from tests.test_resources_calendars import update
    from tests.test_series_left_out import expand

    person = h.seed['people'][0]
    series = _series_with_type(h, 'Monday clinic', 0, [person], 0, type_id=_zero_min_type(h))
    _absence_policy(h, auto_close=True)
    absence = leave(h, person)
    holiday = date_set(h, first='2026-10-05', last='2026-10-05')
    opening(h, holiday)
    selected = expand(h, h.workspace(), series)
    w = selected['workspace']
    assert selected['created_count'] == 0 and 'closed_shift_ids' not in selected
    assert h.detail(w)['shifts'] == []
    assert expand(h, w, series, status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'

    update(h, 'date_sets', holiday, entries=[])
    restored = expand(h, h.refresh_draft_baseline(w), series)
    [closed] = h.detail(restored['workspace'])['shifts']
    assert restored['created_count'] == 1 and restored['closed_shift_ids'] == [closed['id']]
    assert closed['auto_closed'] and closed['cancelled'] and closed['occurrence_on'] == '2026-10-05'
    clear(h, absence)
    opened = reconcile(h, restored['workspace'])
    assert opened['reopened_shift_ids'] == [closed['id']]
    [row] = h.detail(opened['workspace'])['shifts']
    assert row['id'] == closed['id'] and not row['cancelled'] and not row['auto_closed']


def test_reopen_once_after_every_cause_clears_with_history_and_replay(h):
    one, two, _ = h.seed['people']
    w, closed, (first, second) = auto_closed(h, people=[one, two])
    sid = closed['id']
    count = changes(h, w)
    clear(h, first)
    assert reconcile(h, w)['applied_count'] == 0
    partial = leave(h, one, '2026-10-05T10:00:00+02:00', '2026-10-05T11:00:00+02:00')
    clear(h, second)
    assert reconcile(h, w)['applied_count'] == 0
    clear(h, partial)
    assert reconcile(h, w, starts_on='2026-10-06')['applied_count'] == 0
    assert changes(h, w) == count
    [before_reopen] = h.detail(w)['shifts']
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    preview = h.get('coordinator', url)
    assert preview['sessions'] == [] and preview['reopen_shift_ids'] == [sid]
    assert not preview['closure_review_shift_ids'] and PRIVATE not in json.dumps(preview)
    assert h.get('coordinator', url + '?starts_on=2026-10-06')['reopen_shift_ids'] == []
    assert changes(h, w) == count and h.detail(w)['shifts'] == [before_reopen]
    key = str(uuid.uuid4())
    result = reconcile(h, w, key=key)
    assert result['applied_count'] == 1
    assert result['closed_shift_ids'] == [] and result['reopened_shift_ids'] == [sid]
    assert result['closure_provenance'][sid]['closure_source_absences'] == closed['closure_source_absences']
    assert PRIVATE not in json.dumps(result)
    assert reconcile(h, w, key=key)['reopened_shift_ids'] == [sid]
    opened = result['workspace']
    [row] = h.detail(opened)['shifts']
    assert not row['cancelled'] and not row['auto_closed'] and not row['series_modified']
    assert row['participants'] == closed['participants'] == []
    assert row['closure_policy_id'] is row['closure_source_absences'] is row['cancellation_reason'] is None
    assert row['revision'] == closed['revision'] + 1
    assert reconcile(h, opened)['applied_count'] == 0
    assert changes(h, w) == count + 1
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Undo reopening'}, w['id'], opened['revision'])['workspace']
    assert h.detail(undone)['shifts'] == [before_reopen]
    redone = h.command('coordinator', 'workspace.redo', {'reason': 'Redo reopening'}, w['id'], undone['revision'])['workspace']
    assert h.detail(redone)['shifts'] == [row]
    with transaction(h.app.state.engine) as db:
        details = db.scalars(select(m.AuditEvent.detail).where(
            m.AuditEvent.action == 'workspace.reconcile_closures', m.AuditEvent.target_id == w['id'])).all()
    assert [d['reopened_shift_ids'] for d in details if d.get('reopened_shift_ids')] == [[sid]]


def test_pre_generation_reopens_and_records_the_queued_revision(h):
    w, closed, (first,) = auto_closed(h)
    clear(h, first)
    result = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': w['id']},
                       revision=w['revision'])
    assert result['auto_reopened_shift_ids'] == [closed['id']]
    assert 'auto_closed_shift_ids' not in result
    detail = h.detail(w)
    assert not detail['shifts'][0]['cancelled']
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, result['job']['id'])
        assert job.input_snapshot['workspace']['revision'] == detail['workspace']['revision'] == w['revision'] + 1
        audit = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action == 'workspace.reconcile_closures', m.AuditEvent.target_id == w['id'])).one()
        assert audit.detail['trigger'] == 'pre_generation'
        assert audit.detail['reopened_shift_ids'] == [closed['id']]
        assert audit.detail['closed_shift_ids'] == [] and audit.detail['auto_closed'] is False


def test_reconciliation_preserves_manual_locked_edited_and_unproven_closures(h):
    one = h.seed['people'][0]
    typ = _zero_min_type(h)
    templates = [_series_with_type(h, f'Clinic {day}', day, [one], 0, type_id=typ) for day in range(5)]
    first = leave(h, one)
    w = materialise(h, templates[0])
    [manual] = h.detail(w)['shifts']
    _absence_policy(h, auto_close=True)
    w = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'], 'action': 'cancel', 'reason': 'Keep this clinic closed',
        'shift_ids': [manual['id']]}, revision=w['revision'])['workspace']
    for template in templates[1:]:
        w = materialise(h, template, w)
    manual, locked, edited, legacy, inactive = h.detail(w)['shifts']
    assert not manual['auto_closed'] and manual['closure_source_absences']
    assert all(r['auto_closed'] for r in (locked, edited, legacy, inactive))
    w = h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'], 'action': 'lock', 'reason': 'Preserve this session',
        'shift_ids': [locked['id']]}, revision=w['revision'])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        # A legacy closure lacks a proof. An edit outside the session writer may not bump its revision.
        db.get(m.Shift, edited['id']).cancellation_reason = 'Revised reason'
        db.get(m.RecurringSeries, inactive['series_id']).active = False
        for change in db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == w['id'])):
            if legacy['id'] in change.before_snapshot.get('_automatic_closures', {}):
                change.before_snapshot = {k: v for k, v in change.before_snapshot.items() if k != '_automatic_closures'}
    clear(h, first)
    before, count = h.detail(w)['shifts'], changes(h, w)
    preview = h.get('coordinator', f"/api/workspaces/{w['id']}/closure-proposal")
    result = reconcile(h, w)
    assert not result['applied_count'] and result['reopened_shift_ids'] == []
    assert set(result['closure_review_shift_ids']) == {r['id'] for r in (locked, edited, legacy, inactive)}
    assert preview['closure_review_shift_ids'] == result['closure_review_shift_ids']
    assert h.detail(w)['shifts'] == before
    assert changes(h, w) == count


def test_clearing_leave_does_not_override_a_later_calendar_closure(h):
    from tests.test_resources_calendars import attach, calendar

    w, closed, (first,) = auto_closed(h)
    clear(h, first)
    attach(h, calendar(h, overrides=[{'on': '2026-10-05', 'windows': [], 'label': 'Clinic closed'}]))
    result = reconcile(h, w)
    assert result['closure_review_shift_ids'] == [closed['id']]
    assert result['applied_count'] == 0
    assert h.detail(w)['shifts'][0]['cancelled']


def test_mixed_batch_uses_one_edit_and_restores_each_prior_series_flag(h):
    one, two, _ = h.seed['people']
    typ = _zero_min_type(h)
    monday = _series_with_type(h, 'Monday clinic', 0, [one], 0, type_id=typ)
    tuesday = _series_with_type(h, 'Tuesday clinic', 1, [two], 0, type_id=typ)
    first, second = leave(h, one), leave(h, two)
    w = materialise(h, tuesday, materialise(h, monday))
    [mon, tue] = h.detail(w)['shifts']
    _absence_policy(h, auto_close=True)
    closed = reconcile(h, w, ends_on='2026-10-06')
    assert closed['closed_shift_ids'] == [mon['id']]
    clear(h, first)
    count = changes(h, w)
    mixed = reconcile(h, closed['workspace'])
    assert mixed['applied_count'] == 2
    assert mixed['closed_shift_ids'] == [tue['id']]
    assert mixed['reopened_shift_ids'] == [mon['id']]
    assert set(mixed['closure_provenance']) == {mon['id'], tue['id']}
    assert changes(h, w) == count + 1
    assert reconcile(h, mixed['workspace'])['applied_count'] == 0
    clear(h, second)
    # Model a recorded closure made when this occurrence already had manual changes.
    with transaction(h.app.state.engine, write=True) as db:
        change = db.scalars(select(m.ChangeSet).where(
            m.ChangeSet.workspace_id == w['id'],
            m.ChangeSet.resulting_content_revision == mixed['workspace']['content_revision'])).one()
        proof = change.before_snapshot['_automatic_closures'][tue['id']]
        assert proof['series_modified'] is False
        change.before_snapshot = {**change.before_snapshot,
                                  '_automatic_closures': {tue['id']: {**proof, 'series_modified': True}}}
    assert reconcile(h, mixed['workspace'])['reopened_shift_ids'] == [tue['id']]
    assert [r['series_modified'] for r in h.detail(w)['shifts']] == [False, True]


def test_retained_recurring_seat_reopens_only_while_still_safe(h):
    one = h.seed['people'][0]
    typ = _zero_min_type(h)
    w = materialise(h, _series_with_type(h, 'Staffed clinic', 0, [one], 0, type_id=typ))
    [staffed] = h.detail(w)['shifts']
    [participant] = staffed['participants']
    assert participant['person_id'] == one and participant['source'] == 'recurring'
    first = leave(h, one)
    _absence_policy(h, auto_close=True)
    w = reconcile(h, w)['workspace']
    assert h.detail(w)['shifts'][0]['auto_closed']
    clear(h, first)
    collision = h.shift(w, staffed['start'], staffed['end'], people=[one], location=1, typ=typ)
    result = reconcile(h, collision['workspace'])
    assert result['closure_review_shift_ids'] == [staffed['id']]
    assert result['applied_count'] == 0
    w = h.command('coordinator', 'workspace.undo', {'reason': 'Undo conflicting assignment'}, w['id'],
                  collision['workspace']['revision'])['workspace']
    assert reconcile(h, w)['reopened_shift_ids'] == [staffed['id']]
    assert h.detail(w)['shifts'][0]['participants'] == [participant]
