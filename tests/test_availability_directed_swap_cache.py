"""Directed swap status caching in availability.list_all: exact parity, tenant isolation, and O(1) SQL reads."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import swaps
from apps.api.services.event_defaults import seed_department
from apps.api.services.leave_types import seed as seed_leave_types
from apps.api.services.scoring_defaults import seed as seed_scoring_defaults
from apps.api.settings import new_department_session_limits
from apps.api.snapshots import domain_snapshot, snapshot_hash
from packages.domain.validation import evaluate
from .governance_support import identity
from .test_staff_swaps import fixed_clock, ordered_clock  # noqa: F401

BOTH_DATABASES = pytest.mark.parametrize(
    "h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True
)


def _publish_duties(db, *, department_id, created_by, assignment_type_id,
                    location_id, service_id, starts_on, ends_on, pairs, sequence=1,
                    current=True, archived_at=None, effective_until=None, template_validation=None):
    """Create a published rota with one shift/assignment per (person_id, day_offset) pair."""
    workspace = m.Workspace(
        id=m.uid(),
        department_id=department_id,
        name=f"Synthetic Rota {starts_on.isoformat()} #{sequence}",
        starts_on=starts_on,
        ends_on=ends_on,
        status="draft",
        created_by=created_by,
        last_edited_by=created_by,
    )
    db.add(workspace)
    db.flush()
    assignment_type = db.get(m.AssignmentType, assignment_type_id)
    type_snapshot = {
        "id": assignment_type.id,
        "short_code": assignment_type.short_code,
        "name": assignment_type.name,
        "revision": assignment_type.revision,
        "definition": assignment_type.definition,
    }
    assignments = []
    for person_id, day_offset in pairs:
        day = starts_on + timedelta(days=day_offset)
        start = datetime(day.year, day.month, day.day, 8, 0, tzinfo=timezone.utc)
        end = datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc)
        shift = m.Shift(
            id=m.uid(),
            workspace_id=workspace.id,
            assignment_type_id=assignment_type.id,
            type_revision=assignment_type.revision,
            type_snapshot=type_snapshot,
            location_id=location_id,
            start=start,
            end=end,
        )
        db.add(shift)
        db.flush()
        db.add(m.ShiftService(shift_id=shift.id, service_id=service_id))
        assignment = m.Assignment(
            id=m.uid(),
            shift_id=shift.id,
            person_id=person_id,
            start=start,
            end=end,
        )
        db.add(assignment)
        assignments.append(assignment)
    db.flush()
    if template_validation is not None:
        snapshot = {"shifts": [], "people": {}, "locations": {}}
        validation = template_validation
    else:
        snapshot = domain_snapshot(db, workspace, include_fairness=False)
        validation = evaluate(snapshot)
    workspace.status = "published"
    workspace.archived_at = archived_at
    publication = m.Publication(
        id=m.uid(),
        workspace_id=workspace.id,
        department_id=department_id,
        sequence=sequence,
        starts_on=starts_on,
        ends_on=ends_on,
        current=current,
        effective_until=effective_until,
        published_by=created_by,
        snapshot=snapshot,
        validation=validation,
        fingerprint=snapshot_hash(snapshot),
    )
    db.add(publication)
    db.flush()
    for pid in {pid for pid, _ in pairs}:
        db.add(m.PublicationPerson(
            publication_id=publication.id,
            person_id=pid,
        ))
    db.flush()
    return workspace, publication, assignments


def _insert_swap(db, *, department_id, publication_id, proposer_id,
                 proposer_person_id, recipient_id, recipient_person_id, first_assignment_id,
                 second_assignment_id=None, status="offered", expires_at=None, reason="Synthetic swap",
                 waits_for_approval=False):
    row = m.SwapRequest(
        id=m.uid(),
        department_id=department_id,
        kind="give" if second_assignment_id is None else "exchange",
        open_offer=False,
        publication_id=publication_id,
        proposer_id=proposer_id,
        proposer_person_id=proposer_person_id,
        recipient_id=recipient_id,
        recipient_person_id=recipient_person_id,
        first_assignment_id=first_assignment_id,
        second_assignment_id=second_assignment_id,
        expires_at=expires_at or (m.now() + timedelta(days=2)),
        status=status,
        reason=reason,
    )
    db.add(row)
    db.flush()
    db.add(m.SwapEvent(
        id=m.uid(),
        swap_id=row.id,
        actor_id=proposer_id,
        action="offered",
        pair_hash="synthetic",
        reason=reason,
        detail={"waits_for_approval": True} if waits_for_approval else None,
    ))
    db.flush()
    return row


@contextmanager
def _capture_selects(engine):
    statements = []

    def before(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before)


@BOTH_DATABASES
def test_availability_directed_swap_cache_exact_parity_across_states_and_tenants(h, monkeypatch):
    """Cached directed swap status matches uncached effective_status across every swap state and isolates tenants."""
    staff_two = identity(h, "staff_two", ["staff"], h.seed["people"][1])
    revoked_staff = identity(h, "revoked_staff", ["staff"], h.seed["people"][2])
    org_id = h.seed["organisation_id"]
    dept_id = h.seed["department_id"]
    coord_id = h.seed["identities"]["coordinator"]
    staff_id = h.seed["identities"]["staff"]
    p0, p1, p2 = h.seed["people"][:3]
    atype_id = h.seed["type"]
    loc_id = h.seed["locations"][0]
    svc_id = h.seed["services"][0]

    expected_states = {}
    with transaction(h.app.state.engine, write=True) as db:
        # 1. Current publication: pending (offered), counteroffered, accepted, waiting-past-expiry accepted,
        #    reviewing, expired, declined (rejected), withdrawn, published, and access_revoked.
        _, pub_live, live_asg = _publish_duties(
            db, department_id=dept_id, created_by=coord_id,
            assignment_type_id=atype_id, location_id=loc_id, service_id=svc_id,
            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 25),
            pairs=[(p0, d) for d in range(10)] + [(p1, 12), (p2, 13)],
            sequence=1,
        )
        # 2. Archived rota publication -> stale.
        _, pub_archived, arch_asg = _publish_duties(
            db, department_id=dept_id, created_by=coord_id,
            assignment_type_id=atype_id, location_id=loc_id, service_id=svc_id,
            starts_on=date(2026, 11, 1), ends_on=date(2026, 11, 15),
            pairs=[(p0, 0)], sequence=2, archived_at=m.now(),
        )
        # 3. Replaced publication (current=False) -> stale.
        _, pub_replaced, repl_asg = _publish_duties(
            db, department_id=dept_id, created_by=coord_id,
            assignment_type_id=atype_id, location_id=loc_id, service_id=svc_id,
            starts_on=date(2026, 11, 16), ends_on=date(2026, 11, 30),
            pairs=[(p0, 0)], sequence=3, current=False,
        )
        # 4. Partly replaced publication (effective_until before duty day) -> stale.
        _, pub_partly, partly_asg = _publish_duties(
            db, department_id=dept_id, created_by=coord_id,
            assignment_type_id=atype_id, location_id=loc_id, service_id=svc_id,
            starts_on=date(2026, 12, 1), ends_on=date(2026, 12, 15),
            pairs=[(p0, 5)], sequence=4, current=True, effective_until=date(2026, 12, 4),
        )

        # Disable revoked_staff so its open swap evaluates to access_revoked.
        db.get(m.Identity, revoked_staff).disabled = True

        cases = [
            ("pending", pub_live.id, staff_id, p0, staff_two, p1, live_asg[0].id, None, "offered",
             m.now() + timedelta(days=2), False, "offered"),
            ("counteroffered", pub_live.id, staff_id, p0, staff_two, p1, live_asg[1].id, live_asg[10].id, "counteroffered",
             m.now() + timedelta(days=2), False, "counteroffered"),
            ("accepted", pub_live.id, staff_id, p0, staff_two, p1, live_asg[2].id, None, "accepted",
             m.now() + timedelta(days=2), False, "accepted"),
            ("accepted_waits_past_expiry", pub_live.id, staff_id, p0, staff_two, p1, live_asg[3].id, None, "accepted",
             m.now() - timedelta(hours=1), True, "accepted"),
            ("reviewing", pub_live.id, staff_id, p0, staff_two, p1, live_asg[4].id, None, "reviewing",
             m.now() + timedelta(days=2), False, "reviewing"),
            ("expired", pub_live.id, staff_id, p0, staff_two, p1, live_asg[5].id, None, "offered",
             m.now() - timedelta(hours=1), False, "expired"),
            ("declined", pub_live.id, staff_id, p0, staff_two, p1, live_asg[6].id, None, "rejected",
             m.now() + timedelta(days=2), False, "rejected"),
            ("withdrawn", pub_live.id, staff_id, p0, staff_two, p1, live_asg[7].id, None, "withdrawn",
             m.now() + timedelta(days=2), False, "withdrawn"),
            ("published", pub_live.id, staff_id, p0, staff_two, p1, live_asg[8].id, None, "published",
             m.now() + timedelta(days=2), False, "published"),
            ("access_revoked", pub_live.id, revoked_staff, p2, staff_two, p1, live_asg[11].id, None, "offered",
             m.now() + timedelta(days=2), False, "access_revoked"),
            ("archived_rota", pub_archived.id, staff_id, p0, staff_two, p1, arch_asg[0].id, None, "offered",
             m.now() + timedelta(days=2), False, "stale"),
            ("replaced_pub", pub_replaced.id, staff_id, p0, staff_two, p1, repl_asg[0].id, None, "offered",
             m.now() + timedelta(days=2), False, "stale"),
            ("partly_replaced_pub", pub_partly.id, staff_id, p0, staff_two, p1, partly_asg[0].id, None, "offered",
             m.now() + timedelta(days=2), False, "stale"),
        ]
        for label, pub_id, prop_id, prop_pid, rec_id, rec_pid, first_id, second_id, status, exp, waits, want in cases:
            row = _insert_swap(
                db, department_id=dept_id, publication_id=pub_id,
                proposer_id=prop_id, proposer_person_id=prop_pid, recipient_id=rec_id,
                recipient_person_id=rec_pid, first_assignment_id=first_id,
                second_assignment_id=second_id, status=status, expires_at=exp,
                reason=f"Synthetic {label}", waits_for_approval=waits,
            )
            expected_states[row.id] = want

        # Cross-department swap inside the same organisation: must never appear in dept_id's list.
        other_dept = m.Department(
            id=m.uid(), organisation_id=org_id, name="Synthetic Other Dept",
            **new_department_session_limits(),
        )
        db.add(other_dept)
        db.flush()
        seed_department(db, other_dept)
        seed_leave_types(db, other_dept.id)
        seed_scoring_defaults(db, other_dept.id)
        other_cat = m.Category(id=m.uid(), department_id=other_dept.id, name="Other Cat", starts_on=date(2020, 1, 1), active=True)
        other_lt = m.LocationType(id=m.uid(), department_id=other_dept.id, name="Other LT", starts_on=date(2020, 1, 1), active=True)
        db.add_all([other_cat, other_lt])
        db.flush()
        db.add(m.Membership(id=m.uid(), department_id=other_dept.id, person_id=p0, category_id=other_cat.id, starts_on=date(2020, 1, 1)))
        other_loc = m.Location(id=m.uid(), department_id=other_dept.id, location_type_id=other_lt.id, name="Other Loc", starts_on=date(2020, 1, 1), active=True)
        other_svc = m.Service(id=m.uid(), department_id=other_dept.id, name="Other Svc", starts_on=date(2020, 1, 1), active=True)
        other_type = m.AssignmentType(
            id=m.uid(), department_id=other_dept.id,
            short_code="OTH", name="Other Duty",
            starts_on=date(2020, 1, 1), active=True,
            definition=db.get(m.AssignmentType, atype_id).definition,
        )
        db.add_all([other_loc, other_svc, other_type])
        db.flush()
        _, pub_other_dept, other_dept_asg = _publish_duties(
            db, department_id=other_dept.id, created_by=coord_id,
            assignment_type_id=other_type.id, location_id=other_loc.id, service_id=other_svc.id,
            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
            pairs=[(p0, 0)], sequence=1, template_validation=pub_live.validation,
        )
        other_dept_swap = _insert_swap(
            db, department_id=other_dept.id, publication_id=pub_other_dept.id,
            proposer_id=staff_id, proposer_person_id=p0, recipient_id=staff_two, recipient_person_id=p1,
            first_assignment_id=other_dept_asg[0].id, status="offered", reason="Other dept secret",
        )

        # Cross-organisation swap: must never appear in dept_id's list.
        other_org = m.Organisation(id=m.uid(), name="Synthetic Other Org", timezone="UTC")
        db.add(other_org)
        db.flush()
        bind_organisation(db, other_org.id)
        other_org_dept = m.Department(
            id=m.uid(), organisation_id=other_org.id, name="Other Org Dept",
            **new_department_session_limits(),
        )
        db.add(other_org_dept)
        db.flush()
        seed_department(db, other_org_dept)
        seed_leave_types(db, other_org_dept.id)
        seed_scoring_defaults(db, other_org_dept.id)
        op0 = m.Person(id=m.uid(), organisation_id=other_org.id, display_name="Other Org Staff 1")
        op1 = m.Person(id=m.uid(), organisation_id=other_org.id, display_name="Other Org Staff 2")
        db.add_all([op0, op1])
        db.flush()
        oi0 = m.Identity(id=m.uid(), issuer="local-development", subject=op0.id, person_id=op0.id, display_name=op0.display_name)
        oi1 = m.Identity(id=m.uid(), issuer="local-development", subject=op1.id, person_id=op1.id, display_name=op1.display_name)
        db.add_all([oi0, oi1])
        db.flush()
        db.add_all([
            m.RoleBinding(identity_id=oi0.id, department_id=other_org_dept.id, role="staff", starts_on=date(2020, 1, 1)),
            m.RoleBinding(identity_id=oi1.id, department_id=other_org_dept.id, role="staff", starts_on=date(2020, 1, 1)),
        ])
        oo_cat = m.Category(id=m.uid(), department_id=other_org_dept.id, name="OO Cat", starts_on=date(2020, 1, 1), active=True)
        oo_lt = m.LocationType(id=m.uid(), department_id=other_org_dept.id, name="OO LT", starts_on=date(2020, 1, 1), active=True)
        db.add_all([oo_cat, oo_lt])
        db.flush()
        db.add(m.Membership(id=m.uid(), department_id=other_org_dept.id, person_id=op0.id, category_id=oo_cat.id, starts_on=date(2020, 1, 1)))
        oo_loc = m.Location(id=m.uid(), department_id=other_org_dept.id, location_type_id=oo_lt.id, name="OO Loc", starts_on=date(2020, 1, 1), active=True)
        oo_svc = m.Service(id=m.uid(), department_id=other_org_dept.id, name="OO Svc", starts_on=date(2020, 1, 1), active=True)
        oo_type = m.AssignmentType(
            id=m.uid(), department_id=other_org_dept.id,
            short_code="OO", name="OO Duty",
            starts_on=date(2020, 1, 1), active=True,
            definition=db.get(m.AssignmentType, atype_id).definition,
        )
        db.add_all([oo_loc, oo_svc, oo_type])
        db.flush()
        _, pub_other_org, other_org_asg = _publish_duties(
            db, department_id=other_org_dept.id, created_by=oi0.id,
            assignment_type_id=oo_type.id, location_id=oo_loc.id, service_id=oo_svc.id,
            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
            pairs=[(op0.id, 0)], sequence=1, template_validation=pub_live.validation,
        )
        other_org_swap = _insert_swap(
            db, department_id=other_org_dept.id, publication_id=pub_other_org.id,
            proposer_id=oi0.id, proposer_person_id=op0.id, recipient_id=oi1.id, recipient_person_id=op1.id,
            first_assignment_id=other_org_asg[0].id, status="offered", reason="Other org secret",
        )
        leaked_ids = {other_dept_swap.id, other_org_swap.id}

    # Cached response (production path) for both coordinator and staff views.
    cached_coord = h.get("coordinator", "/api/requests/all?types=swap&limit=50")
    cached_staff = h.get("staff", "/api/requests/all?types=swap&limit=50")

    # Verify every expected swap state and strict cross-org / cross-dept isolation.
    coord_by_id = {item["id"]: item for item in cached_coord["items"]}
    assert set(coord_by_id) == set(expected_states)
    assert not (set(coord_by_id) & leaked_ids)
    for swap_id, want in expected_states.items():
        assert coord_by_id[swap_id]["effective_status"] == want

    # Uncached reference response: force swaps.effective_status to ignore any passed cache.
    original_effective_status = swaps.effective_status
    monkeypatch.setattr(swaps, "effective_status", lambda db, row, cache=None: original_effective_status(db, row, None))
    uncached_coord = h.get("coordinator", "/api/requests/all?types=swap&limit=50")
    uncached_staff = h.get("staff", "/api/requests/all?types=swap&limit=50")

    assert cached_coord == uncached_coord
    assert cached_staff == uncached_staff


@BOTH_DATABASES
def test_availability_directed_swap_sql_count_stays_bounded_as_open_swaps_grow(h):
    """SQL query count for /api/requests/all stays O(1) as open directed swaps scale from 2 to 10."""
    staff_two = identity(h, "staff_two", ["staff"], h.seed["people"][1])
    org_id = h.seed["organisation_id"]
    dept_id = h.seed["department_id"]
    coord_id = h.seed["identities"]["coordinator"]
    staff_id = h.seed["identities"]["staff"]
    p0, p1 = h.seed["people"][:2]
    atype_id = h.seed["type"]
    loc_id = h.seed["locations"][0]
    svc_id = h.seed["services"][0]

    # Pre-warm auth session so session lookup/creation is identical across measurements.
    h.get("coordinator", "/api/requests/all?types=swap&limit=50")

    with transaction(h.app.state.engine, write=True) as db:
        pubs_and_assignments = []
        for idx in range(10):
            start = date(2026, 10, 4) + timedelta(days=idx * 7)
            _, pub, asgs = _publish_duties(
                db, department_id=dept_id, created_by=coord_id,
                assignment_type_id=atype_id, location_id=loc_id, service_id=svc_id,
                starts_on=start, ends_on=start + timedelta(days=6),
                pairs=[(p0, 0)], sequence=idx + 1,
                current=(idx % 3 != 0),
                archived_at=(m.now() if idx % 3 == 1 else None),
            )
            pubs_and_assignments.append((pub.id, asgs[0].id))

        for pub_id, asg_id in pubs_and_assignments[:2]:
            _insert_swap(
                db, department_id=dept_id, publication_id=pub_id,
                proposer_id=staff_id, proposer_person_id=p0, recipient_id=staff_two,
                recipient_person_id=p1, first_assignment_id=asg_id, status="offered",
            )

    with _capture_selects(h.app.state.engine) as selects_2:
        page_2 = h.get("coordinator", "/api/requests/all?types=swap&limit=50")
    assert len(page_2["items"]) == 2

    with transaction(h.app.state.engine, write=True) as db:
        for pub_id, asg_id in pubs_and_assignments[2:]:
            _insert_swap(
                db, department_id=dept_id, publication_id=pub_id,
                proposer_id=staff_id, proposer_person_id=p0, recipient_id=staff_two,
                recipient_person_id=p1, first_assignment_id=asg_id, status="offered",
            )

    with _capture_selects(h.app.state.engine) as selects_10:
        page_10 = h.get("coordinator", "/api/requests/all?types=swap&limit=50")
    assert len(page_10["items"]) == 10

    # Zero N+1 growth: scaling from 2 to 10 open directed swaps across distinct publications/rotas
    # executes the exact same number of SELECT statements.
    assert len(selects_10) == len(selects_2), (
        f"Expected O(1) SQL reads (2 swaps: {len(selects_2)}, 10 swaps: {len(selects_10)})"
    )
    # Directed swap status checks must not load full publication snapshots or validation blobs.
    for statement in selects_10:
        assert "publications.snapshot" not in statement, statement
        assert "publications.validation" not in statement, statement
