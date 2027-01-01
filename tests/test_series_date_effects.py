"""Series exceptions share the department date calendar and the draft's reviewed baseline."""
from copy import deepcopy
from datetime import date
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.series_selection import omitted_by
from apps.api.snapshots import domain_snapshot
from packages.domain.recurrence import expand_dated, series_candidate_allowed, stored_series_definition
from .test_date_set_calendars import date_set
from .test_resources_calendars import update
from .test_series_overlap_api import candidate, preview, save
from .test_series_reconciliation import REASON, edit, materialise, reconcile, template
from .unit_seed import SqliteScenarioPool


@pytest.fixture(scope='module')
def series_pool(tmp_path_factory, database_template):
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('series-dates'), *database_template)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(series_pool):
    return series_pool.prepare_test()


def pattern(h, **settings):
    definition = candidate(h)['definition']
    definition.update(days=[dict(definition['days'][0], weekday=i) for i in range(7)], **settings)
    return template(h, definition=definition)


def move(h, row, first, last):
    entries = [dict(row['entries'][0], first_day=first, last_day=last)] if first else []
    return update(h, 'date_sets', row, entries=entries)


def days(h, w):
    return {row['occurrence_on']: row for row in h.detail(w)['shifts']}


def test_overnight_start_day_overlapping_sets_and_literal_exclusions():
    a, b = str(uuid4()), str(uuid4())
    data = {'date_sets': {sid: {'name': 'Dates', 'revision': 1, 'entries': [
        {'id': str(uuid4()), 'name': 'Dates', 'first_day': first, 'last_day': '2026-10-06'} for _ in range(2)]}
        for sid, first in [(a, '2026-10-06'), (b, '2026-10-05')]}}
    original = deepcopy(data)
    d = stored_series_definition({'anchor': '2026-10-04', 'timezone': 'Etc/GMT-2',
        'days': [{'weekday': i, 'start_time': '23:00', 'end_time': '03:00'} for i in range(7)],
        'excluded_dates': ['2026-10-07'], 'excluded_date_set_ids': [a], 'suspend_default_date_set_ids': [b]})
    rows = expand_dated(d, date(2026, 10, 4), date(2026, 10, 8), data=data)
    assert [(r['occurrence_on'].day, r.get('defaults_suspended', False)) for r in rows] == [(4, False), (5, True)]
    assert data == original


def test_template_scope_and_fixed_candidate_pool(h):
    holiday = date_set(h)
    left = pattern(h, excluded_date_set_ids=[holiday['id']])
    right = pattern(h, service_ids=[h.seed['services'][1]], default_person_ids=[h.seed['people'][1]],
                    suspend_default_date_set_ids=[holiday['id']])
    w = h.command('coordinator', 'workspace.create', {'name': 'Two services',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'series_ids': [left['id'], right['id']]})['workspace']
    rows = h.detail(w)['shifts']
    assert len(rows) == 13
    opened, = [r for r in rows if r['occurrence_on'] == '2026-10-04']
    assert opened['series_id'] == right['id'] and not opened['participants'] and not opened['cancelled']
    assert series_candidate_allowed({}, opened, h.seed['people'][2])
    normal = next(r for r in rows if r['series_id'] == right['id'] and r['occurrence_on'] == '2026-10-05')
    assert normal['participants'][0]['fixed'] and normal['series_snapshot']['definition']['usual_assignees_fixed']


def test_overlap_preview_and_save_validate_references_and_clear_explicitly(h):
    holiday = date_set(h, '2026-10-05', '2026-10-05')
    value = candidate(h)
    value['definition']['suspend_default_date_set_ids'] = [str(uuid4())]
    preview(h, value, status=404)
    save(h, value, status=404)
    value['definition']['suspend_default_date_set_ids'] = [holiday['id']]
    proposed = preview(h, value)
    assert [o['occurrence_on'] for o in proposed['occurrences'] if o.get('defaults_suspended')] == ['2026-10-05']
    row = save(h, value)['record']
    del value['definition']['suspend_default_date_set_ids']
    value['description'] = 'Older client'
    row = save(h, value, row)['record']
    assert row['definition']['suspend_default_date_set_ids'] == [holiday['id']]
    value['definition']['suspend_default_date_set_ids'] = []
    assert not save(h, value, row)['record']['definition'].get('suspend_default_date_set_ids')


