"""Reserve a published duty for a colleague without amending or publishing the rota."""
from sqlalchemy import and_, or_, select, update

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import json_value
from apps.api.snapshots import workspace_shifts
from packages.domain.time import aware, zone_info
from packages.domain.validation import joining_overtime

from . import independence, schedule, swaps
from .common import expected, outbox, scoped
from .notification_audience import source_visibility

Call, Invite = m.CoverCall, m.CoverInvite


def _summary(call):
    return {"id": call.id, "revision": call.revision, "status": call.status,
            "seat_start": json_value(call.seat_start), "seat_end": json_value(call.seat_end),
            "counts_as_overtime": call.counts_as_overtime, "approval_required": call.status == "reviewing"}


def projection(call):
    # Only planners need the identity of the person being covered and the successful volunteer.
    # Neither the audience nor anyone's refusal is part of a reservation receipt.
    return {**_summary(call), "publication_id": call.publication_id, "assignment_id": call.assignment_id,
            "seat_person_id": call.seat_person_id, "taken_by_person_id": call.taken_by_person_id,
            "publication_required": call.status == "approved"}


def _duty(db, actor, publication_id, assignment_id, *, call=None, overtime=False):
    publication = scoped(db, m.Publication, publication_id, actor)
    visible = source_visibility(db, actor, m.Publication)
    if visible is not True:
        require(db.scalar(select(m.Publication.id).where(m.Publication.id == publication_id, visible)),
                "NOT_FOUND", "Published duty not found", 404)
    stale = ("COVER_STALE", "This duty has changed. Check the current rota.", 409)
    require(schedule.is_current(db, publication), *stale)
    found = next(((shift, p) for shift in publication.snapshot["shifts"]
                  for p in shift["participants"] if p["id"] == assignment_id), None)
    require(found is not None, "NOT_FOUND", "Published duty not found", 404)
    shift, participant = found
    assignment, live = swaps.assignment(db, publication, assignment_id, participant["person_id"])
    lineage = shift.get("lineage_id") or shift["id"]
    require(live.id == shift["id"] and (live.lineage_id or live.id) == lineage
            and aware(assignment.start) == aware(participant["start"])
            and aware(assignment.end) == aware(participant["end"]), *stale)
    rows = workspace_shifts(db, publication.workspace_id, shift_ids=[live.id])
    require(rows and swaps.same_semantic_shift(shift, rows[0]), *stale)
    fingerprint = swaps.semantic_content([shift])
    if call:
        require(call.duty_lineage_id == lineage and call.expected_content_hash == fingerprint
                and call.seat_person_id == assignment.person_id
                and aware(call.seat_start) == aware(assignment.start)
                and aware(call.seat_end) == aware(assignment.end), *stale)
    overtime = overtime or joining_overtime(shift, participant)
    preview = swaps.Eligibility(db, publication, audience=call is None,
                                overtime_assignment=assignment_id if overtime else None)
    require(assignment_id in preview.assignments and assignment_id not in preview.promised, *stale)
    return publication, assignment, lineage, fingerprint, overtime, preview


def start(db, actor, value):
    require_role(actor, "coordinator")
    publication, seat, lineage, fingerprint, overtime, preview = _duty(
        db, actor, value.publication_id, value.assignment_id, overtime=value.counts_as_overtime)
    duplicate = db.scalar(select(Call.id).where(Call.department_id == actor.department_id,
        Call.publication_id == publication.id, Call.assignment_id == seat.id, Call.status != "stopped"))
    require(not duplicate, "COVER_ALREADY_OPEN", "Cover is already being arranged for this duty", 409)
    people = swaps.eligible_staff(db, publication, seat.id, aware(seat.start), "give", preview=preview)
    people.discard(actor.person_id)
    require(people, "COVER_NO_RECIPIENTS", "No colleagues can take this duty.", 409)
    owner = {"organisation_id": actor.organisation_id, "department_id": actor.department_id}
    shift, _ = preview.assignments[seat.id]
    day = aware(shift["start"]).astimezone(zone_info(schedule.publication_zone(db, publication))).date()
    call = Call(**owner, duty_day=day, publication_id=publication.id, assignment_id=seat.id, duty_lineage_id=lineage,
             expected_content_hash=fingerprint, seat_person_id=seat.person_id, seat_start=seat.start,
             seat_end=seat.end, counts_as_overtime=overtime, started_by=actor.identity_id,
             starter_person_id=actor.person_id)
    db.add(call)
    db.flush()
    db.add_all(Invite(**owner, call_id=call.id, person_id=person) for person in sorted(people))
    outbox(db, actor, f"cover:{call.id}:offer", "cover_offer", {"cover_call_id": call.id, "publication_id": call.publication_id})
    return {"cover_call": projection(call), "broadcast_count": len(people)}


