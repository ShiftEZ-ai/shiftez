"""Exact audit matches precede limits and never confer access to another reader's evidence."""
import base64
import csv
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from apps.api import main
from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .test_audit_recorder import department

PATHS = ("/api/audit", "/api/audit.csv", "/api/audit.jsonl")
STAMP = datetime(2026, 10, 5, 10, tzinfo=UTC)
PRIVATE = ("impersonator_id", "support_grant_id", "request_id")
pytestmark = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)


def seed(h, *rows):
    defaults = dict(organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"],
                    actor_id=h.seed["identities"]["admin"], created_at=STAMP, action="catalogue.update",
                    reason="Synthetic change", detail={}, target_type="settings.entry", outcome="success")
    with transaction(h.app.state.engine, write=True) as db:
        events = [m.AuditEvent(**{**defaults, **row}, id=m.uid(), correlation_id=f"ref-{i}")
                  for i, row in enumerate(rows)]
        db.add_all(events)
        return [row.id for row in events]


def read(client, path="/api/audit", **filters):
    response = client.get(path, params=filters)
    assert response.status_code == 200, response.text
    return response


def matching(client, expected, *, private_only_values=(), **filters):
    page, csv_file, stream = [read(client, path, **filters) for path in PATHS]
    for response in (page, csv_file, stream):
        for value in (*PRIVATE, *private_only_values):
            assert value not in response.text and value not in str(response.headers)
        assert "X-Export-Truncated" not in response.headers
    body = page.json()
    s.AuditPage.model_validate(body)
    assert body["has_more"] is False and body["next_cursor"] is None
    assert [row["correlation_id"] for row in body["events"]] == expected
    assert [row["reference"] for row in csv.DictReader(io.StringIO(csv_file.text))] == expected
    assert int(stream.headers["X-Audit-Count"]) == len(expected)
    # JSONL drains oldest first, with a different tie-break for simultaneous events.
    assert sorted(json.loads(line)["correlation_id"] for line in stream.text.splitlines()) == sorted(expected)
    return body


def test_exact_matches_on_all_surfaces_preserve_unknown_history(h):
    target = m.uid()
    private = dict(impersonator_id=m.uid(), support_grant_id=m.uid(), request_id="review.A:1-x")
    rows = [{**private, "outcome": "denied"}, {"outcome": "failure", "request_id": "review.A:1-x2"},
            {"target_type": "settings.entry2", "trace_id": private["request_id"]},
            {"target_type": None, "organisation_id": None, "outcome": None}]
    seed(h, *({**row, "target_id": target} for row in rows), {**private, "outcome": "denied"})
    admin, auditor = h.client("admin"), h.client("auditor")
    all_rows = matching(admin, ["ref-3", "ref-2", "ref-1", "ref-0"], target_id=target,
                        private_only_values=private.values())
    legacy = all_rows["events"][0]
    assert legacy["outcome"] is None and legacy["target_type"] is None
    for value, reference in zip(s.AUDIT_OUTCOMES, ("ref-2", "ref-0", "ref-1"), strict=True):
        matching(admin, [reference], target_id=target, outcome=value)
    matching(admin, ["ref-1", "ref-0"], target_type="settings.entry", target_id=target)
    matching(admin, [], target_type="Settings.entry", target_id=target)
    for field, value in private.items():
        result = matching(auditor, ["ref-0"], target_id=target, private_only_values=private.values(), **{field: value})
        assert result["people"] == all_rows["people"]
    matching(admin, ["ref-0"], **private, outcome="denied", target_id=target, private_only_values=private.values())
    matching(admin, [], **private, outcome="failure")
    matching(admin, [], request_id="review.a:1-x")


def test_department_is_an_intersection_and_private_lookups_stay_local(h):
    here, org = h.seed["department_id"], h.seed["organisation_id"]
    with transaction(h.app.state.engine, write=True) as db:
        sibling = department(db, org, "Synthetic sibling")
        other = m.Organisation(name="Synthetic neighbour", timezone="UTC")
        db.add(other)
        db.flush()
        foreign_org = other.id
        foreign = department(db, foreign_org, "Synthetic foreign department")
    common = dict(action="feature_flag.update", request_id="shared", target_type="feature")
    seed(h, common, {**common, "department_id": sibling},
         {**common, "department_id": sibling, "action": "catalogue.update"},
         {**common, "organisation_id": foreign_org, "department_id": foreign},
         {**common, "action": "role.grant", "detail": {"source": "migration"}},
         {**common, "action": "role.grant"})
    client = h.client("auditor")
    matching(client, [], department_id=sibling)
    matching(client, ["ref-1", "ref-0"], group="organisation", target_type="feature")
    result = matching(client, ["ref-1"], group="organisation", department_id=sibling)
    assert result["events"][0]["department"] == "Synthetic sibling"
    matching(client, ["ref-0"], group="organisation", department_id=here)
    matching(client, [], group="organisation", department_id=foreign)
    matching(client, ["ref-0"], group="organisation", request_id="shared")
    matching(client, [], group="organisation", department_id=sibling, request_id="shared")
    matching(client, ["ref-5"], action="role", request_id="shared")
    matching(client, ["ref-5"], action="role", actor_id=h.seed["identities"]["admin"], target_type="feature")


