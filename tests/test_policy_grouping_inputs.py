"""Policy grouping person-label projection stays tenant-safe and bounded."""

from time import perf_counter

import pytest
from sqlalchemy import event, insert, select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import policies


def test_grouping_person_ids_collects_all_supported_nested_references():
    people = policies._grouping_person_ids({
        "scope": {
            "person_id": "scope-one",
            "person_ids": ["scope-two"],
            "conditions": {
                "match": "all",
                "conditions": [
                    {"field": "person_ids", "values": ["condition-one"]},
                    {"match": "any", "conditions": [
                        {"field": "usual_assignee_ids", "values": ["condition-two"]},
                    ]},
                ],
            },
        },
        "rule": {"when_person_ids": ["trigger-one"], "supervisor_ids": ["supervisor-one"]},
        "per_person": [{"person_id": "line-one"}],
    })
    assert set(people) == {
        "scope-one", "scope-two", "condition-one", "condition-two", "trigger-one", "supervisor-one", "line-one",
    }


def _actor(h):
    return Actor(h.seed["identities"]["coordinator"], h.seed["department_id"], h.seed["organisation_id"],
                 "Synthetic grouping actor", frozenset({"coordinator"}), h.seed["people"][0], "")


def _people_queries(engine, read):
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        normalized = " ".join(statement.lower().split())
        if " from people " in normalized:
            statements.append(normalized)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = read()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    return result, statements


def test_grouping_inputs_loads_only_referenced_people_and_keeps_tenant_predicate(h):
    first, second, _ = h.seed["people"]
    policy = h.policy({"kind": "max_hours", "hours": 40}, {"person_ids": [first, second]})
    with transaction(h.app.state.engine, write=True) as db:
        foreign_org = m.Organisation(name="Synthetic grouping foreign org", timezone="UTC")
        db.add(foreign_org)
        db.flush()
        foreign_person = m.Person(organisation_id=foreign_org.id, display_name="Synthetic foreign person")
        db.add(foreign_person)
        db.get(m.Policy, policy["id"]).definition = {
            **db.get(m.Policy, policy["id"]).definition,
            "scope": {"person_ids": [first, second, "synthetic-unknown-person", foreign_person.id]},
        }
    with transaction(h.app.state.engine) as db:
        result, statements = _people_queries(
            h.app.state.engine,
            lambda: policies.grouping_inputs(db, _actor(h)),
        )
    rows, labels, _ = result
    assert rows
    assert set(labels["people"]) == {first, second}
    assert len(statements) == 1
    assert "people.organisation_id =" in statements[0]
    assert "people.id in" in statements[0]


def test_duplicate_groups_matches_full_person_label_projection(h, monkeypatch):
    first, second, _ = h.seed["people"]
    h.policy({"kind": "max_hours", "hours": 40}, {"person_ids": [first, second]})
    actor = _actor(h)
    with transaction(h.app.state.engine) as db:
        scoped = policies.duplicate_groups(db, actor)

    original = policies.grouping_inputs

    def full_labels(db, current_actor):
        rows, labels, week_start = original(db, current_actor)
        organisation_id = db.get(m.Department, current_actor.department_id).organisation_id
        labels = {**labels, "people": dict(db.execute(
            select(m.Person.id, m.Person.display_name).where(m.Person.organisation_id == organisation_id)
        ).all())}
        return rows, labels, week_start

    monkeypatch.setattr(policies, "grouping_inputs", full_labels)
    with transaction(h.app.state.engine) as db:
        baseline = policies.duplicate_groups(db, actor)
    assert scoped == baseline


@pytest.mark.cpu_budget
def test_grouping_inputs_100k_unreferenced_people_stays_scoped(scale_harness):
    h = scale_harness()
    first, second, _ = h.seed["people"]
    first_rule = h.policy({"kind": "max_hours", "hours": 40}, {"person_id": first})
    second_rule = h.policy({"kind": "max_hours", "hours": 40}, {"person_id": second})
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, first_rule["id"]).name = "Synthetic weekly limit"
        db.get(m.Policy, second_rule["id"]).name = "Synthetic weekly limit"
    actor = _actor(h)

    def measure_groups():
        began = perf_counter()
        with transaction(h.app.state.engine) as db:
            result = policies.duplicate_groups(db, actor)
        return result, perf_counter() - began

    # The seeded department has three people. Record the complete application path before adding the unrelated
    # population, then repeat it at 100,003 people against the old full-label projection and the scoped projection.
    baseline_three, baseline_three_seconds = measure_groups()
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Person), [
            {"id": f"80000000-0000-4000-8000-{index:012d}", "organisation_id": h.seed["organisation_id"],
             "display_name": f"Synthetic unreferenced person {index}"}
            for index in range(100_000)
        ])

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(policies, "_grouping_person_ids", lambda _value: [])
    try:
        baseline_hundred_thousand, baseline_hundred_thousand_seconds = measure_groups()
    finally:
        monkeypatch.undo()
    scoped_hundred_thousand, scoped_hundred_thousand_seconds = measure_groups()

    assert baseline_three == scoped_hundred_thousand
    assert baseline_hundred_thousand == scoped_hundred_thousand
    assert scoped_hundred_thousand_seconds * 10 <= baseline_hundred_thousand_seconds, {
        "baseline_seconds": baseline_hundred_thousand_seconds,
        "scoped_seconds": scoped_hundred_thousand_seconds,
    }
    print({
        "people": {"three": 3, "hundred_thousand": 100_003},
        "baseline_seconds": {"three": baseline_three_seconds, "hundred_thousand": baseline_hundred_thousand_seconds},
        "scoped_seconds": scoped_hundred_thousand_seconds,
        "speedup": baseline_hundred_thousand_seconds / scoped_hundred_thousand_seconds,
    })
