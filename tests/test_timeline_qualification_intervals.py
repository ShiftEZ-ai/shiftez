"""Who’s available reuses a person's qualification only while the duty and dated facts agree."""
from collections import Counter
from copy import deepcopy

import pytest

from apps.api.services.timeline import _evaluate_rota_eligibility
from packages.domain import validation
from tests.test_schedule_score import data, shift


@pytest.mark.parametrize(("granted", "intervals"), [
    ("a", 1), ("abcd", 1), ("a", 3),
], ids=["sparse", "all eligible", "dated role equivalence"])
def test_one_check_per_person_per_qualification_interval(monkeypatch, granted, intervals):
    snapshot = data([dict(shift(str(day), day, []), service_ids=["clinic"]) for day in range(1, 29)])
    snapshot["eligibilities"] = [{"id": pid, "person_id": pid, "service_id": "clinic"} for pid in granted]
    if intervals > 1:
        # The equivalence introduces two cut points but cannot confer a missing service grant.
        snapshot["role_equivalences"] = [{
            "target_rank_id": "other", "source_evidence": {"category_ids": ["rank"]},
            "service_ids": ["clinic"], "starts_on": "2026-10-08", "ends_on": "2026-10-15",
        }]
    original = deepcopy(snapshot)
    calls = Counter()
    check = validation.qualification_failures

    def counted(context, pid, *args):
        calls[pid] += 1
        return check(context, pid, *args)

    monkeypatch.setattr(validation, "qualification_failures", counted)
    expected = {pid: pid in granted for pid in snapshot["people"]}
    assert _evaluate_rota_eligibility(snapshot, list(expected)) == (expected, 28)
    assert snapshot == original
    assert calls == {pid: 1 if allowed else intervals for pid, allowed in expected.items()}


@pytest.mark.parametrize(("order", "eligible"), [
    ("before", "d"), ("crossing", ""), ("after", "abc"),
    ("before crossing after", "abcd"), ("after crossing before", "abcd"),
])
def test_local_midnight_changes_and_crossing_sessions(order, eligible):
    boundary = "2026-10-06"
    midnight = f"{boundary}T00:00:00+02:00"
    sessions = {
        "before": dict(shift("before", 5, []), end=midnight),
        "crossing": dict(shift("crossing", 5, []), end=f"{boundary}T01:00:00+02:00"),
        "after": dict(shift("after", 6, []), start=midnight),
    }
    snapshot = data([sessions[key] for key in order.split()])
    snapshot["organisation"]["timezone"] = "Etc/GMT-2"
    for duty in snapshot["shifts"]:
        duty["service_ids"] = ["clinic"]
    # A live duty rank can have different dates from the captured catalogue.
    snapshot["memberships"][0]["category_id"] = "late"
    snapshot["categories"]["late"] = {}
    snapshot["_duty_categories"] = {"rank": {}, "late": {"starts_on": boundary}}
    snapshot["eligibilities"] = [
        {"id": "a", "person_id": "a", "service_id": "clinic"},
        {"id": "b", "person_id": "b", "service_id": "clinic", "starts_on": boundary},
        {"id": "d", "person_id": "d", "service_id": "clinic"},
    ]
    snapshot["rotations"] = [
        {"person_id": "c", "rotation_type_id": "visit"},
        {"person_id": "c", "exclude_service_ids": ["clinic"], "ends_on": boundary},
    ]
    snapshot["rotation_type_service_grants"] = [
        {"department_id": "d", "rotation_type_id": "visit", "service_id": "clinic"},
    ]
    snapshot["people"]["d"].update(active=False, inactive_from=boundary)
    expected = {pid: pid in eligible for pid in snapshot["people"]}
    assert _evaluate_rota_eligibility(snapshot, list(expected)) == (expected, len(snapshot["shifts"]))


def test_issued_modes_and_edits_do_not_share_answers():
    regular, extra = shift("regular", 5, []), shift("extra", 6, [])
    for duty in (regular, extra):
        duty["service_ids"] = ["clinic"]
    extra["type_snapshot"]["definition"]["extra_cover"] = True
    snapshot = data([regular, extra])
    snapshot["_qualification_failures_cache"] = {}
    snapshot["eligibilities"] = [
        {"id": "grant", "person_id": "a", "service_id": "clinic", "duty_mode": "overtime"}]
    assert _evaluate_rota_eligibility(snapshot, ["a"]) == ({"a": True}, 2)
    extra["cancelled"] = True
    assert _evaluate_rota_eligibility(snapshot, ["a"]) == ({"a": False}, 1)
    extra["cancelled"] = False
    snapshot["eligibilities"].clear()
    assert _evaluate_rota_eligibility(snapshot, ["a"]) == ({"a": False}, 2)
    assert snapshot["_qualification_failures_cache"] == {}
    snapshot["focus_ids"] = []
    assert _evaluate_rota_eligibility(snapshot, ["a"]) == ({"a": None}, 0)


def test_timeline_matches_fresh_checks_across_edits_and_publication(h, monkeypatch):
    from apps.api.services import timeline
    from tests.test_timeline_data import rota_eligibility_fixture
    from tests.test_timeline_eligibility_snapshot import address, eligible

    draft, first, _ = rota_eligibility_fixture(h)
    path = address(draft["id"], "&limit=200")
    client = h.client("coordinator")

    def uncached(*args):
        return not validation.qualification_failures(*args)

    def check(sessions, expected):
        reply = client.get(path)
        assert reply.status_code == 200
        assert reply.json()["rota_eligibility"]["sessions"] == sessions
        assert eligible(reply.json()) == expected
        with monkeypatch.context() as patch:
            patch.setattr(timeline, "qualified", uncached)
            assert client.get(path).content == reply.content

    detail = h.detail(draft)
    draft = h.shift(detail["workspace"], typ=detail["shifts"][0]["assignment_type_id"],
                    start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00")["workspace"]
    check(2, {first})
    draft = h.shift(draft, start="2026-10-06T08:00:00+02:00", end="2026-10-06T12:00:00+02:00")["workspace"]
    check(3, set(h.seed["people"]))
    h.publish(draft)
    check(3, set(h.seed["people"]))
