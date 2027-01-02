"""A missing occurrence needs the exact omission recorded by the draft."""
from uuid import uuid4

from sqlalchemy import event, func, select

from apps.api import models as m
from apps.api.db import transaction
from .test_date_set_calendars import date_set, opening
from .test_opening_dates import apply, command, preview
from .test_series_date_effects import move, pattern
from .test_series_reconciliation import REASON


def create(h, series, end='2026-10-07'):
    return h.command('coordinator', 'workspace.create', {'name': 'Reviewed opening',
        'starts_on': '2026-10-04', 'ends_on': end, 'series_ids': [s['id'] for s in series]})['workspace']


def saved(h, w):
    with transaction(h.app.state.engine) as db:
        draft = db.get(m.Workspace, w['id'])
        edits = db.scalar(select(func.count()).select_from(m.ChangeSet).where(m.ChangeSet.workspace_id == w['id']))
        return draft.series_selection, edits, draft.content_revision


def test_empty_draft_restores_only_reviewed_dates_once_and_undo_restores_proof(h):
    dates = date_set(h, '2026-10-04', '2026-10-06')
    calendar = opening(h, dates)
    chosen = pattern(h, usual_assignees_fixed=False)
    pattern(h, usual_assignees_fixed=False, default_person_ids=[h.seed['people'][1]])
    w = create(h, [chosen])
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    assert not h.detail(w)['shifts']
    before, edits, revision = saved(h, w)
    proof = before[chosen['id']]['omissions']
    assert proof == {f'2026-10-0{n}': [dates['id'], calendar['id']] for n in (4, 5, 6)}
    body = command(w, dates, calendar, from_on='2026-10-05', until_on='2026-10-06')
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
    assert not writes and saved(h, w) == (before, edits, revision) and not h.detail(w)['shifts']
    assert plan['counts'] == {'closed_count': 0, 'reopened_count': 1, 'review_count': 0}
    item, = plan['opening_impact']
    assert (item['shift_id'], item['series_id'], item['occurrence_on']) == (None, chosen['id'], '2026-10-05')
    assert item['participants'] == [{'person_id': h.seed['people'][0], 'source': 'recurring', 'fixed': False}]
    key = str(uuid4())
    result = apply(h, body, plan, key=key)
    assert result == apply(h, body, plan, key=key)
    w = result['workspace']
    row, = h.detail(w)['shifts']
    assert result['opening_impact'] == [{**item, 'shift_id': row['id']}]
    assert (row['series_id'], row['series_revision'], row['occurrence_on']) == (
        chosen['id'], chosen['revision'], '2026-10-05')
    seat, = row['participants']
    assert (seat['person_id'], seat['source']) == (h.seed['people'][0], 'recurring')
    after, count, current = saved(h, w)
    assert (count, current) == (edits + 1, revision + 1)
    assert after[chosen['id']]['omissions'] == {k: v for k, v in proof.items() if k != '2026-10-05'}
    again = {**body, 'expected_revision': w['revision']}
    assert apply(h, again, preview(h, again), 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    assert saved(h, w) == (after, count, current) and h.detail(w)['shifts'] == [row]
    undone = h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], w['revision'])['workspace']
    assert not h.detail(undone)['shifts'] and saved(h, undone)[0] == before


