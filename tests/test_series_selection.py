"""The draft remembers reviewed templates even when the calendar suppressed every session."""
from datetime import date
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.planning import series_occurrences
from apps.api.services.series_selection import clear_omissions, omitted_by, select_following, selected_revision
from apps.api.snapshots import domain_snapshot
from packages.contracts.schemas import SeriesDefinition
from .test_date_set_calendars import _explicit_override_snapshot, _opening_calendar, date_set, opening
from .test_resources_calendars import update
from .test_series_left_out import expand
from .test_series_reconciliation import REASON, amend_template, reconcile, template


def snapshot(h, w):
    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, w['id']))


def history(h, w, action):
    return h.command('coordinator', 'workspace.' + action, {'reason': REASON}, w['id'], w['revision'])['workspace']


def _opening_selection():
    fixture = _explicit_override_snapshot(service_calendar='clinic', department_calendar='department')
    data, series = fixture['snapshot'], fixture['series']
    definition = SeriesDefinition(timezone='Etc/GMT-2', anchor='2026-10-04', service_ids=series.service_ids,
        days=[{'weekday': 6, 'start_time': '08:00', 'end_time': '12:00'}])
    data['date_sets'] = {'holiday': {'name': 'Dates', 'entries': [
        {'id': 'entry', 'name': 'Holiday', 'first_day': '2026-10-04', 'last_day': '2026-10-04'}]}}
    return data, series, definition


@pytest.mark.parametrize(('holiday_calendar', 'override_calendar'), [
    ('clinic', 'department'), ('department', 'clinic'), ('clinic', 'parent'), ('pool', 'location'),
])
@pytest.mark.parametrize(('opens_at', 'expected_count', 'expected_proof'), [
    ('10:00', 0, False), ('08:00', 1, True),
])
def test_holiday_proof_requires_session_to_fit_other_overrides(
        holiday_calendar, override_calendar, opens_at, expected_count, expected_proof):
    data, series, definition = _opening_selection()
    data['locations'][series.location_id].update(calendar_id='location', parent_id='building')
    data['locations']['building'] = {'calendar_id': 'parent'}
    data['resource_pools']['room'] = {'calendar_id': 'pool'}
    data['types'][series.assignment_type_id]['definition']['resources'] = [
        {'resource_pool_id': 'room', 'units': 1, 'from_minute': 60, 'to_minute': 120}]
    holiday = _opening_calendar(holiday_calendar)
    data['operating_calendars'] = {
        holiday_calendar: holiday,
        override_calendar: _opening_calendar(override_calendar, overrides=[
            {'on': '2026-10-04', 'windows': [{'start_time': opens_at, 'end_time': '12:00'}]}]),
    }
    day, end = date(2026, 10, 4), date(2026, 10, 5)
    proof = {}
    assert len(series_occurrences(data, series, definition, day, end, omissions=proof)) == expected_count
    assert proof == {}
    holiday['definition']['date_set_rules'] = [{'date_set_id': 'holiday', 'windows': []}]
    assert series_occurrences(data, series, definition, day, end, omissions=proof) == []
    assert proof == ({day.isoformat(): ['holiday', holiday_calendar]} if expected_proof else {})


def test_competing_closures_and_explicit_overrides_have_no_single_set_proof():
    data, series, definition = _opening_selection()
    for key in ('clinic', 'department'):
        calendar = _opening_calendar(key)
        calendar['definition']['date_set_rules'] = [{'date_set_id': 'holiday', 'windows': []}]
        data['operating_calendars'][key] = calendar
    for override in (False, True):
        if override:
            data['department']['operating_calendar_id'] = None
            data['operating_calendars']['clinic']['definition']['overrides'] = [{'on': '2026-10-04', 'windows': []}]
        proof = {}
        assert series_occurrences(data, series, definition, date(2026, 10, 4), date(2026, 10, 5),
                                  omissions=proof) == []
        assert proof == {}


def test_later_rule_cannot_claim_a_missing_session_or_reuse_consumed_proof():
    _, _, definition = _opening_selection()
    day, end = date(2026, 10, 4), date(2026, 10, 5)
    series = SimpleNamespace(id='series', revision=1, active=True, starts_on=day, ends_on=end)
    selection = {}
    workspace = SimpleNamespace(series_selection=selection)
    data = {'workspace': {'status': 'draft', 'starts_on': day.isoformat(), 'ends_on': end.isoformat()},
            '_series_selection': selection}
    for source in ('original', 'another'):
        select_following(selection, series, definition, day, end, omissions={day.isoformat(): [source, 'clinic']},
                         materialised=[])
        assert omitted_by(data, vars(series), day, source, calendar_id='clinic') == (source == 'original')
        if source == 'original':
            clear_omissions(workspace, series.id, [day])
            after = {**data, '_series_selection': workspace.series_selection}
            assert not omitted_by(after, vars(series), day, source, calendar_id='clinic')
            assert omitted_by(data, vars(series), day, source, calendar_id='clinic')


