"""Worked weekends: the one definition shared by workload limits, consecutive weekends and fair share.

A weekend is `weekend_days` local days from weekday `weekend_start` (Monday 0). Work credits every weekend its
presence overlaps, so a night that starts the evening before a weekend and ends on its first day works that weekend.
Readers only: nothing here mutates its arguments.
"""

from datetime import timedelta
from zoneinfo import ZoneInfo

from packages.contracts.schemas import WEEKEND_DAYS_DEFAULT, WEEKEND_START_DEFAULT

from .participation import presence_intervals
from .time import aware

ONE = timedelta(days=1)


def weekend_shape(days, minimum=1):
    """The rule shape of a department's weekend days (Monday 0): its first day and its length, at least `minimum`.
    Days that are not one run of up to three have no such shape and keep the contract's defaults."""
    starts = [day for day in days or () if (day - 1) % 7 not in days]
    if len(starts) != 1 or len(days) > 3:
        return {'weekend_start': WEEKEND_START_DEFAULT, 'weekend_days': WEEKEND_DAYS_DEFAULT}
    return {'weekend_start': starts[0], 'weekend_days': max(len(days), minimum)}


def weekend_of(day, rule):
    """First day of the weekend `day` belongs to under the rule's configured shape, or None on a weekday."""
    offset = (day.weekday() - rule.get('weekend_start', WEEKEND_START_DEFAULT)) % 7
    return day - timedelta(days=offset) if offset < rule.get('weekend_days', WEEKEND_DAYS_DEFAULT) else None


def presence_days(intervals, zone):
    """Local days touched by half-open intervals of presence, in order."""
    zone = ZoneInfo(zone)
    days = set()
    for lo, hi in intervals:
        day, last = lo.astimezone(zone).date(), (hi - timedelta(microseconds=1)).astimezone(zone).date()
        while day <= last:
            days.add(day)
            day += ONE
    return sorted(days)


def presence_weekends(intervals, zone, rule):
    """Weekend starts touched by half-open intervals of local presence."""
    return {first for day in presence_days(intervals, zone) if (first := weekend_of(day, rule)) is not None}


def participant_presence(participant):
    """One participant's planned presence: validated segments when split, else the whole reservation (the intervals
    presence_intervals returns, without re-validating unsplit rows that fairness readers never validated)."""
    return (presence_intervals(participant) if participant.get('segments')
            else [(aware(participant['start']), aware(participant['end']))])


def participant_days(participant, zone):
    """Local days one participant is present."""
    return presence_days(participant_presence(participant), zone)


def participant_weekends(participant, zone, rule):
    """Weekend starts one participant's presence overlaps."""
    return presence_weekends(participant_presence(participant), zone, rule)
