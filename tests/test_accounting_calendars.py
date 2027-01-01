"""Pure-domain accounting cadence and shared calendar-fact tests."""
from copy import deepcopy
from datetime import date

import pytest

from packages.domain.accounting_calendars import (
    AccountingCalendar,
    AccountingWindow,
    CadenceResolver,
    CalendarFactResolver,
    calendar_from_legacy_block_quota,
    calendar_from_org_dept_settings,
)


def row(ident, *, department_id=None, kind="fixed_cycle", start="2027-01-01", end=None, **changes):
    values = dict(id=ident, organisation_id="org-1", department_id=department_id, slug="payroll",
                  kind=kind, timezone="UTC", week_start=0, planning_cadence="monthly",
                  cycle_days=28 if kind == "fixed_cycle" else None,
                  anchor_on="2027-01-04" if kind == "fixed_cycle" else None,
                  effective_from=start, effective_to=end, revision=1)
    values.update(changes)
    return AccountingCalendar(**values)


def test_department_inherits_and_overrides_with_effective_boundaries():
    resolver = CadenceResolver([
        row("org", end="2027-07-01"), row("org-next", start="2027-07-01", kind="calendar_month"),
        row("dept", department_id="dept-1", start="2027-03-01", end="2027-05-01", kind="weekly"),
    ])
    assert resolver.resolve_calendar_for_day("org-1", "dept-1", "payroll", "2027-02-28").id == "org"
    assert resolver.resolve_calendar_for_day("org-1", "dept-1", "payroll", "2027-03-01").id == "dept"
    assert resolver.resolve_calendar_for_day("org-1", "dept-1", "payroll", "2027-05-01").id == "org"
    assert resolver.resolve_calendar_for_day("org-1", None, "payroll", "2027-07-01").id == "org-next"


def test_overlap_and_invalid_configuration_fail_closed():
    with pytest.raises(ValueError, match="Overlapping"):
        CadenceResolver([row("a", end="2027-03-01"), row("b", start="2027-02-28")])
    with pytest.raises(ValueError, match="Invalid IANA timezone"):
        row("bad", timezone="Not/AZone")
    with pytest.raises(ValueError, match="positive cycle_days"):
        row("bad", cycle_days=0)
    with pytest.raises(ValueError, match="requires anchor_on"):
        row("bad", anchor_on=None)
    with pytest.raises(ValueError, match="effective_to"):
        row("bad", effective_to="2027-01-01")


@pytest.mark.parametrize(("kind", "week_start", "on", "expected"), [
    ("fixed_cycle", 0, "2027-01-01", ("2026-12-07", "2027-01-04")),
    ("fixed_cycle", 0, "2028-02-29", ("2028-02-28", "2028-03-27")),
    ("calendar_month", 0, "2028-02-29", ("2028-02-01", "2028-03-01")),
    ("weekly", "sunday", "2027-01-06", ("2027-01-03", "2027-01-10")),
    ("weekly", "monday", "2027-01-03", ("2026-12-28", "2027-01-04")),
])
def test_accounting_windows_are_exact_half_open_windows(kind, week_start, on, expected):
    calendar = row("c", kind=kind, week_start=week_start)
    actual = calendar.window_for_day(on)
    assert actual == AccountingWindow(*(date.fromisoformat(item) for item in expected))


@pytest.mark.parametrize(("kind", "week_start", "on", "match"), [
    ("calendar_month", 0, "9999-12-31", "9999-12-31"),
    ("fixed_cycle", 0, "9999-12-31", "9999-12-31"),
    ("weekly", "sunday", "0001-01-01", "0001-01-01"),
])
def test_accounting_windows_fail_closed_at_date_boundaries(kind, week_start, on, match):
    calendar = row("boundary", kind=kind, week_start=week_start,
                   anchor_on="9999-12-31" if kind == "fixed_cycle" else None)
    with pytest.raises(ValueError, match=match):
        calendar.window_for_day(on)


