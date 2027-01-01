"""Shared date-set opening changes require one reviewed, reversible plan per draft."""
from uuid import uuid4

from sqlalchemy import event

from .test_catalogue_preview import state
from .governance_support import identity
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
    identity(h, 'other-coordinator', ['coordinator'])
    w, dates, calendar, series = populated(h)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    before = h.detail(w)['shifts']
    preview(h, body, 403, 'staff')
    apply(h, body, plan, 409, role='other-coordinator')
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


def test_shared_rule_holds_protected_work_and_preserves_linked_context(h):
    from copy import deepcopy
    from apps.api import models as m, snapshots
    from apps.api.db import transaction
    from apps.api.services.series_dates import project_opening_dates

    w, dates, calendar, series = populated(h)
    with transaction(h.app.state.engine) as db:
        data = snapshots.domain_snapshot(db, db.get(m.Workspace, w['id']))
    target = next(row for row in data['shifts'] if row['series_id'] == series[0]['id']
                  and row['occurrence_on'] == '2026-10-04')
    for field, value, reason in (
            ('locked', True, 'ASSIGNMENT_LOCKED'), ('series_modified', True, 'SERIES_MODIFIED'),
            ('occurrence_on', None, 'SERIES_LINEAGE_UNKNOWN'), ('series_revision', None, 'SERIES_LINEAGE_UNKNOWN'),
            ('cancelled', True, 'OTHER_CLOSURE'), ('series_snapshot', None, 'SERIES_LINEAGE_UNKNOWN'),
            ('capacity_slot_closures', [{'status': 'active'}], 'OTHER_CLOSURE'),
            ('fixed', True, 'ASSIGNMENT_FIXED'), ('source', 'manual', 'SERIES_MODIFIED'),
            ('override_reason', 'Private synthetic reason', 'EXCEPTION')):
        edited = deepcopy(target)
        (edited['participants'][0] if field in ('fixed', 'source', 'override_reason') else edited)[field] = value
        source = {**data, 'shifts': [edited if r is target else r for r in data['shifts']]}
        projected, impact = project_opening_dates(source, dates['id'])
        held = next(item for item in impact if item['shift_id'] == target['id'])
        assert held['action'] == 'review' and reason in held['reasons']
        assert 'Private synthetic reason' not in str(impact)
        assert next(row for row in projected['shifts'] if row['id'] == target['id']) == edited
    exc = {'person_id': target['participants'][0]['person_id'], 'starts_on': '2026-10-04',
           'ends_on': '2026-10-05', 'status': 'approved'}
    _, impact = project_opening_dates({**data, 'exceptions': [exc]}, dates['id'])
    assert next(item for item in impact if item['shift_id'] == target['id'])['reasons'] == ['APPROVAL']
    assert [item['action'] for item in impact].count('close') == 3
    linked = {**data, 'focus_ids': [sid for sid in data['focus_ids'] if sid != target['id']]}
    projected, impact = project_opening_dates(linked, dates['id'])
    assert not any(item['shift_id'] == target['id'] for item in impact)
    assert not next(row for row in projected['shifts'] if row['id'] == target['id'])['cancelled']
    assert not any(row['cancelled'] for row in data['shifts'])


def test_reopen_requires_unchanged_proof_clear_calendars_and_safe_capacity(h):
    w, dates, calendar, _ = populated(h)
    body = command(w, dates, calendar)
    w = apply(h, body, preview(h, body))['workspace']
    same = command(w, dates, calendar)
    plan = preview(h, same)
    assert [item['action'] for item in plan['opening_impact']] == ['unchanged'] * 4
    assert apply(h, same, plan, 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    locked = plan['opening_impact'][0]['shift_id']
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [locked],
        'action': 'lock', 'reason': REASON}, revision=w['revision'])['workspace']
    apply(h, same, plan, 409)
    dates = move(h, dates, None, None)
    room = next(r for r in h.get('admin', '/api/catalogues')['locations'] if r['id'] == h.seed['locations'][0])
    update(h, 'locations', room, capacity=2)
    calendar = update(h, 'operating_calendars', calendar, definition={**calendar['definition'],
        'overrides': [{'on': '2026-10-04', 'label': 'Other closure', 'windows': []}], 'date_set_rules': []})
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts']['review_count'] == 4
    assert 'ASSIGNMENT_LOCKED' in next(i for i in plan['opening_impact'] if i['shift_id'] == locked)['reasons']
    for item in plan['opening_impact']:
        assert ('OTHER_CLOSURE' if item['occurrence_on'] == '2026-10-04' else 'REOPEN_UNSAFE') in item['reasons']
    assert apply(h, body, plan, 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    assert sum(r['cancelled'] for r in h.detail(w)['shifts']) == 4


def test_large_shared_edit_queues_the_full_check_once(h, monkeypatch):
    from apps.api.services import planning
    w, dates, calendar, _ = populated(h)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    monkeypatch.setattr(planning, 'SYNC_VALIDATION_SHIFT_LIMIT', len(h.detail(w)['shifts']) - 1)
    result = apply(h, body, plan)
    assert not result['health']['checked']
    assert result['delta']['validation_job_id']
    assert result['closed_count'] == 4


def test_opening_projection_needs_positive_per_day_omission_source(h):
    from apps.api import models as m, snapshots
    from apps.api.db import transaction
    from apps.api.services.series_dates import project_opening_dates

    dates = date_set(h, '2026-10-04', '2026-10-05')
    calendar = opening(h, dates)
    selected = pattern(h, usual_assignees_fixed=False)
    draft = h.command('coordinator', 'workspace.create', {'name': 'Omitted openings',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-06', 'series_ids': [selected['id']]})['workspace']
    with transaction(h.app.state.engine) as db:
        data = snapshots.domain_snapshot(db, db.get(m.Workspace, draft['id']))
    assert not data['shifts']
    proposed = {**data, 'date_sets': {**data['date_sets'], dates['id']: {**dates, 'entries': []}}}

    def proof(snapshot, series, day, set_id, *, calendar_id):
        return (series['id'], day.isoformat(), set_id, calendar_id) == (
            selected['id'], '2026-10-04', dates['id'], calendar['id'])

    projected, impact = project_opening_dates(proposed, dates['id'], previous_date_sets=data['date_sets'],
                                               can_restore=proof)
    assert [(row['series_id'], row['occurrence_on']) for row in projected['shifts']] == [(selected['id'], '2026-10-04')]
    assert {(item['occurrence_on'], item['action']) for item in impact} == {
        ('2026-10-04', 'reopen'), ('2026-10-05', 'review')}
    assert not proposed['shifts']
