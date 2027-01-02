"""Pure, immutable accounting calendars and shared calendar-fact resolution.

This module deliberately keeps date-set expansion in :mod:`packages.domain.date_sets`.
It only resolves the facts produced by that module into accounting windows and policy
predicates, so a date set has one meaning for every caller.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
from collections.abc import Iterable, Mapping, Sequence
from types import MappingProxyType
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .date_sets import resolve_date_sets


_CADENCE_KINDS = frozenset({"fixed_cycle", "calendar_month", "weekly"})
_WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
             "friday": 4, "saturday": 5, "sunday": 6}
_ALIGNMENT_KINDS = {
    "fixed": "fixed_cycle", "fixed_cycle": "fixed_cycle",
    "calendar_month": "calendar_month", "month": "calendar_month",
    "calendar_week": "weekly", "weekly": "weekly", "week": "weekly",
}


def _day(value: date | str, field: str = "day") -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as error:
            raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from error
    raise ValueError(f"{field} must be a date or ISO date string")


def _zone(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("timezone must be a valid IANA timezone")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"Invalid IANA timezone: {value}") from error
    return value


def _weekday(value: int | str) -> int:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized not in _WEEKDAYS:
            raise ValueError("week_start must be Monday-Sunday or an integer from 0 to 6")
        return _WEEKDAYS[normalized]
    if isinstance(value, bool) or not isinstance(value, int) or value not in range(7):
        raise ValueError("week_start must be Monday-Sunday or an integer from 0 to 6")
    return value


class AccountingWindow(NamedTuple):
    """A half-open local-date accounting window."""

    starts_on: date
    ends_on: date


@dataclass(frozen=True, slots=True)
class AccountingCalendar:
    """One immutable, effective-dated accounting cadence row."""

    id: str
    organisation_id: str
    department_id: str | None
    slug: str
    kind: str
    timezone: str
    week_start: int | str
    planning_cadence: str | None = None
    cycle_days: int | None = None
    anchor_on: date | str | None = None
    payroll_calendar_id: str | None = None
    effective_from: date | str = date.min
    effective_to: date | str | None = None
    revision: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("id must be a non-empty string")
        if not isinstance(self.organisation_id, str) or not self.organisation_id:
            raise ValueError("organisation_id must be a non-empty string")
        if self.department_id is not None and (not isinstance(self.department_id, str) or not self.department_id):
            raise ValueError("department_id must be a non-empty string or None")
        if not isinstance(self.slug, str) or not self.slug.strip():
            raise ValueError("slug must be a non-empty string")
        if self.kind not in _CADENCE_KINDS:
            raise ValueError("kind must be one of fixed_cycle, calendar_month, weekly")
        object.__setattr__(self, "timezone", _zone(self.timezone))
        object.__setattr__(self, "week_start", _weekday(self.week_start))
        starts = _day(self.effective_from, "effective_from")
        ends = None if self.effective_to is None else _day(self.effective_to, "effective_to")
        object.__setattr__(self, "effective_from", starts)
        object.__setattr__(self, "effective_to", ends)
        if ends is not None and ends <= starts:
            raise ValueError("effective_to must be after effective_from")
        anchor = None if self.anchor_on is None else _day(self.anchor_on, "anchor_on")
        object.__setattr__(self, "anchor_on", anchor)
        if self.kind == "fixed_cycle":
            if isinstance(self.cycle_days, bool) or not isinstance(self.cycle_days, int) or self.cycle_days <= 0:
                raise ValueError("fixed_cycle requires a positive cycle_days")
            if anchor is None:
                raise ValueError("fixed_cycle requires anchor_on")
        elif self.cycle_days is not None and (
                isinstance(self.cycle_days, bool) or not isinstance(self.cycle_days, int) or self.cycle_days <= 0):
            raise ValueError("cycle_days must be a positive integer when supplied")
        if isinstance(self.revision, bool) or not isinstance(self.revision, int) or self.revision < 1:
            raise ValueError("revision must be a positive integer")

    def window_for_day(self, on: date | str) -> AccountingWindow:
        day = _day(on)
        try:
            if self.kind == "fixed_cycle":
                offset = (day - self.anchor_on).days  # type: ignore[operator]
                starts = self.anchor_on + timedelta(days=(offset // self.cycle_days) * self.cycle_days)  # type: ignore[operator]
            elif self.kind == "calendar_month":
                starts = day.replace(day=1)
            else:
                starts = day - timedelta(days=(day.weekday() - self.week_start) % 7)
            if self.kind == "calendar_month":
                ends = (starts.replace(day=28) + timedelta(days=4)).replace(day=1)
            else:
                ends = starts + timedelta(days=self.cycle_days if self.kind == "fixed_cycle" else 7)
        except OverflowError as error:
            raise ValueError(
                f"Accounting window for {day.isoformat()} exceeds the supported date range (years 1-9999)"
            ) from error
        return AccountingWindow(starts, ends)


def calendar_values(row):
    """Keep audit and display metadata out of scheduling calculations."""
    return {field.name: row[field.name] for field in fields(AccountingCalendar) if field.name in row}


class CadenceResolver:
    """Resolve department rows over organisation defaults without mutating rows."""

    def __init__(self, calendars: Iterable[AccountingCalendar | Mapping]):
        by_id: dict[str, AccountingCalendar] = {}
        by_scope: dict[tuple[str, str | None, str], list[AccountingCalendar]] = {}
        for value in calendars:
            row = value if isinstance(value, AccountingCalendar) else AccountingCalendar(**dict(value))
            if row.id in by_id:
                raise ValueError(f"Duplicate accounting calendar id: {row.id}")
            by_id[row.id] = row
            by_scope.setdefault((row.organisation_id, row.department_id, row.slug), []).append(row)
        for scope, scoped in by_scope.items():
            scoped.sort(key=lambda row: row.effective_from)
            for previous, current in zip(scoped, scoped[1:], strict=False):
                if previous.effective_to is None or current.effective_from < previous.effective_to:
                    label = f"{scope[0]}/{scope[1] or 'organisation'}/{scope[2]}"
                    raise ValueError(f"Overlapping effective ranges for accounting calendar scope {label}")
        self._by_scope = MappingProxyType({scope: tuple(rows) for scope, rows in by_scope.items()})
        self._by_id = MappingProxyType(by_id)

    def resolve_calendar_by_id(self, calendar_id: str) -> AccountingCalendar:
        try:
            return self._by_id[calendar_id]
        except KeyError as error:
            raise ValueError(f"Unknown accounting calendar id: {calendar_id}") from error

    def resolve_calendar_until_change(self, organisation_id: str, department_id: str | None,
                                      slug: str, on: date | str) -> tuple[AccountingCalendar, date | None]:
        """Return the active row and the exclusive end of its precedence, if bounded."""
        day = _day(on)
        next_override = None
        scopes = (department_id, None) if department_id is not None else (None,)
        for department in scopes:
            rows = self._by_scope.get((organisation_id, department, slug), ())
            index = bisect_right(rows, day, key=lambda row: row.effective_from)
            # Ranges cannot overlap within a scope, so only the last start can be active.
            if index:
                calendar = rows[index - 1]
                end = calendar.effective_to
                if end is None or day < end:
                    if next_override is not None and (end is None or next_override < end):
                        end = next_override
                    return calendar, end
            if department is not None and index < len(rows):
                next_override = rows[index].effective_from
        raise ValueError(f"No accounting calendar for organisation {organisation_id}, slug {slug}, on {day}")

    def resolve_calendar_for_day(self, organisation_id: str, department_id: str | None,
                                 slug: str, on: date | str) -> AccountingCalendar:
        return self.resolve_calendar_until_change(organisation_id, department_id, slug, on)[0]

    def accounting_window_for_day(self, organisation_id: str, department_id: str | None,
                                  slug: str, on: date | str) -> AccountingWindow:
        return self.resolve_calendar_for_day(organisation_id, department_id, slug, on).window_for_day(on)

    def accounting_windows_in_range(self, organisation_id: str, department_id: str | None,
                                   slug: str, first: date | str, last: date | str) -> tuple[AccountingWindow, ...]:
        start, end = _day(first, "first"), _day(last, "last")
        if end <= start:
            raise ValueError("last must be after first for a half-open date range")
        windows: list[AccountingWindow] = []
        cursor = start
        while cursor < end:
            calendar, change = self.resolve_calendar_until_change(organisation_id, department_id, slug, cursor)
            stop = min(end, change) if change is not None else end
            while cursor < stop:
                window = calendar.window_for_day(cursor)
                if not windows or windows[-1] != window:
                    windows.append(window)
                cursor = min(stop, window.ends_on)
        return tuple(windows)


def _legacy_values(settings: Mapping, *names, default=None):
    for name in names:
        if name in settings and settings[name] is not None:
            return settings[name]
    return default


def calendar_from_legacy_block_quota(settings: Mapping, *, id: str = "legacy-block-quota",
                                     organisation_id: str = "organisation", department_id: str | None = None,
                                     slug: str = "default", timezone: str = "UTC", week_start: int | str = 0,
                                     planning_cadence: str | None = None, effective_from: date | str = date.min,
                                     effective_to: date | str | None = None, revision: int = 1) -> AccountingCalendar:
    """Project a legacy block-quota settings mapping into one canonical row."""
    if not isinstance(settings, Mapping):
        raise ValueError("legacy block quota settings must be a mapping")
    kind = _legacy_values(settings, "kind", "window_alignment", "alignment")
    if kind is None:
        kind = _legacy_values(settings, "planning_cadence", "cadence", default=None)
    if kind is None:
        raise ValueError("Legacy quota settings require a supported window alignment")
    try:
        kind = _ALIGNMENT_KINDS[kind]
    except KeyError as error:
        raise ValueError(f"Unsupported legacy quota window alignment: {kind}") from error
    anchor = _legacy_values(settings, "anchor_on", "window_anchor_on")
    days = _legacy_values(settings, "cycle_days", "window_days")
    if kind == "fixed_cycle" and anchor is None:
        raise ValueError("fixed legacy quota windows require window_anchor_on")
    if kind == "fixed_cycle" and days is None:
        raise ValueError("fixed legacy quota windows require window_days")
    return AccountingCalendar(id=id, organisation_id=organisation_id, department_id=department_id, slug=slug,
                              kind=kind, timezone=timezone, week_start=week_start,
                              planning_cadence=planning_cadence, cycle_days=days, anchor_on=anchor,
                              payroll_calendar_id=_legacy_values(settings, "payroll_calendar_id"),
                              effective_from=effective_from, effective_to=effective_to, revision=revision)


def quota_cadence_key(calendar: AccountingCalendar) -> tuple:
    """Equivalent cycles may name different occurrences of the same boundary."""
    phase = None
    if calendar.kind == 'fixed_cycle':
        phase = (calendar.cycle_days, calendar.anchor_on.toordinal() % calendar.cycle_days)
    elif calendar.kind == 'weekly':
        phase = calendar.week_start
    return calendar.organisation_id, calendar.department_id, calendar.timezone, calendar.kind, phase


def permanent_quota_calendars(rows, organisation_id, department_id):
    """Only an all-time local row is independent of inherited and future transitions."""
    by_cadence = {}
    local = [row for row in rows if row.get('organisation_id') == organisation_id
             and row.get('department_id') == department_id]
    counts = Counter(row['slug'] for row in local)
    for row in local:
        if row.get('effective_to') is not None:
            continue
        calendar = AccountingCalendar(**calendar_values(row))
        if calendar.effective_from == date.min:
            if counts[calendar.slug] != 1:
                raise ValueError('Overlapping effective ranges for permanent accounting calendar')
            key = quota_cadence_key(calendar)
            if key not in by_cadence or calendar.id < by_cadence[key].id:
                by_cadence[key] = calendar
    return by_cadence


def legacy_quota_calendar(policy, organisation):
    """Read a primitive quota after catalogue defaults and personal overrides have been resolved."""
    rule = policy['definition']['rule']
    alignment = rule.get('window_alignment', 'rolling')
    if (rule['kind'] != 'block_quota' or rule.get('accounting_calendar_id') or alignment == 'rolling'
            or rule.get('prorate_department_days')):
        return None
    settings = {'window_alignment': alignment, 'window_days': rule.get('window_days')}
    if alignment == 'fixed':
        settings['window_anchor_on'] = quota_anchor(policy)
    return calendar_from_legacy_block_quota(
        settings, organisation_id=organisation['id'], department_id=policy['department_id'],
        timezone=organisation['timezone'], week_start=organisation['week_start'])


def quota_anchor(policy):
    """A clipped catalogue line still counts from the original block's first day."""
    rule = policy['definition']['rule']
    if rule.get('window_anchor_on'):
        return rule['window_anchor_on']
    if policy.get('_quota_full_window'):
        return policy['_quota_full_window'][0]
    if rule.get('repeat') and '_counted_scope' not in policy and policy.get('starts_on'):
        return max(str(rule['starts_on']), str(policy['starts_on']))
    return rule['starts_on']