def test_range_decomposition_keeps_full_windows_and_transitions():
    resolver = CadenceResolver([row("a", end="2027-02-01"), row("b", start="2027-02-01", kind="calendar_month")])
    assert resolver.accounting_windows_in_range("org-1", None, "payroll", "2027-01-20", "2027-02-20") == (
        AccountingWindow(date(2027, 1, 4), date(2027, 2, 1)),
        AccountingWindow(date(2027, 2, 1), date(2027, 3, 1)),
    )


def test_range_visits_short_department_override_and_resumes_full_parent_window():
    resolver = CadenceResolver([
        row("org"),
        row("dept", department_id="dept-1", kind="weekly", start="2027-01-13", end="2027-01-16"),
    ])
    parent = AccountingWindow(date(2027, 1, 4), date(2027, 2, 1))
    week = AccountingWindow(date(2027, 1, 11), date(2027, 1, 18))

    def windows(first, last):
        return resolver.accounting_windows_in_range("org-1", "dept-1", "payroll", first, last)

    assert windows("2027-01-04", "2027-01-13") == (parent,)
    assert windows("2027-01-13", "2027-01-16") == (week,)
    assert windows("2027-01-16", "2027-02-01") == (parent,)
    assert windows("2027-01-04", "2027-02-01") == (parent, week, parent)


@pytest.mark.parametrize(("organisation", "department", "slug"), [
    ("org-1", "dept-2", "payroll"),
    ("org-1", None, "payroll"),
    ("org-2", "dept-1", "payroll"),
    ("org-1", "dept-1", "reporting"),
])
def test_range_ignores_overrides_outside_the_requested_scope(organisation, department, slug):
    resolver = CadenceResolver([
        row("parent", organisation_id=organisation, slug=slug),
        row("dept", department_id="dept-1", kind="weekly", start="2027-01-13", end="2027-01-16"),
    ])
    assert resolver.accounting_windows_in_range(organisation, department, slug, "2027-01-04", "2027-02-01") == (
        AccountingWindow(date(2027, 1, 4), date(2027, 2, 1)),
    )


def test_next_change_tracks_only_the_winning_calendar():
    resolver = CadenceResolver([
        row("org", end="2027-01-14"),
        row("next", start="2027-01-14", kind="calendar_month"),
        row("late", department_id="dept-1", kind="weekly", start="2027-01-25"),
        row("early", department_id="dept-1", kind="weekly", start="2027-01-13", end="2027-01-16"),
    ])

    def period(day):
        calendar, end = resolver.resolve_calendar_until_change("org-1", "dept-1", "payroll", day)
        return calendar.id, end

    assert period("2027-01-12") == ("org", date(2027, 1, 13))
    assert period("2027-01-13") == ("early", date(2027, 1, 16))
    assert period("2027-01-16") == ("next", date(2027, 1, 25))
    assert period("2027-01-25") == ("late", None)


@pytest.mark.parametrize(("parent_end", "first_gap"), [
    ("2027-01-12", "2027-01-12"),
    ("2027-01-14", "2027-01-16"),
])
def test_range_fails_at_first_uncovered_day_around_department_override(parent_end, first_gap):
    resolver = CadenceResolver([
        row("later", start="2027-01-18"),
        row("earlier", end=parent_end),
        row("dept", department_id="dept-1", kind="weekly", start="2027-01-13", end="2027-01-16"),
    ])
    with pytest.raises(ValueError, match=f"No accounting calendar for organisation org-1, slug payroll, on {first_gap}"):
        resolver.accounting_windows_in_range("org-1", "dept-1", "payroll", "2027-01-04", "2027-02-01")


