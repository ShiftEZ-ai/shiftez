"""A removed closure is insufficient proof that the draft can safely reopen."""
from .test_date_set_calendars import date_set, opening
from .test_opening_dates import apply, command, omitted_openings, populated, preview
from .test_series_date_effects import move


def test_reopening_rejects_department_switch_to_existing_closed_calendar(h):
    from .test_department_quota_calendar import settings
    from .test_resources_calendars import calendar as make_calendar

    closed = make_calendar(h, week=[{'weekday': 2, 'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}])
    w, dates, calendar, _ = populated(h)
    body = command(w, dates, calendar)
    w = apply(h, body, preview(h, body))['workspace']
    dates = move(h, dates, None, None)
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts']['reopened_count'] == 4
    settings(h, operating_calendar_id=closed['id'])
    assert preview(h, body, 409)['error']['code'] == 'STALE_PREVIEW'
    assert apply(h, body, plan, 409)['error']['code'] == 'STALE_PREVIEW'
    w = h.refresh_draft_baseline(w)
    held = preview(h, command(w, dates, calendar))
    assert [item['reasons'] for item in held['opening_impact']] == [['OTHER_CLOSURE']] * 4
    assert sum(row['cancelled'] for row in h.detail(w)['shifts']) == 4


def test_reopening_holds_skipped_usual_people_and_automatic_absence_closure(h):
    from .test_absence_closure_automation import _absence_policy, _series_with_type, _zero_min_type
    from .test_closure_proposal import away_all_week

    dates = date_set(h, '2026-10-30', '2026-10-30')
    calendar = opening(h, dates)
    person = h.seed['people'][0]
    series = _series_with_type(h, 'Optional clinic', 6, [person], 0, type_id=_zero_min_type(h),
                               usual_assignees_fixed=False)
    away_all_week(h, person)
    w = h.command('coordinator', 'workspace.create', {'name': 'Optional session',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'series_ids': [series['id']]})['workspace']
    row, = h.snapshot(w)['shifts']
    assert not row['participants'] and row['template_skipped'][0]['person_id'] == person
    dates = move(h, dates, '2026-10-04', '2026-10-04')
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    w = apply(h, body, preview(h, body))['workspace']
    dates = move(h, dates, None, None)
    for automatic, expected in ((False, 'REOPEN_UNSAFE'), (True, 'OTHER_CLOSURE')):
        if automatic:
            _absence_policy(h, auto_close=True)
        w = h.refresh_draft_baseline(w)
        body = command(w, dates, calendar)
        plan = preview(h, body)
        item, = plan['opening_impact']
        assert (item['action'], item['reasons']) == ('review', [expected])
        assert apply(h, body, plan, 409)['error']['code'] == 'NO_NEW_OCCURRENCES'
        assert h.detail(w)['shifts'][0]['cancelled']


def test_omission_proof_cannot_override_protected_work(h):
    from apps.api.services.opening_dates import project_opening_dates

    data, proposed, selected, dates, calendar = omitted_openings(h)

    def proof(snapshot, series, day, set_id, *, calendar_id):
        return (series['id'], set_id, calendar_id) == (selected['id'], dates['id'], calendar['id'])

    exc = {'person_id': selected['definition']['default_person_ids'][0], 'starts_on': '2026-10-04',
           'ends_on': '2026-10-05'}
    for protection, reason, remaining in (
            ({'_opening_approved': 'approved'}, 'APPROVAL', []),
            ({'workspace': {**data['workspace'], 'accepted_issues': ['accepted']}}, 'APPROVAL', []),
            ({'workspace': {**data['workspace'], 'base_publication_id': 'published'}}, 'APPROVAL', []),
            ({'exceptions': [{**exc, 'status': 'approved'}]}, 'APPROVAL', ['2026-10-05']),
            ({'exceptions': [{**exc, 'status': 'proposed'}]}, 'EXCEPTION', ['2026-10-05'])):
        projected, impact = project_opening_dates({**proposed, **protection}, dates['id'],
                                                 previous_date_sets=data['date_sets'], can_restore=proof)
        assert [(r['occurrence_on'], r['action'], r['reasons']) for r in impact] == [
            (day, 'reopen', []) if day in remaining else (day, 'review', [reason])
            for day in ('2026-10-04', '2026-10-05')]
        assert [r['occurrence_on'] for r in projected['shifts']] == remaining
        assert projected['focus_ids'] == [r['id'] for r in projected['shifts']]
    assert not data['shifts']