def _visible(db, actor):
    return and_(Call.department_id == actor.department_id, source_visibility(db, actor, Call),
                source_visibility(db, actor, m.Publication, Call.publication_id))


def _locked(db, actor, call_id):
    call = db.scalar(select(Call).where(Call.id == call_id, _visible(db, actor))
                     .with_for_update().execution_options(populate_existing=True))
    require(call is not None, "NOT_FOUND", "Cover call not found", 404)
    return call


def _invited(db, actor, call_id, revision):
    person = swaps.own_person(db, actor)
    call = _locked(db, actor, call_id)
    invite = db.scalar(select(Invite).where(Invite.call_id == call.id, Invite.department_id == actor.department_id,
                                       Invite.person_id == person).with_for_update())
    require(invite is not None, "NOT_FOUND", "Cover call not found", 404)
    require(call.status == "open" and invite.state == "asked", "COVER_TAKEN", "This invitation has closed.", 409)
    if revision is not None:
        expected(call, revision)
    return call, invite


def _safe(db, actor, call, person):
    *_, preview = _duty(db, actor, call.publication_id, call.assignment_id,
                        call=call, overtime=call.counts_as_overtime)
    result = preview.recipient(call.assignment_id, person, aware(call.seat_start), "give")
    require(result["eligible"], "COVER_NOT_SAFE", "This duty can no longer be reserved.", 409)


def _lapse(db, call):
    db.execute(update(Invite).where(Invite.department_id == call.department_id, Invite.call_id == call.id, Invite.state == "asked")
               .values(state="lapsed", replied_at=m.now(), revision=Invite.revision + 1))


def take(db, actor, call_id, revision=None):
    call, invite = _invited(db, actor, call_id, revision)
    require(actor.identity_id != call.started_by and actor.person_id not in {call.starter_person_id, call.seat_person_id}
            and independence.person_key(db, call.started_by) != independence.person_key(db, actor.identity_id),
            "FORBIDDEN", "You cannot reserve this duty.", 403)
    _safe(db, actor, call, invite.person_id)
    call.status, call.taken_by_person_id, call.taken_by_id = "reviewing", invite.person_id, actor.identity_id
    call.taken_at, call.revision = m.now(), call.revision + 1
    invite.state, invite.replied_at, invite.revision = "taken", call.taken_at, invite.revision + 1
    db.flush()
    _lapse(db, call)
    outbox(db, actor, f"cover:{call.id}:review", "cover_review", {"cover_call_id": call.id, "publication_id": call.publication_id})
    return {"cover_call": {**_summary(call), "person_id": invite.person_id}, "approval_required": True}


def decline(db, actor, call_id, revision=None):
    call, invite = _invited(db, actor, call_id, revision)
    invite.state, invite.replied_at, invite.revision = "declined", m.now(), invite.revision + 1
    return {"cover_call": {**_summary(call), "person_id": invite.person_id, "declined": True}}


def _excluded(db, call):
    sign_ins = {call.started_by, call.taken_by_id}
    people = {call.starter_person_id, call.seat_person_id, call.taken_by_person_id}
    return sign_ins, independence.person_keys(db, sign_ins) | {"person:" + p for p in people if p}


def approve(db, actor, call_id, revision=None):
    require_role(actor, "approver")
    call = _locked(db, actor, call_id)
    require(call.status == "reviewing" and call.taken_by_person_id and call.taken_by_id,
            "COVER_STATE", "Only a reserved cover call can be approved", 409)
    excluded, keys = _excluded(db, call)
    independent = actor.identity_id not in excluded and independence.person_key(db, actor.identity_id) not in keys
    independence.ensure(db, actor, "cover.approve", independent,
                        "A participant or starter cannot approve cover.", allow_self_approval=False)
    if revision is not None:
        expected(call, revision)
    require(swaps.staff_identity(db, call.taken_by_id, call.taken_by_person_id, actor.department_id),
            "COVER_NOT_SAFE", "This duty can no longer be reserved.", 409)
    _safe(db, actor, call, call.taken_by_person_id)
    call.status, call.revision = "approved", call.revision + 1
    call.approved_at, call.approved_by = m.now(), actor.identity_id
    return {"cover_call": projection(call), "approved": True, "publication_required": True}


