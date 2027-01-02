"""Opt-in raw history keeps legacy and folded paging, with no authority in a continuation."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import audit_log
from packages.contracts import schemas as s

from .governance_support import identity
from .test_history_reads_bounded import BOTH, add_events
from .test_organisation_isolation import OTHER, second_organisation

STAMP = datetime(2026, 10, 3, 6, 0, 0, 123456, tzinfo=UTC)


@pytest.mark.unit
def test_raw_cursor_rejects_scope_changes_independently_and_requires_a_production_key():
    settings = SimpleNamespace(environment="test", fmuc_data_key="")
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"auditor"}), None, m.uid())
    filters = {"action": [], "actor_id": None, "collection_filter": s.CollectionFilter()}
    zone = ZoneInfo("UTC")
    boundary = {"before_at": STAMP.isoformat(), "before_id": m.uid()}
    key = audit_log.raw_cursor_key(settings, actor, filters, zone)
    token = audit_log.encode_raw_cursor(boundary, key)
    assert audit_log.decode_raw_cursor(token, key) == s.AuditCursor(**boundary)
    for field in ("organisation_id", "department_id", "identity_id", "person_id", "support_grant_id", "agent_grant_id"):
        other = replace(actor, **{field: m.uid()})
        with pytest.raises(Problem) as error:
            audit_log.decode_raw_cursor(token, audit_log.raw_cursor_key(settings, other, filters, zone))
        assert (error.value.status, error.value.code) == (422, "INVALID_CURSOR")
    settings.environment = "production"
    with pytest.raises(Problem) as error:
        audit_log.raw_cursor_key(settings, actor, filters, zone)
    assert (error.value.status, error.value.code) == (503, "AUDIT_CURSOR_UNCONFIGURED")


def _history(h):
    # UUID order deliberately disagrees with insertion order. A tie spans three pages.
    ids = [f"00000000-0000-0000-0000-{i:012d}" for i in (1, 5, 3, 2, 4)]
    target = m.uid()
    add_events(h, [{"id": ident, "target_id": target, "created_at": STAMP - timedelta(days=int(i == 0))}
                   for i, ident in enumerate(ids)])
    return {"target_id": target, "people": False, "limit": 1}, ids[::-1]


def _page(client, params):
    response = client.get("/api/audit", params=params)
    assert response.status_code == 200, response.text
    result = response.json()
    s.AuditPage.model_validate(result)
    return result


@BOTH
def test_raw_cursor_keeps_legacy_boundary_and_pages_timestamp_ties(h):
    params, expected = _history(h)
    client = h.client("auditor")
    legacy = _page(client, params)
    assert "next_raw_cursor" not in legacy
    assert legacy["next_cursor"] == {"before_at": STAMP.isoformat(), "before_id": expected[0]}
    first = _page(client, {**params, "opaque": True})
    token = first.pop("next_raw_cursor")
    assert token and first == legacy
    add_events(h, [{"target_id": params["target_id"], "created_at": STAMP}])
    seen = [first["events"][0]["id"]]
    for size in (2, 1, 1):
        page = _page(client, {**params, "opaque": True, "cursor": token, "limit": size})
        token = page.pop("next_raw_cursor")
        assert page == _page(client, {**params, **legacy["next_cursor"], "limit": size})
        assert bool(token) == page["has_more"]
        seen.extend(event["id"] for event in page["events"])
        legacy = page
    assert token is None and seen == expected


def _reject(client, params):
    response = client.get("/api/audit", params=params)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_CURSOR"


@BOTH
def test_raw_cursor_keeps_ties_when_boundary_actor_no_longer_matches_search(h):
    actor = identity(h, "needle", ["staff"])
    first, second, skipped, third, target = (m.uid() for _ in range(5))
    add_events(h, [{"id": ident, "target_id": target, "created_at": STAMP, **fields} for ident, fields in (
        (third, {"reason": "needle three"}), (skipped, {"actor_id": actor}),
        (second, {"reason": "needle two"}), (first, {"actor_id": actor}))])
    client = h.client("auditor")
    params = {"opaque": True, "target_id": target, "limit": 1, "q": "needle"}
    page = _page(client, params)
    assert [row["id"] for row in page["events"]] == [first]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, actor).display_name = "Renamed"
    for expected in (second, third):
        assert page["next_raw_cursor"]
        page = _page(client, {**params, "cursor": page["next_raw_cursor"]})
        assert [row["id"] for row in page["events"]] == [expected]
    assert page["next_raw_cursor"] is None


@BOTH
def test_raw_cursor_rejects_boundary_when_session_ownership_becomes_ambiguous(h):
    ids = h.seed["identities"]
    older, first, target = m.uid(), m.uid(), m.uid()
    fields = {"action": "session.revoke", "target_id": target, "created_at": STAMP,
              "detail": {"identity_id": ids["operator"]}}
    add_events(h, [{**fields, "id": ident, "correlation_id": ident} for ident in (older, first)])
    params = {"opaque": True, "target_id": target, "action": "session", "limit": 1}
    client = h.client("operator")
    page = _page(client, params)
    assert [row["id"] for row in page["events"]] == [first]
    assert page["next_raw_cursor"]
    add_events(h, [{**fields, "action": "auth.session_revoke", "correlation_id": first,
                    "detail": {"identity_id": ids["staff"]}}])
    assert [row["id"] for row in _page(client, params)["events"]] == [older]
    _reject(client, {**params, "cursor": page["next_raw_cursor"]})


def test_raw_cursor_binds_applied_filters_without_disclosing_them(h):
    params, expected = _history(h)
    client = h.client("auditor")
    actor_id = h.seed["identities"]["coordinator"]
    other = h.seed["identities"]["staff"]
    add_events(h, [{"target_id": params["target_id"], "actor_id": other, "created_at": STAMP}])
    collection = {"as_of": "2026-10-03", "conditions": {"conditions": [{"field": "kind", "values": ["shift"]}]}}
    params.update(opaque=True, action=["shift", "workspace"], actor_id=actor_id, group="rotas",
                  q="Synthetic change", filter=json.dumps(collection))
    params["from"] = "2026-10-02"
    params["to"] = "2026-10-04"
    first = _page(client, params)
    assert first["events"][0]["id"] == expected[0]
    token = first["next_raw_cursor"]
    assert len(token) <= s.AUDIT_CURSOR_MAX_LENGTH
    assert json.loads(audit_log._b64u_decode(token.split(".")[1])) == first["next_cursor"]
    params["cursor"] = token
    second = _page(client, {**params, "action": ["workspace", "shift", "shift"], "q": " Synthetic change ",
                            "filter": json.dumps(dict(reversed(collection.items()))), "people": True})
    assert second["events"][0]["id"] == expected[1]
    for changed in ({"actor_id": other}, {"action": "shift"}, {"q": "change"}, {"group": "people"},
                    {"from": "2026-10-03"}, {"to": "2026-10-05"}, {"target_id": m.uid()}, {"self_approved": True},
                    {"person_id": h.seed["people"][0]},
                    {"filter": json.dumps({**collection, "as_of": "2026-10-02"})},
                    {"filter": json.dumps({**collection, "search_options": {"match": "exact"}})},
                    {"filter": json.dumps({"as_of": "2026-10-03"})}):
        _reject(client, {**params, **changed})


def test_raw_cursor_rejects_mixed_paging_and_other_protocols(h):
    params, _ = _history(h)
    client = h.client("auditor")
    page = _page(client, {**params, "opaque": True})
    token = page["next_raw_cursor"]
    folded = _page(client, {**params, "fold": True})
    run = folded["events"][0]["run_id"]
    assert "next_raw_cursor" not in folded and folded["next_cursor"]
    assert _page(client, {**params, "run_id": run})["events"] == page["events"]
    export = client.get("/api/audit.jsonl", params={"target_id": params["target_id"]})
    stream = export.headers["x-audit-next-cursor"]
    assert client.get("/api/audit.jsonl", params={"cursor": token}).status_code == 422
    assert client.get("/api/audit.jsonl", params={"cursor": stream}).status_code == 200
    _reject(client, {"cursor": token})
    _reject(client, {"fold": True, "cursor": token})
    _reject(client, {"run_id": token})
    for mixed in ({"offset": 1}, {"fold": True}, {"run_id": run}, page["next_cursor"],
                  {"filter": '{"sort":["person","asc"]}'}, {"filter": '{"then_sort":[["reason","desc"]]}'}):
        for base in (params, {**params, "cursor": token}):
            _reject(client, {**base, "opaque": True, **mixed})
    version, payload, signature = token.split(".")
    for bad in ("", "bad", token[:-1], token + "=", f"v2.{payload}.{signature}",
                f"{version}.{payload}.{signature[::-1]}", f"{version}.{payload[::-1]}.{signature}",
                run, folded["next_cursor"], stream):
        _reject(client, {**params, "opaque": True, "cursor": bad})
    assert client.get("/api/audit", params={
        "opaque": True, "cursor": "a" * (s.AUDIT_CURSOR_MAX_LENGTH + 1)}).status_code == 422


def test_raw_cursor_rechecks_reader_and_rejects_changed_authority(h):
    params, _ = _history(h)
    reader = identity(h, "audit-reader", ["staff", "operator", "auditor"])
    client = h.client("audit-reader")
    params.update(opaque=True)
    params["cursor"] = _page(client, params)["next_raw_cursor"]
    identity(h, "another-reader", ["staff", "operator", "auditor"])
    _reject(h.client("another-reader"), params)
    for role in ("auditor", "operator"):
        with transaction(h.app.state.engine, write=True) as db:
            db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == reader, m.RoleBinding.role == role)).revoked = True
        if role == "auditor":
            _reject(client, params)
        else:
            assert client.get("/api/audit", params=params).status_code == 403


def test_organisation_pages_scope_equal_time_rows_before_paging(h):
    from .test_audit_recorder import department

    with transaction(h.app.state.engine, write=True) as db:
        sibling = department(db, h.seed["organisation_id"], "Synthetic sibling")
        reader = db.get(m.Identity, h.seed["identities"]["auditor"])
        foreign = second_organisation(db, reader.password_hash)
    local = h.seed["department_id"]
    outsider = foreign["department_id"]
    add_events(h, [{"department_id": place, "created_at": STAMP, "action": "feature_flag.update",
                    "actor_id": foreign["identities"][OTHER + "admin"] if place == outsider else h.seed["identities"]["admin"]}
                   for place in (local, outsider, sibling)])
    params = {"opaque": True, "limit": 1, "group": "organisation", "action": "feature_flag"}
    client = h.client("auditor")
    first = _page(client, params)
    assert [row["department_id"] for row in first["events"]] == [sibling]
    params["cursor"] = first["next_raw_cursor"]
    _reject(h.client(OTHER + "auditor"), params)
    second = _page(client, params)
    assert [row["department_id"] for row in second["events"]] == [local]
    assert not second["has_more"]


def test_raw_cursor_uses_forced_self_approval_actor(h):
    own, other = (h.seed["identities"][role] for role in ("staff", "admin"))
    add_events(h, [{"actor_id": actor_id, "created_at": STAMP, "detail": {"self_approved": "synthetic"}}
                   for actor_id in (own, other, own, other)])
    params = {"self_approved": True, "action": "shift", "limit": 1, "opaque": True}
    client = h.client("staff")
    first = _page(client, {**params, "actor_id": other})
    second = _page(client, {**params, "cursor": first["next_raw_cursor"]})
    assert first["events"][0]["id"] != second["events"][0]["id"]
    assert second["next_raw_cursor"] is None
    for page in (first, second):
        assert page["people"] == []
        assert [row["actor_id"] for row in page["events"]] == [own]
