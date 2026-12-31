"""One duty selector of a rule: session conditions, weekdays and a window for the local time a duty starts."""
from zoneinfo import ZoneInfo

from .time import aware

ALL_DAY = ('00:00', '24:00')


class DutySelector:
    """Built once per rule; reads only the snapshot and the duty it is asked about."""

    def __init__(self, data, where=None, weekdays=None, start_time=None, end_time=None):
        self.data = data
        self.scope = {'conditions': where} if where else None
        self.weekdays = frozenset(weekdays) if weekdays else None
        self.window = (start_time, end_time) if start_time is not None else ALL_DAY
        self.zone = ZoneInfo(data['organisation']['timezone'])

    def matches(self, shift, start):
        from .validation import session_matches
        local = aware(start).astimezone(self.zone)
        return ((self.weekdays is None or local.weekday() in self.weekdays)
                and self.window[0] <= f'{local:%H:%M}' < self.window[1]
                and (self.scope is None or session_matches(self.data, self.scope, shift)))
