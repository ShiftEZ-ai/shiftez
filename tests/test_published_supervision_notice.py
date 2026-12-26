"""Who supervises whom on a published duty changed: who is told, and what. Taken from #4833 (f6ed09505), where swaps use it."""


def test_supervision_changes_are_collected_for_each_person_and_not_told_for_a_duty_that_is_over(monkeypatch):
    """One entry for each person with all their duties in it; a duty that has ended, or did not change for them, is not."""
    from datetime import datetime, timezone
    from apps.api.services import published_changes
    from apps.worker.main import supervision_text
    monkeypatch.setattr(published_changes.m, "now", lambda: datetime(2026, 10, 4, 12, 0, tzinfo=timezone.utc))
    places = {"locations": {"room": {"name": "Room"}}, "services": {}}

    def rota(*sessions):
        def session(day, *people):
            at = {"start": f"2026-10-{day:02}T08:00:00+00:00", "end": f"2026-10-{day:02}T12:00:00+00:00"}
            return {**at, "id": f"d{day}", "lineage_id": f"d{day}", "assignment_type_id": "t", "type_revision": 1,
                    "type_snapshot": {"name": "Clinic"}, "location_id": "room", "cancelled": False, "locked": False,
                    "attributes": {}, "series_id": None, "service_ids": [], "participants": [
                        {**at, "id": f"d{day}-{person}", "person_id": person, "participation": "staff", "overtime": False,
                         "supervisor_person_id": supervisor} for person, supervisor in people]}
        return [session(*row) for row in sessions]

    pair = lambda supervisor: (("A", None), ("B", None), ("T", supervisor))
    before = rota((4, *pair("A")), (5, *pair("A")), (6, *pair("A")), (7, *pair("A"), ("X", None)))
    after = rota((4, *pair("B")), (5, *pair("B")), (6, *pair("B")), (7, *pair("A"), ("Y", None)))
    changes = published_changes.personal_shift_changes(before, after, places, places)
    assert set(changes) == {"A", "B", "T", "X", "Y"}
    for person in "ABT":
        assert [d["start"][:10] for d in changes[person]["added"]] == ["2026-10-05", "2026-10-06"]
    said = {person: supervision_text(changes[person]["added"][0], changes[person]["removed"]) for person in "ABT"}
    assert said == {"A": " · you no longer supervise a trainee", "B": " · you supervise 1 trainee", "T": " · new supervisor"}