@pytest.mark.parametrize('fixed', [True, False])
def test_move_cancel_and_replay_reconcile_only_affected_generated_seats(h, fixed):
    # An existing fixed placement cannot be released by a calendar move. Restoring one is safe.
    holiday = date_set(h, last='2026-10-07') if fixed else date_set(h)
    series = pattern(h, usual_assignees_fixed=fixed, suspend_default_date_set_ids=[holiday['id']])
    w = materialise(h, series)
    before = days(h, w)
    assert not before['2026-10-04']['participants']
    moved = move(h, holiday, '2026-10-06', '2026-10-07')
    w = h.refresh_draft_baseline(w)
    result = reconcile(h, w, series, from_on='2026-10-04')
    assert (result['updated_count'], result['preserved_count']) == ((2, 5) if fixed else (3, 4))
    w = result['workspace']
    after = days(h, w)
    assert {d: r['id'] for d, r in before.items()} == {d: r['id'] for d, r in after.items()}
    assert not after['2026-10-06']['participants'] and not after['2026-10-07']['participants']
    assert after['2026-10-08'] == before['2026-10-08']
    seat, = after['2026-10-04']['participants']
    assert seat['source'] == 'recurring' and seat['fixed'] is fixed
    assert reconcile(h, w, series, from_on='2026-10-04', status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    assert days(h, w) == after
    move(h, moved, None, None)
    w = h.refresh_draft_baseline(w)
    restored = days(h, reconcile(h, w, series, from_on='2026-10-04')['workspace'])
    assert all(len(r['participants']) == 1 and r['participants'][0]['source'] == 'recurring' for r in restored.values())


def test_project_and_apply_moved_exclusion_keep_other_days(h):
    from apps.api.services.planning import project_series_dates
    holiday = date_set(h)
    series = pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[holiday['id']])
    w = materialise(h, series)
    before = days(h, w)
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w['id']))
    moved = move(h, holiday, '2026-10-06', '2026-10-06')
    proposal = {**data, 'date_sets': {**data['date_sets'], moved['id']: moved}}
    unproven, conflicts = project_series_dates(proposal, data['date_sets'], moved['id'])
    assert conflicts == [{'series_id': series['id'], 'shift_id': None,
                          'occurrence_on': '2026-10-04', 'code': 'SERIES_LINEAGE_UNKNOWN'}]
    assert {r['occurrence_on'] for r in unproven['shifts']} == set(before) - {'2026-10-06'}

    projected, conflicts = project_series_dates(proposal, data['date_sets'], moved['id'], can_restore=omitted_by)
    assert not conflicts and {row['occurrence_on'] for row in data['shifts']} == before.keys()
    assert days(h, w) == before
    w = h.refresh_draft_baseline(w)
    result = reconcile(h, w, series, from_on='2026-10-04')
    assert (result['created_count'], result['removed_count'], result['preserved_count']) == (1, 1, 5)
    after = days(h, result['workspace'])
    assert set(after) == (set(before) - {'2026-10-06'}) | {'2026-10-04'}
    assert set(after) == {row['occurrence_on'] for row in projected['shifts']}
    for day in before.keys() & after.keys():
        assert after[day] == before[day]


