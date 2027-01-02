"""Staff consent is separate from rota review and atomic official publication."""

import copy
import json
from collections import Counter, OrderedDict
from datetime import date, timedelta
from threading import Lock
from weakref import ref
from zoneinfo import ZoneInfo
from sqlalchemy import Text, and_, case, cast, func, literal, null, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, defer, load_only, object_session
from packages.contracts import schemas as s
from packages.domain.duty_runs import CAP, CODES as DUTY_RUN_CODES, ONE_DAY, REST
from packages.domain.finding_causes import SUPERVISION_CODES
from packages.domain.recurrence import inactive
from packages.domain.time import aware, overlaps
from packages.domain.validation import (coverage_boundary_inputs, evaluate, index_person_rows, joined_participants, participation_start_day,
                                        person_active_on, qualified_supervisor, resource_sessions, role_on_duty, supervision_commitments,
                                        trainee_intervals, type_department, workload_predecessors, workload_selected)
from apps.api import models as m
from apps.api.db import bind_organisation
from apps.api.auth import Actor, _local_today, current_roles, department_roles, require_role
from apps.api.errors import Problem, require
from apps.api.serialization import json_value, record
from apps.api.snapshots import (domain_snapshot, snapshot_hash, workspace_shifts, frozen_series_states,
                                inactive_series_shift_ids, shift_records)
from .access import SWAP_AUTOMATION_ISSUER
from .leave_disclosure import staff_overlap_labels
from .organisation_pause import not_paused
from . import former_staff
from .common import scoped, expected, outbox, supersede_outbox, neutral_rota_name
from .conditional_reads import row_revision_stamp
from .organisation_pause import not_paused
from .people import active_people_on
from .person_record import require_person
from .schedule import current_ids, current_publications, is_current

OPEN_STATES = {"offered", "counteroffered", "accepted", "reviewing"}
AGREED_STATES = {"accepted", "reviewing"}
DUTY_PROMISED = "This duty is already part of another agreed swap."
# Validator findings that depend only on the person and the duty they would take, never on other duties.
RECIPIENT_DUTY_CODES = {"NOT_ELIGIBLE", "UNAVAILABLE", "RESTRICTION", "EXTERNAL_ROTATION"}
PRIVATE_TIME_WORDS = {
    "UNAVAILABLE": "is unavailable at that time.",
    "RESTRICTION": "has protected time then.",
}
COLLEAGUE_NOT_FREE = "COLLEAGUE_NOT_FREE"
# One code and one sentence for whatever lies with a colleague.
COLLEAGUE_NOT_FREE_MESSAGE = "Can't take this duty."
SWAP_REFUSED_MESSAGE = "This swap can't go ahead. The coordinator has the details."
RULES_MISSING_MESSAGE = ("This swap's change does not hold the limits and targets exactly as they were approved for this rota. "
                         "A coordinator or approver can decline it in Requests; then both people can agree again. "
                         "Change limits or targets in a change of their own.")
NOT_CHECKED = "The agreed swap could not be checked against the new version of the rota."
# An older problem of the rota, where the department lets those stop a swap (#4952): staff never read whose or which.
SWAP_WAITS = "SWAP_WAITS"
SWAP_WAITS_MESSAGE = "Swaps wait until the rota has been corrected."
# The only reasons for a refused Prepare or Publish that the two people read, in these words and not the stored ones:
# they are about the swap, its duties, or the rota. Every other one is written for the coordinator who can act on it.
STAFF_REFUSALS = {
    "SWAP_ALREADY_STARTED": "One of the duties has already started.",
    "SWAP_ASSIGNMENT_UNAVAILABLE": "One of the duties is closed or locked.",
    "SWAP_CONTENT_CHANGED": "This change does not hold exactly what you both agreed.",
    "SWAP_EXPIRED": "The time to make this swap has passed.",
    "SWAP_NOT_CHECKED": NOT_CHECKED,
    "SWAP_RULES_MISSING": RULES_MISSING_MESSAGE,
    "SWAP_STALE": "A later rota has replaced this one.",
    SWAP_WAITS: SWAP_WAITS_MESSAGE,
}
NO_OTHER_STAFF = "There are no other active staff sign-ins in this department."
UNKNOWN_AUDIENCE_REASON = "Nobody can take this duty under the current rules."
AUDIENCE_NOTICE_TITLE = "Nobody eligible can take this duty"
# Why a swap under way ended: read by both people and by whoever decides swaps, so never a name or somebody's leave.
DUTY_CLOSED = "A duty in it is no longer in the published rota."
DUTY_CHANGED = "A duty in it changed in the published rota."
DUTY_REASSIGNED = "A duty in it now belongs to somebody else."
ALREADY_DONE = "Another change of the rota already did what was agreed. Nothing more is needed."
PARTLY_DONE = "Another change of the rota already gave one of its two duties to the other person."
DUTIES_APART = "Its two duties are now in two different rotas."
DUTY_UNAVAILABLE = "A duty in it is closed or locked."
DUTY_BEGUN = "A duty in it has begun."
NOT_POSSIBLE = "It is no longer possible in the published rota."
PERSON_UNAVAILABLE = "One of the two people can no longer take part in swaps."
ONE_NOT_FREE = "One of the two people is not free at that time."
NOT_A_PAIR = "The trainee and the supervisor on one of its duties may not be paired."
NO_SUPERVISOR = "The trainee on one of its duties would have no supervisor."
TOO_MANY_HOURS = "One of the two people would exceed the limit on working hours."
# The findings a swap can end with that need their own words here. None says who it is about.
NOT_FREE_CODES = frozenset((*PRIVATE_TIME_WORDS, "EXTERNAL_ROTATION", "ROTATION_LEAVE_NEEDS_APPROVAL",
                            "ROTATION_LEAVE_NOT_ALLOWED", COLLEAGUE_NOT_FREE))
ENDED_WORDS = {**dict.fromkeys(NOT_FREE_CODES, ONE_NOT_FREE), SWAP_WAITS: SWAP_WAITS_MESSAGE,
               "MAX_HOURS": TOO_MANY_HOURS, **dict.fromkeys(("SUPERVISION_RANK", "ATTACHMENT_PAIRING"), NOT_A_PAIR),
               **dict.fromkeys(("SUPERVISION_GAP", "SUPERVISION_PAIRING"), NO_SUPERVISOR)}
SUPERVISOR_CHANGED = "The supervisor named before can no longer take this"
CONTINUED = "A new version of the rota was published. Both duties are unchanged, so the swap goes on."
ROTA_ARCHIVED = "The rota it was made for was archived."
NOT_DECIDED = "It was not approved and published before its first duty began."
NOT_READY = "No rota change was ready for approval before its first duty began."
STILL_WAITS = "Both people agreed. It waits for approval until its first duty begins."
ENDED_FOR_THE_OTHER = "This swap can't go ahead any more. Please ask your coordinator."
BEING_PREPARED = ("Something changed after this swap was sent, such as approved leave. Its rota change is being prepared again: "
                  "look again in a few minutes. If the swap no longer fits, it ends and both people are told.")
AUDIENCE_FAILED_TITLE = "Your open offer reached no colleagues"
AUDIENCE_FAILED_MESSAGE = ("Nobody can take it as it is. Open Requests to withdraw it, then offer the duty again or ask your "
                           "coordinator to find cover.")
# What lies with the duty itself, whoever would take it. Everything else reads as UNKNOWN_AUDIENCE_REASON.
AUDIENCE_WORDS = {
    "CALENDAR_CLOSED": "The clinic or location is closed for this duty.",
    "CALENDAR_DATE_SET_UNRESOLVED": "The opening dates for this duty need review.",
    "CALENDAR_TIME_UNRESOLVED": "The opening times for this duty need review.",
    "CALENDAR_UNKNOWN": "The opening calendar for this duty is unavailable.",
    "CATALOGUE_VALIDITY_CHANGED": "The setup for this duty has changed.",
    "CONFIGURED_DURATION_REQUIRED": "This duty must be booked for its full configured duration.",
    "CUSTOM_FIELD_INVALID": "This duty has an invalid configured value.",
    "DURATION_LIMIT": "This duty exceeds its configured duration limit.",
    "LOCATION_CLOSED": "The place for this duty is closed.",
    "LOCATION_INACTIVE": "The place for this duty is inactive at that time.",
    "LOCATION_TYPE": "This duty cannot use its configured place type.",
    "LOCATION_TYPE_INACTIVE": "The place type for this duty is inactive at that time.",
    "REQUIREMENT_OUTSIDE_SHIFT": "A requirement for this duty falls outside its scheduled time.",
    "RESOURCE_INACTIVE": "A resource required for this duty is inactive.",
    "RESOURCE_INTERVAL_OUTSIDE_SHIFT": "A resource is required outside this duty's scheduled time.",
    "RESOURCE_LOCATION": "A required resource cannot be used at this duty's location.",
    "RESOURCE_UNKNOWN": "A resource required for this duty is unavailable.",
    "SERVICE_INACTIVE": "A service for this duty is inactive at that time.",
    "SERVICE_REQUIRED": "This duty needs a service before it can be transferred.",
    SWAP_WAITS: SWAP_WAITS_MESSAGE,
    "SWAP_EXPIRY": "Consent would expire after a duty starts.",
    "SWAP_RETURN_REQUIRED": "Colleagues have no future duty to offer in return on this rota.",
    "TYPE_INACTIVE": "This duty type is inactive at that time.",
    "TYPE_VERSION_CHANGED": "The duty type has changed and needs review.",
}
# A single possible recipient makes even an aggregate about return duties or rota-wait personally identifying.
SAFE_AUDIENCE_REASONS = frozenset(
    words for code, words in AUDIENCE_WORDS.items()
    if code not in {"SWAP_RETURN_REQUIRED", "SWAP_EXPIRY", SWAP_WAITS}
) | {NO_OTHER_STAFF, UNKNOWN_AUDIENCE_REASON}
# Whoever would get the duty cannot have it: not free, not allowed, or on another duty then.
HINDRANCES = RECIPIENT_DUTY_CODES | NOT_FREE_CODES | {"TIME_OVERLAP"}
# What a whole session lacks. They name nobody: a reason about the two only where the swap itself makes it (made_by_the_swap).
GAPS = {"COVERAGE_GAP", "SCOPED_COVERAGE_GAP", "DISTINCT_PERSON_GAP", "LEAD_GAP", "SUPERVISION_LEVEL", "SUPERVISION_GAP", "CAPABILITY_GAP"}
OPTIONAL_NOTE_COMMANDS = {"swap.offer", "swap.accept", "swap.counteroffer", "swap.confirm", "swap.withdraw"}


def optional_swap_note(kind, reason):
    reason = reason.strip()
    return "" if kind == "swap.withdraw" and reason == "Routine update" else reason


def can_read_private_time(actor):
    # The pair that reads every swap in the department and a colleague's availability on their card.
    return actor is not None and actor.permits("coordinator", "approver")


def staff_reader(actor):
    """The person whose own reasons a swap check names; None for a reader who gets every reason."""
    return None if can_read_private_time(actor) else actor.person_id


def staff_refusal(detail):
    """What the two people read of a refused Prepare or Publish; the stored event keeps the coordinator's words."""
    code = detail.get("code") if isinstance(detail, dict) else None
    if isinstance(code, str) and code in STAFF_REFUSALS:
        return {"code": code, "message": STAFF_REFUSALS[code]}
    return {"code": "SWAP_INELIGIBLE", "message": SWAP_REFUSED_MESSAGE}


def stored_audience_reason(message):
    if message is None:
        return None
    # Historical notices repeated the title before the explanation.
    reason = message.removeprefix(AUDIENCE_NOTICE_TITLE + ". ")
    return reason if reason in SAFE_AUDIENCE_REASONS else UNKNOWN_AUDIENCE_REASON


def read_swap_result(actor, result):
    """Apply current reader permissions to projections, including old command receipts."""
    if not can_read_private_time(actor):
        result = {**result, **{key: None if result.get(key) is None else staff_refusal(result[key])
                               for key in ("prepare_refusal", "publish_refusal")}}  # None: not refused
    if "no_eligible_recipients_reason" in result:
        result = {**result, "no_eligible_recipients_reason": stored_audience_reason(result["no_eligible_recipients_reason"])}
    return result


def read_command_result(actor, result):
    return {key: read_swap_result(actor, value) if key in {"swap", "undone"} and isinstance(value, dict) else value
            for key, value in result.items()}


def staff_identity(db, identity_id, person_id, department_id, cache=None):
    """A live staff sign-in whose person is active today; each duty's own dates are judged by the validator."""
    if cache is None:
        rows = db.execute(select(m.Identity, m.Person, m.Department, m.Organisation)
            .join(m.Person, m.Person.id == m.Identity.person_id)
            .join(m.Department, m.Department.id == department_id)
            .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
            .where(m.Identity.id == identity_id, m.Person.id == person_id)).first()
        if rows is None:
            return False
        # Keep the role-calendar rows in the identity map until current_roles has evaluated them.
        identity, person, department, _organisation = rows
    else:
        identity = cache[m.Identity].get(identity_id)
        person = cache[m.Person].get(person_id)
        department = cache[m.Department][department_id]
    return bool(identity and not identity.disabled and identity.person_id == person_id
                and person and person.organisation_id == department.organisation_id
                and person_active_on(person.active, person.inactive_from,
                                     cache["today"] if cache is not None else _local_today(db, department_id))
                and "staff" in (cache["roles"].get(identity_id, ()) if cache is not None
                                else current_roles(db, identity_id, department_id)))


def own_person(db, actor):
    require_role(actor, "staff")
    require(actor.person_id is not None and staff_identity(db, actor.identity_id, actor.person_id, actor.department_id),
            "STAFF_BINDING_REQUIRED", "A current staff role and active person binding are required", 403)
    return actor.person_id


def available_staff(db, person_id, department_id):
    return any(staff_identity(db, identity_id, person_id, department_id) for identity_id in db.scalars(
        select(m.Identity.id).where(m.Identity.person_id == person_id, m.Identity.disabled.is_(False))))


def assignment(db, publication, assignment_id, person_id, *, cache=None):
    participant = cache[m.Assignment].get(assignment_id) if cache is not None and m.Assignment in cache else db.get(m.Assignment, assignment_id)
    shift = (cache[m.Shift].get(participant.shift_id) if participant and cache is not None and m.Shift in cache
             else (db.get(m.Shift, participant.shift_id) if participant else None))
    require(participant is not None and shift is not None and shift.workspace_id == publication.workspace_id
            and participant.person_id == person_id,
            "SWAP_ASSIGNMENT_NOT_FOUND", "Choose your own assignment from this publication", 404)
    require(not shift.cancelled and not shift.locked, "SWAP_ASSIGNMENT_UNAVAILABLE", "Closed or locked sessions cannot be offered", 409)
    require(not inactive(frozen_series_states([record(shift)], publication)[0]),
            'SWAP_ASSIGNMENT_UNAVAILABLE', 'Closed sessions cannot be offered', 409)
    require(aware(participant.start) > m.now(), "SWAP_ALREADY_STARTED", "Only future assignments can be offered", 409)
    require(in_force(db, publication, shift, cache["zone"] if cache is not None and "zone" in cache else None),
            "SWAP_STALE", "A later rota replaced this duty's day; start from the current rota", 409)
    return participant, shift


def in_force(db, publication, row, zone=None):
    """The duty (a Shift or Assignment row) is still on the published rota: not on a day a later rota replaced."""
    from .schedule import in_force_shifts, zone_of
    return not publication.effective_until or bool(in_force_shifts(publication, [row], zone or zone_of(db, publication.department_id)))


def first_start(db, row, cache=None):
    return min(aware((cache[m.Assignment][a] if cache is not None else db.get(m.Assignment, a)).start)
               for a in (row.first_assignment_id, row.second_assignment_id) if a)


def first_start_clause():
    S, A = m.SwapRequest, m.Assignment
    return select(func.min(A.start)).where(or_(A.id == S.first_assignment_id, A.id == S.second_assignment_id)
                                           ).correlate(S).scalar_subquery()


def waits_clause():
    """Agreed swaps that wait for their approval past the offer's deadline. The agreement records it, so that one which had
    already expired when this began does not come back to life unseen (renew)."""
    S = m.SwapRequest
    return and_(S.status.in_(AGREED_STATES), _records_waiting(S.id).correlate(S).exists())


def _records_waiting(swap_id):
    E = m.SwapEvent
    return select(E.id).where(E.swap_id == swap_id, E.detail["waits_for_approval"].as_boolean().is_(True))


def waits(db, row, cache=None):
    if row.status not in AGREED_STATES:
        return False
    if cache is not None:
        return (row.id or row.reopened_from_id) in cache["waiting"]
    # A copy that is not saved yet (carry_on, undo) has no record of its own: what the swap it goes on from says, holds.
    return db.scalar(_records_waiting(row.id or row.reopened_from_id).limit(1)) is not None


def live_until(db, row, cache=None):
    """When a swap under way ends by time: the offer's own deadline is for the answers; once both people have agreed, it
    waits for its approval until the first of its duties begins."""
    return first_start(db, row, cache) if waits(db, row, cache) else aware(row.expires_at)


def live_until_clause():
    """live_until() for a query over swap requests."""
    return case((waits_clause(), first_start_clause()), else_=m.SwapRequest.expires_at)


def effective_status(db, row, cache=None):
    if row.status not in OPEN_STATES:
        return row.status
    # The deadline is never after a duty's start: before it, nothing else needs to be read.
    if aware(row.expires_at) <= m.now() and live_until(db, row, cache) <= m.now():
        return "expired"
    pub = cache[m.Publication][row.publication_id] if cache is not None else db.get(m.Publication, row.publication_id)
    if not (cache.get("all_current") if cache is not None else False) and not is_current(db, pub):
        return "stale"
    if pub.effective_until and not all(in_force(db, pub, cache[m.Assignment].get(a) if cache is not None else db.get(m.Assignment, a),
                                              cache["zone"] if cache is not None else None)
                                       for a in (row.first_assignment_id, row.second_assignment_id) if a):
        return "stale"
    if not staff_identity(db, row.proposer_id, row.proposer_person_id, row.department_id, cache):
        return "access_revoked"
    if row.recipient_id and not staff_identity(db, row.recipient_id, row.recipient_person_id, row.department_id, cache):
        return "access_revoked"
    return row.status


def assert_live(db, row):
    cache = db.info.get("_swap_carry_cache")
    state = effective_status(db, row, cache)
    require(state in OPEN_STATES, "SWAP_" + state.upper(), "This consent is no longer actionable: " + state.replace("_", " "), 409)
    pub = cache[m.Publication][row.publication_id] if cache is not None and row.publication_id in cache.get(m.Publication, {}) else db.get(m.Publication, row.publication_id)
    first, one = assignment(db, pub, row.first_assignment_id, row.proposer_person_id, cache=cache)
    require(aware(row.expires_at) <= aware(first.start), "SWAP_EXPIRY", "Consent cannot extend beyond the offered assignment")
    if row.second_assignment_id:
        second, two = assignment(db, pub, row.second_assignment_id, row.recipient_person_id, cache=cache)
        require(aware(row.expires_at) <= aware(second.start), "SWAP_EXPIRY", "Consent expires before either assignment begins")
        require(one.id != two.id, "INVALID_SWAP", "Select duties from two different sessions")
    return pub


def require_unique_offer(db, department_id, assignment_id, recipient_person_id, exclude_id=None):
    query = select(m.SwapRequest).where(
        m.SwapRequest.department_id == department_id, m.SwapRequest.first_assignment_id == assignment_id,
        m.SwapRequest.recipient_person_id == recipient_person_id,
        m.SwapRequest.status.in_(OPEN_STATES), live_until_clause() > m.now())
    if exclude_id:
        query = query.where(m.SwapRequest.id != exclude_id)
    require(not any(effective_status(db, row) in OPEN_STATES for row in db.scalars(query)),
            "SWAP_DUPLICATE", "This duty is already offered to this colleague", 409)


def _approved_cover_seats(department_id, publication_ids):
    C = m.CoverCall
    return select(C.assignment_id).where(
        C.department_id == department_id, C.publication_id.in_(publication_ids),
        C.status == "approved", C.seat_start > m.now())


def _promises(db, department_id, publication_ids, exclude_id=None):
    """Read both kinds of commitment together. A swap can outlive its offer deadline (live_until).
    Approved cover makes the seat unavailable without disclosing the arrangement to staff."""
    S = m.SwapRequest
    query = select(S.first_assignment_id, S.second_assignment_id, literal(False)).where(
        S.department_id == department_id, S.publication_id.in_(publication_ids), S.status.in_(AGREED_STATES),
        live_until_clause() > m.now())
    if exclude_id:
        query = query.where(S.id != exclude_id)
    covers = _approved_cover_seats(department_id, publication_ids).add_columns(null(), literal(True))
    return {duty: "This duty is no longer available." if covered else DUTY_PROMISED
            for first, second, covered in db.execute(query.union_all(covers)) for duty in (first, second) if duty}


def promised_duties(db, department_id, publication_ids, exclude_id=None):
    return set(_promises(db, department_id, publication_ids, exclude_id))


def require_unpromised(db, department_id, publication_id, *duties, exclude_id=None, way_out=""):
    """Cover approval and swap confirmation share the writer lock, so the second sees the first here."""
    promised = _promises(db, department_id, [publication_id], exclude_id)
    for duty in duties:
        if duty in promised:
            raise Problem(409, "SWAP_DUTY_PROMISED", promised[duty] + way_out)