def resolve_rule_accounting_calendar(rule, resolver, organisation_id, department_id, day):
    """An ID names a calendar family. Each day still uses the applicable revision and scope."""
    if ident := rule.get('accounting_calendar_id'):
        ref = resolver.resolve_calendar_by_id(ident)
        if ref.organisation_id != organisation_id or ref.department_id not in (None, department_id):
            raise ValueError('Accounting calendar is outside the rule scope')
        return resolver.resolve_calendar_for_day(organisation_id, department_id, ref.slug, day)
    legacy = (rule.get('settings') or {}).get('block_quota', rule)
    return calendar_from_legacy_block_quota(
        {key: value for key, value in legacy.items() if key != 'kind' or value != 'block_quota'},
        organisation_id=organisation_id, department_id=department_id)


def calendar_from_org_dept_settings(settings: Mapping, *, id: str = "organisation-department",
                                    organisation_id: str | None = None, department_id: str | None = None,
                                    slug: str = "default", effective_from: date | str = date.min,
                                    effective_to: date | str | None = None, revision: int = 1) -> AccountingCalendar:
    """Project organisation/department settings without modifying the source mapping."""
    if not isinstance(settings, Mapping):
        raise ValueError("organisation/department settings must be a mapping")
    organisation = settings.get("organisation") if isinstance(settings.get("organisation"), Mapping) else settings
    department = settings.get("department") if isinstance(settings.get("department"), Mapping) else settings
    organisation_id = organisation_id or _legacy_values(organisation, "organisation_id", "id", default="organisation")
    department_id = department_id if department_id is not None else _legacy_values(department, "department_id", default=None)
    values = dict(organisation)
    values.update(dict(department))
    for nested in (organisation.get("settings"), department.get("settings")):
        if isinstance(nested, Mapping):
            values.update(dict(nested))
    values.setdefault("timezone", _legacy_values(organisation, "timezone", default="UTC"))
    values.setdefault("week_start", _legacy_values(organisation, "week_start", default=0))
    if not any(name in values for name in ("kind", "window_alignment", "alignment")):
        cadence = values.get("planning_cadence", "calendar_month")
        values["kind"] = {"monthly": "calendar_month", "month": "calendar_month",
                           "weekly": "weekly", "week": "weekly"}.get(cadence, cadence)
    values.setdefault("id", id)
    values.setdefault("organisation_id", organisation_id)
    return calendar_from_legacy_block_quota(values, id=id, organisation_id=organisation_id,
                                            department_id=department_id, slug=slug,
                                            timezone=values["timezone"], week_start=values["week_start"],
                                            planning_cadence=values.get("planning_cadence"),
                                            effective_from=effective_from, effective_to=effective_to,
                                            revision=revision)


