"""Weekly unavailability at a clock change: a time that the clocks skip is the first that exists after it, and a time that
comes twice is the first of the two where it begins and the second where it ends: nobody is booked in time they named. A time that a person types for one date is refused."""
from datetime import date, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.availability_patterns import expand, occurrences
from apps.api.services.overtime_availability import _clock
from packages.domain.time import aware, dated_span, local_midnight, local_stamp
from .test_finding_causes import cause_data, cause_snapshot  # noqa: F401
from .test_quota_working_day_proration import working_data  # noqa: F401


ZONE = "America/New_York"


@pytest.mark.parametrize("day,clock,end,expected", [
    (date(2027, 3, 14), "02:30", "04:00", ("03:00:00-04:00", "04:00:00-04:00")),
    (date(2027, 3, 14), "01:00", "02:30", ("01:00:00-05:00", "03:00:00-04:00")),
    (date(2027, 3, 14), "02:15", "02:45", None),  # the day skips all of it
    (date(2027, 11, 7), "01:30", "02:00", ("01:30:00-04:00", "02:00:00-05:00")),
    (date(2027, 11, 7), "00:30", "01:30", ("00:30:00-04:00", "01:30:00-05:00")),
    (date(2027, 11, 7), "01:15", "01:45", ("01:15:00-04:00", "01:45:00-05:00")),
])
def test_weekly_times_at_a_clock_change(day, clock, end, expected):
    pattern = SimpleNamespace(starts_on=day, ends_on=None, weekdays=[day.weekday()],
                              start_time=clock, end_time=end)
    assert list(occurrences(pattern, day, day, ZoneInfo(ZONE))) == (
        [(*(aware(f"{day}T{at}") for at in expected), day)] if expected else [])


@pytest.mark.parametrize("zone,day,clock,end,start_at,end_at", [
    # Lord Howe moves its clocks by half an hour: 01:30 to 02:00 comes twice in April, 02:00 to 02:30 is skipped in October.
    ("Australia/Lord_Howe", date(2027, 4, 4), "01:00", "01:45", "2027-04-04T01:00:00+11:00", "2027-04-04T01:45:00+10:30"),
    ("Australia/Lord_Howe", date(2027, 4, 4), "01:45", "03:00", "2027-04-04T01:45:00+11:00", "2027-04-04T03:00:00+10:30"),
    ("Australia/Lord_Howe", date(2027, 10, 3), "02:15", "05:00", "2027-10-03T02:30:00+11:00", "2027-10-03T05:00:00+11:00"),
    # Cairo changes at midnight: 23:00 to 24:00 comes twice in October, 00:00 to 01:00 is skipped in April.
    ("Africa/Cairo", date(2027, 10, 28), "20:00", "23:30", "2027-10-28T20:00:00+03:00", "2027-10-28T23:30:00+02:00"),
    ("Africa/Cairo", date(2027, 10, 28), "20:00", "24:00", "2027-10-28T20:00:00+03:00", "2027-10-29T00:00:00+02:00"),
    ("Africa/Cairo", date(2027, 4, 30), "00:00", "06:00", "2027-04-30T01:00:00+03:00", "2027-04-30T06:00:00+03:00"),
    # London: 01:00 to 02:00 is skipped in March and comes twice in October.
    ("Europe/London", date(2026, 3, 29), "01:30", "04:00", "2026-03-29T02:00:00+01:00", "2026-03-29T04:00:00+01:00"),
    ("Europe/London", date(2026, 10, 25), "00:30", "01:30", "2026-10-25T00:30:00+01:00", "2026-10-25T01:30:00+00:00"),
    # The Azores skip midnight in March and go back to it in October.
    ("Atlantic/Azores", date(2026, 3, 29), "00:00", "06:00", "2026-03-29T01:00:00+00:00", "2026-03-29T06:00:00+00:00"),
    ("Atlantic/Azores", date(2026, 10, 24), "20:00", "24:00", "2026-10-24T20:00:00+00:00", "2026-10-25T00:00:00+00:00"),
    ("Atlantic/Azores", date(2026, 10, 25), "00:15", "00:30", "2026-10-25T00:15:00+00:00", "2026-10-25T00:30:00-01:00"),
    # Havana repeats midnight itself: "until 24:00" ends with its own day.
    ("America/Havana", date(2025, 11, 1), "20:00", "24:00", "2025-11-01T20:00:00-04:00", "2025-11-02T00:00:00-04:00"),
])
def test_half_hour_and_midnight_changes(zone, day, clock, end, start_at, end_at):
    from packages.contracts.schemas import SeriesDefinition
    from packages.domain.recurrence import expand as event_times
    pattern = SimpleNamespace(starts_on=day, ends_on=None, weekdays=[day.weekday()], start_time=clock, end_time=end)
    assert list(occurrences(pattern, day, day, ZoneInfo(zone))) == [(aware(start_at), aware(end_at), day)]
    series = SeriesDefinition(timezone=zone, anchor=day, days=[{"weekday": day.weekday(), "start_time": clock, "end_time": end}])
    assert event_times(series, day, day + timedelta(days=1)) == [{"start": aware(start_at), "end": aware(end_at)}]


