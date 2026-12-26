"""Safe colleague cover reservations.

The service deliberately keeps the reserve and the rota change separate.  A colleague can
reserve exactly once after a live eligibility check, while the normal approver and publish
checks remain the authority for changing the published rota.
"""
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import department_roles, require_role
from apps.api.errors import require
from apps.api.serialization import record
from packages.domain.time import aware

from . import swaps
from .common import outbox


def _publication(db, actor, publication_id):
    row = db.scalar(select(m.Publication).where(
        m.Publication.id == publication_id, m.Publication.department_id == actor.department_id))
    require(row is not None and row.current, "NOT_FOUND", "Published rota not found", 404)
    return row


def _assignment(publication, assignment_id):
    for shift in (publication.snapshot or {}).get("shifts", ()):
        for participant in shift.get("participants", ()):
            if participant.get("id") == assignment_id:
                return shift, participant
    return None, None


def _identity_ids(db, department_id, people):
    department = db.get(m.Department, department_id)
    roles = department_roles(db, department_id)
    return list(db.scalars(select(m.Identity.id).join(m.Person, m.Person.id == m.Identity.person_id).where(
        m.Identity.person_id.in_(people), m.Identity.disabled.is_(False),
        m.Person.organisation_id == department.organisation_id,
        m.Identity.id.in_([identity_id for identity_id, held in roles.items() if "staff" in held]))))


def projection(call, *, invites=()):
    return {
        **record(call),
        "invite_count": len(invites),
        "invites": [record(row) for row in invites],
        "approval_required": call.status == "reviewing",
    }


def start(db, actor, value):
    require_role(actor, "coordinator")
    publication = _publication(db, actor, value.publication_id)
    shift, participant = _assignment(publication, value.assignment_id)
    require(participant is not None and participant.get("person_id"), "NOT_FOUND", "Published duty not found", 404)
    assignment = db.get(m.Assignment, value.assignment_id)
    require(assignment is not None and assignment.person_id == participant["person_id"],
            "NOT_FOUND", "Published duty not found", 404)
    lineage = shift.get("lineage_id") or shift.get("id")
    seat_key = f"person:{participant['person_id']}"
    duplicate = db.scalar(select(m.CoverCall).where(
        m.CoverCall.department_id == actor.department_id,
        m.CoverCall.duty_lineage_id == lineage, m.CoverCall.seat_key == seat_key,
        m.CoverCall.status.in_(("open", "taken", "reviewing"))))
    require(duplicate is None, "COVER_ALREADY_OPEN", "Cover is already being arranged for this duty", 409)

    expires = aware(assignment.start)
    people = swaps.eligible_staff(db, publication, assignment.id, expires, "give")
    if value.counts_as_overtime and people:
        # Overtime cover has an additional canonical gate.  A normal eligibility warning
        # cannot authorize extra hours by itself.
        from packages.domain.generation import allocation_overtime_allowed
        preview = swaps.Eligibility(db, publication, audience=True)
        shift_data, participant_data = preview.assignments[assignment.id]
        people = {person_id for person_id in people if allocation_overtime_allowed(
            preview.data, shift_data, person_id, participant=participant_data)}
    call = m.CoverCall(department_id=actor.department_id, publication_id=publication.id,
                       assignment_id=assignment.id, duty_lineage_id=lineage, seat_key=seat_key,
                       seat_person_id=assignment.person_id, seat_start=assignment.start,
                       seat_end=assignment.end, counts_as_overtime=value.counts_as_overtime,
                       plan={"steps": [{"key": "eligible", "audience": "eligible", "award": "first"}]},
                       started_by=actor.identity_id)
    db.add(call)
    db.flush()
    invites = []
    for rank, person_id in enumerate(sorted(people)):
        invite = m.CoverInvite(department_id=actor.department_id, call_id=call.id,
                               person_id=person_id, step=1, rank=rank, reasons=[])
        db.add(invite)
        invites.append(invite)
    db.flush()
    identity_ids = _identity_ids(db, actor.department_id, people)
    if identity_ids:
        outbox(db, actor, f"cover:{call.id}:offer", "cover_offer",
               {"cover_call_id": call.id, "person_ids": sorted(people), "identity_ids": identity_ids})
    return {"cover_call": projection(call, invites=invites), "broadcast_count": len(invites)}


def _call(db, actor, call_id, *, lock=False):
    query = select(m.CoverCall).where(m.CoverCall.id == call_id,
        m.CoverCall.department_id == actor.department_id)
    if lock:
        query = query.with_for_update()
    row = db.scalar(query)
    require(row is not None, "NOT_FOUND", "Cover call not found", 404)
    return row