def test_moved_opening_closes_and_creates_in_one_edit_preserving_removals_and_locks(h):
    dates = date_set(h)
    calendar = opening(h, dates)
    series = pattern(h, usual_assignees_fixed=False)
    w = create(h, [series], end='2026-10-08')
    deleted, closing, protected = h.detail(w)['shifts']
    for row, action in ((deleted, 'remove'), (protected, 'lock')):
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [row['id']],
            'action': action, 'reason': REASON}, revision=w['revision'])['workspace']
    dates = move(h, dates, '2026-10-06', '2026-10-07')
    w = h.refresh_draft_baseline(w)
    locked = h.detail(w)['shifts'][-1]
    _, edits, revision = saved(h, w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert {(i['occurrence_on'], i['action']) for i in plan['opening_impact']} == {
        ('2026-10-04', 'reopen'), ('2026-10-06', 'close'), ('2026-10-07', 'review')}
    w = apply(h, body, plan)['workspace']
    created, cancelled, retained = h.detail(w)['shifts']
    assert created['occurrence_on'] == '2026-10-04' and not created['cancelled']
    assert cancelled['id'] == closing['id'] and cancelled['cancelled']
    assert locked == retained and retained['locked']
    selection, count, current = saved(h, w)
    assert (count, current) == (edits + 1, revision + 1)
    assert selection[series['id']]['omissions'] == {'2026-10-05': None}


def test_current_series_exclusion_and_other_opening_still_block_restoration(h):
    from .test_resources_calendars import update

    dates = date_set(h, '2026-10-04', '2026-10-06')
    calendar = opening(h, dates)
    excluded = h.configure('date_sets', {'name': 'Separate exclusion', 'entries': []})['record']
    chosen = pattern(h, usual_assignees_fixed=False, excluded_date_set_ids=[excluded['id']])
    w = create(h, [chosen])
    update(h, 'date_sets', excluded, entries=[{'name': 'Excluded', 'first_day': '2026-10-04', 'last_day': '2026-10-04'}])
    dates = move(h, dates, '2026-10-05', '2026-10-05')
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert [(i['occurrence_on'], i['action']) for i in plan['opening_impact']] == [('2026-10-06', 'reopen')]
    w = apply(h, body, plan)['workspace']
    assert [r['occurrence_on'] for r in h.detail(w)['shifts']] == ['2026-10-06']
    assert set(saved(h, w)[0][chosen['id']]['omissions']) == {'2026-10-04', '2026-10-05'}


def test_omitted_opening_requires_same_source_actor_and_revision(h):
    from .governance_support import identity
    from .test_resources_calendars import update

    identity(h, 'different-editor', ['coordinator'])
    dates = date_set(h)
    calendar = opening(h, dates)
    other = h.configure('date_sets', {'name': 'Unrelated closure', 'entries': []})['record']
    unrelated = h.configure('operating_calendars', {'name': 'Other opening', 'starts_on': calendar['starts_on'],
        'definition': calendar['definition']})['record']
    chosen = pattern(h, usual_assignees_fixed=False)
    w = create(h, [chosen], end='2026-10-05')
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    before = saved(h, w)
    for request in (command(w, dates, unrelated), command(w, other, calendar)):
        assert not preview(h, request)['opening_impact']
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts']['reopened_count'] == 1
    preview(h, body, 403, role='staff')
    apply(h, body, plan, 403, role='staff')
    assert apply(h, body, plan, 409, role='different-editor')['error']['code'] == 'STALE_PREVIEW'
    update(h, 'recurring_series', chosen, description='Different revision')
    assert apply(h, body, plan, 409)['error']['code'] == 'STALE_PREVIEW'
    held = preview(h, body)
    assert [(i['action'], i['reasons']) for i in held['opening_impact']] == [('review', ['SERIES_LINEAGE_UNKNOWN'])]
    assert apply(h, body, held, 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    assert saved(h, w) == before and not h.detail(w)['shifts']


def test_missing_session_with_fixed_people_busy_assignee_or_approval_is_held(h):
    dates = date_set(h)
    calendar = opening(h, dates)
    fixed = pattern(h)
    busy = pattern(h, usual_assignees_fixed=False, default_person_ids=[h.seed['people'][1]])
    w = create(h, [fixed, busy], end='2026-10-05')
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Approval(workspace_id=w['id'], content_revision=w['content_revision'],
            fingerprint='a' * 64, approved_by=h.seed['identities']['approver'], reason=REASON))
    held = preview(h, body)
    assert len(held['opening_impact']) == 2 and all('APPROVAL' in i['reasons'] for i in held['opening_impact'])
    assert apply(h, body, held, 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    w = h.shift(w, people=[h.seed['people'][1]], service=1)['workspace']
    before = saved(h, w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts'] == {'closed_count': 0, 'reopened_count': 0, 'review_count': 2}
    reasons = {i['series_id']: i['reasons'] for i in plan['opening_impact']}
    assert 'ASSIGNMENT_FIXED' in reasons[fixed['id']] and 'REOPEN_UNSAFE' in reasons[busy['id']]
    assert apply(h, body, plan, 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    assert saved(h, w) == before and len(h.detail(w)['shifts']) == 1


def test_optional_session_stays_missing_while_automatic_absence_closure_applies(h):
    from .test_absence_closure_automation import _absence_policy, _series_with_type, _zero_min_type
    from .test_closure_proposal import away_all_week

    dates = date_set(h)
    calendar = opening(h, dates)
    typ = _zero_min_type(h)
    _absence_policy(h, allow_closure=True, auto_close=True, block_when_mandatory_cover_affected=True)
    person = h.seed['people'][0]
    away_all_week(h, person)
    series = _series_with_type(h, 'Optional opening', 6, [person], 0, type_id=typ, usual_assignees_fixed=False)
    w = create(h, [series], end='2026-10-05')
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    before = saved(h, w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    item, = plan['opening_impact']
    assert item['action'] == 'review' and 'OTHER_CLOSURE' in item['reasons']
    assert apply(h, body, plan, 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
    assert saved(h, w) == before and not h.detail(w)['shifts']


def test_department_calendar_drift_blocks_omitted_dates_until_refresh(h):
    from .test_department_quota_calendar import settings

    dates = date_set(h)
    calendar = opening(h, dates)
    chosen = pattern(h, usual_assignees_fixed=False)
    w = create(h, [chosen], end='2026-10-05')
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    before = saved(h, w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts']['reopened_count'] == 1
    settings(h, operating_calendar_id=calendar['id'])
    assert apply(h, body, plan, 409)['error']['code'] == 'STALE_PREVIEW'
    assert preview(h, body, 409)['error']['code'] == 'STALE_PREVIEW'
    assert saved(h, w) == before and not h.detail(w)['shifts']


def test_receipt_separates_new_shift_ids_from_unmaterialised_review_rows(h):
    dates = date_set(h, '2026-10-04', '2026-10-05')
    calendar = opening(h, dates)
    protected = pattern(h)
    chosen = pattern(h, usual_assignees_fixed=False, default_person_ids=[h.seed['people'][1]])
    w = create(h, [protected, chosen], end='2026-10-06')
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts'] == {'closed_count': 0, 'reopened_count': 2, 'review_count': 2}
    assert all(i['shift_id'] is None for i in plan['opening_impact'])
    result = apply(h, body, plan)
    shifts = h.detail(result['workspace'])['shifts']
    assert len(shifts) == 2 and all(r['series_id'] == chosen['id'] for r in shifts)
    assert {(i['occurrence_on'], i['shift_id']) for i in result['opening_impact'] if i['action'] == 'reopen'} == {
        (r['occurrence_on'], r['id']) for r in shifts}
    assert {(i['series_id'], i['occurrence_on'], i['shift_id']) for i in result['opening_impact']
            if i['action'] == 'review'} == {(protected['id'], day, None) for day in ('2026-10-04', '2026-10-05')}
    selection, _, _ = saved(h, result['workspace'])
    assert not selection[chosen['id']]['omissions'] and len(selection[protected['id']]['omissions']) == 2
