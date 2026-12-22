"""Worked weekends: the one definition shared by workload limits, consecutive weekends and fair share.

A weekend is `weekend_days` local days from weekday `weekend_start` (Monday 0). Work credits every weekend its
presence overlaps, so a night that starts the evening before a weekend and ends on its first day works that weekend.
Readers only: nothing here mutates its arguments.
"""

from datetime import timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from packages.contracts.schemas import WEEKEND_DAYS_DEFAULT, WEEKEND_START_DEFAULT

from .participation import presence_intervals
from .time import aware

ONE = timedelta(days=1)


@lru_cache(maxsize=64)
def _zone_info(name):
    return ZoneInfo(name)


def weekend_of(day, rule):
    """First day of the weekend `day` belongs to under the rule's configured shape, or None on a weekday."""
    offset = (day.weekday() - rule.get('weekend_start', WEEKEND_START_DEFAULT)) % 7
    return day - timedelta(days=offset) if offset < rule.get('weekend_days', WEEKEND_DAYS_DEFAULT) else None


@lru_cache(maxsize=8192)
def _presence_days_cached(intervals, zone):
    tz = zone if isinstance(zone, ZoneInfo) else _zone_info(zone)
    days = set()
    for lo, hi in intervals:
        day, last = lo.astimezone(tz).date(), (hi - timedelta(microseconds=1)).astimezone(tz).date()
        while day <= last:
            days.add(day)
            day += ONE
    return tuple(sorted(days))


def presence_days(intervals, zone):
    """Local days touched by half-open intervals of presence, in order."""
    return list(_presence_days_cached(tuple(intervals), zone))


@lru_cache(maxsize=8192)
def _presence_weekends_cached(intervals, zone, weekend_start, weekend_days):
    days = _presence_days_cached(intervals, zone)
    out = set()
    for day in days:
        offset = (day.weekday() - weekend_start) % 7
        if offset < weekend_days:
            out.add(day - timedelta(days=offset))
    return frozenset(out)


def presence_weekends(intervals, zone, rule):
    """Weekend starts touched by half-open intervals of local presence."""
    return set(_presence_weekends_cached(
        tuple(intervals), zone,
        rule.get('weekend_start', WEEKEND_START_DEFAULT),
        rule.get('weekend_days', WEEKEND_DAYS_DEFAULT),
    ))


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
