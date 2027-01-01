"""The draft remembers reviewed templates even when the calendar suppressed every session."""
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.series_selection import selected_revision
from apps.api.snapshots import domain_snapshot
from .test_date_set_calendars import date_set, opening
from .test_resources_calendars import update
from .test_series_left_out import expand
from .test_series_reconciliation import REASON, amend_template, reconcile, template


def snapshot(h, w):
    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, w['id']))


def history(h, w, action):
    return h.command('coordinator', 'workspace.' + action, {'reason': REASON}, w['id'], w['revision'])['workspace']


def test_create_remembers_only_requested_series_across_calendar_refresh(h):
    chosen, other = template(h, days=(6,)), template(h, days=(0,))
    holiday = date_set(h, last='2026-10-05')
    opening(h, holiday)
    made = h.command('coordinator', 'workspace.create', {'name': 'Closed dates', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'series_ids': [chosen['id'], chosen['id']]})
    w = made['workspace']
    assert made['setup']['created'] == 0 and 'series_selection' not in w
    data = snapshot(h, w)
    assert set(data['_series_selection']) == {chosen['id']}
    assert selected_revision(data, chosen['id'], date(2026, 10, 4)) == chosen['revision']
    assert selected_revision(data, other['id'], date(2026, 10, 5)) is None
    update(h, 'date_sets', holiday, entries=[])
    refreshed = h.refresh_draft_baseline(w)
    assert snapshot(h, refreshed)['_series_selection'] == data['_series_selection']
    result = reconcile(h, refreshed, chosen, from_on='2026-10-04')
    assert result['created_count'] == 1
    row, = h.detail(result['workspace'])['shifts']
    assert (row['series_id'], row['occurrence_on']) == (chosen['id'], '2026-10-04')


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
    opening(h, holiday)
    refreshed = h.refresh_draft_baseline(w)
    removed = reconcile(h, refreshed, chosen, from_on='2026-10-04')
    assert removed['removed_count'] == 1
    w = removed['workspace']
    assert h.detail(w)['shifts'] == [untouched]
    assert selected_revision(snapshot(h, w), chosen['id'], date(2026, 10, 4)) == chosen['revision']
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
