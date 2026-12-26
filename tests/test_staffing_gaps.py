from datetime import date

from packages.domain.staffing_gaps import aggregate_staffing_gaps


def duty(shift_id, day, *, organisation="org-a", department="dept-a", location="room-a",
         duty_type="duty-a", places_open=0, status=None, evidence=True):
    return {
        "organisation_id": organisation,
        "department_id": department,
        "day": day,
        "shift_id": shift_id,
        "start": f"{day}T08:00:00+00:00",
        "end": f"{day}T16:00:00+00:00",
        "assignment_type_id": duty_type,
        "location_id": location,
        "places_needed": places_open + 1,
        "places_open": places_open,
        "status": status,
        "evidence": evidence,
    }


def test_gap_summary_respects_date_location_and_tenant_boundaries():
    rows = [
        duty("inside", "2026-10-05", places_open=2),
        duty("outside-date", "2026-10-06", places_open=5),
        duty("outside-location", "2026-10-05", location="room-b", places_open=4),
        duty("other-tenant", "2026-10-05", organisation="org-b", places_open=9),
    ]

    result = aggregate_staffing_gaps(
        rows, starts_on=date(2026, 10, 5), ends_on=date(2026, 10, 6),
        organisation_id="org-a", department_id="dept-a", location_ids=["room-a"],
    )

    assert result["duties_checked"] == 1
    assert result["duties_below_cover"] == 1
    assert result["places_open"] == result["shortfall"] == 2
    assert [duty.shift_id for duty in result["groups"][0].duties] == ["inside"]


def test_gap_summary_keeps_cancelled_and_unavailable_out_of_shortfall():
    result = aggregate_staffing_gaps([
        duty("cancelled", "2026-10-05", status="cancelled", places_open=8),
        duty("missing", "2026-10-05", evidence=False, places_open=8),
        duty("covered", "2026-10-05"),
    ], starts_on=date(2026, 10, 5), ends_on=date(2026, 10, 6), organisation_id="org-a")

    assert result["duties_checked"] == 1
    assert result["duties_cancelled"] == 1
    assert result["duties_unavailable"] == 1
    assert result["duties_below_cover"] == result["places_open"] == 0
    statuses = {row.shift_id: row.status for row in result["groups"][0].duties}
    assert statuses == {"cancelled": "cancelled", "missing": "unavailable", "covered": "checked"}


def test_gap_summary_groups_by_duty_type_and_location_with_stable_drilldown():
    rows = [
        duty("later", "2026-10-05", location="room-b", duty_type="night", places_open=1),
        duty("first", "2026-10-05", location="room-a", duty_type="day", places_open=1),
        duty("second", "2026-10-05", location="room-a", duty_type="day", places_open=2),
    ]
    result = aggregate_staffing_gaps(rows, starts_on=date(2026, 10, 5), ends_on=date(2026, 10, 6))

    assert [(g.assignment_type_id, g.location_id, g.places_open) for g in result["groups"]] == [
        ("day", "room-a", 3), ("night", "room-b", 1)]
    assert [d.shift_id for d in result["groups"][0].duties] == ["first", "second"]