@pytest.mark.parametrize(('setting', 'approved', 'code'), [
    ('excluded_date_set_ids', True, 'APPROVAL'),
    ('suspend_default_date_set_ids', False, 'EXCEPTION'),
])
def test_participant_decision_blocks_date_change_in_preview_and_apply(h, setting, approved, code):
    from apps.api.services.series_dates import project_series_dates
    from .test_exception_lifecycle import request
    from .test_series_reconciliation import payload

    policy = h.policy({'kind': 'max_duties', 'maximum': 7}, exception=True)
    exc = request(h, policy, '2026-10-05', '2026-10-06')
    if approved:
        h.command('approver', 'exception.approve', {'reason': REASON}, exc['id'], exc['revision'])
    holiday = date_set(h)
    series = pattern(h, usual_assignees_fixed=False, **{setting: [holiday['id']]})
    w = materialise(h, series)
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w['id']))
    moved = move(h, holiday, '2026-10-04', '2026-10-06')
    w = h.refresh_draft_baseline(w)
    before = days(h, w)
    row = before['2026-10-05']
    seat, = row['participants']
    assert not row['locked'] and not seat['fixed'] and seat['source'] == 'recurring'
    assert seat['person_id'] == exc['person_id']
    command = payload(w, series, replace_modified=True)
    trial = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'series.reconcile', 'expected_revision': w['revision'], 'payload': command})
    assert days(h, w) == before
    reply = h.command('coordinator', 'series.reconcile', command, revision=w['revision'], status=409)
    assert trial.status_code == 409 and trial.json()['error']['code'] == code
    assert reply['error']['code'] == code
    assert days(h, w) == before
    proposal = {**data, 'date_sets': {**data['date_sets'], moved['id']: moved}}
    projected, conflicts = project_series_dates(proposal, data['date_sets'], moved['id'])
    assert conflicts == [{'series_id': series['id'], 'shift_id': row['id'], 'occurrence_on': '2026-10-05', 'code': code}]
    assert row['id'] in projected['focus_ids']
    assert next(r for r in projected['shifts'] if r['id'] == row['id']) == next(
        r for r in data['shifts'] if r['id'] == row['id'])
    # The adjacent date starts after the exception ends and remains editable.
    result = reconcile(h, w, series, from_on='2026-10-06')
    after = days(h, result['workspace'])
    assert after['2026-10-05'] == row
    if approved:
        assert '2026-10-06' not in after
    else:
        assert not after['2026-10-06']['participants']
    assert {day: len(r['participants']) for day, r in after.items()} == {
        r['occurrence_on']: len(r['participants']) for r in projected['shifts']}


def test_cancel_exclusion_preserves_mixed_lineage_and_restores_other_series(h):
    from apps.api.services.planning import project_series_dates
    holiday = date_set(h)
    mixed = pattern(h, excluded_date_set_ids=[holiday['id']])
    other = pattern(h, service_ids=[h.seed['services'][1]], default_person_ids=[h.seed['people'][1]],
                    excluded_date_set_ids=[holiday['id']])
    w = h.command('coordinator', 'workspace.create', {'name': 'Mixed lineage',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-07', 'series_ids': [mixed['id'], other['id']]})['workspace']
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w['id']))
    # The exclusion grew to cover an existing legacy session before it was cancelled.
    extended = move(h, holiday, '2026-10-04', '2026-10-05')
    cancelled = move(h, extended, None, None)
    legacy = next(r for r in data['shifts'] if r['series_id'] == mixed['id'] and r['occurrence_on'] == '2026-10-05')
    legacy.update(occurrence_on=None, series_revision=None)
    before = deepcopy([r for r in data['shifts'] if r['series_id'] == mixed['id']])
    proposal = {**data, 'date_sets': {holiday['id']: cancelled}}
    projected, conflicts = project_series_dates(proposal, {holiday['id']: extended}, holiday['id'],
                                                can_restore=lambda *_: True)
    assert [r for r in projected['shifts'] if r['series_id'] == mixed['id']] == before
    assert conflicts == [{'series_id': mixed['id'], 'shift_id': legacy['id'],
                          'occurrence_on': None, 'code': 'SERIES_LINEAGE_UNKNOWN'}]
    assert [r['occurrence_on'] for r in projected['shifts'] if r['series_id'] == other['id']] == [
        '2026-10-04', '2026-10-05', '2026-10-06']