@pytest.mark.parametrize("start,placed", [("01:00:00-05:00", False), ("01:30:00-05:00", True)])
def test_nobody_is_booked_in_the_second_hour_they_named(working_data, start, placed):  # noqa: F811
    """Unavailable 00:30 to 01:30: the check and Auto-schedule both keep the second 01:00 to 01:30 free."""
    import copy
    from packages.domain.cp_sat import generate
    from packages.domain.validation import evaluate
    from .test_finding_causes import policy
    from .test_rule_clock_change import book, rota
    begin = aware("2027-11-07T" + start)
    data, person, sessions = rota(working_data, ZONE, (begin.isoformat(), (begin + timedelta(minutes=20)).isoformat()))
    pattern = SimpleNamespace(id="synthetic-pattern", person_id=person, department_id=data["workspace"]["department_id"], starts_on=date(2027, 11, 7),
                              ends_on=None, weekdays=[6], start_time="00:30", end_time="01:30")
    data["availability"] = expand(SimpleNamespace(scalars=lambda _query: [pattern]), [pattern.department_id], [person],
                                  aware("2027-11-06T00:00:00Z"), aware("2027-11-09T00:00:00Z"), ZONE)
    found = {f["code"] for f in evaluate(book(data, person, sessions))["findings"] if f.get("person_id") == person}
    assert ("UNAVAILABLE" in found) != placed
    policy(data, {"kind": "block_quota", "metric": "duties", "comparison": "minimum", "amount": 1, "starts_on": data["workspace"]["starts_on"],
                  "ends_on": data["workspace"]["ends_on"]}, {"person_id": person}, name="one-duty")
    result = generate(copy.deepcopy(data), 10, deterministic=True, feasibility_only=True)
    assert (result["solver_status"] in {"OPTIMAL", "FEASIBLE"}) == placed, result["solver_status"]


@pytest.mark.parametrize("start,offered", [("01:00:00-05:00", False), ("01:30:00-05:00", True)])
def test_nobody_is_offered_as_a_replacement_in_the_second_hour_they_named(h, start, offered):
    """Unavailable 00:30 to 01:30: the list for a duty in the second 01:00 to 01:30 says so."""
    from .test_staffing_suggestions import ask, row_for
    booked, person = h.seed["people"][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).timezone = ZONE
    h.command("coordinator", "availability_pattern.propose", {
        "person_id": person, "weekdays": [6], "start_time": "00:30", "end_time": "01:30", "starts_on": "2027-11-07"})
    begin = aware("2027-11-07T" + start)
    draft = h.shift(h.workspace("Synthetic clock change", "2027-11-07", "2027-11-08"), begin.isoformat(),
                    (begin + timedelta(minutes=20)).isoformat(), people=[booked])["workspace"]
    session = h.detail(draft)["shifts"][0]
    row = row_for(ask(h, draft, session, replace_assignment_id=session["participants"][0]["id"]), person)
    assert ("UNAVAILABLE" in {f["code"] for f in row["findings"] if f["person_id"] == person}) != offered
    assert (row["person_blockers"] == 0) == offered