def end_others(db, agreed):
    """An agreed swap ends every other open or half-answered swap for either of its duties, each with one notice.

    The department's automation ends them: the people of an ended swap must not read who agreed the other one."""
    S, duties = m.SwapRequest, [d for d in (agreed.first_assignment_id, agreed.second_assignment_id) if d]
    others = list(db.scalars(select(S).where(
        S.department_id == agreed.department_id, S.publication_id == agreed.publication_id, S.id != agreed.id,
        S.status.in_(OPEN_STATES - AGREED_STATES), S.expires_at > m.now(),
        or_(S.first_assignment_id.in_(duties), S.second_assignment_id.in_(duties))).order_by(S.created_at, S.seq)))
    if not others:
        return 0
    actor = system_actor(db, agreed.department_id)
    for row in others:
        drop_unsent(db, row)  # an answer still held back for its Undo would ask for a confirmation that is no longer possible
        row.status, row.revision = "withdrawn", row.revision + 1
        event(db, actor, row, "superseded", "Another swap for one of these duties was agreed.")
    return len(others)


def require_offer_capacity(db, department_id, proposer_id):
    query = select(func.count()).select_from(m.SwapRequest).where(
        m.SwapRequest.department_id == department_id, m.SwapRequest.proposer_id == proposer_id,
        m.SwapRequest.status.in_(OPEN_STATES), live_until_clause() > m.now())
    require(db.scalar(query) < db.get(m.Department, department_id).swap_open_offer_cap,
            "SWAP_LIMIT", "Close existing invitations before opening more", 409)


def public_offer(actor, row):
    return (row.open_offer and not actor.permits("coordinator", "approver")
            and actor.person_id not in {row.proposer_person_id, row.recipient_person_id})


def unclaimed_open():
    row = m.SwapRequest
    return and_(row.open_offer.is_(True), row.recipient_person_id.is_(None),
                row.status == "offered", row.expires_at > m.now())


def get_scoped(db, actor, object_id, responding=False):
    row = scoped(db, m.SwapRequest, object_id, actor)
    if not actor.permits("coordinator", "approver"):
        own_person(db, actor)
    require(actor.permits("coordinator", "approver") or (actor.permits("staff")
            and (actor.person_id in {row.proposer_person_id, row.recipient_person_id}
                 # Replies validate the exact transfer below; racing replies get a revision conflict, never thread data.
                 or (responding and row.open_offer)
                 or row.id in visible_open_ids(db, actor, row.id))),
            "NOT_FOUND", "Swap request not found", 404)
    return row


def latest_thread_id(db, actor, object_id):
    """Resolve an old Requests link; callers still apply the current row's full visibility query.

    Command targets and receipts retain their original IDs. Every traversal step stays in this department.
    """
    S = m.SwapRequest
    thread = select(S.id).where(S.id == object_id, S.department_id == actor.department_id).cte(
        'swap_thread', recursive=True)
    child = aliased(S)
    thread = thread.union(select(child.id).join(thread, child.reopened_from_id == thread.c.id).where(
        child.department_id == actor.department_id))
    later = aliased(S)
    return db.scalar(select(thread.c.id).where(~select(later.id).where(
        later.reopened_from_id == thread.c.id, later.department_id == actor.department_id).exists()).limit(1))


def summary(publication, assignment_id, index=None):
    if not assignment_id:
        return None
    match = index.get(assignment_id) if index is not None else next(
        ((shift, p) for shift in publication.snapshot["shifts"] for p in shift["participants"] if p["id"] == assignment_id), None)
    if match is None:
        return None
    from packages.domain.supervision_teams import shown_role, staff_place
    shift, participant = match
    return {"assignment_id": assignment_id, "person_id": participant["person_id"],
            "person": former_staff.of_publication(object_session(publication), publication).get(participant["person_id"])
                or publication.snapshot["people"].get(participant["person_id"], {}).get("display_name", "Someone"),
            "type": shift["type_snapshot"]["name"], "location": publication.snapshot["locations"][shift["location_id"]]["name"],
            "start": participant["start"], "end": participant["end"],
            "participation": shown_role(staff_place(participant)), "overtime": participant["overtime"],
            "segments": participant.get("segments", []),
            "publication_id": publication.id, "publication_sequence": publication.sequence}


def _viewer_swap_target(actor, item):
    """Return (received_duty, excluded_assignment_id) for the viewing staff member, never for colleagues."""
    if actor is None or not actor.person_id or not actor.permits("staff"):
        return None
    if item.get("effective_status") not in OPEN_STATES:
        return None
    viewer_id = actor.person_id
    proposer_id = item.get("proposer_person_id")
    recipient_id = item.get("recipient_person_id")
    if viewer_id != proposer_id and (
        recipient_id == viewer_id
        or (item.get("open_offer") and recipient_id is None and item.get("effective_status") == "offered")
    ):
        received = item.get("offered_assignment")
        if received and received.get("start") and received.get("end"):
            return received, item.get("second_assignment_id")
        return None
    if viewer_id == proposer_id:
        received = item.get("counteroffered_assignment")
        if received and received.get("start") and received.get("end"):
            return received, item.get("first_assignment_id")
    return None


def attach_viewer_turnarounds(db, actor, items, *, zone=None):
    """Compute exact rest gaps and resulting streak strictly from the viewing staff member's own duties."""
    targets = []
    for item in items:
        target = _viewer_swap_target(actor, item)
        if target is not None:
            targets.append((item, target[0], target[1]))
    if not targets:
        return
    from .person_workload import (
        TURNAROUND_CONTEXT_DAYS, own_published_duties, short_rest, turnaround_for_candidate,
    )
    zone = zone or db.get(m.Organisation, actor.organisation_id).timezone
    tz = ZoneInfo(zone)
    starts = [aware(duty["start"]).astimezone(tz).date() for _, duty, _ in targets]
    ends = [aware(duty["end"]).astimezone(tz).date() for _, duty, _ in targets]
    pad = timedelta(days=TURNAROUND_CONTEXT_DAYS)
    lo = min(starts) - pad if min(starts) > date.min + pad else date.min
    hi = max(ends) + pad + timedelta(days=1) if max(ends) < date.max - pad - timedelta(days=1) else date.max
    own_duties = own_published_duties(db, actor.department_id, actor.person_id, lo, hi, zone)
    short = short_rest(db, actor, actor.person_id,
                       [duty["id"] for duty in own_duties] + [duty["assignment_id"] for _, duty, _ in targets])
    for item, received, excluded_id in targets:
        exclude = (excluded_id,) if excluded_id else ()
        item["viewer_turnaround"] = turnaround_for_candidate(
            own_duties, zone, received["start"], received["end"],
            exclude_ids=exclude, candidate_id=received["assignment_id"], short=short,
        )


def projection(db, row, cache=None, actor=None):
    publication = cache[m.Publication][row.publication_id] if cache is not None else db.get(m.Publication, row.publication_id)
    person = lambda pid: cache[m.Person][pid] if cache is not None else db.get(m.Person, pid)
    index = cache["assignments"][row.publication_id] if cache is not None else None
    audience = cache["audience_states"] if cache is not None else audience_states(db, [row])
    refusal = None
    if row.status == "accepted" and row.workspace_id is None:
        refusal = cache["prepare_refusals"].get(row.id) if cache is not None else db.scalar(
            select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id, m.SwapEvent.action == "prepare_refused")
            .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))
    publish_refusal = None
    if row.workspace_id is not None and row.status != "published":
        publish_refusal = cache["publish_refusals"].get(row.id) if cache is not None else db.scalar(
            select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id, m.SwapEvent.action == "publish_refused")
            .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))
    audience_facts = audience.get(row.id, {"audience_pending": False, "audience_failed": False})
    delivery_status = ('audience_pending' if audience_facts.get('audience_pending') else
                       'audience_failed' if audience_facts.get('audience_failed') else
                       'no_recipients' if audience_facts.get('no_eligible_recipients') else
                       'notified')
    result = {**record(row, exclude=("expected_content_hash",)), "effective_status": effective_status(db, row, cache),
            "prepare_refusal": refusal.detail if refusal else None,
            "publish_refusal": publish_refusal.detail if publish_refusal else None,
            **audience_facts, "delivery_status": delivery_status,
            "supervision": (cache["supervision"] if cache is not None else supervision(db, [row])).get(row.id, []),
            "proposer_name": person(row.proposer_person_id).display_name,
            "recipient_name": person(row.recipient_person_id).display_name if row.recipient_person_id else None,
            "offered_assignment": summary(publication, row.first_assignment_id, index),
            "counteroffered_assignment": summary(publication, row.second_assignment_id, index)}
    if actor is not None:
        result = read_swap_result(actor, result)
    if actor is not None and public_offer(actor, row):
        projected = {**{key: result[key] for key in ("id", "revision", "kind", "open_offer", "status", "effective_status",
            "expires_at", "created_at", "publication_id", "proposer_person_id", "proposer_name", "offered_assignment")},
            "audience_pending": result.get("audience_pending", False), "audience_count": result.get("audience_count"),
            "no_eligible_recipients": result.get("no_eligible_recipients", False),
            "no_eligible_recipients_reason": result.get("no_eligible_recipients_reason"),
            "delivery_status": result.get("delivery_status"),
            "recipient_person_id": None, "recipient_name": None, "second_assignment_id": None, "counteroffered_assignment": None}
        if cache is None:
            attach_viewer_turnarounds(db, actor, [projected])
        return projected
    if actor is not None and cache is None:
        attach_viewer_turnarounds(db, actor, [result])
    return result


def events_for(db, actor, row, thread=False):
    """Consent history belongs to its participants, including when Undo leads to a different recipient."""
    if public_offer(actor, row):
        return []
    reviewer = actor.permits("coordinator", "approver")
    involved = lambda item: reviewer or actor.person_id in {item.proposer_person_id, item.recipient_person_id}
    rows, at = {}, row
    while at is not None:
        if involved(at):
            rows[at.id] = at
        at = db.get(m.SwapRequest, at.reopened_from_id) if thread and at.reopened_from_id else None
    events = db.scalars(select(m.SwapEvent).where(m.SwapEvent.swap_id.in_(rows))
                       .order_by(m.SwapEvent.created_at, m.SwapEvent.seq))
    result = [record(event) for event in events if event.action != "reopened" or not rows[event.swap_id].reopened_from_id
              or involved(db.get(m.SwapRequest, rows[event.swap_id].reopened_from_id))]
    for event in result:
        if event["action"] == "ended":
            event["reason"] = reason_for(event["reason"], event["detail"], actor.person_id, reviewer)
            event["detail"] = None  # it says whom the reason is about
    if not can_read_private_time(actor):
        for event in result:
            if event["action"] in {"prepare_refused", "publish_refused"}:
                shown = staff_refusal(event["detail"])
                event.update(detail=shown, reason=shown["message"])
    return result


def list_cache(db, actor, rows, summaries=True, *, people=None, assignments=None, department=None, organisation=None):
    """The same projections and live-consent checks as commands, with bounded reads for a whole list page."""
    if not rows:
        return {"audience_states": {}, "supervision": {}, "waiting": set(),
                "prepare_refusals": {}, "publish_refusals": {}, "assignments": {}, "zone": None}
    person_ids = {pid for r in rows for pid in (r.proposer_person_id, r.recipient_person_id) if pid}
    identity_ids = {pid for r in rows for pid in (r.proposer_id, r.recipient_id) if pid}
    pub_ids = {r.publication_id for r in rows}
    asgn_ids = {aid for r in rows for aid in (r.first_assignment_id, r.second_assignment_id) if aid}
    unread = [defer(m.Publication.validation), *([] if summaries else [defer(m.Publication.snapshot)])]
    pub_ws = db.execute(select(m.Publication, m.Workspace).join(m.Workspace, m.Workspace.id == m.Publication.workspace_id)
                        .where(m.Publication.id.in_(pub_ids)).options(*unread, load_only(m.Workspace.archived_at))).all() if pub_ids else []
    now_dt = m.now()
    department = department if department is not None else db.get(m.Department, actor.department_id)
    organisation = organisation if organisation is not None else db.get(m.Organisation, actor.organisation_id)
    today = now_dt.astimezone(ZoneInfo(organisation.timezone)).date()
    cache = {
        m.Publication: {pub.id: pub for pub, _ in pub_ws}, m.Workspace: {ws.id: ws for _, ws in pub_ws},
        m.Person: people if (people is not None and person_ids <= people.keys()) else (
            {row.id: row for row in db.scalars(select(m.Person).where(m.Person.id.in_(person_ids)))} if person_ids else {}),
        m.Department: {department.id: department}, "zone": organisation.timezone, "today": today,
    }
    if identity_ids:
        id_rows = db.execute(select(m.Identity, m.RoleBinding).outerjoin(m.RoleBinding, and_(
            m.RoleBinding.identity_id == m.Identity.id, m.RoleBinding.department_id == actor.department_id))
            .where(m.Identity.id.in_(identity_ids))).all()
        cache[m.Identity] = {ident.id: ident for ident, _ in id_rows}
        cache["roles"] = department_roles(db, actor.department_id, day=today, bindings=[b for _, b in id_rows if b is not None])
    else:
        cache[m.Identity], cache["roles"] = {}, {}
    expired_agreed = [r.id for r in rows if r.status in AGREED_STATES and aware(r.expires_at) <= now_dt]
    need_asgn = any(pub.effective_until is not None for pub in cache[m.Publication].values()) or bool(expired_agreed)
    cache[m.Assignment] = (assignments if (assignments is not None and asgn_ids <= assignments.keys()) else
                           {row.id: row for row in db.scalars(select(m.Assignment).where(m.Assignment.id.in_(asgn_ids)))}
                           if (need_asgn and asgn_ids) else {})
    cache["waiting"] = (set(db.scalars(select(m.SwapRequest.id).where(m.SwapRequest.id.in_(expired_agreed), waits_clause())))
                        if expired_agreed else set())
    if summaries:
        prep_ids = [r.id for r in rows if r.status == "accepted" and r.workspace_id is None]
        pub_ref_ids = [r.id for r in rows if r.workspace_id is not None and r.status != "published"]
        cache["prepare_refusals"] = ({e.swap_id: e for e in db.scalars(select(m.SwapEvent).where(
            m.SwapEvent.swap_id.in_(prep_ids), m.SwapEvent.action == "prepare_refused").order_by(m.SwapEvent.created_at, m.SwapEvent.seq))} if prep_ids else {})
        cache["publish_refusals"] = ({e.swap_id: e for e in db.scalars(select(m.SwapEvent).where(
            m.SwapEvent.swap_id.in_(pub_ref_ids), m.SwapEvent.action == "publish_refused").order_by(m.SwapEvent.created_at, m.SwapEvent.seq))} if pub_ref_ids else {})
        cache["supervision"] = supervision(db, rows)
        cache["audience_states"] = audience_states(db, rows)
        cache["assignments"] = {pub.id: {p["id"]: (shift, p) for shift in pub.snapshot["shifts"] for p in shift["participants"]}
                                for pub in cache[m.Publication].values()}
    else:
        cache["prepare_refusals"], cache["publish_refusals"], cache["supervision"] = {}, {}, {}
    return cache


def rule_neighbours(data, shifts, changed, people, rules):
    """Keep the work influenced by a changed duty in scope for rest and next-day rules."""
    neighbours = set()
    zone = data["organisation"]["timezone"]
    rest = [p for p in rules if p["definition"]["rule"]["kind"] == "min_rest" and p["status"] == "active"]
    transitions = any(p["definition"]["rule"]["kind"] == "forbidden_transition" and p["status"] == "active" for p in rules)
    run_rest = any(p["definition"]["rule"]["kind"] == REST and p["status"] == "active" for p in rules)
    if not rest and not transitions and not run_rest:
        return neighbours
    changed_days = {participation_start_day(p, zone) for s in shifts if s["id"] in changed
                    for p in s["participants"] if p["person_id"] in people} if run_rest else set()
    run_ends = changed_days | {day - ONE_DAY for day in changed_days}
    for pid in people:
        duties = [(shift, p, aware(p["start"]), aware(p["end"])) for shift in shifts if not shift["cancelled"]
                  for p in shift["participants"] if p["person_id"] == pid]
        for policy in rest:
            selected, _ = workload_selected(data, policy, pid, duties)
            for previous, current in workload_predecessors(selected):
                if previous[0]["id"] in changed or current[0]["id"] in changed:
                    neighbours.update((previous[0]["id"], current[0]["id"]))
        if run_ends:
            # Removing the continuation or final duty can bring forward the end of the run.
            neighbours.update(s["id"] for s, p, _, _ in duties if participation_start_day(p, zone) in run_ends)
        if transitions:
            days = {participation_start_day(p, zone) for s, p, _, _ in duties if s["id"] in changed}
            neighbours.update(s["id"] for s, p, _, _ in duties
                              if any(abs((participation_start_day(p, zone) - day).days) <= 1 for day in days))
    return neighbours


_ELIGIBILITY_BASE_CACHE: OrderedDict = OrderedDict()
_ELIGIBILITY_BASE_LOCK = Lock()


def _eligibility_cache_key(db, publication, *, audience, absences):
    """Strictly organisation-scoped read-only cache key for a published rota's Eligibility base."""
    if db.new or db.dirty or db.deleted or db.connection().info.get('rota_write'):
        return None
    from .events import projection_expiry
    eng = db.get_bind().engine
    while hasattr(eng, "_proxied"):
        eng = eng._proxied
    engine_ref = ref(eng)
    dept = db.get(m.Department, publication.department_id)
    if dept is None:
        return None
    org = db.get(m.Organisation, dept.organisation_id)
    if org is None:
        return None
    pub_scope = ((m.Department.organisation_id == org.id) if org.share_people_between_departments
                 else (m.Publication.department_id == dept.id))
    current_pubs = tuple(tuple(row) for row in db.execute(
        select(m.Publication.id, m.Publication.workspace_id, m.Publication.effective_until)
        .join(m.Workspace, m.Workspace.id == m.Publication.workspace_id)
        .join(m.Department, m.Department.id == m.Publication.department_id)
        .where(pub_scope, m.Publication.current.is_(True), m.Workspace.archived_at.is_(None))
        .order_by(m.Publication.id)
    ).all())
    today = aware(m.now()).astimezone(ZoneInfo(org.timezone)).date()
    return (
        engine_ref, org.id, dept.id, publication.id, publication.workspace_id, publication.effective_until,
        org.revision, org.input_revision, org.availability_revision, org.timezone, org.share_people_between_departments,
        dept.revision, dept.catalogue_revision, current_pubs, projection_expiry(db, org.id), today,
        bool(audience), bool(absences),
    )