@pytest.mark.parametrize(('action', 'code'), [
    ('lock', 'ASSIGNMENT_LOCKED'), ('manual', 'SERIES_MODIFIED'), ('manual_fixed', 'ASSIGNMENT_FIXED'),
    ('exception', 'SERIES_MODIFIED'), ('generated_fixed', 'ASSIGNMENT_FIXED'), ('revision', 'SERIES_CHANGED'),
])
def test_protected_session_refuses_date_change_even_with_replace_checked(h, action, code):
    from apps.api.services.planning import project_series_dates
    holiday = date_set(h)
    series = pattern(h, usual_assignees_fixed=action == 'generated_fixed', suspend_default_date_set_ids=[holiday['id']])
    w = materialise(h, series)
    restoring = action in ('lock', 'manual', 'manual_fixed')
    row = days(h, w)['2026-10-04' if restoring else '2026-10-05']
    if action in ('lock', 'exception'):
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [row['id']],
            'action': 'lock' if action == 'lock' else 'cancel', 'reason': REASON}, revision=w['revision'])['workspace']
    elif action in ('manual', 'manual_fixed'):
        w = edit(h, w, row, participants=[{'person_id': h.seed['people'][1], 'start': row['start'], 'end': row['end'],
                                          'fixed': action == 'manual_fixed'}])
    elif action == 'revision':
        series = update(h, 'recurring_series', series, description='New revision')
        w = h.refresh_draft_baseline(w)
    else:
        assert not row['locked'] and row['participants'][0]['fixed'] and row['participants'][0]['source'] == 'recurring'
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w['id']))
    moved = move(h, holiday, None, None) if restoring else move(h, holiday, '2026-10-04', '2026-10-05')
    proposal = {**data, 'date_sets': {**data['date_sets'], moved['id']: moved}}
    expected = deepcopy(data['shifts'])
    projected, conflicts = project_series_dates(proposal, data['date_sets'], moved['id'])
    assert projected['shifts'] == expected
    assert {'series_id': series['id'], 'shift_id': row['id'], 'occurrence_on': row['occurrence_on'], 'code': code} in conflicts
    w = h.refresh_draft_baseline(w)
    before = days(h, w)
    refused = reconcile(h, w, series, from_on='2026-10-04', status=409, replace_modified=True)
    assert refused['error']['code'] == code
    assert days(h, w) == before


def test_wholly_omitted_template_needs_explicit_selection_before_restore(h):
    from apps.api.services.planning import project_series_dates
    from .test_department_quota_calendar import settings
    # This scenario isolates the exclusion, including the two normally closed weekend days.
    settings(h, operating_calendar_id=None)
    holiday = date_set(h, '2026-10-04', '2026-10-10')
    series = pattern(h, excluded_date_set_ids=[holiday['id']])
    w = h.command('coordinator', 'workspace.create', {'name': 'Omitted week',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'series_ids': [series['id']]})['workspace']
    assert not days(h, w)
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w['id']))
    cancelled = move(h, holiday, None, None)
    proposed = {**data, 'date_sets': {**data['date_sets'], cancelled['id']: cancelled}}
    projected, conflicts = project_series_dates(proposed, data['date_sets'], cancelled['id'])
    assert not projected['shifts']
    proven, held = project_series_dates(proposed, data['date_sets'], cancelled['id'], can_restore=omitted_by)
    assert not held
    assert [row['occurrence_on'] for row in proven['shifts']] == [date(2026, 10, d).isoformat() for d in range(4, 11)]
    expected = [{'series_id': series['id'], 'shift_id': None,
                 'occurrence_on': date(2026, 10, day).isoformat(), 'code': 'SERIES_LINEAGE_UNKNOWN'}
                for day in range(4, 11)]
    assert conflicts == expected
    partial, conflicts = project_series_dates(proposed, data['date_sets'], cancelled['id'],
                                             can_restore=lambda snapshot, row, day, sid: day.day in (4, 10))
    assert [r['occurrence_on'] for r in partial['shifts']] == ['2026-10-04', '2026-10-10']
    assert conflicts == expected[1:-1]
    assert not proposed['shifts'] and not days(h, w)
    result = reconcile(h, h.refresh_draft_baseline(w), series, from_on='2026-10-04')
    assert result['created_count'] == 7 and len(days(h, result['workspace'])) == 7
    with transaction(h.app.state.engine) as db:
        saved = domain_snapshot(db, db.get(m.Workspace, w['id']))
    assert saved['_series_selection'][series['id']]['omissions'] == {}


