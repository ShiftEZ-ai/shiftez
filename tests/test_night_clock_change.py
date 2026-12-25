"""#4621: a duty keeps its times on the wall when the clocks change. Hours, rest and limits per week count what is real."""
from datetime import date, timedelta

import pytest

from packages.domain.time import duration_hours, duration_refusal, local_stamp, within_duty_duration_limit

DAY = timedelta(days=1)
# Zone, the evening before the change, real hours of 20:00 to 08:00.
NIGHTS = [('Europe/London', date(2027, 3, 27), 11), ('Europe/London', date(2027, 10, 30), 13), ('Europe/London', date(2027, 6, 5), 12),
          ('America/New_York', date(2027, 3, 13), 11), ('America/New_York', date(2027, 11, 6), 13),
          ('Asia/Dubai', date(2027, 3, 27), 12), ('Asia/Dubai', date(2027, 10, 30), 12)]


@pytest.mark.parametrize('zone,day,real', NIGHTS)
def test_a_night_within_its_limit_by_the_wall_fits_on_every_date(zone, day, real):
    start, end = local_stamp(day, '20:00', zone), local_stamp(day + DAY, '08:00', zone)
    assert duration_hours(start, end) == real
    assert within_duty_duration_limit(start, end, 720, zone)
    # Longer by the wall and in real time: refused. In spring a real 12 hours still fits, as before.
    assert within_duty_duration_limit(start, local_stamp(day + DAY, '09:00', zone), 720, zone) is (real == 11)
    assert not within_duty_duration_limit(start, local_stamp(day + DAY, '09:01', zone), 720, zone)


def test_the_refusal_names_the_limit_the_type_and_the_clock_change():
    zone, day = 'Europe/London', date(2027, 10, 30)
    said = duration_refusal('Night', local_stamp(day, '20:00', zone), local_stamp(day + DAY, '09:00', zone), 720, zone)
    assert said == ('This session lasts 14 hours, because the clocks go back during it. '
                    'The duty type Night allows 12 (Configuration › Duty types).')
    plain = duration_refusal('Night', local_stamp(date(2027, 6, 5), '20:00', zone), local_stamp(date(2027, 6, 6), '09:30', zone), 720, zone)
    assert plain.startswith('This session lasts 13.5 hours. The duty type Night allows 12 ')


@pytest.fixture
def london(h):
    from apps.api import models as m
    from apps.api.db import transaction
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Europe/London'
    return h


def nights(h, **definition):
    typ = h.configure('assignment_types', {'name': 'Night', 'starts_on': '2020-01-01',
        'definition': {'default_timing': {'start_time': '20:00', 'end_time': '08:00'},
                       'requirements': [{'minimum': 0}], **definition}})['record']
    from .test_series_reconciliation import template
    return typ, template(h, name='Every night', starts_on='2027-01-01', ends_on='2028-01-01', assignment_type_id=typ['id'],
        definition={'timezone': 'Europe/London', 'anchor': '2027-01-01', 'service_ids': [h.seed['services'][0]],
                    'days': [{'weekday': d, 'start_time': '20:00', 'end_time': '08:00'} for d in range(7)]})


@pytest.mark.parametrize('first,last,change,hours', [('2027-10-25', '2027-11-08', '2027-10-30', 13), ('2027-03-22', '2027-04-05', '2027-03-27', 11)])
def test_a_nightly_session_over_a_year_is_saved_added_and_checked(london, first, last, change, hours):
    h = london
    _, series = nights(h)
    # Until #4620 the last night stays outside: the recurring session is added up to the day before it.
    w = h.workspace(start=first, end=last)
    from .test_series_overlap_api import value_of
    value = {**value_of(series), 'ends_on': str(date.fromisoformat(last) - DAY)}
    series = h.configure('recurring_series', value, series['id'], series['revision'])['record']
    h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_id': series['id']}, revision=w['revision'])
    detail = h.detail(w)
    night = next(r for r in detail['shifts'] if r['occurrence_on'] == change)
    assert duration_hours(night['start'], night['end']) == hours
    assert 'DURATION_LIMIT' not in {f['code'] for f in detail['workspace']['validation']['findings']}