@pytest.mark.parametrize("day,clock,end,expected", [
    (date(2027, 3, 14), "02:30", "04:00", ("03:00:00-04:00", "04:00:00-04:00")),
    (date(2027, 3, 14), "02:15", "02:45", None),
    (date(2027, 11, 7), "01:30", "03:00", ("01:30:00-04:00", "03:00:00-05:00")),
    (date(2027, 11, 7), "00:15", "01:30", ("00:15:00-04:00", "01:30:00-05:00")),
])
def test_events_read_a_clock_change_and_duties_still_ask(day, clock, end, expected):
    from packages.contracts.schemas import SeriesDefinition
    from packages.domain import recurrence
    series = SeriesDefinition(timezone=ZONE, anchor=day, days=[{"weekday": day.weekday(), "start_time": clock, "end_time": end}])
    assert recurrence.expand(series, day, day + timedelta(days=1)) == (
        [{"start": aware(f"{day}T{expected[0]}"), "end": aware(f"{day}T{expected[1]}")}] if expected else [])
    issues = []
    assert recurrence.expand_dated(series, day, day + timedelta(days=1), issues) == []
    assert issues and {issue["occurrence_on"] for issue in issues} == {str(day)}


@pytest.mark.parametrize("day,clock", [
    (date(2027, 3, 14), "02:30"), (date(2027, 11, 7), "01:30"),
])
def test_overtime_clock_rejects_gap_and_fold(day, clock):
    with pytest.raises(ValueError, match="Ambiguous or nonexistent local wall time"):
        _clock(day, clock, ZONE)


@pytest.mark.parametrize("day,hours", [(date(2027, 3, 14), 23), (date(2027, 11, 7), 25)])
def test_recurring_and_overtime_midnight_bounds_have_positive_elapsed_duration(day, hours):
    pattern = SimpleNamespace(starts_on=day, ends_on=None, weekdays=[day.weekday()],
                              start_time="00:00", end_time="24:00")
    start, end, occurrence = next(occurrences(pattern, day, day, ZoneInfo(ZONE)))
    assert occurrence == day
    assert (aware(end) - aware(start)).total_seconds() == hours * 3600
    assert aware(start) == _clock(day, "00:00", ZONE) == local_stamp(day, "00:00", ZONE)
    assert aware(end) == _clock(day, "24:00", ZONE) == local_stamp(day + timedelta(days=1), "00:00", ZONE)


@pytest.mark.parametrize("zone,day,hours", [
    ("Africa/Cairo", date(2027, 4, 30), 23),     # midnight is skipped
    ("Africa/Cairo", date(2027, 10, 28), 25),    # 24:00 goes back to 23:00
    ("America/Havana", date(2025, 3, 9), 23),    # midnight is skipped
    ("America/Havana", date(2025, 11, 2), 25),   # midnight happens twice
    ("Atlantic/Azores", date(2025, 10, 26), 25), # midnight happens twice
    (ZONE, date(2027, 3, 14), 23), (ZONE, date(2027, 11, 7), 25),
    ("Etc/GMT-2", date(2027, 4, 30), 24),
])
def test_a_whole_day_is_every_moment_of_its_local_day(zone, day, hours):
    local = ZoneInfo(zone)
    start, end = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
    instant = timedelta(microseconds=1)
    assert [(at.astimezone(local)).date() for at in (start - instant, start, end - instant, end)] == [
        day - timedelta(days=1), day, day, day + timedelta(days=1)]
    assert (end - start).total_seconds() == hours * 3600