def take(db, actor, call_id):
    require_role(actor, "staff")
    person_id = actor.person_id
    require(person_id is not None, "FORBIDDEN", "A staff profile is required to reserve cover", 403)
    call = _call(db, actor, call_id, lock=True)
    invite = db.scalar(select(m.CoverInvite).where(
        m.CoverInvite.call_id == call.id, m.CoverInvite.department_id == actor.department_id,
        m.CoverInvite.person_id == person_id).with_for_update())
    require(invite is not None and invite.state == "asked", "COVER_INVITE_INVALID",
            "This cover invitation is no longer available", 409)
    require(call.status == "open", "COVER_TAKEN", "Someone was faster", 409)
    publication = _publication(db, actor, call.publication_id)
    result = swaps.Eligibility(db, publication).recipient(call.assignment_id, person_id, aware(call.seat_start), "give")
    require(result["eligible"], "COVER_NOT_SAFE", result.get("message") or "This cover is no longer safe", 409,
            {"findings": result.get("findings", [])})
    now = m.now()
    call.status, call.taken_by_person_id, call.taken_by_id, call.taken_at = "reviewing", person_id, actor.identity_id, now
    call.revision += 1
    invite.state, invite.replied_at, invite.revision = "taken", now, invite.revision + 1
    outbox(db, actor, f"cover:{call.id}:review", "cover_review",
           {"cover_call_id": call.id, "person_ids": [person_id]})
    return {"cover_call": projection(call, invites=[invite]), "approval_required": True}


def decline(db, actor, call_id):
    require_role(actor, "staff")
    require(actor.person_id is not None, "FORBIDDEN", "A staff profile is required", 403)
    call = _call(db, actor, call_id, lock=True)
    invite = db.scalar(select(m.CoverInvite).where(m.CoverInvite.call_id == call.id,
        m.CoverInvite.department_id == actor.department_id, m.CoverInvite.person_id == actor.person_id).with_for_update())
    require(invite is not None and invite.state == "asked", "COVER_INVITE_INVALID", "This cover invitation is closed", 409)
    invite.state, invite.replied_at, invite.revision = "declined", m.now(), invite.revision + 1
    return {"cover_call": projection(call, invites=[invite])}


def approve(db, actor, call_id):
    require_role(actor, "approver")
    call = _call(db, actor, call_id, lock=True)
    require(call.status == "reviewing" and call.taken_by_person_id,
            "COVER_STATE", "Only a reserved cover call can be approved", 409)
    require(actor.identity_id not in {call.taken_by_id, call.started_by},
            "FORBIDDEN", "A cover participant or starter cannot approve this reservation", 403)
    # This is an explicit approval receipt.  The existing publication workflow still has to
    # prepare and publish the rota amendment, so approval cannot silently publish a duty.
    call.status, call.revision = "filled", call.revision + 1
    return {"cover_call": projection(call), "approved": True, "publication_required": True}


def stop(db, actor, call_id, reason=""):
    require_role(actor, "coordinator")
    call = _call(db, actor, call_id, lock=True)
    require(call.status == "open", "COVER_STATE", "Only an open cover call can be stopped", 409)
    call.status, call.stop_code, call.revision = "stopped", (reason or "coordinator_stopped")[:40], call.revision + 1
    for invite in db.scalars(select(m.CoverInvite).where(
            m.CoverInvite.call_id == call.id, m.CoverInvite.state == "asked")):
        invite.state, invite.replied_at, invite.revision = "lapsed", m.now(), invite.revision + 1
    return {"cover_call": projection(call)}


def offers(db, actor):
    require_role(actor, "staff")
    require(actor.person_id is not None, "FORBIDDEN", "A staff profile is required", 403)
    rows = list(db.scalars(select(m.CoverInvite).where(
        m.CoverInvite.department_id == actor.department_id, m.CoverInvite.person_id == actor.person_id,
        m.CoverInvite.state == "asked").order_by(m.CoverInvite.created_at.desc())))
    calls = {row.id: row for row in db.scalars(select(m.CoverCall).where(
        m.CoverCall.id.in_([row.call_id for row in rows]), m.CoverCall.status == "open"))} if rows else {}
    return {"offers": [{"invite": record(invite), "call": projection(calls[invite.call_id])}
                       for invite in rows if invite.call_id in calls]}


def calls(db, actor, state=None):
    require_role(actor, "coordinator", "approver")
    query = select(m.CoverCall).where(m.CoverCall.department_id == actor.department_id)
    if state:
        query = query.where(m.CoverCall.status == state)
    rows = list(db.scalars(query.order_by(m.CoverCall.created_at.desc()).limit(100)))
    return {"calls": [projection(row) for row in rows]}