class Eligibility:
    """One current, in-memory amendment context per lookup; trials use the shared incremental validator."""

    @staticmethod
    def _build_base(db, publication, *, absences):
        from .rota_adjustments import inherited_adjustments
        from .schedule import in_force_snapshot
        # Judged with what was approved for this rota, as every other change to it.
        preview = m.Workspace(id=m.uid(), department_id=publication.department_id, status="draft",
            starts_on=publication.starts_on, ends_on=publication.ends_on, base_publication_id=publication.id,
            revision=1, content_revision=1, rule_adjustments=inherited_adjustments(publication, 'rule_adjustments'),
            target_overrides=inherited_adjustments(publication, 'target_overrides'))
        # Quotas count these copied duties as the candidate amendment's own work.
        own = [{**shift, 'workspace_id': preview.id} for shift in in_force_snapshot(db, publication)["shifts"]]
        # These in-memory trials never publish a fingerprint or an input manifest.
        data = domain_snapshot(db, preview, own_shifts=own, include_fairness=False, include_manifest=False)
        from packages.domain.conditions import active_rules
        if any(p['status'] == 'active'
               and p['definition'].get('severity') == 'mandatory'
               and p['definition']['rule'].get('kind') == 'balance_goal'
               and p['definition']['rule'].get('distribution') == 'share'
               and p['definition']['rule'].get('share_bound') == 'maximum'
               and p['definition']['rule'].get('period') != 'rota'
               for p in active_rules(data['policies'], context=data)):
            data = domain_snapshot(db, preview, own_shifts=own, include_fairness=True, include_manifest=False)
        if not absences:
            data['availability'] = []
            data['rotations'] = [{**row, 'department_available': True} for row in data['rotations']]
            data.pop('rotation_leave_availability', None)
        # Every own session is an exact copy of the in-force publication. There are no staged
        # changes in this new workspace. Keep the issued evidence without computing a whole
        # amendment's affected people and sessions: pair_errors supplies each trial's scope.
        data['_issued_type_versions'] = {shift['id'] for shift in own}
        data['_published_sessions'] = own
        data['_staged_absences'] = set()
        from packages.domain.recurrence import fixed_schedule_people
        fixed_people = fixed_schedule_people(data)
        from .staffing import people_index
        index = people_index(data)
        if not absences:  # Protected time and events that block duties are restrictions in the rules it read: away as well.
            fast = index['fast']
            fast['policies'] = fast['_active_policies'] = [p for p in fast['policies'] if p['definition']['rule']['kind'] != 'restriction']
        base_data = {**index['fast'], '_person_dates_cache': index['dates'],
                     '_fixed_schedule_people': fixed_people}
        from packages.domain.quotas import applicable_policies
        base_data['_quota_policies'] = applicable_policies(base_data)
        focus = frozenset(base_data['focus_ids'])
        base_data['_balance_focus'] = focus
        from .published_changes import department_older_problems_stop
        older_problems_stop = department_older_problems_stop(db, publication.department_id)
        shifts = {shift["id"]: shift for shift in index["live"]}
        assignments = {p["id"]: (shift, p) for shift in index["live"] for p in shift["participants"]}
        spans = index["times"]
        # Swaps never change session envelopes or locations; prepare their shared location/time index once.
        base_data['_resource_shifts'] = index['live']
        if shifts:
            first = next(iter(shifts.values()))
            resource_sessions(base_data, index['live'], first['location_id'], *spans[first['id']])
        by_span = {}
        for sid, span in spans.items():
            by_span.setdefault(span, set()).add(sid)
        by_person = {pid: {s["id"] for s, _, _, _ in duties} for pid, duties in index["duties"].items()}
        return {
            "data": base_data, "index": index, "focus": focus, "older_problems_stop": older_problems_stop,
            "shifts": shifts, "assignments": assignments, "spans": spans, "by_span": by_span, "by_person": by_person,
        }

    def __init__(self, db, publication, *, audience=False, absences=True, reader=None, reuse_base=False,
                 overtime_assignment=None):
        """`absences=False`: as if nobody were away, for what may be said to staff (stands_without_absences). `reader`: see `for_reader`."""
        cache_key = _eligibility_cache_key(db, publication, audience=audience, absences=absences) if reuse_base else None
        base = None
        if cache_key is not None:
            with _ELIGIBILITY_BASE_LOCK:
                base = _ELIGIBILITY_BASE_CACHE.get(cache_key)
                if base is not None:
                    _ELIGIBILITY_BASE_CACHE.move_to_end(cache_key)
        if base is None:
            base = self._build_base(db, publication, absences=absences)
            if cache_key is not None:
                engine_ref, org_id = cache_key[0], cache_key[1]
                with _ELIGIBILITY_BASE_LOCK:
                    for old_key in [k for k in _ELIGIBILITY_BASE_CACHE
                                    if k[0]() is None or (k[0] == engine_ref and k[1] == org_id
                                                          and k[3] == publication.id and k != cache_key)]:
                        _ELIGIBILITY_BASE_CACHE.pop(old_key, None)
                    _ELIGIBILITY_BASE_CACHE[cache_key] = base
                    _ELIGIBILITY_BASE_CACHE.move_to_end(cache_key)
                    while len(_ELIGIBILITY_BASE_CACHE) > 16:
                        _ELIGIBILITY_BASE_CACHE.popitem(last=False)
        self.overtime_assignment = overtime_assignment
        self.audience, self.reader = audience, reader  # `reader`: see `for_reader`
        self.without_absences = None if absences else self
        self.source = db, publication
        self.index = base["index"]
        self.data = {**base["data"], "_assignment_presence_cache": {}}
        self.focus = base["focus"]
        self.older_problems_stop = base["older_problems_stop"]
        self.shifts = base["shifts"]
        self.assignments = base["assignments"]
        self.spans = base["spans"]
        self.by_span = base["by_span"]
        self.by_person = base["by_person"]
        self.near = {}
        self.row_contexts = {}
        self._promised = None
        # Unchanged peers' session checks, shared by trials with the same people and focus (see `pair`).
        self.peer_checks = {}
        self.side_reads = {}
        self.side_checks = {}  # what a session lacked before the change, and what the change leaves as it was (see `marked`)

    @property
    def promised(self):
        if self._promised is None:
            db, publication = self.source
            self._promised = promised_duties(db, publication.department_id, [publication.id])
        return self._promised

    def marked(self, errors, trial, shifts, focus, sessions, whole):
        """These mandatory problems, those the same duties had as published marked as such. `whole`: one of them is about
        somebody's own duties, over days, which are another colleague's in each trial. What a session lacks is the same
        whoever could take the duty, so without such a problem it is read once: for the sessions the problems name, of the duties
        at their time."""
        from packages.domain.published_problems import duties_of, mandatory, mark_already_published, problem_key, remembered, windows_to_count
        if not self.side_reads:  # the same published findings are asked about for every colleague
            self.side_reads = {'read': remembered(mandatory), 'key': remembered(problem_key)}
        people = trial['_partial']['people'] if whole else frozenset()
        if not whole:
            sessions = set(sessions) & set().union(*map(duties_of, errors))
            near = self.touching(sessions)
            shifts = [shift for shift in shifts if shift['id'] in near]
            focus = sorted({shift['id'] for shift in shifts}.intersection(focus))
        published = [self.shifts[shift['id']] for shift in shifts]

        def check(rota, rows=None, **more):
            # The rows of the two people differ from trial to trial, those of a session's own duties only by who is on them.
            key = None if whole or rows else (frozenset(sessions), tuple(focus), json.dumps([[shift['id'], shift['participants']] for shift in rota], default=str))
            if key in self.side_checks:
                return self.side_checks[key]
            data = {**trial, 'shifts': rota, 'focus_ids': focus, '_participation_cache': {}, '_series_candidate_cache': {},
                    '_supervision_commitments': self.data['_supervision_commitments'] if rota is published else supervision_commitments({'shifts': rota}),
                    '_partial': {'shifts': sessions, 'people': people, 'include_resources': True}, **more}
            if rows:
                data.update(rows)
                data['_person_rows'] = index_person_rows(data)
                data['_trial_boundary_inputs'] = coverage_boundary_inputs(data)
            found = evaluate(data, explain_findings=False)
            found = {**found, 'findings': found['session_findings'] + found['person_findings']}
            if key is not None:
                self.side_checks[key] = found
            return found
        return mark_already_published(errors, check(published, _windows_to_count=windows_to_count(errors)), shifts, published,
                                      trial, lambda rota, rows: check(rota, rows)['findings'], **self.side_reads)

    def touching(self, ids):
        """Every session at the time of one of these."""
        spans = {self.spans[sid] for sid in ids}
        for span in spans - self.near.keys():
            self.near[span] = {sid for other, keys in self.by_span.items() if overlaps(*span, *other) for sid in keys}
        return set().union(*(self.near[span] for span in spans))

    def has_already(self, shift, person_id):
        return any(p["person_id"] == person_id for p in shift["participants"])

    def refused_as_there(self, person_id):
        """Somebody who has the session already is refused for that reason alone: nothing else about it is checked."""
        findings = self.for_reader([{"code": "DUPLICATE_PARTICIPATION", "person_id": person_id}], {}, ())
        if self.reader is None:
            self.concerned = [(findings[0], None)]
        return s.SwapEligibility(eligible=False, message=findings[0]["message"], findings=findings).model_dump()

    def pair(self, first_id, second_id, expires_at=None, recipient_id=None, *, public_only=False):
        self.offered_blocked = False  # early refusals (e.g. expiry) never evaluate the offered duty
        one, first = self.assignments[first_id]
        two, second = self.assignments[second_id] if second_id else (None, None)
        if second is not None and expires_at is not None and aware(expires_at) > aware(second["start"]):
            message = "The proposed expiry must precede both assignments"
            return s.SwapEligibility(eligible=False, message=message,
                findings=[{"code": "SWAP_EXPIRY", "message": message}]).model_dump()
        recipient_id = second["person_id"] if second is not None else recipient_id
        if self.has_already(one, recipient_id):
            return self.refused_as_there(recipient_id)
        people = {first["person_id"], recipient_id}
        replacements = {first_id: recipient_id}
        changed = {one["id"]}
        if second is not None:
            replacements[second_id] = first["person_id"]
            changed.add(two["id"])
        # Peers remain visible to pooled cover/limits; only the exchanged sessions change their participants.
        adjacent = self.touching(changed) & self.focus
        touched = (changed & self.focus) if self.audience else adjacent
        # Keep whole person histories and every overlapping peer needed by cover/supervision/session checks.
        context = set().union(*(self.by_person.get(pid, set()) for pid in people))
        context.update(self.touching(adjacent))
        shifts = []
        for sid in sorted(context):
            shift = self.shifts[sid]
            if sid in changed:
                participants = joined_participants(self.data, shift, replacements)
                if self.overtime_assignment == first_id and sid == one["id"]:
                    from packages.domain.generation import allocation_overtime_allowed
                    participants = [{**p, "overtime": True} if p["id"] == first_id else p for p in participants]
                    joining = next(p for p in participants if p["id"] == first_id)
                    if not allocation_overtime_allowed(self.data, shift, recipient_id, participant=joining):
                        return self.refused([{"code": "OVERTIME_NOT_ALLOWED", "message": "Overtime is not available."}])
                shift = {**shift, "participants": participants}
            shifts.append(shift)
        unsupervised = [{"code": "SUPERVISION_PAIRING", "shift_id": shift["id"], "person_id": pid}
                        for shift in shifts if shift["id"] in changed for pid in left_without(self.shifts[shift["id"]], shift)]
        # The trainees named to whoever goes: what is about them is about who takes them over.
        self.handed = {(sid, p["person_id"]) for sid in changed for p in self.shifts[sid]["participants"]
                       if p.get("supervisor_person_id") in {q["person_id"] for q in self.shifts[sid]["participants"] if q["id"] in replacements}}
        self.changed, before = changed, [self.shifts[shift["id"]] for shift in shifts]
        # Patch the department's reservation index for the exchanged duties only. The context holds every duty that
        # overlaps a checked session, so the other reservations a supervisor check reads are the same.
        from .staffing import _trial_supervision_commitments
        commitments = self.data['_supervision_commitments']
        for shift in shifts:
            if shift['id'] in changed:
                commitments = _trial_supervision_commitments({'_supervision_commitments': commitments},
                                                             self.shifts[shift['id']], shift['participants'])
        neighbours = rule_neighbours(self.data, shifts, changed, people, self.index["fast"]["policies"]) & self.focus
        zone = ZoneInfo(self.data["organisation"]["timezone"])
        focus = touched | neighbours
        present = frozenset(people | {p["person_id"] for shift in shifts for p in shift["participants"]})
        if present not in self.row_contexts:
            rows = {name: [r for pid in sorted(present) for r in rows_by_person.get(pid, ())]
                    for name, rows_by_person in self.index["rows_of"].items() if name in self.data}
            # Coverage windows split at these people's dated memberships and authority: prepare them once.
            self.row_contexts[present] = {**rows, '_trial_boundary_inputs': coverage_boundary_inputs({**self.data, **rows})}
        errors, waits, where, after = None, [], (focus, touched, neighbours, adjacent, people, changed), shifts
        for shifts in self.supervised(shifts, changed, replacements, commitments):
            found, older = self.pair_errors(shifts, focus, touched, neighbours, adjacent, people, changed, commitments, present, zone)
            found = [*found, *unsupervised]
            if errors is None or not found and (errors or not older):
                errors, waits, after = found, older, shifts
            if not errors and not waits:
                after = shifts
                break
        self.made, self.sides = None, ((before, *where, self.data['_supervision_commitments'], present, zone), (after, *where, commitments, present, zone))
        # The recipient cannot take the offered duty whatever they give back (see `recipient`).
        self.offered_blocked = any(f["code"] in RECIPIENT_DUTY_CODES and f.get("shift_id") == one["id"]
                                   and f.get("person_id") == recipient_id for f in errors)
        # Whoever may not have the duty is refused for that, with what else is about the two. They never count as cover there,
        # so what the session would lack says something about the others on it.
        if any(f["code"] in RECIPIENT_DUTY_CODES and f.get("shift_id") in changed and f.get("person_id") in people for f in errors):
            errors, waits = [f for f in errors if f.get("person_id") in people], []
        errors = [{**f, "code": "UNAVAILABLE"} if self.elsewhere(f) else f for f in errors]
        waits = [f for f in errors if self.of_the_rota(f, people)] + waits
        concerning = [f for f in errors if not self.of_the_rota(f, people)]
        if any(f["code"] in HINDRANCES and f.get("person_id") in people for f in concerning):
            # Whoever cannot have the duty then is refused for that: what follows from some kinds only would tell which it is.
            concerning = sorted((f for f in concerning if f.get("person_id") in people and f["code"] not in SUPERVISION_CODES),
                                key=lambda f: f["code"] not in HINDRANCES)
        named = staff_overlap_labels(concerning)
        takes = {one["id"]: recipient_id, **({two["id"]: first["person_id"]} if two is not None else {})}
        findings = self.for_reader(named, takes, {one["id"]} if public_only else changed)
        # The rota's own problem, about neither of the two. Only a reader of the whole rota gets the exact words.
        # A colleague-specific refusal is the only answer for that colleague. A rota-level wait
        # is exposed only when no such finding exists, so it cannot obscure who must act.
        if not findings and (waits or errors):
            if self.reader is None:
                findings = [{"code": SWAP_WAITS, "message": self.older(f)} for f in waits or errors]
                self.concerned = [(f, None) for f in findings]
            else:
                findings = [{"code": SWAP_WAITS, "message": SWAP_WAITS_MESSAGE}]
        elif self.reader is None:
            # Each with the person it is about, who is never part of the answer.
            self.concerned = [(f, about.get("person_id")) for f, about in zip(findings, named)]
        findings = list({(f["code"], f["message"]): f for f in findings}.values())  # Two gaps can read the same.
        return s.SwapEligibility(eligible=not findings, message=findings[0]["message"] if findings else None,
                                 findings=findings).model_dump()

    def supervised(self, shifts, changed, replacements, commitments):
        """These sessions with each trainee who comes by the swap under somebody there who may supervise them, one way after
        the other: the two may swap if one of them passes. Nobody who may: the sessions as they are, for the check to say."""
        data = {**self.data, '_supervision_commitments': commitments}
        ways = [shifts]
        for index, shift in enumerate(shifts):
            for p in shift['participants'] if shift['id'] in changed else ():
                if p['id'] not in replacements or not (intervals := trainee_intervals(data, shift, p)):
                    continue
                able = sorted(q['person_id'] for q in shift['participants'] if q is not p
                              and all(qualified_supervisor(data, shift, q, a, b) for a, b in intervals))
                if able:
                    ways = [[*way[:index], {**shift, 'participants': [
                        {**q, 'supervisor_person_id': pid} if q is p else q for q in shift['participants']]}, *way[index + 1:]]
                        for way in ways for pid in able]
        return ways

    def pair_errors(self, shifts, focus, touched, neighbours, adjacent, people, changed, commitments, present, zone, *, raw=False):
        if present not in self.row_contexts:
            rows = {name: [r for pid in sorted(present) for r in by_person.get(pid, ())]
                    for name, by_person in self.index["rows_of"].items() if name in self.data}
            # Coverage windows split at these people's dated memberships and authority: prepare them once.
            self.row_contexts[present] = {**rows, '_trial_boundary_inputs': coverage_boundary_inputs({**self.data, **rows})}
        trial = {**self.data, "shifts": shifts, "focus_ids": sorted(focus),
            '_staffing_selection_source': self.index['fast'], '_participation_cache': {}, '_series_candidate_cache': {},
            '_categories_cache': {}, '_capabilities_cache': {},
            '_supervision_commitments': commitments, '_reuse_supervision_commitments': True,
            "_partial": {"shifts": touched, "people": people, "include_resources": True, 'reuse_sessions': True,
                         **({'coverage_focus': touched} if self.audience else {})}, "quota_subjects": people,
            **self.row_contexts[present],
            "quota_dates": (min(self.spans[s][0] for s in changed).astimezone(zone).date().isoformat(),
                            max(self.spans[s][1] for s in changed).astimezone(zone).date().isoformat())}
        # Colleagues' return duties often share one time, so every trial re-checks the same peers. A session's checks
        # are reused only while its object, participants, supervisor commitments and concurrent leads match. The peer
        # check below also reuses this trial's exchanged duties: their checks read focus only for their own duty, and
        # for a capacity error, which stops the trial here.
        peers = frozenset(adjacent | neighbours)
        checks = self.peer_checks.setdefault((present, peers), {})
        result = evaluate(trial, explain_findings=False, session_cache=checks)
        def mandatory(result, focus, sessions):
            """What the exchange causes or makes worse; and what the published rota had already, where that stops a swap."""
            errors = [f for f in result["session_findings"] + result["person_findings"] if f["severity"] == "error"]
            if raw:
                return errors, []
            # Most colleagues are out at once: a duty they get and may not have, and nothing else. Only beside another problem is
            # the published rota asked, so that a refusal names nothing it had already.
            if all(f["code"] in RECIPIENT_DUTY_CODES and f.get("shift_id") in changed and f.get("person_id") in people for f in errors):
                return errors, []
            errors = self.marked(errors, trial, shifts, sorted(focus), sessions, any(f["severity"] == "error" for f in result["person_findings"]))
            return ([f for f in errors if not f.get('already_published')],
                    [f for f in errors if f.get('already_published')] if self.older_problems_stop else [])
        errors, waits = mandatory(result, focus, touched)
        # Sessions beside the exchanged ones count too, but only inspect those peers when the swap itself can pass.
        if adjacent - touched and not errors:
            result = evaluate({**trial, 'focus_ids': sorted(peers),
                '_partial': {'shifts': adjacent, 'people': people, 'include_resources': True, 'reuse_sessions': True}},
                explain_findings=False, session_cache=checks)
            errors, waits = mandatory(result, peers, adjacent)
        # Staff receive the validator's messages, never private input rows or unrelated duty/person identifiers.
        return errors, waits

    def of_the_rota(self, finding, people):
        """Whether this is about somebody who is not in the swap, or about something the duty lacked before it: never a reason
        about the two, and the same answer whether that person is away, has no room or may not do it. What is about the duty
        itself (its clinic, its room, its setup) concerns the two."""
        code, pid, sid = finding['code'], finding.get('person_id'), finding.get('shift_id')
        if code in GAPS:
            return not self.made_by_the_swap(finding) and (code != 'SUPERVISION_GAP' or self.led_by_others(sid, people))
        if code == 'SUPERVISION_PAIRING' and pid in people:
            return self.led_by_others(sid, people)  # a trainee who comes, and nobody there can take them
        if pid is not None:
            return pid not in people and (sid, pid) not in self.handed
        return sid is not None and sid not in self.changed

    def led_by_others(self, sid, people):
        """Whether somebody else supervises there, or is named to a trainee there and may no longer do it: that is about them."""
        shift = self.shifts[sid]
        named = {p.get('supervisor_person_id') for p in shift['participants']}
        return any(p['person_id'] not in people and (p['person_id'] in named or role_on_duty(self.data, shift, p) == 'supervisor')
                   for p in shift['participants'])

    def made_by_the_swap(self, finding):
        """Whether the swap itself makes this gap or makes it larger: the shared check of the duties before it and after it, as
        if nobody were away, compared as for any other change of the staff."""
        def of(f):
            return f['code'], f.get('shift_id'), f.get('rule_id'), (f.get('detail') or {}).get('capability_id')
        if self.made is None:
            from .staffing import _new_candidate_findings
            self.without_absences = self.without_absences or Eligibility(*self.source, audience=self.audience, absences=False)
            before, after = ({'findings': self.without_absences.pair_errors(*side, raw=True)[0]} for side in self.sides)
            self.made = {of(f) for f in _new_candidate_findings(before, after)}
        return of(finding) in self.made

    def elsewhere(self, finding):
        """A double booking with a duty of another department: staff here cannot see that duty, so it is no reason to name."""
        pair = (finding.get('detail') or {}).get('overlap') or {}
        return finding['code'] == 'TIME_OVERLAP' and any(
            type_department(self.data, self.shifts[sid]) != self.data['workspace']['department_id']
            for sid in (pair.get('shift_id'), pair.get('other_shift_id')) if sid in self.shifts)

    def older(self, finding):
        """The rota's own problem for whoever repairs it: who, which duty, what."""
        from .finding_privacy import generic_message, is_other_department_rest_finding
        person, shift = self.data['people'].get(finding.get('person_id')), self.shifts.get(finding.get('shift_id'))
        when = aware(shift['start']).astimezone(ZoneInfo(self.data['organisation']['timezone'])).strftime('%a %d %b %H:%M') if shift else ''
        policies = self._policies_by_id if hasattr(self, '_policies_by_id') else None
        if policies is None:
            policies = self._policies_by_id = {p['id']: p for p in self.data.get('policies') or () if isinstance(p, dict) and p.get('id')}
        message = (generic_message(finding['code'])
                   if is_other_department_rest_finding(finding, policies, self.data['workspace']['department_id'])
                   else finding.get('message'))
        return ' · '.join(part for part in (person and person['display_name'], shift and f"{shift['type_snapshot']['name']} {when}",
                                            message) if part)

    def for_reader(self, findings, takes, public_ids):
        """Every finding in words for the reader. For a staff reader what lies with themselves or with the duty keeps its
        words and comes first; whatever lies with the colleague is one answer, however much there is of it."""
        def own(finding):
            if finding.get("person_id"):
                return finding["person_id"] == self.reader
            return finding["code"] in AUDIENCE_WORDS or takes.get(finding.get("shift_id")) == self.reader
        named = findings if self.reader is None else [f for f in findings if own(f)]
        return [{"code": f["code"], "message": self.explain(f, public_ids)} for f in named] + (
            [] if len(named) == len(findings) else [{"code": COLLEAGUE_NOT_FREE, "message": COLLEAGUE_NOT_FREE_MESSAGE}])

    def explain(self, finding, public_ids):
        """Name only the offered duty or duties explicitly selected by the participants."""
        pid, sid = finding.get('person_id'), finding.get('shift_id')
        shift = self.shifts.get(sid) if sid in public_ids else None
        typ = shift['type_snapshot']['name'] if shift else 'a duty in this swap'
        if finding['code'] == 'NOT_ELIGIBLE':
            from packages.domain.validation import effective_type_definition, qualification_failures
            failures = qualification_failures(self.data, pid, shift, effective_type_definition(self.data, shift),
                aware(finding.get('start') or shift['start']), aware(finding.get('end') or shift['end'])) if shift else []
            clinic = next((self.data['services'][f['service_id']]['name'] for f in failures if f['code'] == 'ELIGIBILITY_MISSING'), typ)
            return f'The person taking this duty is not eligible for {clinic} for the full duty.'
        if finding['code'] in PRIVATE_TIME_WORDS:
            return f"The person taking {typ} {PRIVATE_TIME_WORDS[finding['code']]}"
        if finding['code'] == 'TIME_OVERLAP':
            start = finding.get('start') or shift and shift.get('start')  # also of a duty that the swap is not about: it is published
            when = aware(start).astimezone(ZoneInfo(self.data['organisation']['timezone'])).strftime('%a %d %b %H:%M') if start else ''
            return f'A person in this swap already has another duty {when}. Offer the overlapping duty in return or choose a different duty.'
        reasons = {
            'MIN_REST': 'This swap leaves too little rest between duties.',
            DUTY_RUN_CODES[REST]: 'This swap leaves too little rest after a run of duties.',
            DUTY_RUN_CODES[CAP]: 'This swap would exceed the limit on consecutive duty days.',
            'FORBIDDEN_TRANSITION': 'These duties cannot be worked on consecutive days.',
            'QUOTA_ABOVE_MAXIMUM': 'This swap would exceed a person’s duty limit.',
            'BALANCE_GOAL': 'This swap would exceed a person’s maximum duty share.',
            'MAX_DUTIES': 'This swap would exceed a person’s duty limit.',
            'QUOTA_BELOW_MINIMUM': 'This swap would leave a person below their required duty count.',
            'CAPABILITY_GAP': 'This swap would leave a duty without the required skills.',
            'SUPERVISION_PAIRING': 'This swap would leave a duty without the required supervision.',
            # Neither says who is the trainee: the person taking the duty can be either of the two.
            'SUPERVISION_GAP': 'This swap would leave a duty without the required supervision.',
            'SUPERVISION_RANK': 'The trainee and the supervisor on this duty may not be paired.',
            'SUPERVISOR_CAPACITY': 'A supervisor on this duty would have more trainees than allowed.',
            'SUPERVISOR_SCOPED_CAPACITY': 'A supervisor on this duty would have more trainees than allowed.',
            'ATTACHMENT_PAIRING': 'A trainee on this duty is attached to another supervisor.',
            'RESOURCE_CAPACITY': 'Too many people would work at the same place at that time.',
            'CALENDAR_CLOSED': 'The clinic or location is closed for this duty.',
        }
        return reasons.get(finding['code'], 'This swap fails a required scheduling check. Ask the coordinator to arrange cover.')

    def staying_participant_away(self, first_id):
        """An unexcused absence on the offered session survives every exchange and supervision choice."""
        from packages.domain.assignment_override import has_override_reason
        from packages.domain.validation import unavailability_overlaps
        shift, _ = self.assignments[first_id]
        # Capacity closures may be projected again when participants change.
        if shift['id'] not in self.focus or self.data.get('_series_state_cache', {}).get('has_capacity_evidence'):
            return False
        return any(p['id'] != first_id and not has_override_reason(p)
                   and any(unavailability_overlaps(self.data, p['person_id'], aware(p['start']), aware(p['end'])))
                   for p in shift['participants'])

    def recipient(self, first_id, person_id, expires_at=None, kind="exchange"):
        if kind == "give":
            return self.pair(first_id, None, expires_at, recipient_id=person_id, public_only=True)
        one, offered = self.assignments[first_id]
        if self.has_already(one, person_id):
            return self.refused_as_there(person_id)
        failures = []
        # The earliest first, never by id: the first reason is the headline.
        held = [(self.shifts[sid], p["id"]) for sid in sorted(self.by_person.get(person_id, set()) & self.focus, key=self.spans.__getitem__)
                if sid != one["id"] and not inactive(self.shifts[sid]) and not self.shifts[sid]["locked"] for p in self.shifts[sid]["participants"]
                if p["person_id"] == person_id and aware(p["start"]) > m.now() and p["id"] not in self.promised]
        # A duty the reader already works on could never come back to them: its reason counts only where there is no other.
        others = [(shift, second_id) for shift, second_id in held if offered["person_id"] not in {p["person_id"] for p in shift["participants"]}]
        for _, second_id in others or held:
            result = self.pair(first_id, second_id, expires_at, public_only=True)
            if result["eligible"]:
                return result
            failures.extend(result["findings"])
            if self.offered_blocked:
                # One trial per such colleague instead of one per return duty they hold.
                return self.refused(result["findings"])
        if not failures:
            failures = [{"code": "SWAP_RETURN_REQUIRED", "message": "This colleague has no future duty available to offer in return on this rota."}]
        failures = [f for f in failures if f["code"] != SWAP_WAITS] or failures  # as for one duty in return (pair)
        return self.refused(list({(f["code"], f["message"]): f for f in failures}.values()))

    def refused(self, findings):
        # One answer for a colleague who can't take it, however many of their return duties were tried.
        findings = [f for f in findings if f["code"] == COLLEAGUE_NOT_FREE] or findings
        return s.SwapEligibility(eligible=False, message=findings[0]["message"], findings=findings).model_dump()