def test_cancelling_the_only_closed_date_clears_proof_once():
    _, _, definition = _opening_selection()
    day, end = date(2026, 10, 4), date(2026, 10, 5)
    series = SimpleNamespace(id='series', revision=1, active=True, starts_on=day, ends_on=end)
    selection = {}
    data = {'workspace': {'status': 'draft', 'starts_on': day.isoformat(), 'ends_on': end.isoformat()},
            '_series_selection': selection}
    select_following(selection, series, definition, day, end, materialised=[],
                     omissions={day.isoformat(): ['holiday', 'clinic']})
    original = vars(series).copy()
    assert omitted_by(data, original, day, 'holiday', calendar_id='clinic')
    series.revision += 1
    cancelled = definition.model_copy(update={'excluded_dates': [day]})
    select_following(selection, series, cancelled, day, end, materialised=[], omissions={})
    assert selected_revision(data, series.id, day) == series.revision
    assert not omitted_by(data, original, day, 'holiday', calendar_id='clinic')
    assert not omitted_by(data, vars(series), day, 'holiday', calendar_id='clinic')
    saved = selection.copy()
    select_following(selection, series, cancelled, day, end, materialised=[], omissions={})
    assert selection == saved


def test_cached_snapshot_sees_selection_only_edit(h):
    series = template(h, days=(6,))
    opening(h, date_set(h))
    w = expand(h, h.workspace(), series)['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        saved, workspace.series_selection = workspace.series_selection, {}
        sources = {}
        before = domain_snapshot(db, workspace, edit_sources=sources)
        workspace.series_selection = saved
        reused = domain_snapshot(db, workspace, edit_sources=sources)
        fresh = domain_snapshot(db, workspace)
        assert before['_series_selection'] == {}
        assert reused['_series_selection'] == fresh['_series_selection'] == saved
        assert selected_revision(reused, series['id'], date(2026, 10, 4)) == series['revision']


def test_create_remembers_only_requested_series_across_calendar_refresh(h):
    chosen, other = template(h, days=(6,)), template(h, days=(0,))
    holiday = date_set(h, last='2026-10-05')
    calendar = opening(h, holiday)
    made = h.command('coordinator', 'workspace.create', {'name': 'Closed dates', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'series_ids': [chosen['id'], chosen['id']]})
    w = made['workspace']
    assert made['setup']['created'] == 0 and 'series_selection' not in w
    data = snapshot(h, w)
    assert set(data['_series_selection']) == {chosen['id']}
    assert selected_revision(data, chosen['id'], date(2026, 10, 4)) == chosen['revision']
    assert selected_revision(data, other['id'], date(2026, 10, 5)) is None
    day = date(2026, 10, 4)
    assert omitted_by(data, chosen, day, holiday['id'], calendar_id=calendar['id'])
    assert not omitted_by(data, chosen, day, holiday['id'])
    assert not omitted_by(data, chosen, day, holiday['id'], calendar_id='another')
    assert not omitted_by(data, chosen, day, 'another', calendar_id=calendar['id'])
    assert not omitted_by(data, {**chosen, 'revision': chosen['revision'] + 1}, day,
                          holiday['id'], calendar_id=calendar['id'])
    update(h, 'date_sets', holiday, entries=[])
    refreshed = h.refresh_draft_baseline(w)
    assert snapshot(h, refreshed)['_series_selection'] == data['_series_selection']
    result = reconcile(h, refreshed, chosen, from_on='2026-10-04')
    assert result['created_count'] == 1
    row, = h.detail(result['workspace'])['shifts']
    assert (row['series_id'], row['occurrence_on']) == (chosen['id'], '2026-10-04')
    assert not omitted_by(snapshot(h, result['workspace']), chosen, day, holiday['id'], calendar_id=calendar['id'])


def test_manual_removal_cannot_turn_into_opening_proof_on_refresh(h):
    series = template(h, days=(6, 0))
    holiday = date_set(h, first='2026-10-05', last='2026-10-05')
    calendar = opening(h, holiday)
    w = expand(h, h.workspace(), series)['workspace']
    row, = h.detail(w)['shifts']
    removed = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [row['id']],
        'action': 'remove', 'reason': REASON}, revision=w['revision'])['workspace']
    update(h, 'date_sets', holiday, entries=[dict(holiday['entries'][0], first_day='2026-10-04')])
    refreshed = h.refresh_draft_baseline(removed)
    assert expand(h, refreshed, series, status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    data = snapshot(h, refreshed)
    assert not omitted_by(data, series, date(2026, 10, 4), holiday['id'], calendar_id=calendar['id'])
    assert omitted_by(data, series, date(2026, 10, 5), holiday['id'], calendar_id=calendar['id'])


def test_empty_expansion_is_a_single_undoable_edit_and_rejects_stale_revisions(h):
    series = template(h, days=(6,))
    opening(h, date_set(h))
    w = h.workspace()
    result = expand(h, w, series)
    selected = result['workspace']
    assert result['created_count'] == 0
    assert selected['content_revision'] == w['content_revision'] + 1
    assert expand(h, w, series, status=409)['error']['code'] == 'STALE_REVISION'
    assert expand(h, selected, series, status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    saved = snapshot(h, selected)['_series_selection']
    assert set(saved) == {series['id']}
    undone = history(h, selected, 'undo')
    assert undone['content_revision'] == selected['content_revision'] + 1
    assert snapshot(h, undone)['_series_selection'] == {}
    redone = history(h, undone, 'redo')
    assert redone['content_revision'] == undone['content_revision'] + 1
    assert snapshot(h, redone)['_series_selection'] == saved
    assert h.detail(redone)['shifts'] == []
    amended = amend_template(h, series)
    assert expand(h, redone, amended, status=409)['error']['code'] == 'SERIES_CHANGED'
    assert reconcile(h, redone, series, from_on='2026-10-04', status=409)['error']['code'] == 'STALE_REVISION'
    assert snapshot(h, redone)['_series_selection'] == saved


@pytest.mark.parametrize('legacy', [False, True])
def test_reconcile_only_selects_the_reviewed_slice_and_revision(h, legacy):
    series = template(h, days=(6, 0))
    opening(h, date_set(h, last='2026-10-05'))
    w = h.workspace()
    if legacy:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, w['id']).series_selection = None
        assert snapshot(h, w)['_series_selection'] is None
    else:
        w = expand(h, w, series)['workspace']
    newer = amend_template(h, series)
    updated = reconcile(h, w, newer)['workspace']
    data = snapshot(h, updated)
    assert selected_revision(data, series['id'], date(2026, 10, 4)) == (None if legacy else series['revision'])
    assert selected_revision(data, series['id'], date(2026, 10, 5)) == newer['revision']
    assert h.detail(updated)['shifts'] == []
    undone = history(h, updated, 'undo')
    assert selected_revision(snapshot(h, undone), series['id'], date(2026, 10, 5)) == (
        None if legacy else series['revision'])
    assert snapshot(h, history(h, undone, 'redo'))['_series_selection'] == data['_series_selection']


def test_last_session_removed_and_restored_without_changing_another_series(h):
    chosen, other = template(h, days=(6,)), template(h, days=(0,))
    w = expand(h, h.workspace(), chosen, other)['workspace']
    first, untouched = h.detail(w)['shifts']
    holiday = date_set(h)
    calendar = opening(h, holiday)
    refreshed = h.refresh_draft_baseline(w)
    removed = reconcile(h, refreshed, chosen, from_on='2026-10-04')
    assert removed['removed_count'] == 1
    w = removed['workspace']
    assert h.detail(w)['shifts'] == [untouched]
    assert selected_revision(snapshot(h, w), chosen['id'], date(2026, 10, 4)) == chosen['revision']
    assert omitted_by(snapshot(h, w), chosen, date(2026, 10, 4), holiday['id'], calendar_id=calendar['id'])
    moved = dict(holiday['entries'][0], first_day='2026-10-09', last_day='2026-10-09')
    update(h, 'date_sets', holiday, entries=[moved])
    restored = reconcile(h, h.refresh_draft_baseline(w), chosen, from_on='2026-10-04')
    assert restored['created_count'] == 1
    new, kept = h.detail(restored['workspace'])['shifts']
    assert (new['series_id'], new['occurrence_on']) == (first['series_id'], first['occurrence_on'])
    assert kept == untouched


def test_group_editor_cannot_undo_a_selection_only_change(h):
    from .test_planning_groups_drafts import group
    group(h)
    series = template(h, days=(6,))
    opening(h, date_set(h))
    w = h.command('admin', 'workspace.create', {'purpose': 'integrated', 'name': 'Shared rota',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['workspace']
    selected = h.command('admin', 'series.expand', {'workspace_id': w['id'], 'series_id': series['id']},
                         revision=w['revision'])['workspace']
    denied = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], selected['revision'], status=403)
    assert denied['error']['code'] == 'ROTA_COORDINATOR_ONLY'
    assert set(snapshot(h, selected)['_series_selection']) == {series['id']}


@pytest.mark.parametrize('legacy', [False, True])
def test_expand_and_reconcile_keep_manual_gap_even_after_revision_change(h, legacy):
    from .test_series_reconciliation import payload
    series = template(h, days=(6, 0))
    w = expand(h, h.workspace(), series)['workspace']
    if legacy:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, w['id']).series_selection = None
    removed, kept = h.detail(w)['shifts']
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [removed['id']],
        'action': 'remove', 'reason': REASON}, revision=w['revision'])['workspace']
    assert snapshot(h, w)['_series_selection'][series['id']]['omissions'] == {'2026-10-04': None}
    other = template(h, days=(1,))
    result = expand(h, h.refresh_draft_baseline(w), series, other)
    assert result['created_count'] == 1
    w = result['workspace']
    assert [r['series_id'] for r in h.detail(w)['shifts']] == [series['id'], other['id']]
    newer = amend_template(h, series, days=[{'weekday': d, 'start_time': '09:00', 'end_time': '13:00'}
                                           for d in (6, 0, 2)])
    w = h.refresh_draft_baseline(w)
    trial = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'series.reconcile', 'expected_revision': w['revision'],
        'payload': payload(w, newer, from_on='2026-10-04')})
    assert trial.status_code == 200, trial.text
    applied = reconcile(h, w, newer, from_on='2026-10-04')
    for counts in (trial.json()['counts'], applied):
        assert (counts['created_count'], counts['updated_count']) == (1, 1)
    after = h.detail(applied['workspace'])['shifts']
    assert [r['occurrence_on'] for r in after] == ['2026-10-05', '2026-10-06', '2026-10-07']
    assert after[0]['id'] == kept['id'] and after[0]['start'] != kept['start']