def test_a_weekly_time_the_clocks_skip_stops_neither_the_draft_nor_its_check(h):
    day, person = date(2027, 3, 14), h.seed["people"][1]
    with transaction(h.app.state.engine, write=True) as db:
        organisation = db.get(m.Organisation, db.get(m.Department, h.seed["department_id"]).organisation_id)
        organisation.timezone = ZONE
    workspace = h.workspace("Synthetic DST recurrence", day.isoformat(), (day + timedelta(days=1)).isoformat())
    checked = h.lifecycle(workspace, "validate")["workspace"]
    h.command("coordinator", "availability_pattern.propose", {
        "person_id": person, "weekdays": [day.weekday()],
        "start_time": "02:30", "end_time": "05:00", "starts_on": day.isoformat(),
    })
    # A check from before the weekly time is not current any more. With it, no check could be made, so none is stored.
    assert h.detail(checked)["current_fingerprint"] != checked["validation"]["fingerprint"]
    workspace = h.shift(checked, "2027-03-14T03:00:00-04:00", "2027-03-14T04:00:00-04:00", people=[])["workspace"]
    [away] = [row for row in h.snapshot(workspace)["availability"] if row["person_id"] == person and row["id"].endswith(day.isoformat())]
    assert (aware(away["start"]), aware(away["end"])) == (aware("2027-03-14T03:00:00-04:00"), aware("2027-03-14T05:00:00-04:00"))
    assert h.command("coordinator", "workspace.validate", {"reason": "Synthetic DST check"}, workspace["id"], workspace["revision"])


@pytest.mark.parametrize("first,last", [(date(2027, 3, 13), date(2027, 3, 14)),
                                       (date(2027, 3, 15), date(2027, 3, 16))])
def test_expansion_holds_only_the_requested_days(h, first, last):
    person = h.seed["people"][1]
    h.command("coordinator", "availability_pattern.propose", {
        "person_id": person, "weekdays": [6], "start_time": "02:30", "end_time": "03:00",
        "starts_on": "2027-03-14", "ends_on": "2027-03-15",
    })
    with transaction(h.app.state.engine) as db:
        assert expand(db, [h.seed["department_id"]], [person],
                      local_stamp(first, "00:00", ZONE), local_stamp(last, "00:00", ZONE), ZONE) == []


@pytest.mark.parametrize("day", [date(2026, 3, 29), date(2026, 10, 25)])
@pytest.mark.parametrize("start,end,available", [
    ("11:00", "12:00", True), ("11:30", "12:30", False),
    ("12:00", "13:00", False), ("13:00", "14:00", True),
])
def test_fairness_samples_local_noon_on_transition_days(day, start, end, available):
    from packages.domain.fairness import AVAILABLE, goal_report, ledger_facts, member_days
    from tests.test_engine_fairness_review import A, B, duty, policy, world

    following, last = day + timedelta(days=1), day + timedelta(days=2)
    data = world([duty(1, following.isoformat(), [A]), duty(2, following.isoformat(), [B])],
                 first=day.isoformat(), last=last.isoformat())
    zone = "Europe/Berlin"
    data["organisation"]["timezone"] = zone
    data["availability"] = [{"person_id": A, "kind": "recorded_leave",
                             "start": local_stamp(day, start, zone), "end": local_stamp(day, end, zone)}]
    days = [day, following] if available else [following]
    assert member_days(data, A, day, last) == days
    assert sum(value for pid, _, key, _, value in ledger_facts(data) if pid == A and key == AVAILABLE) == len(days)

    report = goal_report(data, policy({"metric": "duties", "period": "rota"}))
    rows = {row["person_id"]: row for row in report["people"]}
    assert rows[A]["available_days"] == len(days)
    assert rows[B]["available_days"] == 2
    assert rows[A]["expected"] == round(2 * len(days) / (len(days) + 2), 2)
    assert rows[B]["expected"] == round(4 / (len(days) + 2), 2)


