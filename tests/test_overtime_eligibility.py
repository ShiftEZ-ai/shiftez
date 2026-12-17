"""Volunteer discovery, approval and permission must agree on the same duty."""
from datetime import date

import pytest

from packages.domain.conditions import resolved_rule_context
from packages.domain.fairness import offered_amounts
from packages.domain.generation import allocation_overtime_allowed
from .test_overtime_extra_cover import extra_type
from .test_overtime_volunteer import conditions, decide, eligibility, facts, offer, settings_for
from .test_rule_catalogue_api import approve, line, propose
from .test_tags import members
from .unit_seed import fast_shift, fast_workspace


DAY = "2026-10-05"
NEXT_DAY = "2026-10-06"
MORNING = ("08:00", "12:00")


def limit(window=MORNING, **scope):
    return line(start_time=window[0], end_time=window[1], **scope,
                settings={"block_quota": {"starts_on": DAY, "ends_on": NEXT_DAY, "overtime": "only"}},
                numbers={"max": {"value": 2, "level": "mandatory"}})


def volunteer_rule(h, limits, *, also_required=(), **scope):
    cap = approve(h, propose(h, "duties_per_period", limits)["record"])
    settings = {"required_policy_ids": [cap["id"], *also_required], "volunteer_required": True}
    standing = line(**scope, numbers={"apply": {"level": "medium"}},
                    settings={"allocation_overtime": settings})
    approve(h, propose(h, "overtime_offers", [standing])["record"])
    return cap["id"]


def windows(rows):
    return {(row["starts_on"], row["ends_on"], row["start_time"], row["end_time"]) for row in rows}


@pytest.mark.parametrize("source", ["offer", "limit"])
@pytest.mark.parametrize("kind,field", [
    ("people", "person_ids"), ("services", "service_ids"), ("assignment_types", "assignment_type_ids"),
])
def test_volunteer_rechecks_tag_membership_at_creation_and_approval(h, source, kind, field):
    person, service, duty = h.seed["people"][0], h.seed["services"][0], h.seed["type"]
    if kind == "assignment_types":
        extra_type(h)
    member = (kind, {"people": person, "services": service, "assignment_types": duty}[kind])
    tag = h.configure("tags", {"name": "Synthetic overtime group", "labels": [kind]})["record"]
    tag = members(h, tag, add=[member])["record"]
    scope = {"who" if kind == "people" else "where": conditions(field, tag["id"])}
    if source == "offer":
        cap = volunteer_rule(h, [limit()], **scope)
    else:
        cap = volunteer_rule(h, [limit(**scope)])
    result = eligibility(h)
    assert result["eligible"] and windows(result["offers"]) == {(DAY, NEXT_DAY, *MORNING)}
    if kind != "people":
        assert [item["id"] for item in result["choices"][kind]] == [member[1]]
    selected = {"service_id": service, "assignment_type_id": duty}
    pending = offer(h, **selected)["record"]
    assert pending["status"] == "submitted" and facts(h) == []

    tag = members(h, tag, remove=[member])["record"]
    result = eligibility(h)
    assert not result["eligible"] and result["offers"] == []
    assert result["choices"] == {"services": [], "assignment_types": []}
    refused = {"OVERTIME_NOT_ELIGIBLE", "OVERTIME_SCOPE_NOT_ELIGIBLE"}
    assert offer(h, status=400, **selected)["error"]["code"] in refused
    assert decide(h, pending, status=400)["error"]["code"] in refused
    assert facts(h) == []
    saved = h.get("staff", "/api/requests/all?id=" + pending["id"])["item"]
    assert (saved["status"], saved["revision"]) == ("submitted", pending["revision"])

    members(h, tag, add=[member])
    assert decide(h, pending)["record"]["status"] == "approved"
    [fact] = facts(h)
    assert fact["request_id"] == pending["id"]
    assert fact["data"]["line"]["settings"]["allocation_overtime"]["required_policy_ids"] == [cap]
    assert settings_for(h, fast_workspace(h)) is True