def left_without(before, after):
    """The trainees who stay on this session and lose the supervisor named to them, as whoever comes may not take them over
    (joined_participants). Also where the duty does not ask for named pairs: nobody decided to leave them without one."""
    named = {p["person_id"] for p in before["participants"] if p.get("supervisor_person_id")}
    return [p["person_id"] for p in after["participants"] if p["person_id"] in named and not p.get("supervisor_person_id")]


def read_option(actor, result):
    """A refusal can disclose a colleague's return duties even when the finding names the reader."""
    if result["eligible"] or can_read_private_time(actor):
        return result
    return neutral_refusal()


def neutral_refusal():
    return {"eligible": False, "message": COLLEAGUE_NOT_FREE_MESSAGE,
            "findings": [{"code": COLLEAGUE_NOT_FREE, "message": COLLEAGUE_NOT_FREE_MESSAGE}]}


def recipient_options(actor, preview, first_id, people, kind):
    # Only this staff list collapses every refusal (even no return duty) to the same answer.
    # Planners, invitation audiences and commands still need the ordered, return-specific findings.
    blocked = (not can_read_private_time(actor) and preview.older_problems_stop
               and preview.staying_participant_away(first_id))
    return [{"id": person.id, "display_name": person.display_name,
             **(neutral_refusal() if blocked else read_option(actor, preview.recipient(first_id, person.id, kind=kind)))}
            for person in people]


def require_eligible(result):
    if not result["eligible"]:
        raise Problem(422, "SWAP_INELIGIBLE", result["message"] or "This swap fails mandatory validation",
                      {"findings": result["findings"]})


def nobody_reason(failures):
    """Use the commonest audience explanation, with no text from individual findings."""
    reasons = Counter(AUDIENCE_WORDS.get(f["code"], UNKNOWN_AUDIENCE_REASON) for f in failures)
    return max(reasons, key=lambda reason: (reasons[reason], reason != UNKNOWN_AUDIENCE_REASON, reason)) if reasons else NO_OTHER_STAFF


def eligible_staff(db, publication, assignment_id, expires_at, kind, *, failures=None, stop_after_first=False, preview=None):
    """Freeze the invitation audience once, sharing one validator context across all current staff."""
    department = db.get(m.Department, publication.department_id)
    roles, today = department_roles(db, department.id), _local_today(db, department.id)
    pairs = list(db.execute(select(m.Identity, m.Person).join(m.Person, m.Person.id == m.Identity.person_id).where(
        m.Identity.id.in_([iid for iid, names in roles.items() if "staff" in names]),
        m.Identity.disabled.is_(False), active_people_on(today),
        m.Person.organisation_id == department.organisation_id)))
    cache = {m.Department: {department.id: department}, m.Identity: {i.id: i for i, _ in pairs},
             m.Person: {p.id: p for _, p in pairs}, "roles": roles, "today": today}
    proposer = db.get(m.Assignment, assignment_id).person_id
    people = {p.id for i, p in pairs if p.id != proposer and staff_identity(db, i.id, p.id, department.id, cache)}
    if not people:
        return set()
    preview = preview or Eligibility(db, publication, audience=True, reader=proposer)
    eligible = set()
    for pid in sorted(people):
        result = preview.recipient(assignment_id, pid, expires_at, kind)
        if result['eligible']:
            eligible.add(pid)
            if stop_after_first:
                break
        elif failures is not None:
            failures.extend(result['findings'])
    return eligible


def audience_states(db, rows):
    keys = [f"swap:{r.id}:1:{'reopened' if r.reopened_from_id else 'offered'}" for r in rows
            if r.open_offer and r.status == "offered" and r.recipient_person_id is None and aware(r.expires_at) > m.now()]
    return {payload["swap_id"]: {"audience_pending": bool(payload.get("audience_pending")),
                                 "audience_failed": bool(payload.get("audience_failed")),
                                 "audience_count": payload.get("audience_count"),
                                 'no_eligible_recipients_reason': stored_audience_reason(payload.get('no_eligible_recipients_reason')),
                                 "no_eligible_recipients": payload.get("audience_count") == 0 and not payload.get("audience_pending") and not payload.get("audience_failed")}
            for payload in db.scalars(select(m.Outbox.payload).where(m.Outbox.event_key.in_(keys)))} if keys else {}


def supervision(db, rows):
    """{swap: who comes by it as a trainee, and the supervisor named for them} for the swaps that wait for approval: nobody
    asked the two whom they want, so they read the name before it counts."""
    waiting = [row for row in rows if row.status == "reviewing"]
    if not waiting:
        return {}
    A, S = m.Assignment, m.Shift
    session = func.coalesce(S.lineage_id, S.id)  # a time, type and place can have two: a closed session beside a new one
    given = {ident: at for ident, at in db.execute(select(A.id, session).join(S, S.id == A.shift_id).where(
        A.id.in_([ident for row in waiting for ident in (row.first_assignment_id, row.second_assignment_id) if ident])))}
    named = {(workspace, person, at): supervisor for workspace, person, supervisor, at in db.execute(
        select(S.workspace_id, A.person_id, A.supervisor_person_id, session).join(S, S.id == A.shift_id).where(
            S.workspace_id.in_([row.workspace_id for row in waiting]), A.supervisor_person_id.is_not(None),
            A.person_id.in_({pid for row in waiting for pid in (row.proposer_person_id, row.recipient_person_id)})))}
    if not named:
        return {}
    called = dict(db.execute(select(m.Person.id, m.Person.display_name).where(
        m.Person.id.in_({pid for key, supervisor in named.items() for pid in (key[1], supervisor)}))).all())
    return {row.id: [{"person_id": person, "person": called[person], "supervisor_person_id": supervisor, "supervisor": called[supervisor]}
                     for taken, person in ((row.first_assignment_id, row.recipient_person_id), (row.second_assignment_id, row.proposer_person_id))
                     if taken in given and (supervisor := named.get((row.workspace_id, person, given[taken])))] for row in waiting}


def open_stamp(db, department_id):
    """The open offers, each with the notice that audience_states() reads: one that expires leaves without a write."""
    S, O = m.SwapRequest, m.Outbox
    key = 'swap:' + S.id + ':1:' + case((S.reopened_from_id.is_not(None), 'reopened'), else_='offered')
    # Looked up by its unique key: a join would read the whole outbox.
    notice = select(O.revision).where(O.event_key == key).scalar_subquery()
    version = cast(S.revision, Text) + '|' + func.coalesce(cast(notice, Text), '')
    return row_revision_stamp(db, select(S.id, version.label('revision')).where(
        S.department_id == department_id, S.status.in_(OPEN_STATES), live_until_clause() > m.now()))


def earlier_forms(db, row):
    """Every earlier form of a swap, newest first, back to its beginning: through publications and Undo alike."""
    while row.reopened_from_id:
        row = db.get(m.SwapRequest, row.reopened_from_id)
        yield row


def continued_offers(db, row):
    """The earlier forms of an open offer that publications carried on, newest first. An Undo keeps the publication and
    starts anew, as its colleagues heard in between that the offer was taken; one that came before anybody heard does not."""
    while row.reopened_from_id:
        earlier = db.get(m.SwapRequest, row.reopened_from_id)
        # On the same version without an Undo: its change was made anew (prepare_again).
        if earlier.publication_id == row.publication_id and db.scalar(select(m.SwapEvent.id).where(
                m.SwapEvent.swap_id == earlier.id, m.SwapEvent.action == "undo").limit(1)) and not db.scalar(select(m.Outbox.id).where(
                m.Outbox.state == "superseded",
                m.Outbox.event_key.in_([f"swap:{earlier.id}:2:{step}" for step in ("accept", "counteroffer", "withdraw", "reject")]))):
            return
        yield earlier
        row = earlier


def open_answers(db, department_id, identity_id):
    """The swaps whose answer this sign-in can confirm now, each with its earlier forms that had this same answer. Asked of
    the swap itself: however it ends or stops, the notice that asks for the confirmation goes, and it is back with it."""
    S = m.SwapRequest
    waiting = [row for row in db.scalars(select(S).where(S.department_id == department_id, S.proposer_id == identity_id,
                   S.open_offer.is_(True), S.status == "counteroffered", S.expires_at > m.now()))
               if effective_status(db, row) == "counteroffered"]
    # The form that was answered: the notice names that one, and what goes on from it since keeps its answer.
    E = m.SwapEvent
    return {next((form.id for form in (row, *earlier_forms(db, row)) if db.scalar(select(E.id).where(
        E.swap_id == form.id, E.action.in_(("accept", "counteroffer"))).limit(1))), row.id) for row in waiting}


def offer_notice(db, row):
    return db.scalar(select(m.Outbox).where(m.Outbox.event_key ==
                                            f"swap:{row.id}:1:{'reopened' if row.reopened_from_id else 'offered'}"))


def told_before(db, row):
    """Who knows of this same offer from before a publication carried it on: by its notice, or as the one who reopened it."""
    told = set()
    for earlier in continued_offers(db, row):
        notice = offer_notice(db, earlier)
        if notice is None or notice.state in {"superseded", "failed"}:
            continue
        told.update(notice.payload["person_ids"])
        if earlier.reopened_from_id:
            told.add(db.scalar(select(m.Identity.person_id).where(m.Identity.id == notice.payload.get("actor_id"))))
    return told


def tell_owner(db, row, outcome, *, reason=None):
    """One notice that nobody can take the offer now, not again while each publication ends the same way."""
    for earlier in continued_offers(db, row):
        notice = offer_notice(db, earlier)
        state = notice.payload if notice is not None else {}
        same = (state.get("audience_failed") if outcome == "audience_failed" else
                not state.get("audience_failed") and not state.get("audience_pending") and state.get("audience_count") == 0)
        if not same:
            break
        if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == f"swap:{earlier.id}:1:{outcome}")):
            return
    outbox(db, system_actor(db, row.department_id), f"swap:{row.id}:{row.revision}:{outcome}", "swap",
           {"swap_id": row.id, "person_ids": [row.proposer_person_id], "notice": outcome,
            "no_eligible_recipients_reason": reason})


def _refused_automation(columns, paused):
    """Open offers without colleagues only because their department's automation was refused as a disabled sign-in.
    One found dead once (resume_audience) is not among them again. A paused organisation's wait until it goes on."""
    S, J, I, D = m.SwapRequest, m.Job, m.Identity, m.Department
    return (select(*columns).select_from(S).join(D, D.id == S.department_id)
        .join(m.Outbox, m.Outbox.event_key == 'swap:' + S.id + ':1:reopened')
        .join(I, and_(I.issuer == SWAP_AUTOMATION_ISSUER, I.subject == S.department_id))
        .join(J, and_(J.department_id == S.department_id, J.requested_by == I.id, J.kind == "swap_audience",
                      J.status == "failed", J.error_code == "ACCESS_REVOKED",
                      J.input_snapshot["swap_id"].as_string() == S.id))
        .where(unclaimed_open(), not_paused(S.department_id), S.id.not_in(paused), m.Outbox.payload["audience_failed"].as_boolean().is_(True),
               m.Outbox.payload["audience_settled"].as_boolean().is_not(True)))


def organisations_with_refused_automation(db, *, paused=()):
    """Which organisations have such an offer: their ids and nothing of an offer, so the others cost no question."""
    return list(db.scalars(_refused_automation([m.Department.organisation_id], paused).distinct()
                           .order_by(m.Department.organisation_id)))


def refused_automation(db, organisation_id, limit, *, paused=()):
    """One organisation's offers to take up again, each with its job. The condition names the organisation: naming it for
    the transaction alone narrows nothing in tables without row security."""
    S = m.SwapRequest
    return db.execute(_refused_automation([S.id, m.Job.id], paused).where(m.Department.organisation_id == organisation_id)
                      .order_by(S.expires_at, S.id).limit(limit)).all()


def resume_audience(db, swap_id, job_id):
    """Queue the refused search again, on the same job and notice, while the offer can still be taken.

    One that cannot (its owner left, the duty changed or closed, a later rota) is settled and keeps no place among those
    still to be taken up. Its owner hears it once, while the duty is still ahead and unless an earlier notice said so.

    It trusts neither id: job and notice must be this offer's own, in the organisation this transaction names."""
    job, row = db.get(m.Job, job_id, with_for_update=True), db.get(m.SwapRequest, swap_id)
    notice = offer_notice(db, row) if row is not None else None
    department = db.get(m.Department, row.department_id) if row is not None else None
    if (job is None or notice is None or department is None or job.kind != "swap_audience" or (job.input_snapshot or {}).get("swap_id") != row.id
            or not row.department_id == job.department_id == notice.department_id
            or db.info.get("rota_organisation_id") != department.organisation_id):
        return False
    if (job.status != "failed" or not notice.payload.get("audience_failed") or notice.payload.get("audience_settled")
            or row.status != "offered" or row.recipient_person_id is not None or aware(row.expires_at) <= m.now()):
        return False
    if not audience_live(db, row):
        notice.payload = {**notice.payload, "audience_settled": True}
        duty = db.get(m.Assignment, row.first_assignment_id)
        told = db.scalar(select(m.Outbox.id).where(m.Outbox.event_key.in_(
            [f"swap:{row.id}:{row.revision}:{said}" for said in ("audience_failed", "no_recipients", "rota_changed")])).limit(1))
        if duty is not None and aware(duty.start) > m.now() and told is None:
            tell_owner(db, row, "audience_failed")
        return False
    notice.payload = {**notice.payload, "audience_pending": True, "audience_failed": False}
    notice.state = "queued"
    notice.revision += 1
    job.status, job.error_code, job.completed_at, job.result = "queued", None, None, None
    job.revision += 1
    return True


def successor(row, publication, same):
    """The same swap on a new version of the rota, with every consent given so far. A change in review is prepared anew."""
    return m.SwapRequest(kind=row.kind, open_offer=row.open_offer, department_id=row.department_id,
        publication_id=publication.id, proposer_id=row.proposer_id, proposer_person_id=row.proposer_person_id,
        recipient_id=row.recipient_id, recipient_person_id=row.recipient_person_id,
        first_assignment_id=same[row.first_assignment_id],
        second_assignment_id=same[row.second_assignment_id] if row.second_assignment_id else None,
        expires_at=row.expires_at, status="accepted" if row.status == "reviewing" else row.status, reason=row.reason,
        counteroffered_at=row.counteroffered_at, confirmed_at=row.confirmed_at, reopened_from_id=row.id)


def cannot_be_approved(db, row):
    """Whether the prepared change of this swap is refused as it is, whoever approves it: what it was checked against for
    its review has changed (a rule, somebody's leave), the rota it was made from has, or it lacks what was approved for that
    rota. The same questions as the approval asks. A draft waits for its coordinator, not for an approval."""
    if row.status != "reviewing":
        return False
    from .rota_adjustments import lost_adjustments
    publication, workspace = db.get(m.Publication, row.publication_id), db.get(m.Workspace, row.workspace_id)
    return (row.workspace_id in outdated_changes(db, [row]) or bool(lost_adjustments(workspace, publication))
            or row.expected_content_hash != expected_content(db, publication, row))


PREPARE_AGAIN_PAUSE = timedelta(minutes=10)  # between two changes made anew by the watcher for one swap


def whose_step(db, row):
    """What an agreed swap waits for now, and the sign-ins that can do it: never somebody whom the review would refuse."""
    from .reviews import deciders
    roles = department_roles(db, row.department_id)
    identities = {i.id: i for i in db.scalars(select(m.Identity).where(m.Identity.id.in_(list(roles)), m.Identity.disabled.is_(False)))}
    workspace = db.get(m.Workspace, row.workspace_id) if row.workspace_id else None
    step = ("prepare" if workspace is None else "publish" if workspace.status == "approved" else
            "send" if workspace.status != "submitted" or workspace.archived_at is not None else "approve")
    if step == "approve":
        able = deciders(db, workspace, roles, identities)
        if able:
            return step, able
        step = "nobody"
    coordinators = {iid for iid in identities if "coordinator" in roles.get(iid, ())}
    parties = {iid for iid in coordinators if identities[iid].person_id in {row.proposer_person_id, row.recipient_person_id}}
    return step, coordinators - parties or coordinators