def test_legacy_gap_cannot_gain_proof_from_a_new_holiday(h):
    series = template(h, days=(6, 0))
    w = expand(h, h.workspace(), series)['workspace']
    removed, kept = h.detail(w)['shifts']
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [removed['id']],
        'action': 'remove', 'reason': REASON}, revision=w['revision'])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).series_selection = None
    holiday = date_set(h)
    calendar = opening(h, holiday)
    reviewed = reconcile(h, h.refresh_draft_baseline(w), series, from_on='2026-10-04')['workspace']
    assert not omitted_by(snapshot(h, reviewed), series, date(2026, 10, 4), holiday['id'], calendar_id=calendar['id'])
    update(h, 'date_sets', holiday, entries=[])
    w = h.refresh_draft_baseline(reviewed)
    assert expand(h, w, series, status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    result = reconcile(h, w, series, from_on='2026-10-04')
    assert result['created_count'] == 0
    assert [row['id'] for row in h.detail(result['workspace'])['shifts']] == [kept['id']]
    retimed = amend_template(h, series, end="12:00")
    changed = reconcile(h, h.refresh_draft_baseline(result['workspace']), retimed, from_on='2026-10-04')
    assert (changed['created_count'], changed['updated_count']) == (0, 1)
    remaining, = h.detail(changed['workspace'])['shifts']
    assert remaining['id'] == kept['id'] and remaining['start'] != kept['start']


def test_deleting_another_legacy_series_preserves_unknown_history(h):
    missing, other = template(h, days=(6,)), template(h, days=(0,))
    w = expand(h, h.workspace(), missing, other)['workspace']
    first, second = h.detail(w)['shifts']

    def remove(w, row):
        return h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [row['id']],
            'action': 'remove', 'reason': REASON}, revision=w['revision'])['workspace']

    w = remove(w, first)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).series_selection = None
    w = remove(w, second)
    holiday = date_set(h)
    calendar = opening(h, holiday)
    reviewed = reconcile(h, h.refresh_draft_baseline(w), missing, from_on='2026-10-04')['workspace']
    assert not omitted_by(snapshot(h, reviewed), missing, date(2026, 10, 4), holiday['id'], calendar_id=calendar['id'])
    update(h, 'date_sets', holiday, entries=[])
    w = h.refresh_draft_baseline(reviewed)
    assert expand(h, w, missing, status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    assert h.detail(w)['shifts'] == []


def test_new_weekdays_can_open_immediately_or_after_their_only_holiday_clears(h):
    series = template(h, days=(0,))
    holiday = date_set(h, first='2026-10-07', last='2026-10-07')
    calendar = opening(h, holiday)
    w = expand(h, h.workspace(), series)['workspace']
    newer = amend_template(h, series, days=[{'weekday': d, 'start_time': '08:00', 'end_time': '12:00'}
                                           for d in (0, 1, 2)])
    changed = reconcile(h, h.refresh_draft_baseline(w), newer, from_on='2026-10-04')
    assert (changed['created_count'], changed['updated_count']) == (1, 1)
    w = changed['workspace']
    assert [row['occurrence_on'] for row in h.detail(w)['shifts']] == ['2026-10-05', '2026-10-06']
    day = date(2026, 10, 7)
    assert omitted_by(snapshot(h, w), newer, day, holiday['id'], calendar_id=calendar['id'])
    update(h, 'date_sets', holiday, entries=[])
    restored = expand(h, h.refresh_draft_baseline(w), newer)
    assert restored['created_count'] == 1
    w = restored['workspace']
    assert not omitted_by(snapshot(h, w), newer, day, holiday['id'], calendar_id=calendar['id'])
    assert [row['occurrence_on'] for row in h.detail(w)['shifts']] == ['2026-10-05', '2026-10-06', '2026-10-07']
    assert expand(h, w, newer, status=409)['error']['code'] == 'NO_NEW_OCCURRENCES'


@pytest.mark.parametrize('source', ['opening', 'exclusion'])
@pytest.mark.parametrize('other', ['service_week', 'resource_week', 'resource_override', 'partial_rule', 'same_calendar'])
def test_only_credit_source_when_all_other_windows_fit(source, other):
    from packages.domain.recurrence import stored_series_definition
    data, series, definition = _opening_selection()
    holiday = '00000000-0000-0000-0000-000000000005'
    data['date_sets'][holiday] = data['date_sets']['holiday']
    clinic = _opening_calendar('clinic')
    if source == 'exclusion':
        definition = stored_series_definition({**definition.model_dump(mode='json'), 'excluded_date_set_ids': [holiday]})
    else:
        clinic['definition']['date_set_rules'] = [{'date_set_id': holiday, 'windows': []}]
    competitor = _opening_calendar('department')
    if other.startswith('resource'):
        data['department']['operating_calendar_id'] = None
        data['resource_pools']['room'] = {'calendar_id': 'department'}
        data['types'][series.assignment_type_id]['definition']['resources'] = [
            {'resource_pool_id': 'room', 'units': 1, 'from_minute': 60, 'to_minute': 120}]
    data['operating_calendars'] = {'clinic': clinic, 'department': competitor}
    day = date(2026, 10, 4)
    start = '09:00' if other.startswith('resource') else '08:00'
    for opens, fits in [(start, True), ('10:00', False)]:
        windows = [{'start_time': opens, 'end_time': '12:00'}]
        if other == 'resource_override':
            competitor['definition']['overrides'] = [{'on': day.isoformat(), 'windows': windows}]
        elif other == 'partial_rule':
            competitor['definition']['date_set_rules'] = [{'date_set_id': 'holiday', 'windows': windows}]
        else:
            target = clinic if other == 'same_calendar' else competitor
            target['definition']['week'] = [{'weekday': 6, 'windows': windows}]
        proof = {}
        assert series_occurrences(data, series, definition, day, date(2026, 10, 5), omissions=proof) == []
        owner = 'clinic' if source == 'opening' else None
        assert proof == ({day.isoformat(): [holiday, owner]} if fits else {})


def test_competing_series_exclusions_and_calendar_closures_cannot_claim_the_date():
    from packages.domain.recurrence import stored_series_definition
    data, series, base = _opening_selection()
    day, end = date(2026, 10, 4), date(2026, 10, 5)
    a, b = ('00000000-0000-0000-0000-000000000005', '00000000-0000-0000-0000-000000000006')
    data['date_sets'] = dict.fromkeys((a, b), data['date_sets']['holiday'])
    calendar = _opening_calendar('clinic')
    data['operating_calendars'] = {'clinic': calendar}
    for exclusions, closures in [([a, b], []), ([a], [a]), ([a], [b]), ([], [a, b])]:
        definition = stored_series_definition({**base.model_dump(mode='json'), 'excluded_date_set_ids': exclusions})
        calendar['definition']['date_set_rules'] = [{'date_set_id': sid, 'windows': []} for sid in closures]
        proof = {}
        assert series_occurrences(data, series, definition, day, end, omissions=proof) == []
        assert proof == {}
