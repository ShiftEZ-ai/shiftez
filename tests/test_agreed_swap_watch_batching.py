"""Constant-read agreed swap watching and shared publication reads on continuation (#5108)."""
from datetime import timedelta

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from apps.api.services.job_slots import CHECK_KINDS
from apps.worker import main as worker
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity, swap_automation, transition
from .test_open_offer_continuation import change_published_by_a_person
from .unit_seed import fast_publish, fast_shift, fast_workspace


def _count_sql(engine, fn):
    total = [0]

    def listener(conn, cursor, stmt, params, ctx, executemany):
        total[0] += 1

    event.listen(engine, "before_cursor_execute", listener)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    return result, total[0]


def _seed_agreed_swaps(h, n_swaps, *, auto_prepare=False, days_ahead=10):
    p1, p2, p3 = h.seed["people"][:3]
    if "staff_two" not in h.seed["identities"]:
        identity(h, "staff_two", ["staff"], person=p2)
    swap_automation(h, prepare=auto_prepare, publish=False)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).swap_open_offer_cap = max(200, n_swaps + 10)
    base = m.now().replace(hour=8, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    ws = fast_workspace(
        h,
        start=base.date().isoformat(),
        end=(base.date() + timedelta(days=n_swaps + 5)).isoformat(),
    )
    for i in range(n_swaps):
        day = base + timedelta(days=i // 2)
        hour = 8 + (i % 2) * 4
        ws = fast_shift(
            h, ws, day.replace(hour=hour).isoformat(), day.replace(hour=hour + 3).isoformat(), [p1]
        )["workspace"]
    ws = fast_shift(
        h,
        ws,
        (base + timedelta(days=n_swaps // 2 + 2)).replace(hour=8).isoformat(),
        (base + timedelta(days=n_swaps // 2 + 2)).replace(hour=11).isoformat(),
        [p3],
    )["workspace"]
    pub_id = fast_publish(h, ws)["publication_id"]
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, pub_id)
        shifts = sorted(pub.snapshot["shifts"], key=lambda s: s["start"])
        p1_assigns = [s["participants"][0]["id"] for s in shifts if s["participants"][0]["person_id"] == p1]
        p3_assign = [s["participants"][0]["id"] for s in shifts if s["participants"][0]["person_id"] == p3][0]
    assert len(p1_assigns) == n_swaps
    expires = (m.now() + timedelta(days=min(5, max(1, days_ahead - 1)))).isoformat()
    created = []
    for aid in p1_assigns:
        row = h.command("staff", "swap.offer", {
            "publication_id": pub_id,
            "assignment_id": aid,
            "kind": "give",
            "recipient_person_id": p2,
            "expires_at": expires,
            "reason": "Synthetic agreed swap",
        })["swap"]
        row = transition(h, row, "accept", "staff_two")["swap"]
        created.append(transition(h, row, "confirm")["swap"])
    return pub_id, created, p3_assign, base


@pytest.mark.parametrize("auto_prepare", [False, True], ids=["accepted", "reviewing"])
def test_watch_agreed_swaps_idle_sql_count_is_constant(tmp_path, database_template, auto_prepare):
    """One idle watch_agreed_swaps pass uses the exact same SQL count for 5 swaps as for 20 swaps."""
    from .conftest import sqlite_harness

    counts = {}
    for n in (5, 20):
        sub = tmp_path / f"n_{n}_{auto_prepare}"
        sub.mkdir(parents=True, exist_ok=True)
        gen = sqlite_harness(sub, database_template)
        h = next(gen)
        try:
            _seed_agreed_swaps(h, n, auto_prepare=auto_prepare)
            # Warm steady-state review_currency projections on pass 1 (relevant when auto_prepare=True).
            worker._agreed_swaps_watched.pop(h.app.state.engine, None)
            assert worker.watch_agreed_swaps(h.app.state.engine) == 0
            worker._agreed_swaps_watched.pop(h.app.state.engine, None)
            changed, sql = _count_sql(h.app.state.engine, lambda: worker.watch_agreed_swaps(h.app.state.engine))
            assert changed == 0
            counts[n] = sql
        finally:
            next(gen, None)
    assert counts[20] == counts[5], f"Expected constant SQL reads across N=5 vs N=20, got {counts}"


def test_watch_agreed_swaps_parity_across_action_paths_and_org_isolation(h, monkeypatch):
    """Mixed batch: idle, reminder due, expired, unavailable participant, and second-org isolation."""
    monkeypatch.setattr(worker, "prune_security_state", lambda _engine, **_settings: 0)
    p1, p2, p3 = h.seed["people"][:3]
    if "staff_two" not in h.seed["identities"]:
        identity(h, "staff_two", ["staff"], person=p2)
    if "staff_three" not in h.seed["identities"]:
        identity(h, "staff_three", ["staff"], person=p3)
    swap_automation(h, prepare=False, publish=False)
    start_clock = m.now().replace(hour=8, minute=0, second=0, microsecond=0)
    # Four staggered duties: day+2 (will expire), day+3 (will be reminded), day+10 (idle), day+12 (unavailable).
    offsets = (2, 3, 10, 12)
    ws = fast_workspace(
        h,
        start=start_clock.date().isoformat(),
        end=(start_clock.date() + timedelta(days=15)).isoformat(),
    )
    for d in offsets:
        day = start_clock + timedelta(days=d)
        ws = fast_shift(h, ws, day.replace(hour=8).isoformat(), day.replace(hour=11).isoformat(), [p1])["workspace"]
    pub_id = fast_publish(h, ws)["publication_id"]
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, pub_id)
        assigns = [s["participants"][0]["id"] for s in sorted(pub.snapshot["shifts"], key=lambda s: s["start"])]
    expires = (m.now() + timedelta(hours=18)).isoformat()
    created = []
    for idx, aid in enumerate(assigns):
        recip_person, recip_role = (p3, "staff_three") if idx == 3 else (p2, "staff_two")
        row = h.command("staff", "swap.offer", {
            "publication_id": pub_id,
            "assignment_id": aid,
            "kind": "give",
            "recipient_person_id": recip_person,
            "expires_at": expires,
            "reason": "Synthetic mixed watcher swap",
        })["swap"]
        row = transition(h, row, "accept", recip_role)["swap"]
        created.append(transition(h, row, "confirm")["swap"])
    s_expire, s_remind, s_idle, s_unavail = [row["id"] for row in created]

    # Add a second isolated organisation with no swaps; configure cover_alert_lead_hours=[24]; disable staff_three.
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name="Other Synthetic Org", timezone="UTC")
        db.add(other_org)
        db.flush()
        db.add(m.Department(organisation_id=other_org.id, name="Other Dept"))
        db.get(m.Department, h.seed["department_id"]).cover_alert_lead_hours = [24]
        db.get(m.Identity, h.seed["identities"]["staff_three"]).disabled = True

    # Advance clock to day+2 at 09:00 (1h after s_expire started, 23h before s_remind starts, 8d before s_idle).
    freeze_clock(monkeypatch, lambda: start_clock + timedelta(days=2, hours=1))
    worker._agreed_swaps_watched.pop(h.app.state.engine, None)
    changed = worker.watch_agreed_swaps(h.app.state.engine)
    assert changed == 3  # remind + expire + unavailable; idle untouched

    with transaction(h.app.state.engine) as db:
        assert db.get(m.SwapRequest, s_idle).status == "accepted"
        assert db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == f"swap:{s_idle}:approval_due")) is None
        assert db.get(m.SwapRequest, s_remind).status == "accepted"
        assert db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == f"swap:{s_remind}:approval_due")) is not None
        assert db.scalar(select(m.SwapEvent.id).where(
            m.SwapEvent.swap_id == s_expire, m.SwapEvent.action == "expired")) is not None
        assert db.get(m.SwapRequest, s_unavail).status == "withdrawn"
        assert db.scalar(select(m.SwapEvent.id).where(
            m.SwapEvent.swap_id == s_unavail, m.SwapEvent.action == "ended")) is not None

    # Second pass: nothing left to do (reminder already sent, expired/unavailable settled, idle still ahead).
    worker._agreed_swaps_watched.pop(h.app.state.engine, None)
    assert worker.watch_agreed_swaps(h.app.state.engine) == 0