def stop(db, actor, call_id, revision):
    require_role(actor, "coordinator")
    call = _locked(db, actor, call_id)
    require(call.status in ("open", "reviewing"), "COVER_STATE", "This cover call has closed.", 409)
    if revision is not None:
        expected(call, revision)
    call.status, call.revision = "stopped", call.revision + 1
    _lapse(db, call)
    return {"cover_call": projection(call)}


def _active(db, department, status):
    # The publication can remain current after a newer rota has taken over some of its days.
    current = schedule.current_ids(db, department).where(
        or_(m.Publication.effective_until.is_(None), Call.duty_day < m.Publication.effective_until)).correlate(Call)
    return select(Call).where(Call.department_id == department, Call.status == status, Call.seat_start > m.now(),
                              Call.publication_id.in_(current))


def notice_scope(db, actor):
    """An Inbox copy stops asking for an action when the call closes or its reader loses access."""
    roles = getattr(actor, "roles", ()) or ()
    person = getattr(actor, "person_id", None)
    kind = m.Outbox.kind
    call_id = m.Outbox.payload["cover_call_id"].as_string()
    allowed = [and_(kind.not_in(("cover_offer", "cover_review")), call_id.is_(None))]
    if person and "staff" in roles:
        invited = _offers(db, actor, person).with_only_columns(Call.id)
        allowed.append(and_(kind == "cover_offer", call_id.in_(invited)))
    if "approver" in roles:
        review = _active(db, actor.department_id, "reviewing").where(
            _visible(db, actor), Call.started_by != actor.identity_id, Call.taken_by_id != actor.identity_id)
        if person:
            review = review.where(Call.seat_person_id != person, Call.taken_by_person_id != person,
                                  Call.starter_person_id.is_distinct_from(person))
        allowed.append(and_(kind == "cover_review", call_id.in_(review.with_only_columns(Call.id))))
    return or_(*allowed)


def _offers(db, actor, person):
    return _active(db, actor.department_id, "open").join(Invite, Invite.call_id == Call.id).where(
        _visible(db, actor), Invite.department_id == actor.department_id, Invite.person_id == person,
        Invite.state == "asked")


def offers(db, actor):
    person = swaps.own_person(db, actor)
    rows = db.scalars(_offers(db, actor, person).order_by(Call.seat_start, Call.id).limit(100))
    return {"offers": [{"call": _summary(row)} for row in rows]}


def calls(db, actor, state=None):
    require_role(actor, "coordinator", "approver")
    query = select(Call).where(_visible(db, actor))
    if state:
        query = query.where(Call.status == state)
    return {"calls": [projection(row) for row in db.scalars(query.order_by(Call.created_at.desc(), Call.id).limit(100))]}


def detail(db, actor, call_id):
    require_role(actor, "coordinator", "approver")
    call = db.scalar(select(Call).where(_visible(db, actor), Call.id == call_id))
    require(call is not None, "NOT_FOUND", "Cover call not found", 404)
    return {"cover_call": projection(call)}


def recipients(db, event, roles, identities):
    """Resolve current sign-ins in bulk. The outbox itself contains no private invite list."""
    offer = event.kind == "cover_offer"
    call = db.scalar(_active(db, event.department_id, "open" if offer else "reviewing")
                     .where(Call.id == event.payload.get("cover_call_id"),
                            Call.publication_id == event.payload.get("publication_id")))
    if not call:
        return set()
    role = "staff" if offer else "approver"
    ids = {key for key, held in roles.items() if role in held}
    if identities is not None:
        ids.intersection_update(identities)
    query = select(m.Identity.id, m.Identity.person_id).where(m.Identity.id.in_(ids), ~m.Identity.disabled)
    if offer:
        from .people import active_people_on
        invited = select(Invite.person_id).where(Invite.department_id == call.department_id, Invite.call_id == call.id,
                                           Invite.state == "asked")
        return set(db.scalars(query.join(m.Person, m.Identity.person_id == m.Person.id).where(
            m.Person.organisation_id == call.organisation_id, m.Person.id.in_(invited),
            active_people_on(independence.today(db, call.department_id)))))
    excluded, keys = _excluded(db, call)
    return {iid for iid, person in db.execute(query) if iid not in excluded and f"person:{person}" not in keys}