@pytest.mark.parametrize("second,different_type,hours", [
    pytest.param(MORNING, True, 4, id="exact"),
    pytest.param(("10:00", "14:00"), False, 6, id="overlap"),
    pytest.param(("12:00", "16:00"), False, 8, id="adjacent"),
    pytest.param(("10:00", "14:00"), True, 6, id="incompatible-duty-types"),
])
def test_limit_pairs_preserve_distinct_duties_without_combining_permission(h, second, different_type, hours):
    person, duty = h.seed["people"][0], h.seed["type"]
    other = extra_type(h)["id"] if different_type else duty
    pairs = [(duty, MORNING), (other, second)]
    cap = volunteer_rule(h, [limit(window, where=conditions("assignment_type_ids", typ)) for typ, window in pairs])
    expected = {(DAY, NEXT_DAY, *window) for _, window in pairs}
    result = eligibility(h)
    assert result["eligible"] and windows(result["offers"]) == expected
    assert {item["id"] for item in result["choices"]["assignment_types"]} == {duty, other}
    assert all(row["required_policy_ids"] == [cap] for row in result["offers"])
    if different_type and second != MORNING:
        # Each clock and duty exists, but neither selection has a common witness.
        for typ, start, end in ((other, MORNING[0], second[0]), (duty, MORNING[1], second[1])):
            denied = offer(h, assignment_type_id=typ, start_time=start, end_time=end, status=400)
            assert denied["error"]["code"] == "OVERTIME_SCOPE_NOT_ELIGIBLE"
        assert facts(h) == []
    pending = offer(h)["record"]
    assert pending["status"] == "submitted" and facts(h) == []
    assert decide(h, pending)["record"]["status"] == "approved"
    approved = facts(h)
    assert {fact["request_id"] for fact in approved} == {pending["id"]}
    lines = [fact["data"]["line"] for fact in approved]
    assert windows(lines) == expected
    assert all(row["settings"]["allocation_overtime"]["required_policy_ids"] == [cap] for row in lines)

    probes = [(typ, window, True) for typ, window in pairs]
    if second != MORNING:
        probes.append((duty, (MORNING[0], second[1]), False))
        if different_type:
            probes.extend([(other, (MORNING[0], second[1]), False), (other, MORNING, False), (duty, second, False)])
    workspace = fast_workspace(h)
    expected_permissions = {}
    for typ, (start, end), allowed in probes:
        created = fast_shift(h, workspace, start=f"{DAY}T{start}:00+02:00", end=f"{DAY}T{end}:00+02:00",
                             typ=typ, people=[])
        workspace = created["workspace"]
        expected_permissions[created["shift_id"]] = allowed
    snapshot = h.snapshot(workspace)
    assert offered_amounts(snapshot, date.fromisoformat(DAY), date.fromisoformat(NEXT_DAY), [person])[person] == hours
    context = resolved_rule_context(snapshot)
    assert {shift["id"]: allocation_overtime_allowed(context, shift, person)
            for shift in context["shifts"]} == expected_permissions


def test_required_limits_must_match_the_same_duty(h):
    duty, other = h.seed["type"], extra_type(h)["id"]
    required = h.policy({"kind": "block_quota", "metric": "duties", "comparison": "maximum", "amount": 2,
                         "starts_on": DAY, "ends_on": NEXT_DAY}, {"assignment_type_id": duty})
    afternoon = ("12:00", "16:00")
    volunteer_rule(h, [
        limit(MORNING, where=conditions("assignment_type_ids", other)),
        limit(afternoon, where=conditions("assignment_type_ids", duty)),
    ], also_required=[required["id"]])
    result = eligibility(h)
    assert windows(result["offers"]) == {(DAY, NEXT_DAY, *afternoon)}
    assert [item["id"] for item in result["choices"]["assignment_types"]] == [duty]
    denied = offer(h, start_time=MORNING[0], end_time=MORNING[1], status=400)
    assert denied["error"]["code"] == "OVERTIME_NOT_ELIGIBLE"
    assert facts(h) == []
    assert decide(h, offer(h)["record"])["record"]["status"] == "approved"
    assert windows(fact["data"]["line"] for fact in facts(h)) == {(DAY, NEXT_DAY, *afternoon)}
    workspace = fast_workspace(h)
    assert settings_for(h, workspace) is False
    assert settings_for(h, workspace, start_time=afternoon[0], end_time=afternoon[1]) is True


@pytest.mark.parametrize("second", [("10:00", "14:00"), ("12:00", "16:00")], ids=["overlap", "adjacent"])
def test_separate_approvals_cannot_extend_a_duty_beyond_either_limit(h, second):
    volunteer_rule(h, [limit(), limit(second)])
    requests = set()
    for start, end in (MORNING, second):
        row = offer(h, start_time=start, end_time=end)["record"]
        assert decide(h, row)["record"]["status"] == "approved"
        requests.add(row["id"])
    assert len(requests) == 2
    assert {fact["request_id"] for fact in facts(h)} == requests
    workspace = fast_workspace(h)
    for start, end in (MORNING, second):
        assert settings_for(h, workspace, start_time=start, end_time=end) is True
    assert settings_for(h, workspace, start_time=MORNING[0], end_time=second[1]) is False
