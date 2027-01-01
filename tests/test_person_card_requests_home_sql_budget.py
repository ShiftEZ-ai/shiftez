"""SQL-count budgets and response/role/disclosure parity for Person Card, Requests, and Home."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import event

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services import availability, home, person_availability, person_card, person_workload, policies
from .clock_support import freeze_clock


def _count_selects(engine, fn):
    selects = 0

    def before(_c, _cur, stmt, *_a):
        nonlocal selects
        if stmt.lstrip().upper().startswith("SELECT"):
            selects += 1

    event.listen(engine, "before_cursor_execute", before)
    try:
        return fn(), selects
    finally:
        event.remove(engine, "before_cursor_execute", before)


def _seed_rich_department(h):
    ws = h.workspace(name="October published", start="2026-10-11", end="2026-10-25")
    ws = h.shift(ws, start="2026-10-12T08:00:00+02:00", end="2026-10-12T16:00:00+02:00",
                 people=[h.seed["people"][0], h.seed["people"][1]])["workspace"]
    ws = h.shift(ws, start="2026-10-14T08:00:00+02:00", end="2026-10-14T16:00:00+02:00",
                 people=[h.seed["people"][0]])["workspace"]
    pub_id = h.publish(ws)["publication_id"]
    draft = h.workspace(name="November draft", start="2026-11-01", end="2026-12-01")
    h.shift(draft, start="2026-11-02T08:00:00+02:00", end="2026-11-02T14:00:00+02:00", people=[h.seed["people"][0]])
    dept_id, people = h.seed["department_id"], h.seed["people"]
    staff_id, coord_id = h.seed["identities"]["staff"], h.seed["identities"]["coordinator"]
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([
            m.RequestRecord(department_id=dept_id, person_id=people[0], kind="leave",
                            start=datetime(2026, 10, 15, 8, tzinfo=timezone.utc), end=datetime(2026, 10, 16, 18, tzinfo=timezone.utc),
                            status="submitted", private_reason="Synthetic private leave note", created_by=staff_id),
            m.RequestRecord(department_id=dept_id, person_id=people[1], kind="leave",
                            start=datetime(2026, 10, 18, 8, tzinfo=timezone.utc), end=datetime(2026, 10, 19, 18, tzinfo=timezone.utc),
                            status="approved", private_reason="Approved synthetic leave", created_by=staff_id,
                            decided_by=coord_id, decided_at=datetime(2026, 10, 10, 10, tzinfo=timezone.utc)),
            m.AvailabilityPattern(department_id=dept_id, person_id=people[0], weekdays=[1], start_time="08:00", end_time="12:00",
                                  starts_on=date(2026, 10, 1), ends_on=date(2026, 12, 31), status="proposed",
                                  note="Synthetic clinic", created_by=staff_id),
            m.StaffWish(department_id=dept_id, person_id=people[0], kind="prefer_off", points=1,
                        first_day=date(2026, 10, 20), last_day=date(2026, 10, 20), status="open", created_by=staff_id),
        ])
        asgn = db.query(m.Assignment).join(m.Shift).filter(m.Shift.workspace_id == ws["id"]).first()
        db.add(m.SwapRequest(department_id=dept_id, publication_id=pub_id, kind="give", open_offer=True,
                             proposer_id=staff_id, proposer_person_id=asgn.person_id, first_assignment_id=asgn.id,
                             status="offered", expires_at=datetime(2026, 10, 20, 12, tzinfo=timezone.utc), reason="Synthetic swap offer"))


def test_person_card_requests_and_home_sql_budgets_and_parity(h, monkeypatch):
    now, day = datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc), date(2026, 10, 12)
    freeze_clock(monkeypatch, now)
    _seed_rich_department(h)
    coord = h.client("coordinator")
    token, pid = coord.cookies["rota_session"], h.seed["people"][0]

    # 1. Person Card: warm HTTP, 304 ETag, direct SQL budget, standalone parity, and staff role scoping.
    assert coord.get(f"/api/people/{pid}/card").status_code == 200
    card_resp, card_http_selects = _count_selects(h.app.state.engine, lambda: coord.get(f"/api/people/{pid}/card"))
    assert card_resp.status_code == 200 and len(card_resp.json()["today"]) == 1 and len(card_resp.json()["coming_up"]) >= 1
    assert card_http_selects <= 18, f"warm Person Card HTTP used {card_http_selects} SELECTs"
    resp304, tag_selects = _count_selects(
        h.app.state.engine, lambda: coord.get(f"/api/people/{pid}/card", headers={"If-None-Match": card_resp.headers["etag"]}))
    assert resp304.status_code == 304 and tag_selects <= 6, f"Person Card 304 ETag used {tag_selects} SELECTs"

    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, token, settings=h.settings)
        card, card_selects = _count_selects(h.app.state.engine, lambda: person_card.read(db, actor, pid))
        assert card_selects <= 14, f"direct person_card.read used {card_selects} SELECTs"
        assert card["workload"] == person_workload.read(db, actor, pid, on=day)
        assert card["rules"] == policies.rules_for_person(db, actor, pid, day)["rules"]
        assert card["availability"] == person_availability.list_availability(db, actor, pid, day, day + timedelta(days=366))

        # 2. Requests unified/list: ETag, all, stage-filtered, for_me SQL budgets + stage & leave-disclosure parity.
        _, req_etag_selects = _count_selects(h.app.state.engine, lambda: availability.requests_etag(db, actor, "all"))
        assert req_etag_selects <= 2, f"requests_etag used {req_etag_selects} SELECTs"
        all_res, all_selects = _count_selects(h.app.state.engine, lambda: availability.list_all(db, actor))
        assert all_selects <= 18, f"direct list_all used {all_selects} SELECTs"
        waiting_res, waiting_selects = _count_selects(h.app.state.engine, lambda: availability.list_all(db, actor, stages=("waiting",)))
        assert waiting_selects <= 18, f"filtered list_all used {waiting_selects} SELECTs"
        for_me_res, for_me_selects = _count_selects(h.app.state.engine, lambda: availability.list_all(db, actor, for_me=True))
        assert for_me_selects <= 10, f"for_me list_all used {for_me_selects} SELECTs"
        assert all_res["counts"]["stages"] == waiting_res["counts"]["stages"]
        assert sum(all_res["counts"]["stages"].values()) == all_res["total"]
        assert all_res["counts"]["to_decide"] == for_me_res["total"]
        leave_items = [i for i in all_res["items"] if i["source"] == "request" and i.get("kind") == "leave"]
        assert any("Synthetic private leave note" in str(i) for i in leave_items)
        auditor = authenticate(db, h.client("auditor").cookies["rota_session"], settings=h.settings)
        assert all("Synthetic private leave note" not in str(i) for i in availability.list_all(db, auditor)["items"])

        # 3. Home: uncached direct SQL budget + attention parity.
        uncached, uncached_selects = _count_selects(
            h.app.state.engine, lambda: home._home_uncached(db, actor, max_days=366, now=now,
                has_pending_acknowledgements=False, failed_notifications=0))
        assert uncached_selects <= 18, f"_home_uncached used {uncached_selects} SELECTs"
        assert uncached["rotas"] >= 2 and {"patterns", "unchecked"} <= {item["key"] for item in uncached["attention"]}

    assert coord.get("/api/home").status_code == 200
    warm_home, warm_home_selects = _count_selects(h.app.state.engine, lambda: coord.get("/api/home"))
    assert warm_home.status_code == 200 and warm_home_selects <= 10, f"warm /api/home used {warm_home_selects} SELECTs"
    for role in ("admin", "approver", "staff"):
        r = h.client(role).get("/api/home")
        assert r.status_code == 200 and {"attention", "rotas", "review_rotas", "my_requests", "recent_changes"} <= r.json().keys()
        if role == "approver":
            assert "requests" in {item["key"] for item in r.json()["attention"]}
    staff_client = h.client("staff")
    if (me_pid := staff_client.get("/api/me").json().get("person_id")):
        own_card = staff_client.get(f"/api/people/{me_pid}/card")
        assert own_card.status_code == 200 and "rules" not in own_card.json()["permitted_sections"]


def test_person_card_categorys_contract_and_live_rank_update(h, monkeypatch):
    """Person Card keeps the canonical `person.categorys` key and refreshes on new rank memberships across reader paths."""
    freeze_clock(monkeypatch, datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc))
    target = h.seed["people"][0]
    coord, staff = h.client("coordinator"), h.client("staff")
    # Ensure `staff` exercises the colleague (non-workload / `current_people`) path too.
    colleague = next((pid for pid in h.seed["people"] if pid != staff.get("/api/me").json().get("person_id")), target)

    # Both coordinator (shared dept_data fast path) and staff colleague (`current_people` path) return `categorys`, not `categories`.
    before_coord = coord.get(f"/api/people/{colleague}/card?partial=true")
    before_staff = staff.get(f"/api/people/{colleague}/card?partial=true")
    assert before_coord.status_code == 200 and before_staff.status_code == 200
    for resp in (before_coord, before_staff):
        person = resp.json()["person"]
        assert "categorys" in person and "categories" not in person
        assert isinstance(person["categorys"], list)

    # Adding a new rank and membership invalidates the ETag and exposes the new rank in `person.categorys`.
    rank_id = h.configure("categories", {"name": "Synthetic new rank", "starts_on": "2020-01-01"})["record"]["id"]
    h.command("coordinator", "membership.create", {"person_id": colleague, "starts_on": "2020-01-01", "category_id": rank_id})

    for client, before in ((coord, before_coord), (staff, before_staff)):
        after = client.get(f"/api/people/{colleague}/card?partial=true", headers={"If-None-Match": before.headers["etag"]})
        assert after.status_code == 200
        assert after.headers["etag"] != before.headers["etag"]
        person = after.json()["person"]
        assert "categorys" in person and "categories" not in person
        assert {"id": rank_id, "name": "Synthetic new rank"} in person["categorys"]
