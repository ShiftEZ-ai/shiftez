"""Audience guards, email recipients and tag references read every absolute operand shape."""
from datetime import date
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import email_audiences, policies, tags
from packages.contracts import schemas as s
from .test_bulk_selection import actor
from .test_events import event_type, value


SHAPES = ("legacy", "raw", "wrapped", "wrapped_list")


def literal(field, identifier, shape, *, negative=False):
    if shape == "legacy":
        return {"field": field, "op": "none" if negative else "any", "values": [identifier]}
    operand = identifier if shape == "raw" else {"kind": "absolute", "value": [identifier] if shape == "wrapped_list" else identifier}
    return {"field": field, "op": "is_not" if negative else "is", "value": operand}


def audience(line):
    return {"where": {"conditions": [{"conditions": [line]}]}}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("reference", ["foreign_service", "foreign_person", "wrong_record_kind", "wrong_tag_kind"])
def test_event_and_type_audience_guards_refuse_every_absolute_shape_and_sign(h, shape, reference):
    typ = event_type(h)
    if reference == "wrong_tag_kind":
        target = h.configure("tags", {"name": "Programme audience tag", "labels": ["programmes"]})["record"]["id"]
        field, code = "service_ids", "TAG_KIND"
    elif reference == "wrong_record_kind":
        target, field, code = h.seed["services"][0], "category_ids", "AUDIENCE_REFERENCE"
    else:
        with transaction(h.app.state.engine, write=True) as db:
            if reference == "foreign_person":
                org = m.Organisation(name="Foreign operand audience organisation", timezone="Etc/GMT-2", week_start=6)
                db.add(org)
                db.flush()
                row = m.Person(organisation_id=org.id, display_name="Foreign operand audience person")
                field = "person_ids"
            else:
                dept = m.Department(organisation_id=h.seed["organisation_id"], name="Foreign operand audience department")
                db.add(dept)
                db.flush()
                row = m.Service(department_id=dept.id, name="Foreign operand audience clinic", starts_on=date(2020, 1, 1))
                field = "service_ids"
            db.add(row)
            db.flush()
            target, code = row.id, "AUDIENCE_REFERENCE"
    for negative in (False, True):
        selected = audience(literal(field, target, shape, negative=negative))
        invalid_type = h.configure("event_types", {"name": "Rejected operand audience type", "starts_on": "2020-01-01",
            "default_audience": selected}, status=422)
        assert invalid_type["error"]["code"] == code
        invalid_event = h.configure("events", value(typ, audience=selected), role="coordinator", status=422)
        assert invalid_event["error"]["code"] == code


@pytest.fixture
def unlinked_recipients(h):
    with transaction(h.app.state.engine, write=True) as db:
        selected, member, unaffiliated = people = [m.Person(organisation_id=h.seed["organisation_id"],
            display_name=f"Operand email-only person {index}", work_email=f"operand-{index}@example.test") for index in range(3)]
        db.add_all(people)
        db.flush()
        db.add(m.Membership(department_id=h.seed["department_id"], person_id=member.id,
            category_id=h.seed["category"], starts_on=date(2020, 1, 1)))
        return {"selected": selected.id, "member": member.id, "unaffiliated": unaffiliated.id}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("negative", [False, True])
def test_email_preview_includes_named_unlinked_people_without_widening_negative_audiences(h, unlinked_recipients, shape, negative):
    chosen = unlinked_recipients["selected"]
    selected = audience(literal("person_ids", chosen, shape, negative=negative))
    with transaction(h.app.state.engine) as db:
        expected = ({person.id for person in email_audiences.extra_people(db, h.seed["department_id"],
            {"everyone": True}, date(2026, 10, 4))} - {chosen}) if negative else {chosen}
        assert (unlinked_recipients["member"] in expected) == negative
        assert unlinked_recipients["unaffiliated"] not in expected
        assert {person.id for person in email_audiences.extra_people(db, h.seed["department_id"], selected,
            date(2026, 10, 4))} == expected
    event = h.configure("events", value(event_type(h), audience=selected), role="coordinator")["record"]
    result = h.get("coordinator", f"/api/events/{event['id']}/email-preview")
    assert {person["person_id"] for person in result["recipients"] + result["missing_addresses"]
            if person["identity_id"] is None} == expected
    assert not unlinked_recipients["unaffiliated"] in {person["person_id"] for person in result["recipients"]}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("negative", [False, True])