@pytest.mark.parametrize('protection', ['manual', 'unknown', 'override', 'supervisor', 'closed', 'moved', 'frozen',
                                        'fixed', 'usual_fixed'])
def test_protected_work_is_never_treated_as_generated_even_when_the_name_matches(protection):
    from apps.api.services.series_dates import changed_dates
    series, day = {'id': 'series', 'revision': 1}, date(2026, 10, 4)
    times = {'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}
    seat = {**times, 'person_id': 'usual', 'source': 'recurring', 'participation': 'staff', 'fixed': False}
    row = {**times, 'id': 'session', 'series_revision': 1, 'participants': [seat],
           'series_snapshot': {'definition': {'default_person_ids': ['usual'], 'usual_assignees_fixed': False}}}
    context = {'data': {'workspace': {}}, 'exceptions': {'usual': []}}
    assert changed_dates(series, {day: row}, {}, **context) == ({day: None}, [])
    if protection == 'fixed':
        seat['fixed'] = True
    elif protection == 'usual_fixed':
        row['series_snapshot']['definition']['usual_assignees_fixed'] = True
    elif protection == 'closed':
        row['cancelled'] = True
    elif protection == 'frozen':
        row['series_state_frozen'] = True
    else:
        seat.update({'manual': {'source': 'manual'}, 'unknown': {'source': None},
                     'override': {'override_reason': 'Reviewed exception'}, 'supervisor': {'supervisor_person_id': 'senior'},
                     'moved': {'start': '2026-10-04T08:30:00+02:00'}}[protection])
    code = 'ASSIGNMENT_FIXED' if protection in ('fixed', 'usual_fixed') else 'SERIES_MODIFIED'
    assert changed_dates(series, {day: row}, {}, **context) == ({}, [{'series_id': 'series', 'occurrence_on': day.isoformat(),
        'shift_id': 'session', 'code': code}])


@pytest.mark.parametrize('evidence', ['accepted_issues', 'base_publication_id', '_opening_approved'])
def test_reviewed_draft_holds_removals_and_additions(evidence):
    from apps.api.services.series_dates import changed_dates
    data = {'workspace': {}}
    if evidence == '_opening_approved':
        data[evidence] = 'approval'
    else:
        data['workspace'][evidence] = ['accepted'] if evidence == 'accepted_issues' else 'publication'
    row = {'id': 'existing', 'participants': [], 'series_snapshot': {'definition': {'default_person_ids': []}}}
    saved = {date(2026, 10, 5): row}
    planned = {date(2026, 10, 6): {'defaults_suspended': False}}
    assert changed_dates({'id': 'series'}, saved, planned, data=data, exceptions={}) == ({}, [
        {'series_id': 'series', 'shift_id': 'existing', 'occurrence_on': '2026-10-05', 'code': 'APPROVAL'},
        {'series_id': 'series', 'shift_id': None, 'occurrence_on': '2026-10-06', 'code': 'APPROVAL'}])


@pytest.mark.parametrize('status', ['submitted', 'approved', 'published', 'superseded'])
def test_project_preserves_reviewed_and_issued_work(status):
    from apps.api.services.planning import project_series_dates
    data = {'workspace': {'status': status}, 'shifts': [{'id': 'session', 'series_id': 'series'}]}
    original = deepcopy(data)
    assert project_series_dates(data, {}, 'calendar') == (original, [])
    assert data == original


def test_approved_series_is_not_reconciled_after_calendar_change(h):
    from apps.api.services.planning import project_series_dates
    holiday = date_set(h)
    definition = candidate(h)['definition']
    definition.update(usual_assignees_fixed=False, excluded_date_set_ids=[holiday['id']])
    series = template(h, definition=definition)
    w = materialise(h, series)
    w = h.lifecycle(w, 'submit')['workspace']
    w = h.lifecycle(w, 'approve', 'approver')['workspace']
    before = days(h, w)
    assert set(before) == {'2026-10-05'}
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w['id']))
    moved = move(h, holiday, '2026-10-05', '2026-10-05')
    proposal = {**data, 'date_sets': {**data['date_sets'], moved['id']: moved}}
    projected, conflicts = project_series_dates(proposal, data['date_sets'], moved['id'])
    assert not conflicts and projected['shifts'] == data['shifts']
    assert reconcile(h, w, series, status=409, replace_modified=True)['error']['code'] == 'WORKFLOW_STATE'
    assert days(h, w) == before