def test_post_publication_continuation_reuses_eligibility_base_and_invalidates_on_input_change(h, monkeypatch):
    """Continuing multiple agreed swaps on the same published rota builds Eligibility base once and invalidates on input change."""
    pub_id, created, p3_assign, _base = _seed_agreed_swaps(h, 6, auto_prepare=False)
    latest = change_published_by_a_person(h, pub_id, p3_assign, person_id=h.seed["people"][0])

    swaps._ELIGIBILITY_BASE_CACHE.clear()
    builds = [0]
    orig_build = swaps.Eligibility._build_base

    @staticmethod
    def counted_build(db, publication, *, absences):
        builds[0] += 1
        return orig_build(db, publication, absences=absences)

    monkeypatch.setattr(swaps.Eligibility, "_build_base", counted_build)

    jobs = 0
    while worker.process_one(h.app.state.engine, settings=h.settings, solver_workers=1, kinds=CHECK_KINDS):
        jobs += 1
    assert jobs == 6
    assert builds[0] == 1, f"Expected 1 Eligibility base build for 6 swaps on same publication, got {builds[0]}"

    with transaction(h.app.state.engine) as db:
        reopened = list(db.scalars(select(m.SwapRequest).where(
            m.SwapRequest.publication_id == latest, m.SwapRequest.status == "accepted")))
        assert len(reopened) == 6
        statuses = list(db.scalars(select(m.Job.status).where(m.Job.kind == "swap_audience")))
        assert statuses == ["succeeded"] * 6

    # Ordinary single-swap Eligibility lookups (e.g. /api/swaps/options) never reuse the agreed-continuation cache.
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, latest)
        swaps.Eligibility(db, pub)
    assert builds[0] == 2

    # Explicit reuse_base=True hits the cached publication base before any input change.
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, latest)
        swaps.Eligibility(db, pub, reuse_base=True)
    assert builds[0] == 2

    # Mutating organisation input_revision must invalidate the cached Eligibility base.
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed["organisation_id"])
        org.input_revision = (org.input_revision or 0) + 1
    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, latest)
        swaps.Eligibility(db, pub, reuse_base=True)
    assert builds[0] == 3