def prepare_again(db, row):
    """The same swap on the same version of the rota, with a change made anew from the days still in force."""
    carry_on(db, row, db.get(m.Publication, row.publication_id),
             {a: a for a in (row.first_assignment_id, row.second_assignment_id) if a})


def carry_on(db, row, publication, same, reason=None, *, cache=None):
    """A swap between two named people after a publication: on at the same step while both duties and both people are as
    they were, else ended for `reason`. The rules are checked by a job, outside the publication (settle_agreed)."""
    again = about = None
    if reason is None:
        again = successor(row, publication, same)
        prev_cache = db.info.get("_swap_carry_cache")
        if cache is not None:
            db.info["_swap_carry_cache"] = cache
        try:
            assert_live(db, again)
            if again.recipient_id is None and not available_staff(db, again.recipient_person_id, again.department_id):
                reason, about = PERSON_UNAVAILABLE, [again.recipient_person_id]
        except Problem as exc:
            about = unavailable_parties(db, again) if exc.code == "SWAP_ACCESS_REVOKED" else None
            reason = {"SWAP_ACCESS_REVOKED": PERSON_UNAVAILABLE, "SWAP_ASSIGNMENT_UNAVAILABLE": DUTY_UNAVAILABLE,
                      "SWAP_ALREADY_STARTED": DUTY_BEGUN}.get(exc.code, NOT_POSSIBLE)
        finally:
            if cache is not None:
                if prev_cache is None:
                    db.info.pop("_swap_carry_cache", None)
                else:
                    db.info["_swap_carry_cache"] = prev_cache
    if reason is not None:
        end_swap(db, row, reason, about=about)
        return
    row.status, row.revision = "withdrawn", row.revision + 1
    archive_amendment(db, row, "Automatic archive: the published rota changed and the swap goes on with a change made anew")
    db.add(again)
    actor = cache["system_actor"] if cache is not None and "system_actor" in cache else system_actor(db, row.department_id)
    event(db, actor, again, "reopened", CONTINUED, notify=False)
    if again.status == "accepted":
        # The kind of the open offers' search: a worker of the earlier release beside this one finds nothing to do in it
        # and leaves the swap agreed, where a kind it does not know would be run as a check of the whole rota.
        inputs = {"swap_id": again.id, "event_key": f"swap:{again.id}:{again.revision}:reopened", "agreed": True}
        from . import jobs
        jobs.require_job_admission(db, actor, "swap_audience")
        db.add(m.Job(department_id=again.department_id, workspace_id=publication.workspace_id,
                     requested_by=actor.identity_id, kind="swap_audience",
                     input_snapshot=inputs, input_fingerprint=snapshot_hash(inputs)))


def unavailable_parties(db, row):
    return [person for identity, person in ((row.proposer_id, row.proposer_person_id), (row.recipient_id, row.recipient_person_id))
            if identity and not staff_identity(db, identity, person, row.department_id)]


def without_access(db, rows):
    """Those of these agreed swaps that one of the two people can no longer take part in: a few reads for each department."""
    found = set()
    for department_id in {row.department_id for row in rows}:
        here = [row for row in rows if row.department_id == department_id]
        cache = {model: {one.id: one for one in db.scalars(select(model).where(model.id.in_(ids)))} for model, ids in (
            (m.Identity, {i for row in here for i in (row.proposer_id, row.recipient_id) if i}),
            (m.Person, {p for row in here for p in (row.proposer_person_id, row.recipient_person_id) if p}))}
        cache |= {m.Department: {department_id: db.get(m.Department, department_id)},
                  "roles": department_roles(db, department_id), "today": _local_today(db, department_id)}
        found |= {row.id for row in here for identity, person in (
            (row.proposer_id, row.proposer_person_id), (row.recipient_id, row.recipient_person_id))
            if identity and not staff_identity(db, identity, person, department_id, cache)}
    return found


def reason_for(reason, detail, person_id, reviewer):
    """The end of a swap as this reader gets it: a reason about the rota as it is, one about a person for that person and
    for whoever plans or decides, and one common sentence for everybody else."""
    about = (detail or {}).get("about")
    if about is None:
        return reason
    return detail["reason"] if reviewer or person_id in about else detail.get("own", {}).get(person_id, reason)


def end_swap(db, row, reason, *, about=None, own=None, rota_archived=False):
    """Close a swap that cannot go on. Both people and whoever decides swaps get one notice, however late it is sent.

    `about`: the people whom the reason is about, if it is not about the rota (reason_for). `own`: another reason that the
    other person has, by person."""
    detail = None if about is None else {"reason": reason, "about": [pid for pid in about if pid], **({"own": own} if own else {})}
    ended = {**ending(db, row, reason), "detail": detail, "rota_archived": rota_archived}
    if detail is not None:
        ended["reason"] = reason = ENDED_FOR_THE_OTHER
    starts = min(aware(duty["start"]) for duty in ended["duties"])
    row.status, row.revision = "withdrawn", row.revision + 1
    archive_amendment(db, row)
    drop_unsent(db, row)
    if starts > m.now():
        ended["duty_start"] = starts.isoformat()  # sent after that moment, it says that the swap ended before (ended_words)
    event(db, system_actor(db, row.department_id), row, "ended", reason, detail, ended=ended)


def end_with_archive(db, publication, archived_at):
    """The archive of a rota is final: every swap still under way on it ends, once, and no Restore brings it back. Whoever
    loses a duty hears that from the rota's own message, so this one only says that nothing was swapped (`rota_archived`,
    ended_words). One whose first duty had begun by then was over before, and ends for that reason."""
    S = m.SwapRequest
    for row in list(db.scalars(select(S).where(S.department_id == publication.department_id, S.publication_id == publication.id,
                                               S.status.in_(OPEN_STATES)).order_by(S.created_at, S.seq))):
        if live_until(db, row) > archived_at:
            end_swap(db, row, ROTA_ARCHIVED, rota_archived=True)
        elif db.scalar(select(S.id).where(S.id == row.id, undecided())) is not None:
            end_undecided(db, row, rota_archived=True)


def drop_unsent(db, row):
    """What still waits to be sent about a swap that has ended is no news any more: only its end is sent."""
    supersede_outbox(db, system_actor(db, row.department_id), (),
                     prefixes=[f"swap:{ident}:" for ident in (row.id, *(earlier.id for earlier in continued_offers(db, row)))])


def can_offer(db, row, person_id):
    """Whether this person's own duty of an ended swap can be offered again now: theirs, still to come and in no other
    agreed swap."""
    duty = db.get(m.Assignment, row.first_assignment_id if person_id == row.proposer_person_id else row.second_assignment_id or "")
    if duty is None or duty.person_id != person_id:
        return False
    A, S, P, W = m.Assignment, m.Shift, m.Publication, m.Workspace
    session = db.get(S, duty.shift_id)
    for publication, now in db.execute(select(P, A.id).join(S, S.id == A.shift_id).join(P, P.workspace_id == S.workspace_id).join(W, W.id == P.workspace_id).where(
        P.department_id == row.department_id, P.current.is_(True), W.archived_at.is_(None), A.person_id == person_id,
        A.start == duty.start, A.end == duty.end, S.assignment_type_id == session.assignment_type_id)).all():
        try:
            assignment(db, publication, now, person_id)
            break
        except Problem:
            continue  # a closed session can stand beside the duty, with the same person on it
    else:
        return False
    return now not in promised_duties(db, row.department_id, [publication.id])


def ending(db, row, reason):
    """What a notice about the whole swap says and whom it reaches: its duties, never a name, and the reviewers of the
    change it has or had."""
    publication = db.get(m.Publication, row.publication_id)
    duties = [summary(publication, a) for a in (row.first_assignment_id, row.second_assignment_id) if a]
    prepared = row if row.workspace_id else last_prepared(db, row)
    review = change_before_archive(db, prepared)["review_snapshot"] if prepared else None
    return {"reason": reason, "moved": reason in {ALREADY_DONE, PARTLY_DONE}, "review_route": bool(review and review["route_id"]),
            "duties": [{key: duty[key] for key in ("type", "location", "start", "end")} for duty in duties]}


def undecided():
    """Agreed swaps whose first duty has begun, each until its end is recorded, however late the worker is. Only those that
    record that they wait: one that an earlier release left ended before this was watched, and stays as it is."""
    S, now = m.SwapRequest, m.now()
    return and_(waits_clause(), first_start_clause() <= now,
                ~select(m.SwapEvent.id).where(m.SwapEvent.swap_id == S.id, m.SwapEvent.action == "expired").exists())


def end_undecided(db, row, *, rota_archived=False):
    """An agreed swap that nobody approved in time: its rota change is archived, and both people and whoever decides swaps
    hear it once, with the reason why nobody could if there is one. Its state is "expired" by the clock already."""
    if about := unavailable_parties(db, row):
        end_swap(db, row, PERSON_UNAVAILABLE, about=about, rota_archived=rota_archived)
        return
    reason = NOT_READY if (being_checked(db, row) or cannot_be_approved(db, row)
                           or row.workspace_id is None and prepare_refusal(db, row)) else NOT_DECIDED
    archive_amendment(db, row, "Automatic archive: the swap this rota change carried was not approved before its first duty began")
    db.flush()
    drop_unsent(db, row)
    event(db, system_actor(db, row.department_id), row, "expired", reason, ended={**ending(db, row, reason), "rota_archived": rota_archived})


def _agreed_ahead(db):
    """Agreed swaps on a current rota: whose first duty has begun, and all that are still ahead, as a rule or somebody's
    leave can change what they were checked against at any time."""
    S, P, W, now = m.SwapRequest, m.Publication, m.Workspace, m.now()
    return (select(S).join(P, P.id == S.publication_id).join(W, W.id == P.workspace_id).join(
                m.Department, m.Department.id == S.department_id)
            .where(P.current.is_(True), W.archived_at.is_(None), or_(undecided(), and_(
                S.status.in_(AGREED_STATES), first_start_clause() > now))))


def organisations_with_agreed(db):
    return organisations_with(db, AGREED_STATES)


def organisations_with(db, states):
    """Which organisations have swaps in these states. Nothing of a rota is read: that needs the organisation's name first."""
    S, D = m.SwapRequest, m.Department
    return list(db.scalars(select(D.organisation_id).join(S, S.department_id == D.id).where(S.status.in_(states), not_paused(D.id))
                           .distinct().order_by(D.organisation_id)))


def _without_access_batch(db, rows, *, depts=None, zone=None):
    """Batched access check across all rows in one organisation: O(1) queries per organisation."""
    if not rows:
        return set()
    dept_ids = {row.department_id for row in rows}
    if depts is None:
        depts = {d.id: d for d in db.scalars(select(m.Department).where(m.Department.id.in_(dept_ids)))}
    identity_ids = {i for row in rows for i in (row.proposer_id, row.recipient_id) if i}
    person_ids = {p for row in rows for p in (row.proposer_person_id, row.recipient_person_id) if p}
    identities = ({i.id: i for i in db.scalars(select(m.Identity).where(m.Identity.id.in_(identity_ids)))}
                  if identity_ids else {})
    people = ({p.id: p for p in db.scalars(select(m.Person).where(m.Person.id.in_(person_ids)))}
              if person_ids else {})
    bindings_by_dept = {}
    if identity_ids:
        for binding in db.scalars(select(m.RoleBinding).where(
                m.RoleBinding.department_id.in_(dept_ids), m.RoleBinding.identity_id.in_(identity_ids))):
            bindings_by_dept.setdefault(binding.department_id, []).append(binding)
    today_by_dept = {}
    if zone is not None:
        today = aware(m.now()).astimezone(ZoneInfo(zone)).date()
        today_by_dept = {did: today for did in dept_ids}
    else:
        org_ids = {d.organisation_id for d in depts.values()}
        orgs = {o.id: o for o in db.scalars(select(m.Organisation).where(m.Organisation.id.in_(org_ids)))}
        now_utc = aware(m.now())
        today_by_dept = {did: now_utc.astimezone(ZoneInfo(orgs[depts[did].organisation_id].timezone)).date()
                         for did in dept_ids}
    roles_by_dept = {did: department_roles(db, did, day=today_by_dept[did], bindings=bindings_by_dept.get(did, ()))
                     for did in dept_ids}
    found = set()
    for row in rows:
        did = row.department_id
        cache = {m.Identity: identities, m.Person: people, m.Department: depts,
                 "roles": roles_by_dept[did], "today": today_by_dept[did]}
        for identity, person in ((row.proposer_id, row.proposer_person_id), (row.recipient_id, row.recipient_person_id)):
            if identity and not staff_identity(db, identity, person, did, cache):
                found.add(row.id)
                break
    return found


def _continued_offers_batch(db, rows):
    """Batched equivalent of continued_offers(db, row) for a set of swap rows: O(chain depth) queries."""
    by_id = {row.id: row for row in rows}
    frontier = {row.reopened_from_id for row in rows if row.reopened_from_id and row.reopened_from_id not in by_id}
    while frontier:
        fetched = list(db.scalars(select(m.SwapRequest).where(m.SwapRequest.id.in_(frontier))))
        for item in fetched:
            by_id[item.id] = item
        frontier = {item.reopened_from_id for item in fetched
                    if item.reopened_from_id and item.reopened_from_id not in by_id}
    same_pub_earlier = set()
    for row in rows:
        cur = row
        while cur.reopened_from_id and (earlier := by_id.get(cur.reopened_from_id)) is not None:
            if earlier.publication_id == cur.publication_id:
                same_pub_earlier.add(earlier.id)
            cur = earlier
    undone_ids = set()
    superseded_ids = set()
    if same_pub_earlier:
        undone_ids = set(db.scalars(select(m.SwapEvent.swap_id).where(
            m.SwapEvent.swap_id.in_(same_pub_earlier), m.SwapEvent.action == "undo").distinct()))
        if undone_ids:
            keys = [f"swap:{eid}:2:{step}" for eid in undone_ids for step in ("accept", "counteroffer", "withdraw", "reject")]
            superseded_keys = set(db.scalars(select(m.Outbox.event_key).where(
                m.Outbox.state == "superseded", m.Outbox.event_key.in_(keys))))
            superseded_ids = {eid for eid in undone_ids if any(
                f"swap:{eid}:2:{step}" in superseded_keys for step in ("accept", "counteroffer", "withdraw", "reject"))}
    result = {}
    for row in rows:
        chain = []
        cur = row
        while cur.reopened_from_id and (earlier := by_id.get(cur.reopened_from_id)) is not None:
            if earlier.publication_id == cur.publication_id and earlier.id in undone_ids and earlier.id not in superseded_ids:
                break
            chain.append(earlier)
            cur = earlier
        result[row.id] = chain
    return result


def agreed_to_watch(db, organisation_id):
    """One organisation's agreed swaps that need something now: a change made anew, their reminder, or their end."""
    rows = list(db.scalars(_agreed_ahead(db).where(m.Department.organisation_id == organisation_id)
                           .order_by(m.SwapRequest.created_at, m.SwapRequest.seq)))
    if not rows:
        return []
    now = m.now()
    dept_ids = {row.department_id for row in rows}
    depts = {d.id: d for d in db.scalars(select(m.Department).where(m.Department.id.in_(dept_ids)))}
    zone = db.get(m.Organisation, organisation_id).timezone
    pub_ids = {row.publication_id for row in rows}
    pubs = {p.id: p for p in db.scalars(select(m.Publication).where(m.Publication.id.in_(pub_ids))
                                        .options(defer(m.Publication.snapshot), defer(m.Publication.validation)))}
    assign_ids = {a for row in rows for a in (row.first_assignment_id, row.second_assignment_id) if a}
    assigns = {a.id: a for a in db.scalars(select(m.Assignment).where(m.Assignment.id.in_(assign_ids)))} if assign_ids else {}
    accepted_ids = [row.id for row in rows if row.status == "accepted"]
    checking = (set(db.scalars(select(m.Job.input_snapshot["swap_id"].as_string()).where(
        m.Job.department_id.in_(dept_ids), m.Job.kind == "swap_audience", m.Job.status.in_(("queued", "running")),
        m.Job.input_snapshot["swap_id"].as_string().in_(accepted_ids)))) if accepted_ids else set())
    waiting = set(db.scalars(select(m.SwapEvent.swap_id).where(
        m.SwapEvent.swap_id.in_([row.id for row in rows]),
        m.SwapEvent.detail["waits_for_approval"].as_boolean().is_(True)).distinct()))
    lost = _without_access_batch(db, rows, depts=depts, zone=zone)
    outdated = outdated_changes(db, rows) if any(row.status == "reviewing" for row in rows) else set()
    # Preload outbox reminder/renewal state in one batch for rows that reach the reminder check.
    leads_by_dept = {did: [timedelta(hours=hours) for hours in dept.cover_alert_lead_hours] for did, dept in depts.items()}
    reminder_candidates = []
    for row in rows:
        pub = pubs[row.publication_id]
        if not all(in_force(db, pub, assigns[a], zone) for a in (row.first_assignment_id, row.second_assignment_id) if a):
            continue
        begins = min(aware(assigns[a].start) for a in (row.first_assignment_id, row.second_assignment_id) if a)
        if begins <= now or row.id in checking or row.id not in waiting or row.id in lost:
            continue
        if row.status == "reviewing" and row.workspace_id in outdated:
            continue
        lead = max((item for item in leads_by_dept[row.department_id] if aware(row.confirmed_at) + item < begins), default=None)
        if (lead is not None and begins <= now + lead) or row.reopened_from_id:
            reminder_candidates.append(row)
    said_by_row = {}
    if reminder_candidates:
        chains = _continued_offers_batch(db, reminder_candidates)
        all_keys = [f"swap:{form.id}:{notice}" for row in reminder_candidates
                    for form in (row, *chains[row.id]) for notice in ("approval_due", "still_waits")]
        all_said = dict(db.execute(select(m.Outbox.event_key, m.Outbox.state)
                                   .where(m.Outbox.event_key.in_(all_keys))).all()) if all_keys else {}
        for row in reminder_candidates:
            row_keys = (f"swap:{form.id}:{notice}" for form in (row, *chains[row.id])
                        for notice in ("approval_due", "still_waits"))
            said_by_row[row.id] = {k: all_said[k] for k in row_keys if k in all_said}
    legacy = [row.id for row in rows if row.id not in waiting]
    cache = {m.Department: depts, m.Publication: pubs, m.Assignment: assigns, "zone": zone,
             "renewal_conflicts": _renewal_conflicts(db, legacy) if legacy else set(),
             "checking": checking, "waiting": waiting, "lost": lost, "said": said_by_row, "all_current": True}
    return [row.id for row in rows if watched_step(db, row, outdated, lost, cache=cache)]


def outdated_changes(db, rows):
    """The rota changes of these swaps whose review no longer fits the current rules and people: one read for all."""
    from .reviews import read_input_status
    ids = [row.workspace_id for row in rows if row.status == "reviewing"]
    changes = list(db.scalars(select(m.Workspace).where(m.Workspace.id.in_(ids)))) if ids else []
    return read_input_status(db, changes)[1] if changes else set()


def _renewal_conflicts(db, swap_ids):
    """A later swap, even if withdrawn, or a live commitment on either seat prevents legacy renewal."""
    S, other = m.SwapRequest, aliased(m.SwapRequest)
    duties = (S.first_assignment_id, S.second_assignment_id)
    covers = _approved_cover_seats(S.department_id, [S.publication_id]).where(m.CoverCall.assignment_id.in_(duties))
    swaps = select(other.id).where(
        other.department_id == S.department_id, other.id != S.id,
        or_(other.first_assignment_id.in_(duties), other.second_assignment_id.in_(duties)),
        or_(other.created_at > S.confirmed_at, other.confirmed_at > S.confirmed_at, and_(
            other.status.in_(OPEN_STATES), or_(other.status.in_(AGREED_STATES), other.expires_at > m.now()))))
    return set(db.scalars(select(S.id).where(S.id.in_(swap_ids), or_(covers.exists(), swaps.exists()))))


def renewable(db, row, begins, lead, *, cache=None):
    """Whether a swap agreed before the update, whose offer deadline has passed since, may wait for its approval again.
    Nobody was told that it had ended, so each of these must still hold: both people may take part, both duties stand as
    they were agreed, neither conflicts with cover or another swap, a change in review is still exactly this swap, and there is
    time left to decide."""
    from .rota_adjustments import lost_adjustments
    if begins <= m.now() + lead:
        return False
    if cache is not None:
        if row.id in cache["lost"] or row.id in cache["renewal_conflicts"]:
            return False
    elif _renewal_conflicts(db, [row.id]) or not (
            staff_identity(db, row.proposer_id, row.proposer_person_id, row.department_id)
            and staff_identity(db, row.recipient_id, row.recipient_person_id, row.department_id)):
        return False
    publication = db.get(m.Publication, row.publication_id)
    duties = [a for a in (row.first_assignment_id, row.second_assignment_id) if a]
    try:
        for duty, person in zip(duties, (row.proposer_person_id, row.recipient_person_id)):
            assignment(db, publication, duty, person, cache=cache)
    except Problem:
        return False
    if row.workspace_id is None:
        return True
    workspace = db.get(m.Workspace, row.workspace_id)
    return (workspace.archived_at is None and workspace.status in {"draft", "submitted", "approved"}
            and row.expected_content_hash == expected_content(db, publication, row)
            == agreed_content(db, publication, row, workspace_shifts(db, workspace.id))
            # Prepared without what was approved for this rota, it could only be declined (validate_publication).
            and not lost_adjustments(workspace, publication))