def test_public_filters_respect_private_events_actor_options_and_own_decisions(h):
    staff = h.seed["identities"]["staff"]
    hidden = h.seed["identities"]["approver"]
    common = dict(outcome="failure", target_type="review")
    own = {**common, "actor_id": staff, "detail": {"self_approved": True}}
    seed(h, own, {**own, "actor_id": h.seed["identities"]["admin"]}, {**common, "actor_id": staff},
         {**common, "actor_id": hidden, "action": "rule.propose"},
         {**common, "actor_id": hidden, "action": "account.password_change"})
    result = matching(h.client("operator"), ["ref-2", "ref-1", "ref-0"], **common)
    assert hidden not in str(result["people"])
    matching(h.client("auditor"), [f"ref-{i}" for i in reversed(range(5))], **common)
    page = read(h.client("staff"), **common, self_approved=True, actor_id=hidden).json()
    assert [row["correlation_id"] for row in page["events"]] == ["ref-0"]
    assert page["people"] == []


def test_protected_references_require_direct_review_even_on_self_approval(h, monkeypatch):
    # The private request field is omitted even when the public correlation reference has the same value.
    values = dict(impersonator_id=m.uid(), support_grant_id=m.uid(), request_id="ref-0")
    seed(h, {**values, "detail": {"self_approved": True}, "actor_id": h.seed["identities"]["staff"]})
    capability = "can_filter_private_audit_references"

    def refused(client):
        assert read(client, "/api/me").json()[capability] is False
        for path in PATHS:
            for field, value in values.items():
                response = client.get(path, params={field: value, "self_approved": True})
                assert response.status_code == 403 and response.json()["error"]["code"] == "FORBIDDEN"
                assert value not in response.text and "X-Audit-Count" not in response.headers

    refused(h.client("staff"))
    refused(h.client("operator"))
    auditor = h.client("auditor")
    for client in (h.client("admin"), auditor):
        me = read(client, "/api/me").json()
        assert s.Me.model_validate(me).can_filter_private_audit_references is True
        assert me.pop(capability) is True
        assert s.Me.model_validate(me).can_filter_private_audit_references is False
        matching(client, ["ref-0"], **values, self_approved=True)
    with monkeypatch.context() as policy:
        policy.setitem(s.PERMISSIONS, "audit.read", ("admin",))
        refused(auditor)

    authenticate = main.authenticate

    def refused_as(**overrides):
        def delegated(*args, **kwargs):
            return replace(authenticate(*args, **kwargs), **overrides)

        monkeypatch.setattr(main, "authenticate", delegated)
        refused(auditor)

    refused_as(agent_grant_id=m.uid())
    refused_as(session_id="")


def test_envelope_validation_rejects_invalid_and_ambiguous_queries_without_echo(h):
    client = h.client("admin")
    for field, value in (("department_id", "bad-department"), ("support_grant_id", "bad-grant"),
                         ("impersonator_id", "bad-person"), ("outcome", "succeeded"),
                         ("target_type", "x" * 81), ("target_type", "private%text"),
                         ("request_id", "x" * 65), ("request_id", " unsafe request "), ("request_id", ""),
                         ("request_id", ["private-first", "private-second"])):
        for path in PATHS:
            response = client.get(path, params={field: value})
            assert response.status_code == 422, (path, field, response.text)
            if value:
                assert all(item not in response.text for item in (value if isinstance(value, list) else [value]))