def test_tag_name_reference_counts_and_rename_guard_follow_absolute_operands(h, shape, negative):
    tag = h.configure("tags", {"name": "Operand referenced team", "labels": ["people"]})["record"]
    chosen = literal("tags", tag["name"].upper(), shape, negative=negative)
    policy = h.policy({"kind": "min_rest", "hours": 11}, {"conditions": {"conditions": [chosen]}})
    model_tag = SimpleNamespace(id=tag["id"], name=tag["name"])
    assert tags.names_used(policy["definition"]) == {tag["name"].lower()}
    assert tags.lines_naming(policy["definition"], model_tag) == 1
    listed = next(row for row in h.get("coordinator", "/api/catalogues")["tags"] if row["id"] == tag["id"])
    assert listed["used_by"] == {"lines": 1, "rules": 1}
    refused = h.configure("tags", {"name": "Renamed operand team", "labels": ["people"]}, tag["id"], tag["revision"], status=409)
    assert refused["error"]["code"] == "TAG_NAME_IN_USE"


@pytest.mark.parametrize("shape", SHAPES)
def test_tag_id_references_count_once_and_native_selectors_keep_name_guards(shape):
    tag = SimpleNamespace(id="tag-operand-id", name="Operand team")
    definition = {"rule": {"lines": [{"who": {"conditions": [literal("person_ids", tag.id, shape)]},
        "where": {"conditions": [literal("tags", tag.name, shape, negative=True)]}}]}}
    assert tags.lines_naming(definition, tag) == 2
    assert tags.names_used(definition) == {tag.name.lower()}
    relative = {"scope": {"conditions": {"conditions": [{"field": "tags", "value": {"kind": "relative", "token": "me"}}]}}}
    assert tags.lines_naming(relative, tag) == 0 and tags.names_used(relative) == set()


@pytest.mark.parametrize("shape", SHAPES)
def test_policy_reference_guard_uses_shared_reader_for_models_and_flat_projection(h, shape):
    with transaction(h.app.state.engine) as db:
        viewer = actor(db, h)
        policies.condition_references(db, viewer, s.Conditions.model_validate({"conditions": [
            literal("service_ids", h.seed["services"][0], shape)]}))
        policies.condition_references(db, viewer, SimpleNamespace(conditions=[SimpleNamespace(
            field="service_ids", values=[h.seed["services"][0]])]))
        with pytest.raises(Problem) as refused:
            policies.condition_references(db, viewer, s.Conditions.model_validate({"conditions": [
                literal("category_ids", h.seed["services"][0], shape, negative=True)]}))
        assert refused.value.status == 404


def test_tag_usage_walks_a_rule_again_only_for_the_tags_its_words_name(h, monkeypatch):
    rows = [h.configure("tags", {"name": f"Usage team {number}", "labels": ["people"]})["record"] for number in range(6)]
    for chosen in (literal("tags", rows[1]["name"].upper(), "legacy"), literal("person_ids", rows[2]["id"], "legacy")):
        h.policy({"kind": "min_rest", "hours": 11}, {"conditions": {"conditions": [chosen]}})
    from apps.api.db import transaction
    walked, original = [], tags.lines_naming
    with transaction(h.app.state.engine) as db:
        listed = [db.get(m.Tag, row["id"]) for row in rows]
        policies = [policy.definition for policy in db.query(m.Policy).where(
            m.Policy.department_id == h.seed["department_id"], m.Policy.status.in_(("active", "proposed")))]
        expected = {tag.id: [n for n in (original(policy, tag) for policy in policies) if n] for tag in listed}
        monkeypatch.setattr(tags, "lines_naming", lambda definition, tag: walked.append(tag.id) or original(definition, tag))
        found = tags.usage(db, h.seed["department_id"], listed)
    assert found == {ident: {"lines": sum(counts), "rules": len(counts)} for ident, counts in expected.items()}
    assert found[rows[1]["id"]] == found[rows[2]["id"]] == {"lines": 1, "rules": 1}
    assert walked == [rows[1]["id"], rows[2]["id"]]


