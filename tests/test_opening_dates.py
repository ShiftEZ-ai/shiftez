"""Shared date-set opening changes require one reviewed, reversible plan per draft."""
from uuid import uuid4

from sqlalchemy import event

from .test_catalogue_preview import state
from .test_resources_calendars import update
from .test_date_set_calendars import date_set, opening
from .test_series_date_effects import move, pattern
from .test_series_reconciliation import REASON


def populated(h):
    room = next(r for r in h.get("admin", "/api/catalogues")["locations"] if r["id"] == h.seed["locations"][0])
    update(h, "locations", room, capacity=3)
    dates = date_set(h, '2026-10-30', '2026-10-30')
    calendar = opening(h, dates)
    series = [pattern(h, usual_assignees_fixed=False, default_person_ids=[h.seed['people'][n]],
                      service_ids=[h.seed['services'][int(n == 2)]]) for n in range(3)]
    draft = h.command('coordinator', 'workspace.create', {'name': 'Shared openings',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-08', 'series_ids': [s['id'] for s in series]})['workspace']
    dates = move(h, dates, '2026-10-04', '2026-10-05')
    return h.refresh_draft_baseline(draft), dates, calendar, series


def command(w, dates, calendar, **fields):
    return {'kind': 'series.reconcile', 'expected_revision': w['revision'],
            'payload': {'workspace_id': w['id'], 'calendar_id': calendar['id'], 'date_set_id': dates['id'],
                        'from_on': w['starts_on'], 'until_on': w['ends_on'], 'reason': REASON, **fields}}


def preview(h, body, status=200, role='coordinator'):
    response = h.client(role).post('/api/planner/preview', json=body)
    assert response.status_code == status, response.text
    return response.json()


def apply(h, body, plan, status=200, *, key=None, role='coordinator'):
    response = h.client(role).post('/api/commands', json={**body, 'expected_fingerprint': plan.get('source_fingerprint')},
                                   headers={'idempotency-key': key or str(uuid4())})
    assert response.status_code == status, response.text
    return response.json()


def test_shared_closure_move_retract_and_replay(h):
    w, dates, calendar, (left, right, other) = populated(h)
    body = command(w, dates, calendar, until_on='2026-10-05')
    before = h.detail(w)['shifts']
    counts = state(h)
    writes = []

    def capture(conn, cursor, statement, *args):
        if statement.strip().split()[0].upper() in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE'):
            writes.append(statement.split()[:3])

    engine = h.app.state.engine
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        plan = preview(h, body)
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    assert not writes
    assert not plan['committed'] and h.detail(w)['shifts'] == before and state(h) == counts
    assert plan['counts'] == {'closed_count': 2, 'reopened_count': 0, 'review_count': 0}
    assert {(item['series_id'], item['action'], item['occurrence_on']) for item in plan['opening_impact']} == {
        (series['id'], 'close', '2026-10-04') for series in (left, right)}
    for item in plan['opening_impact']:
        participant, = item['participants']
        assert participant == {'person_id': next(s for s in (left, right) if s['id'] == item['series_id'])[
            'definition']['default_person_ids'][0], 'source': 'recurring', 'fixed': False}
    key = str(uuid4())
    result = apply(h, body, plan, key=key)
    assert result == apply(h, body, plan, key=key)
    assert result['opening_impact'] == plan['opening_impact']
    closed = result['workspace']
    assert closed['revision'] == w['revision'] + 1 and closed['status'] == 'draft'
    assert {r['id'] for r in h.detail(closed)['shifts'] if r['cancelled']} == {
        item['shift_id'] for item in plan['opening_impact']}
    dates = move(h, dates, '2026-10-06', '2026-10-06')
    w = h.refresh_draft_baseline(closed)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts'] == {'closed_count': 2, 'reopened_count': 2, 'review_count': 0}, plan['opening_impact']
    w = apply(h, body, plan)['workspace']
    assert [r['occurrence_on'] for r in h.detail(w)['shifts'] if r['cancelled']] == ['2026-10-06'] * 2
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts']['reopened_count'] == 2
    w = apply(h, body, plan)['workspace']
    after = h.detail(w)['shifts']
    assert not any(r['cancelled'] for r in after)
    assert [r for r in after if r['series_id'] == other['id']] == [r for r in before if r['series_id'] == other['id']]
    assert [(r['id'], r['participants'], r['series_snapshot']) for r in after] == [
        (r['id'], r['participants'], r['series_snapshot']) for r in before]


def test_review_is_required_bound_to_editor_range_and_live_inputs(h):
    w, dates, calendar, series = populated(h)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    before = h.detail(w)['shifts']
    preview(h, body, 403, 'staff')
    apply(h, body, plan, 403, role='staff')
    apply(h, body, {}, 409)
    preview(h, command(w, dates, calendar, until_on='2026-10-09'), 422)
    apply(h, command(w, dates, calendar, from_on='2026-10-05'), plan, 409)
    update(h, 'recurring_series', series[0], description='Changed series')
    assert apply(h, body, plan, 409)['error']['code'] == 'STALE_PREVIEW'
    plan = preview(h, body)
    assert [item['reasons'] for item in plan['opening_impact'] if item['series_id'] == series[0]['id']] == [
        ['SERIES_CHANGED'], ['SERIES_CHANGED']]
    update(h, 'operating_calendars', calendar, name='Changed opening hours')
    assert apply(h, body, plan, 409)['error']['code'] == 'STALE_PREVIEW'
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    move(h, dates, None, None)
    assert apply(h, body, plan, 409)['error']['code'] == 'STALE_PREVIEW'
    assert h.detail(w)['shifts'] == before
