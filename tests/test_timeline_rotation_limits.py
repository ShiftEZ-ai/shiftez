"""Compare rotation conflict checks with the fully explained validator, including trial work."""

import copy
from datetime import date

import pytest

from apps.api.auth import Actor
from apps.api.services import availability, timeline, timeline_commands
from packages.contracts.schemas import RotationInput, TimelineRotationInput
from packages.domain import validation
from tests.test_fix_list_open_place_limits import _policy, _snapshot, _uid, _weekends_policy


@pytest.mark.parametrize("case", ["unassigned", "assigned", "pooled"])
def test_only_timeline_conflicts_get_open_place_trials(monkeypatch, case):
    person, colleague = _uid("person-0"), _uid("person-1")
    representative, target = sorted((_uid("target"), _uid("peer")))
    unrelated = {day: _uid(f"open-{day}") for day in (10, 24, 31)}

    def duty(sid, day, people):
        return {"id": sid, "start": f"2026-10-{day:02}T08:00:00+02:00",
                "end": f"2026-10-{day:02}T12:00:00+02:00", "people": people}

    # The only remaining candidate for the target has already reached the weekend maximum.
    shifts = [duty(_uid("existing"), 3, [colleague]),
              duty(target, 17, [] if case == "unassigned" else [person]),
              *(duty(sid, day, []) for day, sid in unrelated.items())]
    policies = [_weekends_policy()]
    if case == "pooled":
        shifts.insert(0, duty(representative, 17, []))
        policies.append(_policy("Shared cover", {"kind": "minimum_cover", "aggregation": "service_group",
                                                 "minimum": 1}, scope={"service_ids": [_uid("service-sat-clinic")]}))
    data = _snapshot(("Trainee", "Colleague"), shifts=shifts, policies=policies)
    actor = Actor(_uid("author"), data["department"]["id"], data["organisation"]["id"],
                  "Coordinator", frozenset({"coordinator"}), None, _uid("session"))
    rotation = RotationInput(person_id=person, cohort_id=_uid("cohort"), service_id=_uid("service-sat-clinic"),
                             starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1), department_available=False)
    value = TimelineRotationInput(action="create", reason="Synthetic placement", **rotation.model_dump())
    monkeypatch.setattr(timeline, "_check_data", lambda *args: copy.deepcopy(data))
    monkeypatch.setattr(timeline_commands.catalogue, "validate_references", lambda *args: None)
    monkeypatch.setattr(availability, "rotation_leave_conflicts", lambda *args, **kwargs: [])
    evaluate = validation.evaluate
    trials, checks = [], []

    def count_trial(snapshot, **options):
        trials.extend(options["session_focus"])
        return evaluate(snapshot, **options)

    monkeypatch.setattr(validation, "evaluate", count_trial)

    def run(full):
        trials.clear()
        checks.clear()

        def check(snapshot, **options):
            if full:
                options.pop("explain_open_place", None)
            result = evaluate(snapshot, **options)
            checks.append([(row["code"], row["shift_id"], row["severity"]) for row in result["findings"]])
            return result

        monkeypatch.setattr(timeline_commands, "evaluate", check)
        conflicts = timeline_commands._conflicts(None, actor, value, [rotation], None)
        return conflicts, list(checks), sorted(trials)

    expected, baseline, all_trials = run(True)
    actual, checked, selected_trials = run(False)
    assert actual == expected
    assert checked == baseline and len(checked) == 2
    assert set(unrelated.values()) <= set(all_trials)
    assert all(set(unrelated.values()) <= {sid for code, sid, _ in rows if code == "COVERAGE_GAP"} for rows in checked)
    if case == "unassigned":
        assert actual == []
        assert selected_trials == []
        return
    [conflict] = [row for row in actual if row["code"] == "EXTERNAL_ROTATION"]
    [gap] = [row for row in conflict["detail"]["derived_findings"] if row["code"] == "COVERAGE_GAP"]
    assert gap["cause"]["limit_blocks"]["limits"] == [
        {"name": "Weekends", "rule_id": _uid("policy-Weekends"), "personal": False, "count": 1}]
    if case == "pooled":
        [pooled] = [row for row in actual if row["code"] == "SCOPED_COVERAGE_GAP"]
        assert pooled["shift_id"] == representative
        assert target in pooled["detail"]["affected_shift_ids"]
        assert pooled["cause"]["limit_blocks"] == gap["cause"]["limit_blocks"]
        assert selected_trials == [representative, target]
    else:
        assert selected_trials == [target]