@pytest.mark.parametrize("first,last,overlap", [
    ("01:00:00-04:00", "01:15:00-04:00", False),
    ("01:30:00-04:00", "01:45:00-04:00", True),
    ("01:30:00-05:00", "01:45:00-05:00", True),   # 01:30 the second time, before 02:00
    ("02:00:00-05:00", "03:00:00-05:00", False),
])
def test_exact_window_in_a_repeated_hour(first, last, overlap):
    day = date(2027, 11, 7)
    pattern = SimpleNamespace(id="synthetic-pattern", person_id="synthetic-person", department_id="synthetic-department",
                              starts_on=day, ends_on=None, weekdays=[6], start_time="01:30", end_time="02:00")
    db = SimpleNamespace(scalars=lambda _query: [pattern])
    assert bool(expand(db, [pattern.department_id], [pattern.person_id], aware("2027-11-07T" + first),
                       aware("2027-11-07T" + last), ZONE)) == overlap


@pytest.fixture
def weekly_pattern_at_the_change(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        db.get(m.Organisation, department.organisation_id).timezone = ZONE
        department.leave_reason_display = "type"
        row = m.AvailabilityPattern(department_id=department.id, person_id=h.seed["people"][1], weekdays=[6],
            start_time="02:30", end_time="03:00", starts_on=date(2027, 3, 14), ends_on=date(2027, 3, 15),
            status="active", created_by=h.seed["identities"]["coordinator"])
        db.add(row)
        db.flush()
        actor = SimpleNamespace(department_id=department.id, organisation_id=department.organisation_id,
                                support_grant_id=None, permits=lambda *_roles: True)
        return actor, row.id


def test_request_impact_excludes_an_occurrence_after_the_rota(h, weekly_pattern_at_the_change):
    from apps.api.services.availability import _impact

    actor, pattern_id = weekly_pattern_at_the_change
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Workspace(department_id=actor.department_id, name="Synthetic rota before transition",
            starts_on=date(2027, 3, 13), ends_on=date(2027, 3, 14),
            created_by=h.seed["identities"]["coordinator"], last_edited_by=h.seed["identities"]["coordinator"]))
    items = [{"id": pattern_id, "source": "pattern", "stage": "approved", "person_id": h.seed["people"][1]}]
    with transaction(h.app.state.engine) as db:
        _impact(db, actor, items)
    assert items[0]["impact_count"] == items[0]["schedule_impact"]["count"] == 0


def test_leave_disclosure_excludes_an_occurrence_after_the_finding(h, weekly_pattern_at_the_change):
    from apps.api.services.leave_disclosure import disclose_leave

    actor, _ = weekly_pattern_at_the_change
    start, end = local_stamp(date(2027, 3, 13), "12:00", ZONE), local_stamp(date(2027, 3, 13), "24:00", ZONE)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(department_id=actor.department_id, person_id=h.seed["people"][1], start=start, end=end,
            kind="recorded_leave", leave_type="Synthetic leave", private_reason="Synthetic absence",
            recorded_by=h.seed["identities"]["coordinator"]))
    finding = {"code": "UNAVAILABLE", "person_id": h.seed["people"][1], "start": start.isoformat(), "end": end.isoformat()}
    before = finding.copy()
    with transaction(h.app.state.engine) as db:
        result = disclose_leave(db, actor, finding)
    assert finding == before
    assert result == {**before, "leave": {"type": "Synthetic leave", "starts_on": "2027-03-13", "ends_on": "2027-03-13"}}


def test_a_records_whole_day_dates_clip_a_span_at_local_midnight():
    zone = 'Europe/London'  # the clocks change on 2026-10-25: the last day ends an hour later in UTC
    start, end = aware('2026-10-24T10:00:00Z'), aware('2026-10-27T10:00:00Z')
    whole = {'starts_on': date(2026, 10, 25), 'ends_on': '2026-10-26'}
    assert dated_span(whole, start, end, zone) == (aware('2026-10-24T23:00:00Z'), aware('2026-10-26T00:00:00Z'))
    assert dated_span({'starts_on': None}, start, end, zone) == (start, end)
    assert dated_span({'starts_on': '2026-01-01', 'ends_on': '2027-01-01'}, start, end, zone) == (start, end)