def test_equal_timestamp_boundaries_filter_before_folding_expansion_and_export(h, monkeypatch):
    selected = {"request_id": "selected", "outcome": "denied"}
    first, _, second, _, third, _ = seed(
        h, {**selected, "reason": "Synthetic earlier run"}, {**selected, "outcome": "success"},
        selected, {**selected, "request_id": "adjacent"}, selected, {})
    client = h.client("auditor")

    def page(**options):
        return read(client, **selected, people=False, **options).json()

    raw = page(limit=1)
    assert [row["id"] for row in raw["events"]] == [third]
    assert set(raw["next_cursor"]) == {"before_id", "before_at"}
    more = page(**raw["next_cursor"])
    assert [row["id"] for row in more["events"]] == [second, first]
    assert more["next_cursor"] is None
    for search in ({}, {"q": "Synthetic"}):
        folded = page(fold=True, limit=1, **search)
        [run] = folded["events"]
        assert (run["id"], run["count"], folded["changes"]) == (third, 2, 2)
        assert "selected" not in base64.urlsafe_b64decode(run["run_id"] + "==").decode()
        assert [row["id"] for row in page(run_id=run["run_id"])["events"]] == [third, second]
        tail = page(fold=True, cursor=folded["next_cursor"], **search)
        assert [row["id"] for row in tail["events"]] == [first]
        assert tail["next_cursor"] is None

    monkeypatch.setattr(main, "AUDIT_EXPORT_MAX", 2)
    csv_file = read(client, PATHS[1], **selected)
    assert csv_file.headers["X-Export-Truncated"] == "2"
    assert [row["reference"] for row in csv.DictReader(io.StringIO(csv_file.text.split("\n", 1)[1]))] == ["ref-4", "ref-2"]
    stream = read(client, PATHS[2], **selected)
    assert stream.headers["X-Export-Truncated"] == stream.headers["X-Audit-Count"] == "2"
    token = stream.headers["X-Audit-Next-Cursor"]
    assert "selected" not in base64.urlsafe_b64decode(token.split(".")[1] + "==").decode()
    last = read(client, PATHS[2], cursor=token, **selected)
    assert "X-Export-Truncated" not in last.headers and last.headers["X-Audit-Count"] == "1"
    assert [json.loads(line)["id"] for line in (stream.text + last.text).splitlines()] == sorted([first, second, third])
    # The export token is a chronological checkpoint. Current filters and permissions still apply.
    assert read(client, PATHS[2], cursor=token, request_id="missing").headers["X-Audit-Count"] == "0"
    assert h.client("operator").get(PATHS[2], params={**selected, "cursor": token}).status_code == 403


@pytest.mark.parametrize(("ordering", "reference", "position"), [
    ({}, "ref-0", "newest"),
    ({"sort": ["created_at", "asc"]}, "ref-1", "first"),
    ({"then_sort": [["created_at", "asc"]]}, "ref-1", "first"),
])
def test_capped_csv_describes_the_selected_order(h, monkeypatch, ordering, reference, position):
    selected = {"request_id": "selected"}
    seed(h, selected, {**selected, "created_at": STAMP - timedelta(minutes=1)})
    monkeypatch.setattr(main, "AUDIT_EXPORT_MAX", 1)
    response = read(h.client("auditor"), PATHS[1], **selected, filter=json.dumps(ordering))
    assert response.headers["X-Export-Truncated"] == "1"
    note, header, row = csv.reader(io.StringIO(response.content.decode("utf-8-sig")))
    assert header == ["time", "person", "action", "what_changed", "reason", "self_approved", "reference", "values", "department"]
    assert row[6] == reference
    assert note == [f"Note: only the {position} 1 matching changes are included. Narrow the dates or filters to export the rest."]


def test_filtered_pages_bound_sql_and_use_indexed_history(h):
    selected = dict(support_grant_id=m.uid(), request_id="batch", impersonator_id=m.uid(),
                    outcome="failure", target_type="batch")
    seed(h, *([selected] * 101), *([{}] * 101))
    engine, client = h.app.state.engine, h.client("admin")
    queries = []

    def capture(connection, cursor, sql, params, *args):
        if sql.startswith("SELECT"):
            queries.append((sql, params))

    def measure(limit, filters):
        queries.clear()
        event.listen(engine, "before_cursor_execute", capture)
        try:
            page = read(client, limit=limit, people=False, **filters).json()
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert len(page["events"]) == limit and page["has_more"]
        [(sql, params)] = [(sql, params) for sql, params in queries if sql.startswith("SELECT audit_events.id ")]
        assert "LIMIT" in sql and all(f"audit_events.{key} =" in sql for key in filters)
        if engine.dialect.name == "sqlite":
            with engine.connect() as connection:
                plan = [row[-1] for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
            assert any("SEARCH audit_events USING" in detail for detail in plan), plan
        return len(queries)

    one = measure(1, selected)
    assert measure(100, selected) == one
    for key in selected:
        measure(1, {key: selected[key]})