def test_excluded_selection_only_reconcile_restores_once_and_preserves_manual_removal(h):
    holiday = date_set(h, '2026-10-04', '2026-10-10')
    series = pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[holiday['id']])
    w = h.workspace()
    selected = reconcile(h, w, series, from_on='2026-10-04')
    assert selected['created_count'] == 0 and not days(h, selected['workspace'])
    assert selected['workspace']['content_revision'] == w['content_revision'] + 1
    w = selected['workspace']
    shortened = move(h, holiday, '2026-10-06', '2026-10-10')
    restored = reconcile(h, h.refresh_draft_baseline(w), series, from_on='2026-10-04')
    assert restored['created_count'] == 2
    w = restored['workspace']
    removed = days(h, w)['2026-10-04']
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [removed['id']],
        'action': 'remove', 'reason': REASON}, revision=w['revision'])['workspace']
    move(h, shortened, None, None)
    restored = reconcile(h, h.refresh_draft_baseline(w), series, from_on='2026-10-04')
    # The department's Friday and Saturday closures were independent of this date set.
    assert restored['created_count'] == 3
    w = restored['workspace']
    assert set(days(h, w)) == {date(2026, 10, d).isoformat() for d in range(5, 9)}
    from .test_series_left_out import expand
    assert expand(h, w, series, status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w['id']))
    assert data['_series_selection'][series['id']]['omissions'] == {'2026-10-04': None}


def test_suspension_preview_and_apply_leave_manual_deletion_alone(h):
    from .test_series_reconciliation import payload
    holiday = date_set(h)
    series = pattern(h, usual_assignees_fixed=False, suspend_default_date_set_ids=[holiday['id']])
    w = materialise(h, series)
    row = days(h, w)['2026-10-07']
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [row['id']],
        'action': 'remove', 'reason': REASON}, revision=w['revision'])['workspace']
    move(h, holiday, '2026-10-04', '2026-10-05')
    w = h.refresh_draft_baseline(w)
    before = days(h, w)
    trial = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'series.reconcile', 'expected_revision': w['revision'], 'payload': payload(w, series)})
    assert trial.status_code == 200, trial.text
    assert days(h, w) == before and '2026-10-07' not in before
    result = reconcile(h, w, series)
    for counts in (trial.json()['counts'], result):
        assert (counts['created_count'], counts['updated_count'], counts['removed_count']) == (0, 1, 0)
    after = days(h, result['workspace'])
    assert after.keys() == before.keys()
    assert before['2026-10-05']['participants'] and not after['2026-10-05']['participants']