def watched_step(db, row, outdated=None, lost=None, *, cache=None):
    begins, now = first_start(db, row, cache), m.now()
    pub = cache[m.Publication][row.publication_id] if cache is not None else db.get(m.Publication, row.publication_id)
    zone = cache["zone"] if cache is not None else None
    if not all(in_force(db, pub, cache[m.Assignment][a] if cache is not None else db.get(m.Assignment, a), zone)
               for a in (row.first_assignment_id, row.second_assignment_id) if a):
        return None
    if begins <= now:
        return "end"
    # The department's lead times for a duty that needs somebody's action.
    dept = cache[m.Department][row.department_id] if cache is not None else db.get(m.Department, row.department_id)
    leads = [timedelta(hours=hours) for hours in dept.cover_alert_lead_hours]
    if (row.id in cache["checking"]) if cache is not None else being_checked(db, row):
        return None  # its change is prepared in a moment (settle_agreed): then it is clear whose step is next
    waiting = waits(db, row, cache)
    lost_set = cache["lost"] if (lost is None and cache is not None) else (without_access(db, [row]) if lost is None else lost)
    if (waiting or aware(row.expires_at) > now) and row.id in lost_set:
        return "unavailable"
    if not waiting:
        if aware(row.expires_at) > now:
            return "prepare_again" if cannot_be_approved(db, row) else "record"
        return "renew" if renewable(db, row, begins, max(leads), cache=cache) else None
    # Never a swap that waits for an approval nobody can give. Only what can change without a publication is asked each
    # round (continue_swaps sees to the rest), and all of it before a reminder.
    again = "prepare_again" if row.reopened_from_id is None or aware(row.created_at) <= now - PREPARE_AGAIN_PAUSE else None
    if row.status == "reviewing" and row.workspace_id in (outdated_changes(db, [row]) if outdated is None else outdated):
        return again
    # One reminder, at the longest lead time the agreement was in time for.
    lead = max((lead for lead in leads if aware(row.confirmed_at) + lead < begins), default=None)
    due = lead is not None and begins <= now + lead
    if not (due or row.reopened_from_id):
        return None
    if cache is not None and cache.get("all_current"):
        # Already verified in_force, begins > now, waiting, current publication, and access (row.id not in lost_set).
        if row.status not in AGREED_STATES or row.id in lost_set:
            return None
    elif effective_status(db, row) not in AGREED_STATES:
        return None
    # One of an earlier form that was never sent (swap_notice_outdated) told nobody. If it was to say that an expired swap
    # waits again, both people still have to hear it: now, for the form that goes on.
    if cache is not None:
        said = cache["said"].get(row.id, {})
    else:
        said = dict(db.execute(select(m.Outbox.event_key, m.Outbox.state).where(m.Outbox.event_key.in_(
            [f"swap:{form.id}:{notice}" for form in (row, *continued_offers(db, row)) for notice in ("approval_due", "still_waits")]))).all())
    if any(state != "superseded" or key.startswith(f"swap:{row.id}:") for key, state in said.items()):
        return None
    renew = any(key.endswith(":still_waits") for key in said)
    return None if not (due or renew) else again if cannot_be_approved(db, row) else "renew" if renew else "remind"


def being_checked(db, row):
    J = m.Job
    return row.status == "accepted" and db.scalar(select(J.id).where(
        J.department_id == row.department_id, J.kind == "swap_audience", J.status.in_(("queued", "running")),
        J.input_snapshot["swap_id"].as_string() == row.id).limit(1)) is not None


def watch_agreed(db, swap_id):
    """Remind whoever has the next step of an agreed swap once, or end it when its first duty has begun or one of the two
    people can no longer take part. One agreed under the earlier release is recorded as waiting: quietly while its offer
    still runs, else with one notice to all (renew)."""
    row = bound_swap(db, swap_id)
    if row is None or row.status not in AGREED_STATES or not is_current(db, db.get(m.Publication, row.publication_id)):
        return None
    step = watched_step(db, row)
    if step == "end":
        if db.scalar(select(m.SwapRequest.id).where(m.SwapRequest.id == row.id, undecided())) is None:
            return None
        end_undecided(db, row)
    elif step == "unavailable":
        end_swap(db, row, PERSON_UNAVAILABLE, about=unavailable_parties(db, row))
    elif step == "prepare_again":
        prepare_again(db, row)
    elif step in {"record", "renew"}:
        actor = system_actor(db, row.department_id)
        db.add(m.SwapEvent(swap_id=row.id, actor_id=actor.identity_id, action="still_waits", pair_hash=pair_hash(row),
                           reason=STILL_WAITS, detail={"waits_for_approval": True}))
        if step == "renew":
            about = ending(db, row, None)
            outbox(db, actor, f"swap:{row.id}:still_waits", "swap", {
                "swap_id": row.id, "person_ids": [row.proposer_person_id, row.recipient_person_id], "notice": "still_waits",
                "duty_start": first_start(db, row).isoformat(), "duties": about["duties"], "review_route": about["review_route"]})
    elif step == "remind":
        # Who gets it and what it asks for is worked out when it is sent (whose_step).
        about = ending(db, row, None)
        outbox(db, system_actor(db, row.department_id), f"swap:{row.id}:approval_due", "swap", {
            "swap_id": row.id, "person_ids": [], "notice": "approval_due", "duty_start": live_until(db, row).isoformat(),
            "duties": about["duties"], "review_route": about["review_route"]})
    return step


def watch_before_publication(db, department_id):
    """What the worker's next look would do for an agreed swap whose first duty has begun, or which was agreed before the
    update and whose offer deadline has passed (renew). On the version that is replaced now, nobody would look at it any
    more, and why it could not be approved would be asked against the new one."""
    S, P, now = m.SwapRequest, m.Publication, m.now()
    for swap_id in list(db.scalars(select(S.id).join(P, P.id == S.publication_id).where(
            S.department_id == department_id, P.current.is_(True), or_(undecided(), and_(
                S.status.in_(AGREED_STATES), S.expires_at <= now, first_start_clause() > now, ~waits_clause()))
            ).order_by(S.created_at, S.seq))):
        watch_agreed(db, swap_id)


def last_prepared(db, row):
    """The form of an agreed swap that already had a rota change before publications carried it on, unless the change could
    not be prepared again since."""
    for earlier in continued_offers(db, row):
        if earlier.workspace_id:
            return earlier
        if prepare_refusal(db, earlier):
            return None
    return None


def prepare_refusal(db, row):
    return db.scalar(select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id, m.SwapEvent.action == "prepare_refused")
                     .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))


def change_before_archive(db, row):
    """The review a prepared swap's rota change had: an archived change keeps it aside, one that stayed still has it."""
    workspace = db.get(m.Workspace, row.workspace_id)
    return workspace.archive_state or {key: getattr(workspace, key) for key in ("status", "content_revision", "review_snapshot")}


def bound_swap(db, swap_id):
    """The swap, with every further read of this transaction bound to its organisation."""
    row = db.get(m.SwapRequest, swap_id)
    if row is not None:
        bind_organisation(db, db.get(m.Department, row.department_id).organisation_id)
    return row


def check_agreed(db, swap_id):
    """Why a swap carried on by a publication cannot go ahead under the current rules, or None. Read outside the writer."""
    row = bound_swap(db, swap_id)
    state = effective_status(db, row) if row is not None else None
    if state == "access_revoked":
        return {"refusal": PERSON_UNAVAILABLE, "about": unavailable_parties(db, row)}
    if state != "accepted":
        return {"refusal": None}
    people = {row.proposer_person_id, row.recipient_person_id}
    preview = Eligibility(db, db.get(m.Publication, row.publication_id), reuse_base=True)
    result = preview.pair(
        row.first_assignment_id, row.second_assignment_id, recipient_id=row.recipient_person_id)
    if result["eligible"]:
        return {"refusal": None}
    found, stands = refusals(preview, people), stands_without_absences(db, row, reuse_base=True)
    refusal = found[0][1]
    about = sorted({pid for _, words, pid in found if pid and words == refusal})
    if refusal == SWAP_WAITS_MESSAGE or not about and any(words == refusal for _, words, _ in stands):
        return {"refusal": refusal, "about": None, "own": {}}  # about the rota: everybody reads it
    # Each of the two reads what is about themselves, or who may supervise whom; else the common sentence (reason_for).
    own, theirs = {}, {words for _, words, pid in [*found, *stands] if pid}
    for code, words, pid in [*found, *stands]:
        if pid in people and (code == COLLEAGUE_NOT_FREE or (code, words, pid) in stands):
            own.setdefault(pid, words)
        elif pid is None and code != SWAP_WAITS and words not in theirs and (code, words, pid) in stands:
            for person in people:
                own.setdefault(person, words)
    return {"refusal": refusal, "about": about, "own": {pid: words for pid, words in own.items() if pid not in about}}


def settle_agreed(db, swap_id, result, error=None):
    """Bring a swap carried on by a publication back to the step it had: agreed, prepared or in review. One that the
    current rules refuse ends. Nothing is done if somebody moved it on or another version was published meanwhile."""
    # A failed job reads no rule, and it can be ended among those of other organisations.
    row = db.get(m.SwapRequest, swap_id) if error else bound_swap(db, swap_id)
    if row is None or row.status != "accepted" or effective_status(db, row) not in {"accepted", "access_revoked"}:
        return
    if not error and result["refusal"]:
        end_swap(db, row, result["refusal"], about=result.get("about"), own=result.get("own"))
        return
    prepared = last_prepared(db, row)
    if prepared is None and not db.get(m.Department, row.department_id).swap_auto_prepare:
        return  # a coordinator prepares it, and it is checked then
    if error:
        event(db, system_actor(db, row.department_id), row, "prepare_refused", NOT_CHECKED,
              {"code": "SWAP_NOT_CHECKED", "message": NOT_CHECKED})
        return
    if prepared is None:
        automatically_prepare(db, row)
        return
    before, workspace = change_before_archive(db, prepared), db.get(m.Workspace, prepared.workspace_id)
    archive_amendment(db, prepared)  # nothing to do unless a running check kept it from being archived before
    # An approval names one exact version of the rota, so it never moves to another: its approver is asked again.
    decided = db.scalar(select(m.ReviewDecision.id).where(m.ReviewDecision.workspace_id == workspace.id,
        m.ReviewDecision.content_revision == before["content_revision"]).limit(1)) is not None
    automatically_prepare(db, row, again=True, submit=before["status"] != "draft", notify=decided,
                          urgency=workspace.urgency, urgency_reason=workspace.urgency_reason)


def audience_live(db, row):
    if not row or not row.open_offer or row.recipient_person_id is not None or effective_status(db, row) != "offered":
        return False
    try:
        assert_live(db, row)
    except Problem:
        return False
    return True


def compute_audience(db, inputs):
    """Read/validate outside the shared writer lock; responses always validate current facts again."""
    if inputs.get("agreed"):
        return check_agreed(db, inputs["swap_id"])
    row = db.get(m.SwapRequest, inputs["swap_id"])
    if not audience_live(db, row):
        return {"person_ids": []}
    publication = db.get(m.Publication, row.publication_id)
    failures = []
    people = eligible_staff(db, publication, row.first_assignment_id, aware(row.expires_at), row.kind, failures=failures)
    return {'person_ids': sorted(people), 'no_eligible_recipients_reason': nobody_reason(failures) if not people else None}


def store_audience(db, inputs, result, error=None):
    """Commit membership, completion (including an empty audience), and notification recipients together."""
    if inputs.get("agreed"):
        settle_agreed(db, inputs["swap_id"], result, error)
        return {"audience_count": 0}
    row = db.get(m.SwapRequest, inputs["swap_id"])
    notice = db.scalar(select(m.Outbox).where(m.Outbox.event_key == inputs["event_key"]))
    if not notice.payload.get("audience_pending"):
        return {"audience_count": 0}
    standing = audience_live(db, row)
    live = standing and not error
    people = set(result["person_ids"]) if live else set()
    computed_at = m.now()
    db.add_all(m.SwapOfferAudience(swap_id=row.id, person_id=pid, computed_at=computed_at) for pid in sorted(people))
    notified = (people | set(notice.payload["person_ids"])) - {inputs.get("exclude_person_id")} - told_before(db, row)
    notice.payload = {**notice.payload, "audience_pending": False, "audience_failed": bool(error),
                      'no_eligible_recipients_reason': result.get('no_eligible_recipients_reason') if live else None,
                      "person_ids": sorted(notified), "audience_count": len(people),
                      **({"audience_computed_at": computed_at.isoformat()} if not error else {})}
    if live and not people and not error:
        tell_owner(db, row, 'no_recipients', reason=result.get('no_eligible_recipients_reason'))
    if standing and error:
        tell_owner(db, row, 'audience_failed')
    if not live:
        notice.state = "superseded"
    notice.revision += 1
    return {"audience_count": len(people)}


def visible_open_ids(db, actor, swap_id=None):
    """Indexed invitation membership, filtered for live consent before pagination; no eligibility trials."""
    if not actor.person_id or not actor.permits("staff") or not staff_identity(
            db, actor.identity_id, actor.person_id, actor.department_id):
        return set()
    query = select(m.SwapRequest).join(m.SwapOfferAudience, m.SwapOfferAudience.swap_id == m.SwapRequest.id)
    query = query.join(m.Assignment, m.Assignment.id == m.SwapRequest.first_assignment_id)
    query = query.join(m.Shift, m.Shift.id == m.Assignment.shift_id)
    query = query.where(m.SwapOfferAudience.person_id == actor.person_id,
               m.SwapRequest.department_id == actor.department_id, unclaimed_open(),
               m.SwapRequest.proposer_person_id != actor.person_id, m.Assignment.start > m.now(),
               m.Shift.cancelled.is_(False), m.Shift.locked.is_(False),
               m.SwapRequest.publication_id.in_(current_ids(db, actor.department_id)))
    if swap_id:
        query = query.where(m.SwapRequest.id == swap_id)
    rows = list(db.scalars(query))
    cache = list_cache(db, actor, rows, summaries=False) if rows else None
    return {row.id for row in rows if effective_status(db, row, cache) == "offered"}


def options(db, actor, assignment_id=None, swap_id=None, recipient_id=None, kind=None):
    person_id = own_person(db, actor)
    require(not (assignment_id and swap_id), "INVALID_SWAP", "Choose an offered duty or a received offer, not both")
    require(not recipient_id or (assignment_id and not swap_id), "INVALID_SWAP", "Choose your offered duty before a recipient")
    department = db.get(m.Department, actor.department_id)
    row = get_scoped(db, actor, swap_id) if swap_id else None
    if row:
        require(person_id == row.recipient_person_id or (row.open_offer and row.recipient_person_id is None
                and person_id != row.proposer_person_id),
                "FORBIDDEN", "Only an eligible recipient can choose a return duty", 403)
        publication = assert_live(db, row)
        require(kind is None or kind == row.kind, "INVALID_SWAP", "Use the offer's swap kind")
    kind = row.kind if row else kind or next(iter(department.swap_kinds_allowed), None)
    if not row:
        require(kind is None or kind in department.swap_kinds_allowed,
                "SWAP_KIND_DISABLED", "This swap kind is not allowed by the department", 409)
        if kind is None:
            return {"assignments": [], "recipients": [], "assignment_id": assignment_id, "swap_id": swap_id,
                    "recipient_id": recipient_id, "kind": None, "allowed_kinds": [],
                    "assignments_partial": False, "recipients_partial": False,
                    "basis": "The department does not currently allow swap offers"}
    # Fetch each issued snapshot once, not once per offered assignment in the join.
    query = select(m.Assignment, m.Publication.id).join(m.Shift, m.Shift.id == m.Assignment.shift_id)
    query = query.join(m.Publication, m.Publication.workspace_id == m.Shift.workspace_id).where(
                m.Publication.id.in_(current_ids(db, actor.department_id)),
                m.Assignment.person_id == person_id, m.Assignment.start > m.now(),
                m.Shift.cancelled.is_(False), m.Shift.locked.is_(False))
    if row:
        first = db.get(m.Assignment, row.first_assignment_id)
        query = query.where(m.Publication.id == publication.id, m.Shift.id != first.shift_id)
    inactive_ids = inactive_series_shift_ids(db, query.with_only_columns(m.Shift.id, maintain_column_froms=True))
    if inactive_ids:
        query = query.where(m.Shift.id.not_in(inactive_ids))
    selected = list(db.execute(query.order_by(m.Assignment.start, m.Assignment.id).limit(201)))
    publications = {pub.id: pub for pub in db.scalars(select(m.Publication).where(
        m.Publication.id.in_({pid for _, pid in selected})).options(defer(m.Publication.validation)))} if selected else {}
    entries = [(assignment, publications[pid]) for assignment, pid in selected]
    indexes = {pid: {p['id']: (shift, p) for shift in pub.snapshot['shifts'] for p in shift['participants']}
               for pid, pub in publications.items()}
    roles = department_roles(db, actor.department_id)
    bindings = list(db.execute(select(m.Identity, m.Person).join(m.Person, m.Person.id == m.Identity.person_id)
                    .where(m.Identity.id.in_(roles), m.Person.id != person_id)
                    .order_by(m.Person.display_name, m.Person.id)))
    cache = {m.Identity: {identity.id: identity for identity, _ in bindings},
             m.Person: {person.id: person for _, person in bindings},
             m.Department: {actor.department_id: department}, "roles": roles,
             "today": _local_today(db, actor.department_id)}
    # Apply the command's eligibility predicate before limiting; one role/identity read for the whole department.
    people = list({person.id: person for identity, person in bindings
                   if staff_identity(db, identity.id, person.id, actor.department_id, cache)}.values())[:501]
    promised = _promises(db, actor.department_id, list(publications), swap_id) if publications else {}
    entries = [(a, pub) for a, pub in entries if in_force(db, pub, a) and a.id not in promised]
    # The unqualified read is used by Home and to open the offer sheet. It only needs the
    # person's duties and the linked staff directory; eligibility is specific to a selected
    # duty and is checked by the command, so do not run one validator trial per colleague here.
    if not row and assignment_id is None:
        return {"assignments": [summary(pub, a.id, indexes[pub.id]) for a, pub in entries[:200]],
                "recipients": [{"id": person.id, "display_name": person.display_name,
                                "eligible": None, "message": None, "findings": []}
                               for person in people[:500] if entries],
                "assignment_id": entries[0][0].id if entries else None, "swap_id": swap_id,
                "recipient_id": recipient_id, "kind": kind,
                "allowed_kinds": department.swap_kinds_allowed,
                "assignments_partial": len(entries) > 200, "recipients_partial": bool(entries) and len(people) > 500,
                "basis": "Own future published duties and linked staff names only; choose a duty to check eligibility"}
    if row:
        preview = Eligibility(db, publication, reader=staff_reader(actor))
        assignments = ([{**summary(pub, a.id, indexes[pub.id]),
                         **read_option(actor, preview.pair(row.first_assignment_id, a.id, row.expires_at))}
                       for a, pub in entries[:200]] if kind == "exchange" else [])
        offered_duty = summary(publication, row.first_assignment_id)
        if offered_duty and offered_duty.get("start") and offered_duty.get("end"):
            from .person_workload import (
                TURNAROUND_CONTEXT_DAYS, own_published_duties, short_rest, turnaround_for_candidate,
            )
            zone = db.get(m.Organisation, actor.organisation_id).timezone
            tz = ZoneInfo(zone)
            pad = timedelta(days=TURNAROUND_CONTEXT_DAYS)
            offered_start = aware(offered_duty["start"]).astimezone(tz).date()
            offered_end = aware(offered_duty["end"]).astimezone(tz).date()
            lo = offered_start - pad if offered_start > date.min + pad else date.min
            hi = offered_end + pad + timedelta(days=1) if offered_end < date.max - pad - timedelta(days=1) else date.max
            own_duties = own_published_duties(db, actor.department_id, person_id, lo, hi, zone)
            taken = offered_duty["assignment_id"]
            short = short_rest(db, actor, person_id, [taken, *(duty["id"] for duty in own_duties)])
            for item in assignments:
                item["viewer_turnaround"] = turnaround_for_candidate(
                    own_duties, zone, offered_duty["start"], offered_duty["end"],
                    exclude_ids=(item["assignment_id"],), candidate_id=taken, short=short,
                )
            give_turnaround = turnaround_for_candidate(
                own_duties, zone, offered_duty["start"], offered_duty["end"],
                candidate_id=taken, short=short,
            ) if kind == "give" else None
        else:
            give_turnaround = None
        recipients = []
    else:
        give_turnaround = None
        if assignment_id:
            participant = db.get(m.Assignment, assignment_id)
            shift = db.get(m.Shift, participant.shift_id) if participant else None
            publication = db.scalar(current_publications(db, [actor.department_id], workspace_ids=[shift.workspace_id],
                                                         as_query=True)) if shift else None
            require(publication is not None, "SWAP_ASSIGNMENT_NOT_FOUND", "Choose your own current published duty", 404)
            assignment(db, publication, assignment_id, person_id)
            if assignment_id in promised:
                raise Problem(409, "SWAP_DUTY_PROMISED", promised[assignment_id])
        elif entries:
            participant, publication = entries[0]
            assignment_id = participant.id
        assignments = [summary(pub, a.id, indexes[pub.id]) for a, pub in entries[:200]]
        preview = Eligibility(db, publication, audience=True, reader=staff_reader(actor)) if assignment_id else None
        recipients = recipient_options(actor, preview, assignment_id, people[:500], kind) if assignment_id else []
        if recipient_id:
            recipient = next((person for person in recipients if person["id"] == recipient_id), None)
            require(recipient is not None, "NOT_FOUND", "Choose an active departmental staff recipient", 404)
    return {"assignments": assignments, "recipients": recipients, "assignment_id": assignment_id, "swap_id": swap_id,
            "recipient_id": recipient_id, "kind": kind, "allowed_kinds": department.swap_kinds_allowed,
            **(read_option(actor, preview.recipient(row.first_assignment_id, person_id, row.expires_at, kind))
               if row and kind == "give" else {}),
            **({"viewer_turnaround": give_turnaround} if row and kind == "give" and give_turnaround is not None else {}),
            # Why nobody can take the chosen duty, from the checks above (never a second rule in the client).
            "no_eligible_recipients_reason": nobody_reason([f for r in recipients for f in r["findings"]])
                if assignment_id and not row and not any(r["eligible"] for r in recipients) else None,
            "assignments_partial": len(entries) > 200 and not (row and kind == "give"),
            "recipients_partial": not row and len(people) > 500,
            "basis": "Own future published duties and active staff names only; no colleague schedules or private attributes"}


