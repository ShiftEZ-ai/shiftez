"""Regression bounds and ETag/isolation invariants for the five draft-open reads (#4756)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from apps.api import models as m, serialization
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from tests.clock_support import freeze_clock
from tests.conftest import TEST_PASSWORD
from tests.test_organisation_isolation import OTHER, second_organisation
from tests.unit_seed import (
    SqliteScenarioPool,
    fast_publish,
    fast_shift,
    fast_workspace,
    restore_scenario,
)


def _base_setup(h):
    for role in ("coordinator", "approver", "staff", "admin"):
        h.client(role)


@pytest.fixture(scope="module")
def _draft_open_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp("draft-open-reads-4756"),
        template_path,
        seed,
        base_setup=_base_setup,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(_draft_open_pool):
    return _draft_open_pool.prepare_test()


def _capture_sql(engine, fn):
    statements = []

    def before_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
    return result, statements


def _seed_draft_and_published(h):
    pub_ws = fast_workspace(h, "Published overlapping week", start="2026-10-05", end="2026-10-12")
    pub_ws = fast_shift(
        h, pub_ws,
        start="2026-10-07T08:00:00+02:00",
        end="2026-10-07T12:00:00+02:00",
        people=[h.seed["people"][0]],
    )["workspace"]
    pub = fast_publish(h, pub_ws)

    draft = fast_workspace(h, "Draft open target", start="2026-10-05", end="2026-10-19")
    draft = fast_shift(
        h, draft,
        start="2026-10-05T08:00:00+02:00",
        end="2026-10-05T12:00:00+02:00",
        people=[h.seed["people"][0]],
    )["workspace"]
    draft = fast_shift(
        h, draft,
        start="2026-10-06T08:00:00+02:00",
        end="2026-10-06T12:00:00+02:00",
        people=[h.seed["people"][1]],
    )["workspace"]
    h.command("coordinator", "workspace.validate", {"reason": "Seed checked draft"},
              draft["id"], draft["revision"], hydrate_validation=False)
    return draft, pub


def _five_paths(workspace_id, span="start=2026-10-05&end=2026-10-12"):
    return {
        "compact": f"/api/workspaces/{workspace_id}?view=compact",
        "part=shifts": f"/api/workspaces/{workspace_id}/parts?part=shifts&{span}&offset=0",
        "part=validation": f"/api/workspaces/{workspace_id}/parts?part=validation&{span}&offset=0",
        "workspaces?limit=50": "/api/workspaces?limit=50&offset=0",
        "schedule/sessions": f"/api/schedule/sessions?{span}",
    }


def _reads_validation_blob(statements):
    return any(
        "workspaces.validation" in s
        and "FROM workspaces" in s
        and not s.startswith("SELECT count(")
        and "JSON_EXTRACT(workspaces.validation" not in s
        and "workspaces.validation ->" not in s
        and "workspaces.validation->>" not in s
        for s in statements
    )


def _reads_review_snapshot_blob(statements):
    return any(
        "workspaces.review_snapshot" in s
        and "FROM workspaces" in s
        and not s.startswith("SELECT count(")
        for s in statements
    )


def test_draft_open_five_reads_statement_bounds_and_blob_avoidance(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 4, 8, 0, tzinfo=timezone.utc))
    draft, _ = restore_scenario(h, "draft_and_published", _seed_draft_and_published)
    client = h.client("coordinator")
    engine = h.app.state.engine
    paths = _five_paths(draft["id"])

    bounds_304 = {
        "compact": 8,
        "part=shifts": 6,
        "part=validation": 6,
        "workspaces?limit=50": 5,
        "schedule/sessions": 6,
    }

    for name, path in paths.items():
        first = client.get(path)
        assert first.status_code == 200, (name, first.status_code, first.text)
        etag = first.headers.get("etag")
        assert etag, f"Missing ETag on {name}"

        # Measure steady-state full 200 (cache-miss DB read so blob avoidance is actually checked) and conditional 304.
        serialization.clear_workspace_json_cache()
        r200, sql_200 = _capture_sql(engine, lambda p=path: client.get(p))
        assert r200.status_code == 200
        assert r200.headers.get("etag") == etag
        assert r200.json() == first.json()

        r304, sql_304 = _capture_sql(engine, lambda p=path, t=etag: client.get(p, headers={"If-None-Match": t}))
        assert r304.status_code == 304, (name, r304.status_code, r304.text)
        assert r304.content == b""
        assert r304.headers.get("etag") == etag

        # Every 304 must be strictly cheaper in SQL than its full 200 and stay within its deterministic bound.
        assert len(sql_304) < len(sql_200), (name, len(sql_304), len(sql_200), sql_304)
        assert len(sql_304) <= bounds_304[name], (name, len(sql_304), sql_304)

        # No 304 may ever hydrate heavy Workspace JSON blobs.
        assert not _reads_validation_blob(sql_304), (name, sql_304)
        assert not _reads_review_snapshot_blob(sql_304), (name, sql_304)

        if name == "compact":
            assert r200.json()["workspace"]["validation_current"] is True
            assert len(sql_200) <= 18, sql_200
            assert not _reads_validation_blob(sql_200), sql_200
            assert not _reads_review_snapshot_blob(sql_200), sql_200
        elif name in ("part=shifts", "workspaces?limit=50"):
            assert not _reads_validation_blob(sql_200), (name, sql_200)
            assert not _reads_review_snapshot_blob(sql_200), (name, sql_200)
        elif name == "schedule/sessions":
            assert len(r200.json()["shifts"]) >= 1
            for prefix in ("SELECT shifts.", "SELECT publications.", "SELECT date_sets.", "SELECT event_occurrences."):
                assert not any(s.startswith(prefix) for s in sql_304), (prefix, sql_304)


def test_draft_open_reads_invalidate_304_on_relevant_changes(h, monkeypatch):
    # Etc/GMT-2 is UTC+2, so 21:55 UTC is 23:55 local on 2026-10-04; advancing 10 minutes crosses local midnight
    # without expiring the login session.
    freeze_clock(monkeypatch, datetime(2026, 10, 4, 21, 55, tzinfo=timezone.utc))
    draft, pub = restore_scenario(h, "draft_and_published", _seed_draft_and_published)
    client = h.client("coordinator")
    paths = _five_paths(draft["id"])

    def fetch_etags():
        out = {}
        for name, path in paths.items():
            r = client.get(path)
            assert r.status_code == 200, (name, r.status_code)
            out[name] = (r.headers["etag"], r.json())
            r304 = client.get(path, headers={"If-None-Match": out[name][0]})
            assert r304.status_code == 304, name
        return out

    def assert_invalidated(before, names):
        after = {}
        for name in names:
            old_tag, _ = before[name]
            r = client.get(paths[name], headers={"If-None-Match": old_tag})
            assert r.status_code == 200, f"{name} returned stale 304"
            new_tag = r.headers["etag"]
            assert new_tag != old_tag, f"{name} reused stale ETag"
            fresh = client.get(paths[name])
            assert fresh.status_code == 200 and fresh.json() == r.json()
            r304 = client.get(paths[name], headers={"If-None-Match": new_tag})
            assert r304.status_code == 304
            after[name] = (new_tag, r.json())
        return after

    # 1. Shift edit invalidates compact, part=shifts, part=validation, workspaces?limit=50.
    tags = fetch_etags()
    updated = fast_shift(
        h, draft,
        start="2026-10-08T08:00:00+02:00",
        end="2026-10-08T12:00:00+02:00",
        people=[h.seed["people"][0]],
    )["workspace"]
    tags.update(assert_invalidated(tags, ("compact", "part=shifts", "part=validation", "workspaces?limit=50")))
    assert len(tags["part=shifts"][1]["items"]) == 3

    # 2. Rule / policy change bumps org input_revision and invalidates all 5 reads.
    h.policy({"kind": "min_rest", "hours": 14})
    tags.update(assert_invalidated(tags, ("compact", "part=shifts", "part=validation", "workspaces?limit=50", "schedule/sessions")))

    # 3. Automatic validation check update (zero workspace.revision bump) invalidates compact, part=validation, workspaces?limit=50.
    checked = h.command("coordinator", "workspace.validate", {"automatic": True, "reason": "Automatic check after rule change"},
                        updated["id"], updated["revision"], hydrate_validation=False)
    assert checked["workspace"]["revision"] == updated["revision"]
    tags.update(assert_invalidated(tags, ("compact", "part=validation", "workspaces?limit=50")))

    # 4. Person display_name change (org input revision) invalidates schedule/sessions & parts.
    with transaction(h.app.state.engine, write=True) as db:
        person = db.get(m.Person, h.seed["people"][0])
        person.display_name = "Synthetic Updated Person"
    tags.update(assert_invalidated(tags, ("compact", "part=shifts", "part=validation", "workspaces?limit=50", "schedule/sessions")))
    assert tags["schedule/sessions"][1]["people"][h.seed["people"][0]]["display_name"] == "Synthetic Updated Person"

    # 5. Department leave_reason_display change invalidates compact, parts, schedule/sessions.
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed["department_id"])
        dept.leave_reason_display = "details" if dept.leave_reason_display != "details" else "none"
        dept.revision += 1
    tags.update(assert_invalidated(tags, ("compact", "part=shifts", "part=validation", "workspaces?limit=50", "schedule/sessions")))

    # 6. Sibling draft rename invalidates parts and list; published rota rename invalidates schedule/sessions.
    sibling = fast_workspace(h, "Sibling draft", start="2026-10-19", end="2026-10-26")
    with transaction(h.app.state.engine, write=True) as db:
        ws = db.get(m.Workspace, sibling["id"])
        ws.name = "Renamed sibling draft"
        ws.revision += 1
    tags.update(assert_invalidated(tags, ("part=shifts", "part=validation", "workspaces?limit=50")))
    with transaction(h.app.state.engine, write=True) as db:
        pub_ws = db.get(m.Workspace, pub["workspace"]["id"])
        pub_ws.name = "Renamed published week"
        pub_ws.revision += 1
    tags.update(assert_invalidated(tags, ("schedule/sessions",)))
    assert any(src["name"] == "Renamed published week" for src in tags["schedule/sessions"][1]["sources"])

    # 7. Query parameter changes never return a 304 for a previous query's ETag.
    for name, alt_path in (
        ("compact", f"/api/workspaces/{draft['id']}?view=full"),
        ("part=shifts", f"/api/workspaces/{draft['id']}/parts?part=shifts&start=2026-10-05&end=2026-10-07&offset=0"),
        ("part=validation", f"/api/workspaces/{draft['id']}/parts?part=validation&start=2026-10-05&end=2026-10-07&offset=0"),
        ("workspaces?limit=50", "/api/workspaces?limit=1&offset=0"),
        ("schedule/sessions", "/api/schedule/sessions?start=2026-10-05&end=2026-10-09"),
    ):
        r = client.get(alt_path, headers={"If-None-Match": tags[name][0]})
        assert r.status_code == 200, (name, alt_path, r.status_code)
        assert r.headers["etag"] != tags[name][0]

    # 8. Local day rollover (23:55 -> 00:05 local) invalidates day-sensitive ETags cleanly via freeze_clock.
    freeze_clock(monkeypatch, datetime(2026, 10, 4, 22, 5, tzinfo=timezone.utc))
    assert_invalidated(tags, ("compact", "part=shifts", "part=validation", "workspaces?limit=50", "schedule/sessions"))


def test_draft_open_reads_never_return_304_across_users_roles_private_or_orgs(h):
    draft, _ = restore_scenario(h, "draft_and_published", _seed_draft_and_published)
    coord = h.client("coordinator")
    approver = h.client("approver")
    staff = h.client("staff")
    paths = _five_paths(draft["id"])

    coord_etags = {}
    for name, path in paths.items():
        r = coord.get(path)
        assert r.status_code == 200, (name, r.status_code)
        coord_etags[name] = r.headers["etag"]

    # 1. Different authorized user (approver) sending coordinator's ETag must get 200 with own ETag, never 304.
    for name, path in paths.items():
        r = approver.get(path, headers={"If-None-Match": coord_etags[name]})
        assert r.status_code == 200, (name, r.status_code)
        assert r.headers["etag"] != coord_etags[name]

    # 2. Unauthorized user (staff) sending valid coordinator ETag must get 403 on planning reads, never 304.
    for name in ("compact", "part=shifts", "part=validation", "workspaces?limit=50"):
        r = staff.get(paths[name], headers={"If-None-Match": coord_etags[name]})
        assert r.status_code == 403, (name, r.status_code)

    # 3. Private draft: another coordinator sending owner's valid ETag must get 404, never 304.
    private_ws = h.command(
        "coordinator", "workspace.create",
        {"name": "Private draft 4756", "starts_on": "2026-11-02", "ends_on": "2026-11-09",
         "visibility": "private", "purpose": "sandbox"},
        hydrate_validation=False,
    )["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        other_coord = m.Identity(
            issuer="local-development", subject="coord_peer_4756", display_name="Peer Coordinator",
            password_hash=PASSWORDS.hash(TEST_PASSWORD),
        )
        db.add(other_coord)
        db.flush()
        db.add(m.RoleBinding(
            identity_id=other_coord.id, department_id=h.seed["department_id"],
            role="coordinator", starts_on=date(2020, 1, 1),
        ))
    peer_client = h.client("coord_peer_4756")
    for suffix in (
        "?view=compact",
        "/parts?part=shifts&start=2026-11-02&end=2026-11-09&offset=0",
        "/parts?part=validation&start=2026-11-02&end=2026-11-09&offset=0",
    ):
        priv_path = f"/api/workspaces/{private_ws['id']}{suffix}"
        owner_resp = coord.get(priv_path)
        assert owner_resp.status_code == 200
        owner_tag = owner_resp.headers["etag"]
        peer_resp = peer_client.get(priv_path, headers={"If-None-Match": owner_tag})
        assert peer_resp.status_code == 404, (suffix, peer_resp.status_code)

    # 4. Role change invalidates a user's own ETag immediately (never serves stale 304).
    approver_tags = {}
    for name, path in paths.items():
        r = approver.get(path)
        assert r.status_code == 200
        approver_tags[name] = r.headers["etag"]
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(
            identity_id=h.seed["identities"]["approver"], department_id=h.seed["department_id"],
            role="coordinator", starts_on=date(2020, 1, 1),
        ))
    for name, path in paths.items():
        r = approver.get(path, headers={"If-None-Match": approver_tags[name]})
        assert r.status_code == 200, (name, r.status_code)
        assert r.headers["etag"] != approver_tags[name]

    # 5. Revoking all planning roles denies with 403 even with a valid prior ETag.
    with transaction(h.app.state.engine, write=True) as db:
        for binding in db.scalars(select(m.RoleBinding).where(
            m.RoleBinding.identity_id == h.seed["identities"]["approver"]
        )):
            binding.revoked = True
        db.add(m.RoleBinding(
            identity_id=h.seed["identities"]["approver"], department_id=h.seed["department_id"],
            role="staff", starts_on=date(2020, 1, 1),
        ))
    for name in ("compact", "part=shifts", "part=validation", "workspaces?limit=50"):
        r = approver.get(paths[name], headers={"If-None-Match": approver_tags[name]})
        assert r.status_code == 403, (name, r.status_code)

    # 6. Cross-organisation isolation: another organisation's coordinator sending valid ETags
    #    gets 404 on workspace reads and 200 (never 304) with zero foreign records on list/schedule reads.
    with transaction(h.app.state.engine, write=True) as db:
        second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    other_org_coord = h.client(OTHER + "coordinator")
    for name in ("compact", "part=shifts", "part=validation"):
        r = other_org_coord.get(paths[name], headers={"If-None-Match": coord_etags[name]})
        assert r.status_code == 404, (name, r.status_code)
    for name in ("workspaces?limit=50", "schedule/sessions"):
        r = other_org_coord.get(paths[name], headers={"If-None-Match": coord_etags[name]})
        assert r.status_code == 200, (name, r.status_code)
        assert r.headers["etag"] != coord_etags[name]
        assert draft["id"] not in r.text


def test_request_parents_opt_in_rearms_fresh_after_between_read_snapshots(h, monkeypatch):
    from apps.api import auth
    from apps.api.db import RequestDatabase, request_database

    base_at = datetime(2026, 10, 4, 9, 0, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, base_at)
    client = h.client("coordinator")
    assert client.get("/api/me").status_code == 200
    token = client.cookies.get("rota_session")
    assert token

    restarts = 0
    real_between = auth.between_read_snapshots

    def spy_between(db, operation):
        nonlocal restarts
        restarts += 1
        return real_between(db, operation)

    monkeypatch.setattr(auth, "between_read_snapshots", spy_between)

    # 1. Opted-in request: after between_read_snapshots restarts the read snapshot,
    #    _request_parents is re-armed as a fresh dict without carrying stale objects.
    due_at = base_at + timedelta(seconds=65)
    freeze_clock(monkeypatch, due_at)
    req_token = request_database.set(RequestDatabase(
        after_response=lambda *_args, **_kwargs: None,
        activity_at=due_at,
        has_session_cookie=True,
    ))
    try:
        with transaction(h.app.state.engine, snapshot=True) as db:
            stale_marker = object()
            initial_parents = {("stale", "id"): stale_marker}
            db.info["_request_parents"] = initial_parents
            actor = auth.authenticate(db, token, settings=h.app.state.settings)
            assert restarts == 1
            rearmed = db.info.get("_request_parents")
            assert isinstance(rearmed, dict)
            assert rearmed is not initial_parents
            assert ("stale", "id") not in rearmed
            assert (m.Department, actor.department_id) in rearmed
            dept, dept_sql = _capture_sql(h.app.state.engine, lambda: db.get(m.Department, actor.department_id))
            assert dept is rearmed[(m.Department, actor.department_id)]
            assert dept_sql == []
            org = db.get(m.Organisation, actor.organisation_id)
            assert rearmed.get((m.Organisation, actor.organisation_id)) is org
            org_again, org_sql = _capture_sql(h.app.state.engine, lambda: db.get(m.Organisation, actor.organisation_id))
            assert org_again is org
            assert org_sql == []
    finally:
        request_database.reset(req_token)

    # 2. Non-opted-in request: _request_parents stays absent after between_read_snapshots.
    due_at_2 = due_at + timedelta(seconds=65)
    freeze_clock(monkeypatch, due_at_2)
    req_token = request_database.set(RequestDatabase(
        after_response=lambda *_args, **_kwargs: None,
        activity_at=due_at_2,
        has_session_cookie=True,
    ))
    try:
        with transaction(h.app.state.engine, snapshot=True) as db:
            assert "_request_parents" not in db.info
            auth.authenticate(db, token, settings=h.app.state.settings)
            assert restarts == 2
            assert "_request_parents" not in db.info
    finally:
        request_database.reset(req_token)