def test_range_keeps_each_week_once_across_adjacent_revisions():
    resolver = CadenceResolver([
        row("second", kind="weekly", start="2027-01-13"),
        row("first", kind="weekly", end="2027-01-13"),
    ])
    assert resolver.accounting_windows_in_range("org-1", "dept-1", "payroll", "2027-01-10", "2027-01-19") == (
        AccountingWindow(date(2027, 1, 4), date(2027, 1, 11)),
        AccountingWindow(date(2027, 1, 11), date(2027, 1, 18)),
        AccountingWindow(date(2027, 1, 18), date(2027, 1, 25)),
    )


def date_data():
    return {"date_sets": {"special_coverage_week_1": {"id": "special_coverage_week_1", "name": "Synthetic coverage",
        "active": True, "entries": [{"id": "e1", "name": "Synthetic week", "first_day": "2027-01-04", "last_day": "2027-01-08"}]}}}


def test_one_date_set_drives_opening_intersection_and_rule_predicates():
    resolver = CalendarFactResolver(date_data())
    service = {"definition": {"timezone": "UTC", "week": [{"weekday": 0, "windows": [{"start_time": "08:00", "end_time": "16:00"}]}],
        "date_set_rules": [{"date_set_id": "special_coverage_week_1", "windows": [{"start_time": "09:00", "end_time": "15:00"}]}]}}
    location = {"definition": {"timezone": "UTC", "week": [{"weekday": 0, "windows": [{"start_time": "10:00", "end_time": "14:00"}]}],
        "date_set_rules": [{"date_set_id": "special_coverage_week_1", "windows": [{"start_time": "11:00", "end_time": "13:00"}]}]}}
    assert resolver.operating_windows_for_day("2027-01-04", service, location) == (
        {"start_time": "11:00", "end_time": "13:00"},)
    assert resolver.rule_applies_on_day("2027-01-04", ["special_coverage_week_1"])
    assert not resolver.rule_applies_on_day("2027-01-04", exclude_date_set_ids=["special_coverage_week_1"])
    assert not resolver.rule_applies_on_day("2027-01-09", include_date_set_ids=["special_coverage_week_1"])


def test_prepared_sequence_facts_honor_entry_name_filters():
    prepared = [{"set_id": "special_coverage_week_1", "name": "Synthetic week",
                 "first_day": "2027-01-04", "last_day": "2027-01-08"}]
    resolver = CalendarFactResolver(prepared)
    calendar = {"definition": {"date_set_rules": [{
        "date_set_id": "special_coverage_week_1", "entry_names": ["Other entry"],
        "windows": [{"start_time": "09:00", "end_time": "15:00"}],
    }]}}
    assert resolver.operating_windows_for_day("2027-01-04", calendar) == ()
    calendar["definition"]["date_set_rules"][0]["entry_names"] = ["Synthetic week"]
    assert resolver.operating_windows_for_day("2027-01-04", calendar) == (
        {"start_time": "09:00", "end_time": "15:00"},)


def test_unknown_date_set_references_fail_closed_and_adapters_do_not_mutate():
    resolver = CalendarFactResolver(date_data())
    with pytest.raises(ValueError, match="Unknown date_set_id"):
        resolver.rule_applies_on_day("2027-01-04", include_date_set_ids=["missing"])
    with pytest.raises(ValueError, match="Unknown date_set_id"):
        resolver.operating_windows_for_day("2027-01-04", {"definition": {"date_set_rules": [{"date_set_id": "missing"}]}})
    source = {"window_alignment": "fixed", "window_days": 14, "window_anchor_on": "2027-01-01"}
    before = deepcopy(source)
    calendar = calendar_from_legacy_block_quota(source, organisation_id="org-1")
    assert calendar.kind == "fixed_cycle" and source == before
    settings = {"organisation": {"id": "org-1", "timezone": "UTC", "week_start": "monday"},
                "department": {"department_id": "dept-1", "window_alignment": "calendar_month"}}
    before = deepcopy(settings)
    assert calendar_from_org_dept_settings(settings).department_id == "dept-1"
    assert settings == before
