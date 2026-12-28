"""An overtime offer for all day is the whole local day, also where the clocks skip or repeat midnight. A typed hour that does not
exist, or comes twice, is refused in words that name the day."""
from datetime import date, timedelta

import pytest

from apps.api.db import transaction
from apps.api.services.overtime_availability import _clock
from apps.api import models as m
from packages.domain.time import aware
from .test_overtime_volunteer import decide, facts, offer, offer_rule

NEW_YORK, CAIRO, AZORES, FIXED = 'America/New_York', 'Africa/Cairo', 'Atlantic/Azores', 'Etc/GMT-2'


@pytest.fixture
def ruled(h):
    def build(zone):
        offer_rule(h, cap_ends_on='2027-06-01')
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Organisation, db.get(m.Department, h.seed['department_id']).organisation_id).timezone = zone
        return h
    return build


def asked(h, first, last):
    return h.get('staff', f"/api/requests/overtime-eligibility?starts_on={first}&ends_on={last}&person_id={h.seed['people'][0]}")


@pytest.mark.parametrize('zone,first,last,days', [
    (CAIRO, '2027-04-28', '2027-05-03', 5),     # midnight of 30 April is skipped
    (CAIRO, '2026-10-28', '2026-11-01', 4),     # 29 October has 25 hours
    (AZORES, '2026-10-23', '2026-10-27', 4),    # midnight of 25 October comes twice
    (NEW_YORK, '2027-03-13', '2027-03-16', 3), (NEW_YORK, '2026-10-31', '2026-11-03', 3), (FIXED, '2027-04-28', '2027-05-03', 5)])
def test_every_day_of_the_weeks_ahead_can_be_offered_whole(ruled, zone, first, last, days):
    h = ruled(zone)
    result = asked(h, first, last)
    assert result['eligible'] and len(result['offers']) == days
    assert {(row['start_time'], row['end_time']) for row in result['offers']} == {('00:00', '24:00')}
    row = offer(h, starts_on=first, ends_on=last, dates=[], weekdays=list(range(7)))['record']
    decide(h, row)
    fact, = facts(h)  # one approval for all the days, the day of the change included
    line = fact['data']['line']
    assert (line['starts_on'], line['ends_on'], line['start_time'], line['end_time']) == (first, last, '00:00', '24:00')


@pytest.mark.parametrize('zone,day,start,end,words', [
    (CAIRO, '2027-04-30', '00:30', '08:00', 'Clocks go forward on Fri 30 Apr 2027, so 00:30 doesn’t exist. Enter 01:00 or another time.'),
    (NEW_YORK, '2027-03-14', '02:30', '08:00', 'Clocks go forward on Sun 14 Mar 2027, so 02:30 doesn’t exist. Enter 03:00 or another time.'),
    (NEW_YORK, '2026-11-01', '00:15', '01:30', 'Clocks go back on Sun 1 Nov 2026, so 01:30 happens twice. Enter another time.')])
def test_a_typed_hour_at_the_change_is_refused_in_words(ruled, zone, day, start, end, words):
    h = ruled(zone)
    after = str(date.fromisoformat(day) + timedelta(days=1))
    error = offer(h, starts_on=day, ends_on=after, dates=[day], start_time=start, end_time=end, status=422)['error']
    assert (error['code'], error['message']) == ('VALUE_INVALID', words)
    assert not h.get('staff', '/api/requests')['requests']


def test_the_day_begins_and_ends_at_its_first_moments():
    assert _clock(date(2027, 4, 30), '00:00', CAIRO) == _clock(date(2027, 4, 29), '24:00', CAIRO) == aware('2027-04-30T01:00+03:00')
    assert _clock(date(2026, 10, 25), '00:00', AZORES) == _clock(date(2026, 10, 24), '24:00', AZORES) == aware('2026-10-25T00:00+00:00')
