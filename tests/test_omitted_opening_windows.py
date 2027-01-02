"""A recorded holiday never authorises work outside the current opening windows."""
from copy import deepcopy

from apps.api.services.opening_dates import project_opening_dates
from .test_date_set_calendars import _opening_calendar, date_set, opening
from .test_department_quota_calendar import settings
from .test_omitted_openings import create, saved
from .test_opening_dates import apply, command, omitted_openings, preview
from .test_resources_calendars import calendar as make_calendar, pool
from .test_series_date_effects import move, pattern


def project(data, proposed, dates):
    from apps.api.services.series_selection import omitted_by

    return project_opening_dates(proposed, dates['id'], previous_date_sets=data['date_sets'], can_restore=omitted_by)


def test_moving_and_retracting_holiday_respects_current_department_hours_and_retains_proof(h):
    dates = date_set(h)
    calendar = opening(h, dates)
    chosen = pattern(h, usual_assignees_fixed=False)
    w = create(h, [chosen], end='2026-10-06')
    monday, = h.detail(w)['shifts']
    proof = saved(h, w)[0]
    assert proof[chosen['id']]['omissions'] == {'2026-10-04': [dates['id'], calendar['id']]}
    department = make_calendar(h, week=[
        {'weekday': 6, 'windows': [{'start_time': '10:00', 'end_time': '12:00'}]},
        {'weekday': 0, 'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}])
    settings(h, operating_calendar_id=department['id'])
    w = h.refresh_draft_baseline(w)
    data = h.snapshot(w)
    for new_day, action in (('2026-10-05', 'close'), (None, 'reopen')):
        dates = move(h, dates, new_day, new_day)
        w = h.refresh_draft_baseline(w)
        body = command(w, dates, calendar)
        plan = preview(h, body)
        expected = {('2026-10-04', 'review', ('OTHER_CLOSURE',)), ('2026-10-05', action, ())}
        assert {(i['occurrence_on'], i['action'], tuple(i['reasons'])) for i in plan['opening_impact']} == expected
        if new_day:
            proposed = {**data, 'date_sets': h.snapshot(w)['date_sets']}
            projected, impact = project(data, proposed, dates)
            assert {(i['occurrence_on'], i['action'], tuple(i['reasons'])) for i in impact} == expected
            row, = projected['shifts']
            assert row['id'] == monday['id'] and row['cancelled']
        w = apply(h, body, plan)['workspace']
        row, = h.detail(w)['shifts']
        assert row['id'] == monday['id'] and row['cancelled'] == bool(new_day)
        assert saved(h, w)[0] == proof

    settings(h, operating_calendar_id=None)
    w = h.refresh_draft_baseline(w)
    body = command(w, dates, calendar)
    plan = preview(h, body)
    assert plan['counts'] == {'reopened_count': 1, 'closed_count': 0, 'review_count': 0}
    w = apply(h, body, plan)['workspace']
    assert [r['occurrence_on'] for r in h.detail(w)['shifts']] == ['2026-10-04', '2026-10-05']
    assert not saved(h, w)[0][chosen['id']]['omissions']


def test_projection_checks_all_openings_and_only_the_required_pool_interval(h):
    resource = pool(h)
    data, proposed, series, dates, calendar = omitted_openings(h)
    location = series['location_id']
    days = ['2026-10-04', '2026-10-05']
    for owner in ('service', 'location', 'parent', 'pool'):
        current = deepcopy(proposed)
        partial = _opening_calendar('partial', week=[
            {'weekday': 6, 'windows': [{'start_time': '10:00', 'end_time': '12:00'}]},
            {'weekday': 0, 'windows': [{'start_time': '09:00', 'end_time': '10:00'}]}])
        partial['active'] = True
        current['operating_calendars']['partial'] = partial
        if owner == 'service':
            current['operating_calendars'][calendar['id']]['definition']['week'] = partial['definition']['week']
        elif owner == 'location':
            current['locations'][location]['calendar_id'] = 'partial'
        elif owner == 'parent':
            current['locations'][location]['parent_id'] = 'building'
            current['locations']['building'] = {'calendar_id': 'partial'}
        else:
            current['resource_pools'][resource['id']]['calendar_id'] = 'partial'
            current['types'][series['assignment_type_id']]['definition']['resources'] = [
                {'resource_pool_id': resource['id'], 'units': 1, 'from_minute': 60, 'to_minute': 120}]
        projected, impact = project(data, current, dates)
        allowed = ['2026-10-05'] if owner == 'pool' else []
        assert [r['occurrence_on'] for r in projected['shifts']] == allowed, owner
        assert projected['focus_ids'] == [r['id'] for r in projected['shifts']]
        assert [(i['occurrence_on'], i['action'], i['reasons']) for i in impact] == [
            (day, 'reopen', []) if day in allowed else (day, 'review', ['OTHER_CLOSURE']) for day in days], owner
        assert projected['_series_selection'] == data['_series_selection']