def _window_parts(window) -> tuple[str, str]:
    if isinstance(window, Mapping):
        return window["start_time"], window["end_time"]
    if isinstance(window, (tuple, list)) and len(window) == 2:
        return window[0], window[1]
    raise ValueError("Opening windows must contain start_time and end_time")


def _window_dict(start: str, end: str) -> dict[str, str]:
    return {"start_time": start, "end_time": end}


def _intersect_windows(left: Iterable, right: Iterable) -> tuple[dict[str, str], ...]:
    result = []
    for first in left:
        a, b = _window_parts(first)
        for second in right:
            c, d = _window_parts(second)
            start, end = max(a, c), min(b, d)
            if start < end:
                result.append(_window_dict(start, end))
    return tuple(sorted(result, key=lambda item: (item["start_time"], item["end_time"])))


class CalendarFactResolver:
    """Resolve date-set facts once for operating windows and rule predicates."""

    def __init__(self, resolved_sets: Mapping | Sequence | None = None, *, data: Mapping | None = None):
        source = data if data is not None else resolved_sets
        source = source or {}
        resolved_rows = source if isinstance(source, Sequence) and not isinstance(source, (str, bytes)) else None
        if isinstance(source, Mapping) and "date_sets" in source:
            self._data = {"date_sets": source.get("date_sets") or {}}
        elif isinstance(source, Mapping) and "set_ids" in source:
            # A prepared date-set cache is useful when a caller already resolved
            # the range. It has no catalogue rows, so membership still comes from
            # the cache and references are checked against its set IDs.
            self._data = {"date_sets": {set_id: {"id": set_id} for values in source["set_ids"].values()
                                        for set_id in values}}
        else:
            self._data = {"date_sets": dict(source) if isinstance(source, Mapping) else {}}
        self._set_ids = frozenset({*self._data["date_sets"], *(
            value.get("id") for value in self._data["date_sets"].values()
            if isinstance(value, Mapping) and value.get("id"))})
        self._resolved = (resolved_rows if resolved_rows is not None else
                          resolved_sets if isinstance(resolved_sets, Mapping) and "date_sets" not in resolved_sets else None)
        if resolved_rows is not None:
            self._set_ids = frozenset({*self._set_ids, *(row.get("set_id") for row in resolved_rows
                                                       if isinstance(row, Mapping) and row.get("set_id"))})

    def _known(self, ids: Iterable[str]) -> None:
        unknown = sorted(set(ids) - self._set_ids)
        if unknown:
            raise ValueError(f"Unknown date_set_id: {unknown[0]}")

    @staticmethod
    def matching(data, day, ids, names=None):
        """Read a selector through the shared range index, checking even negative references."""
        from .date_sets import matching_date_sets
        sets = data.get('date_sets') or {}
        for ident in ids or ():
            if ident not in sets:
                raise ValueError(f'Unknown date_set_id: {ident}')
        cache = data.get('_date_set_cache')
        if not cache or not cache['first'] <= day <= cache['last'] or cache['errors']:
            data = {'date_sets': sets}
        return matching_date_sets(data, day, ids, names)

    def _memberships(self, on: date | str, resolved_sets=None, entry_names: Iterable[str] = ()) -> frozenset[str]:
        day = _day(on)
        names = tuple(entry_names)
        facts = resolved_sets if resolved_sets is not None else self._resolved
        if isinstance(facts, Mapping) and "set_ids" in facts:
            memberships = facts["set_ids"].get(day, facts["set_ids"].get(day.isoformat(), ()))
            return frozenset(memberships)
        if isinstance(facts, Sequence) and not isinstance(facts, (str, bytes)):
            return frozenset(row["set_id"] for row in facts if isinstance(row, Mapping)
                             and row.get("first_day") is not None and row.get("last_day") is not None
                             and (not names or row.get("name") in names)
                             and _day(row["first_day"]) <= day <= _day(row["last_day"]))
        if isinstance(facts, Mapping) and facts and "date_sets" not in facts:
            memberships = set()
            for set_id, days in facts.items():
                if isinstance(days, Mapping):
                    days = days.get("days", days.get("dates", ()))
                if days and isinstance(next(iter(days)), Mapping):
                    if any(row.get("first_day") is not None and row.get("last_day") is not None
                           and _day(row["first_day"]) <= day <= _day(row["last_day"]) for row in days):
                        memberships.add(set_id)
                    continue
                if day in days or day.isoformat() in days:
                    memberships.add(set_id)
            return frozenset(memberships)
        rows = resolve_date_sets(self._data, day, day, entry_names=names or None)
        return frozenset(row["set_id"] for row in rows)

    def rule_applies_on_day(self, on: date | str, include_date_set_ids: Iterable[str] = (),
                            exclude_date_set_ids: Iterable[str] = (), resolved_sets=None) -> bool:
        includes, excludes = tuple(include_date_set_ids), tuple(exclude_date_set_ids)
        self._known((*includes, *excludes))
        memberships = self._memberships(on, resolved_sets)
        return (not includes or bool(memberships.intersection(includes))) and not memberships.intersection(excludes)

    def _calendar_windows(self, calendar: Mapping | None, day: date, resolved_sets=None) -> tuple[dict[str, str], ...] | None:
        if calendar is None:
            return None
        if not calendar.get("active", True):
            return ()
        if calendar.get("starts_on") and day < _day(calendar["starts_on"], "starts_on"):
            return ()
        if calendar.get("ends_on") and day >= _day(calendar["ends_on"], "ends_on"):
            return ()
        definition = calendar.get("definition", calendar)
        rules = [row for row in definition.get('overrides', ()) if row.get('date_set_id')]
        rules.extend(definition.get('date_set_rules', ()))
        references = [rule.get("date_set_id") for rule in rules]
        self._known(reference for reference in references if reference is not None)
        overrides = {str(row["on"]): row for row in definition.get("overrides", []) if row.get("on")}
        override = overrides.get(day.isoformat())
        if override is not None:
            return tuple(_window_dict(*_window_parts(window)) for window in override.get("windows", ()))
        for rule in rules:
            if rule.get("date_set_id") in self._memberships(day, resolved_sets, rule.get("entry_names", ())):
                return tuple(_window_dict(*_window_parts(window)) for window in rule.get("windows", ()))
        weekly = {int(row["weekday"]): row.get("windows", ()) for row in definition.get("week", ())}
        return tuple(_window_dict(*_window_parts(window)) for window in weekly.get(day.weekday(), ()))

    def operating_windows_for_day(self, on: date | str, service_calendar: Mapping | None = None,
                                  location_calendar: Mapping | None = None, resolved_sets=None):
        day = _day(on)
        service = self._calendar_windows(service_calendar, day, resolved_sets)
        location = self._calendar_windows(location_calendar, day, resolved_sets)
        if service is None:
            return location
        if location is None:
            return service
        return _intersect_windows(service, location)

    # Explicit aliases keep the fact resolver convenient at the two trust boundaries.
    resolve_operating_windows = operating_windows_for_day
    operating_calendar_windows = operating_windows_for_day