def list_requests(db, actor, limit=50, offset=0, person_id=None):
    require_role(actor, "staff", "coordinator", "approver")
    query = select(m.SwapRequest).where(m.SwapRequest.department_id == actor.department_id)
    if person_id:
        require_person(db, actor, person_id, ("coordinator", "approver"))
        query = query.where(or_(m.SwapRequest.proposer_person_id == person_id,
                                m.SwapRequest.recipient_person_id == person_id))
    if not actor.permits("coordinator", "approver"):
        own_person(db, actor)
        query = query.where(or_(m.SwapRequest.proposer_person_id == actor.person_id,
                                m.SwapRequest.recipient_person_id == actor.person_id,
                                and_(m.SwapRequest.id.in_(visible_open_ids(db, actor)), unclaimed_open())))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = list(db.scalars(query.order_by(m.SwapRequest.created_at.desc(), m.SwapRequest.seq.desc()).offset(offset).limit(limit)))
    cache = list_cache(db, actor, rows) if rows else None
    swaps_list = [{**projection(db, row, cache, actor),
                   **({"direction": "offered" if row.proposer_person_id == person_id else "received"} if person_id else {})}
                  for row in rows]
    attach_viewer_turnarounds(db, actor, swaps_list, zone=cache["zone"] if cache else None)
    return {"swaps": swaps_list, "total": total, "limit": limit,
            "offset": offset, "has_more": offset + len(rows) < total}


def pair_hash(row):
    return snapshot_hash({"publication_id": row.publication_id, "first": row.first_assignment_id,
                          "second": row.second_assignment_id, "proposer": row.proposer_id,
                          "recipient": row.recipient_id, "expires_at": aware(row.expires_at).isoformat(),
                          **({"kind": row.kind} if row.kind == "give" else {})})


def event(db, actor, row, action, reason, detail=None, *, notify=True, repeated=False, ended=None):
    db.flush()
    if action in {"confirm", "reopened"} and row.status == "accepted":
        detail = {**(detail or {}), "waits_for_approval": True}
    event_id = m.uid()
    db.add(m.SwapEvent(id=event_id, swap_id=row.id, actor_id=actor.identity_id, action=action,
                       pair_hash=pair_hash(row), reason=reason, detail=detail))
    payload = {"swap_id": row.id, "person_ids": [pid for pid in (row.proposer_person_id, row.recipient_person_id) if pid]}
    if ended:
        # Each key is written out: which records a notice names decides who may get it (notification_audience).
        payload.update(notice="ended", reason=ended["reason"], detail=ended.get("detail"), moved=ended["moved"],
                       review_route=ended["review_route"], duties=ended["duties"], duty_start=ended.get("duty_start"),
                       rota_archived=ended.get("rota_archived", False))
    pending = row.open_offer and row.recipient_person_id is None and action in {"offered", "reopened"}
    # Publication can be refused again after reapproval, and a change prepared again, without changing protected consent.
    key = f"swap:{row.id}:{event_id if repeated or action == 'publish_refused' else row.revision}:{action}"
    if pending:
        payload.update(person_ids=[row.proposer_person_id] if action == "reopened" else [],
                       open_offer_step="offered", audience_pending=True)
        inputs = {"swap_id": row.id, "event_key": key,
                  "exclude_person_id": actor.person_id if action == "reopened" else None}
        from . import jobs
        jobs.require_job_admission(db, actor, "swap_audience")
        db.add(m.Job(department_id=row.department_id,
            workspace_id=db.get(m.Publication, row.publication_id).workspace_id, requested_by=actor.identity_id,
            kind="swap_audience", input_snapshot=inputs, input_fingerprint=snapshot_hash(inputs)))
    elif row.open_offer and action in {"accept", "counteroffer"}:
        audience = set(db.scalars(select(m.SwapOfferAudience.person_id).where(m.SwapOfferAudience.swap_id == row.id)))
        publication = db.get(m.Publication, row.publication_id)
        duties = [summary(publication, a) for a in (row.first_assignment_id, row.second_assignment_id) if a]
        payload.update(person_ids=sorted(set(payload["person_ids"]) | audience),
                       open_offer_step="taken",
                       # Whoever made the offer has the next step: their copy says so, while it is so (open_answers).
                       answer_identity_id=row.proposer_id, answer_by=aware(row.expires_at).isoformat(),
                       duties=[{key: duty[key] for key in ("type", "location", "start", "end")} for duty in duties])
    if action == "superseded":
        payload["people_only"] = True  # nothing for a planner to do
    if action == "reopened":
        payload["person_ids"] = [pid for pid in payload["person_ids"] if pid != actor.person_id]
    notice = outbox(db, actor, key, "swap", payload, undoable=action in UNDOABLE)
    if not notify:
        notice.state = "superseded"


def semantic_content(shifts):
    """Ignore clone IDs/revisions only, never times, people, locks or type/attribute values."""
    cleaned = []
    for shift in shifts:
        # Only hashed, never mutated: no copy.
        item = {key: shift[key] for key in ("assignment_type_id", "type_revision", "type_snapshot",
                "location_id", "cancelled", "locked", "attributes", "series_id")}
        item.update({key: aware(shift[key]).isoformat() for key in ("start", "end")})
        item["service_ids"] = sorted(shift["service_ids"])
        item["participants"] = sorted([{
            "person_id": p["person_id"], "start": aware(p["start"]).isoformat(), "end": aware(p["end"]).isoformat(),
            "participation": p["participation"], "overtime": p["overtime"],
            "supervisor_person_id": p.get('supervisor_person_id'), "team_lead": p.get('team_lead', False),
            **({"segments": [{key: aware(part[key]).isoformat() for key in ("start", "end")}
                             for part in p["segments"]]} if p.get("segments") else {})}
            for p in shift["participants"]], key=snapshot_hash)
        cleaned.append(item)
    if len(cleaned) > 1:
        cleaned.sort(key=snapshot_hash)
    return snapshot_hash(cleaned)


def _same_instant(a, b):
    if a == b and type(a) is type(b):
        return True
    return aware(a) == aware(b)


def _same_json(a, b):
    if a is b:
        return True
    ta, tb = type(a), type(b)
    if ta is tb:
        if ta is dict:
            return len(a) == len(b) and a.keys() == b.keys() and all(_same_json(a[k], b[k]) for k in a)
        if ta is list or ta is tuple:
            return len(a) == len(b) and all(_same_json(x, y) for x, y in zip(a, b))
        return a == b
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same_json(x, y) for x, y in zip(a, b))
    if isinstance(a, (dict, list, tuple, bool, int, float)) or isinstance(b, (dict, list, tuple, bool, int, float)):
        return False
    return json_value(a) == json_value(b)


def _same_participant(a, b):
    if (a["person_id"] != b["person_id"]
            or a["participation"] != b["participation"]
            or type(a["overtime"]) is not type(b["overtime"]) or a["overtime"] != b["overtime"]
            or a.get("supervisor_person_id") != b.get("supervisor_person_id")
            or type(a.get("team_lead", False)) is not type(b.get("team_lead", False))
            or a.get("team_lead", False) != b.get("team_lead", False)
            or not _same_instant(a["start"], b["start"])
            or not _same_instant(a["end"], b["end"])):
        return False
    sa, sb = a.get("segments"), b.get("segments")
    if not sa and not sb:
        return True
    if not sa or not sb or len(sa) != len(sb):
        return False
    return all(_same_instant(x["start"], y["start"]) and _same_instant(x["end"], y["end"]) for x, y in zip(sa, sb))


def _participant_sort_key(p):
    sup = p.get("supervisor_person_id")
    segs = p.get("segments")
    return (
        p["person_id"],
        aware(p["start"]),
        aware(p["end"]),
        p["participation"],
        type(p["overtime"]).__name__,
        p["overtime"],
        sup is not None,
        sup or "",
        type(p.get("team_lead", False)).__name__,
        p.get("team_lead", False),
        tuple((aware(part["start"]), aware(part["end"])) for part in segs) if segs else (),
    )


def same_semantic_shift(a, b):
    """Exact single-shift equivalence to ``semantic_content([a]) == semantic_content([b])`` without JSON hashing."""
    if a is b:
        return True
    if (a["assignment_type_id"] != b["assignment_type_id"]
            or a["type_revision"] != b["type_revision"]
            or a["location_id"] != b["location_id"]
            or type(a["cancelled"]) is not type(b["cancelled"]) or a["cancelled"] != b["cancelled"]
            or type(a["locked"]) is not type(b["locked"]) or a["locked"] != b["locked"]
            or a["series_id"] != b["series_id"]):
        return False
    if not _same_instant(a["start"], b["start"]) or not _same_instant(a["end"], b["end"]):
        return False
    sa, sb = a["service_ids"], b["service_ids"]
    if len(sa) != len(sb) or (sa != sb and sorted(sa) != sorted(sb)):
        return False
    pa, pb = a["participants"], b["participants"]
    if len(pa) != len(pb):
        return False
    if len(pa) == 1:
        if not _same_participant(pa[0], pb[0]):
            return False
    elif len(pa) > 1:
        if [_participant_sort_key(p) for p in pa] != [_participant_sort_key(p) for p in pb]:
            if sorted(_participant_sort_key(p) for p in pa) != sorted(_participant_sort_key(p) for p in pb):
                return False
    return _same_json(a["attributes"], b["attributes"]) and _same_json(a["type_snapshot"], b["type_snapshot"])


def expected_content(db, publication, row, data=None):
    """What the two colleagues agreed, as the change must hold it: the published rota with each of them on the other's duty,
    in their own role there. `data` is the change's own snapshot, which knows their ranks and skills."""
    from .schedule import in_force_snapshot
    data = data or domain_snapshot(db, db.get(m.Workspace, row.workspace_id), include_fairness=False, include_objectives=False, include_manifest=False)
    shifts = copy.deepcopy(in_force_snapshot(db, publication)["shifts"])
    # By the id of the copy that the change holds: today's supervision is prepared for that one only.
    copies = {session_of(shift): shift['id'] for shift in data['shifts'] if row.workspace_id and shift['workspace_id'] == row.workspace_id}
    replacements = {row.first_assignment_id: row.recipient_person_id}
    if row.kind == 'exchange':
        replacements[row.second_assignment_id] = row.proposer_person_id
    for shift in shifts:
        shift['participants'] = joined_participants(data, {**shift, 'id': copies.get(session_of(shift), shift['id'])}, replacements)
    return agreed_content(db, publication, row, shifts)


def session_of(shift):
    """The identity of a session, which a change made from a version of the rota keeps (planning.copy_snapshot_into)."""
    return shift.get('lineage_id') or shift['id']


def comers(publication, row):
    """{(who comes to a duty by this swap, that very session)}. Never found by time, type and place: the same person can be on
    a closed session beside it, too."""
    taken = {row.first_assignment_id: row.recipient_person_id, row.second_assignment_id: row.proposer_person_id}
    return {(taken[p['id']], session_of(shift)) for shift in publication.snapshot['shifts'] for p in shift['participants'] if p['id'] in taken}


def agreed_content(db, publication, row, shifts):
    """`semantic_content` without the supervisor of whoever comes by the swap: the two did not agree on that person, whom the
    preparation names and the approver sees. Everybody else's stays in it, so no other change rides along."""
    came = comers(publication, row)
    return semantic_content([{**shift, 'participants': [
        {**p, 'supervisor_person_id': None} if (p['person_id'], session_of(shift)) in came else p for p in shift['participants']]}
        for shift in shifts])


def named_supervisors(db, form):
    """{who comes to a duty by this form of a swap: the supervisor that its prepared change names for them there}. Each form
    is read with the version of the rota that its own change was made from."""
    came = comers(db.get(m.Publication, form.publication_id), form)
    A, S = m.Assignment, m.Shift
    return {person: supervisor for person, supervisor, session in db.execute(
        select(A.person_id, A.supervisor_person_id, func.coalesce(S.lineage_id, S.id)).join(S, S.id == A.shift_id).where(
            S.workspace_id == form.workspace_id, A.supervisor_person_id.is_not(None), A.person_id.in_({person for person, _ in came})))
            if (person, session) in came}


def swap_rota_name(db, publication, row):
    """Keep swap identities in the scoped request/audit, never in a shared rota label."""
    base = db.get(m.Workspace, publication.workspace_id)
    return neutral_rota_name(db, base) if base else f"Rota version {publication.sequence}"


def prepare(db, actor, row, value):
    from . import planning
    from .rota_adjustments import inherited_adjustments
    from apps.api.snapshots import prepared_snapshot_inputs
    publication = assert_live(db, row)
    require(row.status == "accepted", "SWAP_STATE", "Both staff confirmations are required before preparation", 409)
    own_memo = '_assignment_reply_inputs' not in db.info
    if own_memo:
        db.info['_assignment_reply_inputs'] = {}
    try:
        workspace = m.Workspace(department_id=actor.department_id, created_by=actor.identity_id,
                                last_edited_by=actor.identity_id, name=swap_rota_name(db, publication, row),
                                starts_on=publication.starts_on, ends_on=publication.ends_on, base_publication_id=publication.id,
                                urgency=value.urgency, urgency_reason=value.reason if value.urgency == "urgent" else "",
                                target_overrides=inherited_adjustments(publication, 'target_overrides'),
                                rule_adjustments=inherited_adjustments(publication, 'rule_adjustments'))
        db.add(workspace)
        db.flush()
        from apps.api.workspace_baselines import capture_draft_baseline
        capture_draft_baseline(db, workspace, actor.identity_id,
                               reason="Captured draft baseline for swap workspace")
        from .schedule import in_force_snapshot
        in_force_pub = in_force_snapshot(db, publication)
        org = db.get(m.Organisation, actor.organisation_id)
        shared = prepared_snapshot_inputs(db, org)
        desired = expected_content(db, publication, row, domain_snapshot(
            db, workspace, shared_inputs=shared,
            own_shifts=[{**shift, 'workspace_id': workspace.id} for shift in in_force_pub['shifts']],
            include_fairness=False, include_objectives=False, include_manifest=False))
        row.workspace_id, row.expected_content_hash, row.status = workspace.id, desired, "reviewing"
        row.revision += 1
        db.flush()
        # Reject unconfigured urgency immediately; ordinary submit will pin the route again.
        if value.urgency == "urgent":
            from .reviews import resolve_route
            resolve_route(db, workspace)
        mapping = planning.copy_snapshot_into(db, actor, workspace, in_force_pub)
        earlier = last_prepared(db, row)
        named = named_supervisors(db, earlier) if earlier else None  # a change made anew keeps the name both read
        if row.kind == "give":
            before = planning.workspace_content(db, workspace)
            participant = db.get(m.Assignment, mapping[row.first_assignment_id])
            # The trainees named to the giver go to the taker, whom the check found able to supervise them (joined_participants).
            planning.replace_participants(db, actor, workspace, before, {participant.id: row.recipient_person_id}, pick=True, named=named)
            for key, field in planning.assignment_source(actor, 'swap').items():
                setattr(participant, key, field)
            shift = db.get(m.Shift, participant.shift_id)
            if shift.series_id:
                shift.series_modified = True
            db.flush()
            planning.require_pairing_authority(db, actor, workspace, shift_records(db, [shift]), planning.saved_sessions(before))
            result = planning.changed(db, actor, workspace, before, value.reason)
        else:
            result = planning.swap(db, actor, s.Command(kind="draft.swap", expected_revision=workspace.revision,
                payload={"workspace_id": workspace.id, "first_assignment_id": mapping[row.first_assignment_id],
                         "second_assignment_id": mapping[row.second_assignment_id], "reason": value.reason}), pick=True, named=named)
        # Both kinds are asked the same, also about a problem that neither of the two has anything to do with.
        from apps.api.serialization import without_round_evidence
        from .published_changes import stopping_problems
        require(not stopping_problems(workspace, result["validation"]), "SWAP_INVALID", "The complete duty transfer failed validation; no change was saved",
                422, without_round_evidence(result["validation"]))
        prepared = workspace_shifts(db, workspace.id)
        require(agreed_content(db, publication, row, prepared) == desired,
                "SWAP_CONTENT_CHANGED", "Prepared amendment differs from the consented duties", 409)
        now = {session_of(shift): shift for shift in prepared}
        require(not any(left_without(shift, now[session_of(shift)]) for shift in in_force_pub["shifts"]),
                "SWAP_INVALID", NO_SUPERVISOR.rstrip("."), 422)
        return result
    finally:
        if own_memo:
            db.info.pop('_assignment_reply_inputs', None)


def system_actor(db, department_id):
    """An internal department principal with no sign-in, staff binding or review authority."""
    department = db.get(m.Department, department_id)
    query = select(m.Identity).where(m.Identity.issuer == SWAP_AUTOMATION_ISSUER,
                                     m.Identity.subject == department_id)
    identity = db.scalar(query)
    if identity is None:
        try:
            with db.begin_nested():
                identity = m.Identity(issuer=SWAP_AUTOMATION_ISSUER, subject=department_id,
                                      display_name="Department swap automation", disabled=True)
                db.add(identity)
                db.flush()
        except IntegrityError:
            identity = db.scalar(query)
            if identity is None:
                raise
    return Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                 frozenset({"coordinator"}), None, "")


def automatic_lifecycle(db, actor, row, action, *, notify=True):
    from . import planning
    workspace = db.get(m.Workspace, row.workspace_id)
    # Shown to the approver and in the history: what happened, in words that nobody could take for a person's own.
    reason = {"submit": "Both colleagues agreed. Sent for approval automatically.",
              "publish": "Approved. Published automatically."}.get(action, f"Swap agreed by both colleagues: automatic {action}.")
    result = planning.lifecycle(db, actor, s.Command(kind="workspace." + action, target_id=workspace.id,
                                expected_revision=workspace.revision, payload={"reason": reason}),
                                notify_reviewers=notify)
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                       action="workspace." + action, target_id=workspace.id, reason=reason,
                       detail={"swap_id": row.id, "automatic": True},
                       correlation_id=db.info.get("correlation_id", "swap-automation")))
    return result


ROTA_NEEDS_REPAIR = "ROTA_NEEDS_REPAIR"


def refused_preparation(exc):
    """Why an agreed swap was not prepared or published, as both colleagues and the coordinator read it. Nobody but the coordinator can
    put a check right, so it never asks the colleagues to acknowledge or fix anything."""
    safe = "This rota does not pass its checks with the swap. Your coordinator can see why and decide."
    message = exc.message if isinstance(exc.message, str) else ""
    # A hand-preparation refusal has already been reduced to this safe supervision reason by true_refusal().
    if message.rstrip(".") == NO_SUPERVISOR.rstrip("."):
        return {"code": exc.code, "message": exc.message}
    if message.rstrip(".") == SWAP_WAITS_MESSAGE.rstrip("."):
        return {"code": SWAP_WAITS, "message": SWAP_WAITS_MESSAGE}
    if exc.code not in {"VALIDATION_FAILED", "SWAP_INVALID"}:
        return {"code": exc.code, "message": safe}
    details = exc.details if isinstance(exc.details, dict) else {}
    # What the check carries over from the published rota, of sessions it did not read again, is no reason of this change.
    errors = [row for row in details.get("change_findings", details.get("findings", [])) if row["severity"] == "error"]
    if errors and all(row.get("already_published") for row in errors):
        return {"code": SWAP_WAITS, "message": SWAP_WAITS_MESSAGE}  # only where older problems stop a change (#4952)
    codes = {row["code"] for row in errors}
    if exc.code == "VALIDATION_FAILED" and codes and codes <= {"SUPERVISION_GAP", "SUPERVISION_PAIRING"}:
        return {"code": ROTA_NEEDS_REPAIR, "message": "A session of this rota needs a supervisor first. Your coordinator has to repair it."}
    return {"code": exc.code, "message": safe}


def _ended_finding(finding):
    code = finding["code"]
    if code in NOT_FREE_CODES:
        return COLLEAGUE_NOT_FREE, ONE_NOT_FREE
    if code == SWAP_WAITS:
        return SWAP_WAITS, SWAP_WAITS_MESSAGE
    return code, ENDED_WORDS.get(code, finding["message"])


def refusals(preview, people):
    """[(code, words, person)] of this check's last pair, first what has words of its own for an ended swap."""
    # Who may supervise whom is recorded against the trainee: one who only stays on a duty is neither of the two, so that
    # reason is about the duty.
    found = [(code, words, None if code in SUPERVISION_CODES and pid not in people else pid)
             for finding, pid in preview.concerned for code, words in (_ended_finding(finding),)]
    return sorted(found, key=lambda one: one[0] not in ENDED_WORDS)