def _policy_projection(definitions):
    return SimpleNamespace(info={}, new=(), dirty=(), deleted=(), scalars=lambda query: iter(definitions))


def test_unrelated_policies_do_not_add_lookups_per_tag():
    probes = 0

    class TagId(str):
        def __hash__(self):
            nonlocal probes
            probes += 1
            return super().__hash__()

    listed = [SimpleNamespace(id=TagId(f"id-{i}"), name=f"Team {i}") for i in range(10)]
    definitions = [literal("person_ids", "id-3", "raw")]
    db = _policy_projection(definitions)
    expected = tags.usage(db, "dept", listed)
    initial = probes
    definitions.extend({"scope": {"tags": [f"Other {i}"]}} for i in range(100))
    probes = 0
    found = tags.usage(db, "dept", listed)
    assert probes == initial
    assert found == expected
    assert found["id-3"] == {"lines": 1, "rules": 1}


def test_tag_usage_keeps_single_key_matches_in_order_without_sorting(monkeypatch):
    listed = [SimpleNamespace(id="a", name="Alpha"), SimpleNamespace(id="b", name="Beta"),
              SimpleNamespace(id="same", name="Same"), SimpleNamespace(id="unused", name="Unused")]
    definitions = [{"tags": ["BETA", "beta", "same"]}, literal("person_ids", "a", "raw")] * 2
    sorts = []

    def track_sort(items):
        sorts.append(items)
        return sorted(items)

    monkeypatch.setattr(tags, "sorted", track_sort, raising=False)
    found = tags.usage(_policy_projection(definitions), "dept", listed)
    assert found["a"] == found["b"] == found["same"] == {"lines": 2, "rules": 2}
    assert found["unused"] == {"lines": 0, "rules": 0}
    assert not sorts


def test_tag_usage_counts_matching_positions_once_in_policy_order(monkeypatch):
    listed = [SimpleNamespace(id="id-b", name="Straße"), SimpleNamespace(id="id-a", name="Équipe")]
    mixed = {"tags": ["ÉQUIPE", "équipe", "id-a"], "who": literal("person_ids", "id-a", "wrapped")}
    definitions = [
        literal("tags", "ÉQUIPE", "wrapped_list"),
        mixed,
        {"field": "tags", "value": {"kind": "relative", "token": "id-a"}},
        {"tags": ["STRASSE"]},
        dict(mixed),
        literal("tags", "STRAẞE", "legacy"),
        literal("person_ids", "id-a", "raw"),
    ]
    positions = {id(definition): i for i, definition in enumerate(definitions)}
    walked, original = [], tags.lines_naming

    def count(definition, tag):
        walked.append((tag.id, positions[id(definition)]))
        return original(definition, tag)

    monkeypatch.setattr(tags, "lines_naming", count)
    found = tags.usage(_policy_projection(definitions), "dept", listed)
    assert list(found) == ["id-b", "id-a"]
    assert found == {"id-b": {"lines": 1, "rules": 1}, "id-a": {"lines": 8, "rules": 4}}
    assert walked == [("id-b", 5), ("id-a", 0), ("id-a", 1), ("id-a", 2), ("id-a", 4), ("id-a", 6)]