def stands_without_absences(db, row, *, reuse_base=False):
    """What refuses this swap also if nobody were away.

    The rule: what staff read never depends on anybody's absence. A reason is said to them only if it is one of these; what is
    about somebody who is not in the swap is none at all (of_the_rota)."""
    preview = Eligibility(db, db.get(m.Publication, row.publication_id), absences=False, reuse_base=reuse_base)
    preview.pair(row.first_assignment_id, row.second_assignment_id, recipient_id=row.recipient_person_id)
    return refusals(preview, {row.proposer_person_id, row.recipient_person_id})


def true_refusal(db, row, problem):
    """`problem`, the refusal of a preparation that is rolled back, with its true reason where that is who may supervise
    whom: both people and whoever decides read it on the swap, which stays agreed. Any other refusal stays as it is, also
    one that only somebody's absence causes."""
    if problem.code != "SWAP_INVALID":
        return problem
    said = next((words for code, words, _ in stands_without_absences(db, row) if code in SUPERVISION_CODES), None)
    return problem if said is None else Problem(problem.status, problem.code, said.rstrip("."), problem.details)


def prepare_by_hand(db, actor, row, value):
    try:
        with db.begin_nested():
            return prepare(db, actor, row, value)
    except Problem as exc:
        raise true_refusal(db, row, exc) from exc


def automatically_prepare(db, row, *, again=False, submit=True, notify=True, urgency="routine", urgency_reason=""):
    """`again`: a change prepared again after a publication stands where it stood (`submit`, the urgency), and nobody hears
    twice that it is in review (`notify`: its approver has to decide again) or, for the same cause, could not be prepared."""
    actor = system_actor(db, row.department_id)
    reason = "Department automatically prepares the agreed swap for independent review"
    own_memo = '_assignment_reply_inputs' not in db.info
    if own_memo:
        db.info['_assignment_reply_inputs'] = {}
    try:
        # Consent is already saved; a refused preparation must leave no partial amendment or notifications.
        with db.begin_nested():
            result = prepare(db, actor, row, s.SwapPrepareInput(reason=urgency_reason or reason, urgency=urgency))
            earlier = last_prepared(db, row) if again else None
            read = named_supervisors(db, earlier) if earlier else {}
            changed = any(read.get(person, now) != now for person, now in named_supervisors(db, row).items())
            event(db, actor, row, "prepare_again" if again else "prepare", reason, notify=notify and not changed)
            if changed:  # said to all once, and in place of the other: it says as well that it waits for approval
                event(db, actor, row, "supervisor", SUPERVISOR_CHANGED, repeated=True)
            if submit:
                result = automatic_lifecycle(db, actor, row, "submit", notify=notify)
    except Problem as exc:
        exc = true_refusal(db, row, exc)
        earlier = next(continued_offers(db, row), None)
        known, detail = prepare_refusal(db, earlier) if earlier is not None else None, refused_preparation(exc)
        event(db, actor, row, "prepare_refused", detail["message"], detail,
              notify=known is None or (known.detail or {}).get("code") != detail["code"])
        return {}
    finally:
        if own_memo:
            db.info.pop('_assignment_reply_inputs', None)
    return result


def automatically_publish(db, row):
    actor = system_actor(db, row.department_id)
    try:
        # Keep the human approval even when automatic publication is refused.
        with db.begin_nested():
            return automatic_lifecycle(db, actor, row, "publish")
    except Problem as exc:
        if result := with_another_supervisor(db, actor, row):
            return result
        # Both colleagues read it, so it never quotes the check: that may name somebody else.
        detail = {"code": exc.code, "message": refused_preparation(exc)["message"]}
        if isinstance(exc.details, dict) and exc.details.get('stale_approval'):
            detail['stale_approval'] = True
        event(db, actor, row, "publish_refused", detail["message"], detail)
        return {}


def with_another_supervisor(db, actor, row):
    """The supervisor named for whoever comes can no longer take them: another one is named, and the change goes back to the
    approver, who sees the new pair. Nothing where that is not the reason, or where nobody else may."""
    workspace = db.get(m.Workspace, row.workspace_id)
    try:
        if not supervisors_now(db, actor, workspace, row, named=True):
            return None  # refused for another reason: the approval stands
        with db.begin_nested():
            before = workspace.content_revision
            automatic_lifecycle(db, actor, row, "reopen")
            result = automatic_lifecycle(db, actor, row, "submit")
            require(workspace.content_revision != before, 'SWAP_STATE', 'The supervisor did not change', 409)
            return result
    except Problem:
        return None


def archive_amendment(db, row, reason=None):
    """A closed swap takes its unpublished rota change with it (issue 2740): archived with its review withdrawn and
    evidence kept, so it never lingers as a live draft that overlaps the next swap. Restore brings it back.

    Closing the swap never depends on it: a refused archive (a check queued or running on the change, say) rolls back
    alone and is audited; the change stays, and publication refuses it because its consent is closed."""
    from . import planning
    from .workspace_access import access_record
    workspace = db.get(m.Workspace, row.workspace_id) if row.workspace_id else None
    if workspace is None or workspace.archived_at is not None or workspace.status not in {"draft", "submitted", "approved"}:
        return
    actor = system_actor(db, row.department_id)
    # A fixed reason: the participants' own notes stay on the swap, never on the rota.
    reason = reason or f"Automatic archive: the swap this rota change carried was {row.status}"
    audit = dict(department_id=row.department_id, actor_id=actor.identity_id, target_id=workspace.id,
                 correlation_id=db.info.get("correlation_id", "swap-automation"))
    try:
        with db.begin_nested():
            planning.archive_workspace(db, actor, workspace, access_record(db, workspace), reason)
            db.add(m.AuditEvent(action="workspace.archive", reason=reason, detail={"swap_id": row.id, "automatic": True},
                                **audit))
    except Problem as exc:
        # The same evidence shape as a refused command (services/command_refusals.py).
        db.add(m.AuditEvent(action="command.refused", reason="Automatic archive skipped: " + exc.message,
                            detail={"error_code": exc.code, "command_kind": "workspace.archive", "status": exc.status,
                                    "target_id": workspace.id, "target_kind": "workspace", "roles": [],
                                    "swap_id": row.id, "automatic": True}, **audit))


def swap_command(db, actor, command):
    kind = command.kind
    if kind == "swap.offer":
        person_id = own_person(db, actor)
        value = s.SwapOfferInput.model_validate(command.payload)
        department = db.get(m.Department, actor.department_id)
        require(value.kind in department.swap_kinds_allowed,
                "SWAP_KIND_DISABLED", "This swap kind is not allowed by the department", 409)
        require(value.recipient_person_id is not None or department.swap_open_offers,
                "SWAP_OPEN_DISABLED", "Open swap offers are not allowed by the department", 409)
        publication = scoped(db, m.Publication, value.publication_id, actor, options=[defer(m.Publication.validation)])
        require(is_current(db, publication), "SWAP_STALE", "Start from the current publication", 409)
        first, _ = assignment(db, publication, value.assignment_id, person_id)
        require(value.recipient_person_id != person_id, "INVALID_SWAP", "Choose another person")
        require(value.recipient_person_id is None or available_staff(db, value.recipient_person_id, actor.department_id),
                "RECIPIENT_UNAVAILABLE", "Recipient is not an active staff member in this department", 404)
        department, moment = db.get(m.Department, actor.department_id), m.now()
        # Compare durations instead of adding a potentially huge configured window to a date.
        require(moment < value.expires_at <= aware(first.start)
                and (value.expires_at - moment).total_seconds() <= department.swap_offer_window_days * 86400,
                "SWAP_EXPIRY", f"Consent expires within {department.swap_offer_window_days} days and before the offered assignment begins")
        require_unique_offer(db, actor.department_id, first.id, value.recipient_person_id)
        require_unpromised(db, actor.department_id, publication.id, first.id)
        if value.recipient_person_id:
            preview = Eligibility(db, publication, reader=staff_reader(actor))
            require_eligible(read_option(actor, preview.recipient(first.id, value.recipient_person_id, value.expires_at, value.kind)))
        else:
            failures = []
            recipients = eligible_staff(db, publication, first.id, value.expires_at, value.kind,
                                        failures=failures, stop_after_first=True)
            if not recipients:
                why = nobody_reason(failures)
                if not can_read_private_time(actor):
                    why = stored_audience_reason(why)
                reason = 'Nobody can take this duty — ask your coordinator.' + ('' if why == UNKNOWN_AUDIENCE_REASON else ' ' + why)
                require(False, 'SWAP_NO_RECIPIENTS', reason, 422,
                        {'audience_count': 0, 'no_eligible_recipients': True,
                         'no_eligible_recipients_reason': reason})
        require_offer_capacity(db, actor.department_id, actor.identity_id)
        row = m.SwapRequest(kind=value.kind, open_offer=value.recipient_person_id is None,
                            department_id=actor.department_id, publication_id=publication.id,
                            proposer_id=actor.identity_id, proposer_person_id=person_id,
                            recipient_person_id=value.recipient_person_id, first_assignment_id=first.id,
                            expires_at=value.expires_at, reason=value.reason)
        db.add(row)
        event(db, actor, row, "offered", value.reason)
        return {"swap": projection(db, row)}
    row = get_scoped(db, actor, command.target_id, responding=kind in {"swap.accept", "swap.counteroffer"})
    expected(row, command.expected_revision)
    result = {}
    if kind == "swap.undo":
        value = s.Decision.model_validate(command.payload)
        if not actor.permits("coordinator", "approver"):
            own_person(db, actor)
        again = undo(db, actor, row, value.reason)
        return {"swap": projection(db, again), "undone": projection(db, row)}
    if kind in {"swap.withdraw", "swap.reject"}:
        # The one required reason: a coordinator's or approver's refusal of a swap both people agreed to.
        value = (s.Decision if kind == "swap.reject" else s.SwapNote).model_validate(command.payload)
        require(row.status in OPEN_STATES, "SWAP_STATE", "This swap is already closed", 409)
        if kind == "swap.withdraw":
            own_person(db, actor)
            require(actor.identity_id == row.proposer_id or
                    (actor.person_id == row.recipient_person_id and row.recipient_id in {None, actor.identity_id}),
                    "FORBIDDEN", "Only the bound participants can withdraw consent", 403)
            row.status = "withdrawn"
        else:
            require_role(actor, "coordinator", "approver")
            row.status = "rejected"
    else:
        if kind in {"swap.accept", "swap.counteroffer"}:
            person_id = own_person(db, actor)
            require(person_id != row.proposer_person_id, "FORBIDDEN", "You cannot respond to your own offer", 403)
            require(row.recipient_person_id in {None, person_id}, "FORBIDDEN", "Only an eligible recipient can respond to this offer", 403)
        publication = assert_live(db, row)
        if kind == "swap.accept":
            value = s.SwapNote.model_validate(command.payload)
            require(row.kind == "give", "SWAP_KIND", "An exchange requires a duty in return", 409)
            require(row.status == "offered", "SWAP_STATE", "Only an unanswered give-away can be accepted", 409)
            require_unpromised(db, row.department_id, row.publication_id, row.first_assignment_id, exclude_id=row.id)
            require_eligible(Eligibility(db, publication, reader=staff_reader(actor)).recipient(row.first_assignment_id, person_id, row.expires_at, row.kind))
            require_unique_offer(db, row.department_id, row.first_assignment_id, person_id, row.id)
            row.recipient_person_id, row.recipient_id = person_id, actor.identity_id
            row.counteroffered_at, row.status = m.now(), "counteroffered"
        elif kind == "swap.counteroffer":
            value = s.SwapCounterofferInput.model_validate(command.payload)
            require(row.kind == "exchange", "SWAP_KIND", "A give-away is accepted without a return duty", 409)
            require(row.status == "offered", "SWAP_STATE", "A counteroffer can be made only once; otherwise start a new request", 409)
            second, shift = assignment(db, publication, value.assignment_id, person_id)
            first = db.get(m.Assignment, row.first_assignment_id)
            require(shift.id != first.shift_id, "INVALID_SWAP", "Choose a different session")
            require(aware(row.expires_at) <= aware(second.start), "SWAP_EXPIRY", "The proposed expiry must precede both assignments")
            require_unpromised(db, row.department_id, row.publication_id, first.id, second.id, exclude_id=row.id)
            require_eligible(Eligibility(db, publication, reader=staff_reader(actor)).pair(row.first_assignment_id, second.id))
            require_unique_offer(db, row.department_id, row.first_assignment_id, person_id, row.id)
            row.second_assignment_id, row.recipient_id, row.recipient_person_id = second.id, actor.identity_id, person_id
            row.counteroffered_at, row.status = m.now(), "counteroffered"
        elif kind == "swap.confirm":
            own_person(db, actor)
            value = s.SwapNote.model_validate(command.payload)
            require(row.status == "counteroffered", "SWAP_STATE", "The recipient must acknowledge the offer before confirmation", 409)
            require(actor.identity_id == row.proposer_id, "FORBIDDEN", "Only the original proposer can confirm this swap", 403)
            require_unpromised(db, row.department_id, row.publication_id, row.first_assignment_id, row.second_assignment_id,
                               exclude_id=row.id)
            require_eligible(Eligibility(db, publication, reader=staff_reader(actor)).pair(row.first_assignment_id, row.second_assignment_id,
                                                           recipient_id=row.recipient_person_id))
            row.confirmed_at, row.status = m.now(), "accepted"
        elif kind == "swap.prepare":
            require_role(actor, "coordinator")
            value = s.SwapPrepareInput.model_validate(command.payload)
            result = prepare_by_hand(db, actor, row, value)
        else:
            require(False, "UNKNOWN_COMMAND", "Unsupported swap command")
    if kind != "swap.prepare":
        row.revision += 1
    if kind in {"swap.withdraw", "swap.reject"}:
        archive_amendment(db, row)  # after the revision: the swap row's guard takes status and revision in one write
    reason = optional_swap_note(kind, value.reason) if kind in OPTIONAL_NOTE_COMMANDS else value.reason
    event(db, actor, row, kind.removeprefix("swap."), reason)
    if kind == "swap.confirm" and (ended := end_others(db, row)):
        result["ended_offers"] = ended  # an Undo does not bring them back: its message says so
    if kind == "swap.confirm" and db.get(m.Department, actor.department_id).swap_auto_prepare:
        automatically_prepare(db, row)
    return {**result, "swap": projection(db, row)}


UNDOABLE = {"reject", "withdraw", "counteroffer", "accept", "confirm"}


def undo(db, actor, row, reason):
    """Undo this person's latest step (decline, withdraw, offer in return, confirm) as a compensating, forward-only
    action: the swap is closed (already, for decline and withdraw; withdrawn otherwise) and a NEW swap is inserted at the
    earlier stage, carrying exactly the consent that was valid then and linked to this one. Nothing is moved backwards
    (the 0005 guard). Only before the swap was prepared into a rota change, and only while it could still go ahead."""
    last = db.scalar(select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id)
                     .where(m.SwapEvent.action.not_in(("prepare_refused", "still_waits")))
                     .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))
    require(last is not None and last.action in UNDOABLE and last.actor_id == actor.identity_id, "SWAP_UNDO_UNAVAILABLE",
            "Only your own latest step on this swap can be undone", 409)
    require(row.workspace_id is None, "SWAP_UNDO_UNAVAILABLE", "The rota change is already prepared; withdraw or decline it instead", 409)
    require(not db.scalar(select(m.SwapRequest.id).where(m.SwapRequest.reopened_from_id == row.id)), "SWAP_UNDO_UNAVAILABLE",
            "This step was already undone", 409)
    if last.action in {"reject", "withdraw"}:
        require(row.status in {"rejected", "withdrawn"}, "SWAP_UNDO_UNAVAILABLE", "This swap has moved on since", 409)
        stage = "accepted" if row.confirmed_at else "counteroffered" if row.counteroffered_at else "offered"
    elif last.action == "confirm":
        require(row.status == "accepted", "SWAP_UNDO_UNAVAILABLE", "This swap has moved on since", 409)
        stage = "counteroffered"
    else:
        require(row.status == "counteroffered", "SWAP_UNDO_UNAVAILABLE", "The duty transfer has already been confirmed"
                if row.kind == "give" else "The pair has already been confirmed", 409)
        stage = "offered"
    later = stage in {"counteroffered", "accepted"}
    recipient_person_id = None if row.open_offer and not later else row.recipient_person_id
    again = m.SwapRequest(kind=row.kind, open_offer=row.open_offer,
                          department_id=row.department_id, publication_id=row.publication_id, proposer_id=row.proposer_id,
                          proposer_person_id=row.proposer_person_id, recipient_person_id=recipient_person_id,
                          first_assignment_id=row.first_assignment_id, expires_at=row.expires_at, reason=row.reason, status=stage,
                          recipient_id=row.recipient_id if later else None,
                          second_assignment_id=row.second_assignment_id if later else None,
                          counteroffered_at=row.counteroffered_at if later else None,
                          confirmed_at=row.confirmed_at if stage == "accepted" else None, reopened_from_id=row.id)
    publication = assert_live(db, again)  # unexpired, current publication, both people still on staff, both duties still offerable
    require_unique_offer(db, row.department_id, row.first_assignment_id, recipient_person_id, row.id)
    require_unpromised(db, row.department_id, row.publication_id, again.first_assignment_id, again.second_assignment_id,
                       exclude_id=row.id, way_out=" Withdraw it instead." if row.status in OPEN_STATES else "")
    if row.status not in OPEN_STATES:
        require_offer_capacity(db, row.department_id, row.proposer_id)
    if recipient_person_id is not None:
        preview = Eligibility(db, publication, reader=staff_reader(actor))
        require_eligible(preview.pair(again.first_assignment_id, again.second_assignment_id,
                                    recipient_id=recipient_person_id) if later else
                         read_option(actor, preview.recipient(again.first_assignment_id, recipient_person_id,
                                                              aware(again.expires_at), again.kind)))
    notice_key = f"swap:{row.id}:{row.revision}:{last.action}"
    if row.status in OPEN_STATES:  # an offer in return or a confirmation: this swap closes forward
        row.status = "withdrawn"
        row.revision += 1
    db.flush()
    db.add(m.SwapEvent(swap_id=row.id, actor_id=actor.identity_id, action="undo", pair_hash=pair_hash(row), reason=reason))
    db.add(again)
    db.flush()
    event(db, actor, again, "reopened", reason, notify=not supersede_outbox(db, actor, notice_key))
    if stage == "accepted":  # offers made since it was withdrawn
        end_others(db, again)
    return again


def supervisors_now(db, actor, workspace, row, *, named=False):
    """[(place, supervisor)] of whoever comes by this swap as a trainee and has another supervisor now than in the change: the
    one named stays while they may take them, else the next is chosen as at the preparation. `named`: only where one was named."""
    from .supervisor_options import name_supervisors
    came = comers(db.get(m.Publication, row.publication_id), row)
    content = {'shifts': copy.deepcopy(workspace_shifts(db, workspace.id))}
    seats = [(shift['id'], p, p.get('supervisor_person_id')) for shift in content['shifts'] for p in shift['participants']
             if (p['person_id'], session_of(shift)) in came and (p.get('supervisor_person_id') or not named)]
    if not seats:
        return []
    name_supervisors(db, actor, workspace, content, [(shift_id, p['person_id']) for shift_id, p, _ in seats], pick=True)
    return [(p['id'], p.get('supervisor_person_id')) for _, p, was in seats if p.get('supervisor_person_id') != was]


def keep_supervised(db, actor, workspace):
    """Before a swap goes to the approver: whoever comes by it as a trainee keeps the supervisor in the change while that one
    may still take them; else the next is named as at the preparation, and the two are told, not asked again. True if one changed."""
    row = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id))
    if row is None or row.status != 'reviewing':
        return False
    lost = supervisors_now(db, actor, workspace, row)
    for place, supervisor in lost:
        seat = db.get(m.Assignment, place)
        seat.supervisor_person_id = supervisor
        seat.revision += 1
    if lost:
        event(db, actor, row, "supervisor", SUPERVISOR_CHANGED, repeated=True)
    return bool(lost)


def validate_publication(db, workspace, data=None):
    row = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id))
    if row is None:
        return None
    publication = assert_live(db, row)
    require(row.status == "reviewing" and row.confirmed_at is not None and row.counteroffered_at is not None,
            "SWAP_CONSENT_REQUIRED", "Both unexpired staff consents must remain active through publication", 409)
    data = data or domain_snapshot(db, workspace, include_fairness=False, include_objectives=False, include_manifest=False)
    require(workspace.base_publication_id == publication.id and row.expected_content_hash == expected_content(db, publication, row, data)
            and row.expected_content_hash == agreed_content(db, publication, row, workspace_shifts(db, workspace.id)),
            "SWAP_CONTENT_CHANGED", "This change does not hold exactly what the two colleagues agreed, each in their own role. "
            "Decline the swap in Requests; the two can then agree it again.", 409)
    # A change that an earlier release prepared has none of them: every check of it asked too little, and so would the
    # version it publishes. Both people agree again and it is prepared anew.
    from .rota_adjustments import lost_adjustments
    require(not lost_adjustments(workspace, publication), "SWAP_RULES_MISSING",
            RULES_MISSING_MESSAGE, 409)
    return row


def published(db, actor, row, publication_id, reason):
    if row is not None:
        row.status, row.result_publication_id = "published", publication_id
        row.revision += 1
        event(db, actor, row, "published", reason)
