"""Bounded calendar projection; staff selection is enforced before any rows leave the API."""
from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import func, select
from apps.api import models as m
from apps.api.auth import department_person, require_role
from apps.api.errors import require
from apps.api.serialization import record
from apps.api.snapshots import workspace_shifts, project_series_shifts
from packages.contracts.schemas import ABSENCE_CATEGORY_LABELS, ABSENCE_REPORT_LABEL, PERMISSIONS
from packages.domain.time import aware, overlaps
from packages.domain.recurrence import inactive
from .common import scoped, local_date_span
from .leave_disclosure import display, leave_wording, with_leave
from .schedule import running_publications
from . import schedule as schedule_service
from .schedule_view import published_shifts, date_markers
from . import leave_types
from .catalogue import membership_covers
from .training import catalogue_scope, led_programmes, span_scope

_CALENDAR_ETAG_VERSION = 'calendar-v2'  # Team lead marks use the attendee's booked overtime mode.


def _calendar_scope(
        db, actor, start, end, workspace_id, programme_id, category_id, person_id, mode):
    """Validate the calendar request and resolve the people visible to it.

    This is deliberately shared by the projection and its validator. A conditional
    read must perform the same access and bounded-read checks before it can return
    304, while avoiding the session and leave projection that dominates large reads.
    """
    require_role(
        actor, "staff", "admin", "coordinator", "approver", "auditor", "programme_lead")
    require(0 <= (end - start).days <= 31 and start < date.max,
            "CALENDAR_RANGE", "Choose a period of 1–31 days")
    if start == end:
        end += timedelta(days=1)
    require(mode in {None, 'physical', 'virtual', 'unspecified'}, 'CALENDAR_MODE',
            'Choose a supported consultation mode')
    team = actor.permits("admin", "coordinator", "approver", "auditor", "programme_lead")
    restricted = led_programmes(db, actor) is not None
    if not team:
        require(
                not workspace_id and (not person_id or person_id == actor.person_id), "FORBIDDEN",
                "Staff can view only their own published schedule", 403)
        require(
            bool(actor.person_id), "PERSON_REQUIRED", "Your account is not linked to a person", 403)
        person_id = actor.person_id

    (
        organisation_id,
        timezone,
        input_revision,
        availability_revision,
        department_revision,
        catalogue_revision,
        leave_reason_display,
    ) = db.execute(
        select(
            m.Organisation.id,
            m.Organisation.timezone,
            m.Organisation.input_revision,
            m.Organisation.availability_revision,
            m.Department.revision,
            m.Department.catalogue_revision,
            m.Department.leave_reason_display,
        )
        .join(m.Department, m.Department.organisation_id == m.Organisation.id)
        .where(
            m.Organisation.id == actor.organisation_id,
            m.Department.id == actor.department_id,
        )
    ).one()
    lo, hi = local_date_span(start, end, timezone)
    memberships = list(db.scalars(select(m.Membership).where(m.Membership.department_id == actor.department_id,
        m.Membership.person_id == person_id if person_id else True,
        m.Membership.starts_on < end, (m.Membership.ends_on.is_(None) | (m.Membership.ends_on > start)))))
    ids = {r.person_id for r in memberships if not category_id or r.category_id == category_id}
    programme_members = list(db.scalars(select(m.ProgrammeMembership).where(m.ProgrammeMembership.department_id == actor.department_id,
        m.ProgrammeMembership.person_id == person_id if person_id else True,
        m.ProgrammeMembership.starts_on < end, m.ProgrammeMembership.ends_on > start,
        catalogue_scope(db, actor, "programme_memberships", m.ProgrammeMembership))))
    if restricted:
        ids &= {r.person_id for r in programme_members}
    if programme_id:
        ids &= {r.person_id for r in programme_members if r.programme_id == programme_id}
    if person_id:
        ids &= {person_id}
        # Own schedule (and team single-person reads) still show published duties when no active rank covers [start, end).
        if (person_id not in ids and not category_id and not programme_id
                and (person_id == actor.person_id or (team and not restricted))
                and db.scalar(select(m.Person.id).where(m.Person.id == person_id,
                                                        department_person(actor.organisation_id, actor.department_id)))):
            ids.add(person_id)
    require(len(ids) <= 2000, "CALENDAR_LIMIT", "Filter the calendar to at most 2,000 people", 409)
    draft = scoped(db, m.Workspace, workspace_id, actor) if workspace_id else None
    return {
        'team': team,
        'restricted': restricted,
        'person_id': person_id,
        'timezone': timezone,
        'input_revision': input_revision,
        'availability_revision': availability_revision,
        'department_revision': department_revision,
        'catalogue_revision': catalogue_revision,
        'leave_reason_display': leave_reason_display,
        'organisation_id': organisation_id,
        'ids': ids,
        'programme_members': programme_members,
        'draft': draft,
        'end': end,
        'local_span': (lo, hi),
    }


def _calendar_runtime_stamp(db, actor, context):
    """Capture currently running archived assignments visible in this calendar.

    A staff reader selects a running shift through their own assignment, then the
    projection keeps every paired assignment on that shift. Filter by selected
    shifts after reading the shared running rows so the validator follows that
    visibility rule exactly.
    """
    P, W, S, A = m.Publication, m.Workspace, m.Shift, m.Assignment
    lo, hi = context['local_span']
    rows = db.execute(
        select(P.id, S.id, A.id, A.person_id, A.start, A.end)
        .select_from(P)
        .join(W, W.id == P.workspace_id)
        .join(S, S.workspace_id == W.id).join(A, A.shift_id == S.id)
        .where(
            *schedule_service._running_archived(actor.department_id, m.now()),
            A.end > lo,
            S.start < hi,
        )
    ).all()
    person_id = context['person_id'] if not context['team'] else None
    if person_id is not None:
        selected_shifts = {
            shift_id
            for (
                _publication_id,
                shift_id,
                _assignment_id,
                assigned_person_id,
                _start,
                _end,
            ) in rows
            if assigned_person_id == person_id
        }
        rows = [row for row in rows if row[1] in selected_shifts]
    publication_aggregate = db.execute(
        select(
            func.count(P.id),
            func.coalesce(func.sum(P.revision), 0),
            func.max(P.created_at),
        ).where(P.department_id == actor.department_id, P.current.is_(True))
    ).one()
    return (
        publication_aggregate,
        schedule_service._counted_archived.get(),
        tuple(sorted(rows)),
    )


def prepare_calendar(
        db, actor, start, end, workspace_id=None, programme_id=None, category_id=None, person_id=None,
        service_id=None, location_id=None, mode=None):
    """Return the validator and a lazy projection bound to this authorized read snapshot."""
    context = _calendar_scope(
        db, actor, start, end, workspace_id, programme_id, category_id, person_id, mode)
    from .conditional_reads import revision_etag
    end = context['end']
    timezone = context['timezone']
    local_today = m.now().astimezone(ZoneInfo(timezone)).date().isoformat()
    actor_scope = (
        actor.identity_id,
        actor.department_id,
        actor.organisation_id,
        actor.person_id,
        tuple(sorted(actor.roles)),
        actor.agent_grant_id,
        actor.support_grant_id,
        actor.is_test,
    )
    draft = context['draft']
    draft_stamp = ((draft.id, draft.revision, draft.content_revision, draft.status,
                    draft.starts_on, draft.ends_on) if draft else None)
    runtime_stamp = _calendar_runtime_stamp(db, actor, context)
    tag = 'W/' + revision_etag(
        _CALENDAR_ETAG_VERSION, actor_scope, start, end, workspace_id, programme_id, category_id,
        context['person_id'], service_id, location_id, mode, context['restricted'],
        tuple(sorted(context['ids'])), timezone, local_today,
        (
            context['input_revision'],
            context['availability_revision'],
            context['department_revision'],
            context['catalogue_revision'],
            context['leave_reason_display'],
        ),
        draft_stamp,
        runtime_stamp,
    )

    def project():
        return _project_calendar(db, actor, context, start, programme_id, category_id,
                                 service_id, location_id, mode)

    return tag, project


def calendar(
        db, actor, start, end, workspace_id=None, programme_id=None, category_id=None, person_id=None,
        service_id=None, location_id=None, mode=None):
    context = _calendar_scope(
        db, actor, start, end, workspace_id, programme_id, category_id, person_id, mode)
    return _project_calendar(db, actor, context, start, programme_id, category_id,
                             service_id, location_id, mode)


def _project_calendar(db, actor, context, start, programme_id, category_id, service_id, location_id, mode):
    team = context['team']
    restricted = context['restricted']
    person_id = context['person_id']
    timezone = context['timezone']
    end = context['end']
    input_revision = context['input_revision']
    availability_revision = context['availability_revision']
    ids = context['ids']
    programme_members = context['programme_members']
    lo, hi = context['local_span']
    people = [{"id": person_id, "display_name": display_name} for person_id, display_name in db.execute(
        select(m.Person.id, m.Person.display_name).where(
            m.Person.organisation_id == actor.organisation_id, m.Person.id.in_(ids)
        ).order_by(m.Person.display_name, m.Person.id)
    )]
    events, sessions = [], []

    def append(event):
        if event['kind'] == 'duty' and ((service_id and service_id not in event['service_ids'])
                or (location_id and location_id != event['location_id'])
                or (mode and not any(s['mode'] == mode for s in event['services']))):
            return
        if event["person_id"] in ids and overlaps(lo, hi, aware(event["start"]), aware(event["end"])):
            events.append(event)
            require(len(events) <= 10000, "CALENDAR_LIMIT", "Narrow the calendar period or people filter", 409)

    draft = context['draft']
    # Each rota on the days it is in force, read for this window only (Shift rows, not snapshots: design §9); one being
    # replaced from the shown draft's first day ends there. A duty that began in an earlier or archived one and still runs is
    # included.
    pubs = [p for p in running_publications(db, actor.department_id, start, end, zone=timezone, light=True)
            if not draft or p.id != draft.base_publication_id and p.workspace_id != draft.id]
    window = published_shifts(db, pubs, timezone, start, end,
                              {draft.replaces_publication_id: draft.starts_on} if draft and draft.replaces_publication_id else None,
                              person_id=person_id if not team else None)
    # Clinic and place names as issued with each rota: only those two small parts of the snapshot are read.
    P = m.Publication
    issued = {i: (sv or {}, lc or {}) for i, sv, lc in db.execute(select(P.id, P.snapshot["services"], P.snapshot["locations"]).where(
        P.id.in_([p.id for p in pubs])))} if pubs else {}
    sources = [([s for s in window if s['publication_id'] == p.id], "published", p.id, *issued.get(p.id, ({}, {}))) for p in pubs]
    if draft:
        from .leave_disclosure import overlap_labels
        shifts = overlap_labels(db, actor, project_series_shifts(db, draft, workspace_shifts(db, draft.id)))
        services = {r.id: record(r) for r in db.scalars(select(m.Service).where(m.Service.id.in_(
            {sid for shift in shifts for sid in shift['service_ids']})))}
        locations = {r.id: record(r) for r in db.scalars(select(m.Location).where(m.Location.id.in_(
            {shift['location_id'] for shift in shifts})))}
        sources.append((shifts, draft.status, draft.id, services, locations))
    from .leadership import qualified_lead_marks
    from .people import duty_ranks
    from packages.domain.supervision_teams import session_supervision_summary, team_facts
    all_shifts = qualified_lead_marks(db, actor.department_id, [s for shifts, *_ in sources for s in shifts],
                                      publications=pubs)
    ranked = duty_ranks(db, actor.department_id, all_shifts, timezone,
                        issued=draft is not None and draft.status in ('published', 'superseded'),
                        roles=actor.permits(*PERMISSIONS['schedule.read_team']))
    ranked_by_id = {s['id']: s for s in ranked}
    for shifts, state, source, services, locations in sources:
        shifts = [ranked_by_id[s['id']] for s in shifts]
        for shift in shifts:
            service_labels = [{'id': sid, 'name': services.get(sid, {}).get('name', 'Service not recorded'),
                               'mode': services.get(sid, {}).get('mode', 'unspecified')} for sid in shift['service_ids']]
            if (team and overlaps(lo, hi, aware(shift['start']), aware(shift['end']))
                    and (not service_id or service_id in shift['service_ids'])
                    and (not location_id or location_id == shift['location_id'])
                    and (not mode or any(s['mode'] == mode for s in service_labels))
                    and (not (person_id or programme_id or category_id or restricted)
                         or any(p['person_id'] in ids for p in shift['participants']))):
                sup = session_supervision_summary([] if inactive(shift) else shift['participants'])
                sessions.append({'shift_id': shift['id'], 'source_id': source, 'state': state,
                    'label': shift['type_snapshot']['name'], 'start': shift['start'], 'end': shift['end'],
                    'location_id': shift['location_id'], 'location_name': locations.get(shift['location_id'], {}).get('name', 'Location not recorded'),
                    'services': service_labels, 'assigned_people': 0 if inactive(shift) else len(shift['participants']),
                    'supervisor_count': sup['supervisor_count'], 'trainee_count': sup['trainee_count'],
                    'pairing_credit': sup['pairing_credit'],
                    'cancelled': shift['cancelled'], 'cancellation_reason': shift.get('cancellation_reason'),
                    'closed': shift.get('closed', False), 'closure_reason': shift.get('closure_reason')})
                if shift.get('double_booking_conflicts'):
                    sessions[-1]['double_booking_conflicts'] = shift['double_booking_conflicts']
                require(len(sessions) <= 5000, 'CALENDAR_LIMIT', 'Narrow the session date range', 409)
            if inactive(shift):
                continue  # A closure is visible to coordinators, never scheduled work.
            teams = team_facts(shift["participants"])
            for participant in shift["participants"]:
                append({"id": participant["id"], "person_id": participant["person_id"], "kind": "duty",
                    "label": shift["type_snapshot"]["name"], "start": participant["start"], "end": participant["end"],
                    "colour": shift["type_snapshot"].get("definition", {}).get("colour", ""),
                    "state": state, "source_id": source, "shift_id": shift["id"],
                    **({"rota_archived": True} if shift.get("rota_archived") else {}),
                    "service_ids": shift["service_ids"], "location_id": shift["location_id"],
                    "location_name": locations.get(shift['location_id'], {}).get('name', 'Location not recorded'),
                    "services": service_labels,
                    "participation": participant.get("participation", "staff"),
                    **({"role_on_duty": participant["role_on_duty"]} if participant.get("role_on_duty") else {}),
                    "supervisor_person_id": participant.get("supervisor_person_id"),
                    **teams[participant["id"]],
                    "team_lead": participant.get("team_lead", False),
                    "overtime": participant.get("overtime", False)})
    # Only the viewer's own published duties carry report status and rest-gap / streak turnaround facts.
    own_duties = [e for e in events if e['kind'] == 'duty' and e['state'] == 'published'
                  and e['person_id'] == actor.person_id]
    if own_duties:
        from .person_workload import (
            TURNAROUND_CONTEXT_DAYS, duty_turnarounds, own_published_duties, short_rest,
        )
        pad = timedelta(days=TURNAROUND_CONTEXT_DAYS)
        ctx_start = start - pad if start > date.min + pad else date.min
        ctx_end = end + pad if end < date.max - pad else date.max
        context_duties = own_published_duties(db, actor.department_id, actor.person_id, ctx_start, ctx_end, timezone)
        turnarounds = duty_turnarounds(context_duties, timezone,
                                       short=short_rest(db, actor, actor.person_id, [d['id'] for d in context_duties]))
        for duty in own_duties:
            if duty['id'] in turnarounds:
                duty['turnaround'] = turnarounds[duty['id']]
    if own_duties and actor.permits('staff'):
        from .published_changes import reported_duties
        R = m.RequestRecord
        duties = reported_duties(db, actor.department_id, R.person_id == actor.person_id, R.start < hi, R.end > lo)
        statuses = dict(db.execute(select(duties.c.assignment_id, R.status).select_from(duties).join(R, R.id == duties.c.request_id)
            .where(duties.c.publication_id.in_([p.id for p in pubs]))).all())
        for duty in own_duties:
            if duty['id'] in statuses:
                duty['own_report_status'] = statuses[duty['id']]
    rotations = list(db.scalars(select(m.Rotation).where(m.Rotation.department_id == actor.department_id,
        m.Rotation.person_id.in_(ids), m.Rotation.starts_on < end, m.Rotation.ends_on > start,
        catalogue_scope(db, actor, "rotations", m.Rotation))))
    service_ids = {service_id for r in rotations
                   for service_id in (r.include_service_ids or ([r.service_id] if r.service_id else []))  # noqa: E501
                   if service_id not in set(r.exclude_service_ids or ())}
    services = dict(db.execute(select(m.Service.id, m.Service.name).where(
        m.Service.department_id == actor.department_id, m.Service.id.in_(service_ids))).all()) if service_ids else {}
    rotation_types = dict(db.execute(select(m.RotationType.id, m.RotationType.name).where(m.RotationType.id.in_(
        {r.rotation_type_id for r in rotations if r.rotation_type_id}))).all()) if rotations else {}
    for r in rotations:
        rotation_start, rotation_end = local_date_span(r.starts_on, r.ends_on, timezone)
        labels = [services.get(service_id) for service_id in (r.include_service_ids or ([r.service_id] if r.service_id else [])) if service_id in services]  # noqa: E501
        append({"id": r.id, "person_id": r.person_id, "kind": "rotation", "label": rotation_types.get(r.rotation_type_id) or ", ".join(labels) or "Rotation",
            "start": rotation_start.isoformat(), "end": rotation_end.isoformat(),
            "state": "Assignable" if r.department_available else "Away · unavailable"})
    unavailable = list(db.scalars(select(m.Availability).where(m.Availability.department_id == actor.department_id,
        m.Availability.person_id.in_(ids), m.Availability.start < hi, m.Availability.end > lo, m.Availability.retracted.is_(False),
        span_scope(db, actor, m.Availability) if restricted else True)))
    report_ids = {row.request_id for row in unavailable if row.request_id}
    reports = {row.id: row for row in db.scalars(select(m.RequestRecord).where(
        m.RequestRecord.department_id == actor.department_id, m.RequestRecord.id.in_(report_ids),
        m.RequestRecord.kind == 'absence_report'))} if report_ids else {}
    names = {r['id']: r['leave_type_name'] for r in leave_types.names(db, actor.department_id, [record(r) for r in unavailable])}
    department = db.get(m.Department, actor.department_id)
    zone = ZoneInfo(timezone)
    for r in unavailable:
        report = reports.get(r.request_id)
        wording = leave_wording(department, actor, report or r, names[r.id])
        if report:
            label = wording.get('label') or ABSENCE_CATEGORY_LABELS.get(
                wording.get('absence_reason'), wording.get('absence_reason', ABSENCE_REPORT_LABEL))
            shown = display('details' if wording.get('note') else 'type' if wording else 'none', label,
                            aware(r.start), aware(r.end), wording.get('note'), zone)
            wording = {**wording, 'label': label}
        else:
            shown = display('details' if wording['leave_type_name'] else 'none', names[r.id], aware(r.start), aware(r.end),
                            wording.get('note'), zone)
        append(with_leave({"id": r.id, "person_id": r.person_id, "kind": "availability", **wording,
            'counts_as_unavailable': r.counts_as_unavailable,
            "start": aware(r.start).isoformat(), "end": aware(r.end).isoformat(), "state": "Recorded"}, shown))
    academic = []
    entry_query = select(m.ProgrammeCalendarEntry).where(
        m.ProgrammeCalendarEntry.department_id == actor.department_id,
        m.ProgrammeCalendarEntry.starts_on < end, m.ProgrammeCalendarEntry.ends_on > start,
        catalogue_scope(db, actor, "programme_calendar_entries", m.ProgrammeCalendarEntry))
    if programme_id:
        entry_query = entry_query.where(m.ProgrammeCalendarEntry.programme_id == programme_id)
    needs_membership = not team or bool(person_id or category_id)
    if needs_membership:
        entry_query = entry_query.where(m.ProgrammeCalendarEntry.programme_id.in_(
            {r.programme_id for r in programme_members if r.person_id in ids}))
    entries = list(db.scalars(entry_query.order_by(m.ProgrammeCalendarEntry.starts_on, m.ProgrammeCalendarEntry.id).limit(501)))
    require(len(entries) <= 500, 'CALENDAR_LIMIT', 'Narrow the programme calendar period', 409)
    programmes = dict(db.execute(select(m.Programme.id, m.Programme.name).where(m.Programme.id.in_(
        {entry.programme_id for entry in entries}))).all()) if entries else {}
    if needs_membership and entries:
        members_by_programme = defaultdict(list)
        for member in programme_members:
            if member.person_id in ids:
                members_by_programme[member.programme_id].append(member)
    full_members = defaultdict(lambda: defaultdict(list))
    if team and entries:
        # A narrow calendar window must still assess membership over each whole academic entry.
        for member in db.scalars(select(m.ProgrammeMembership).where(
                m.ProgrammeMembership.department_id == actor.department_id,
                m.ProgrammeMembership.programme_id.in_(programmes), m.ProgrammeMembership.person_id.in_(ids),
                m.ProgrammeMembership.starts_on < max(e.ends_on for e in entries),
                m.ProgrammeMembership.ends_on > min(e.starts_on for e in entries),
                catalogue_scope(db, actor, "programme_memberships", m.ProgrammeMembership))):
            full_members[member.programme_id][member.person_id].append((member.starts_on, member.ends_on))
    confirmed = {}
    for entry in entries:
        programme, first, last = entry.programme_id, entry.starts_on, entry.ends_on
        if programme_id and programme != programme_id:
            continue
        if needs_membership:
            visible_start, visible_end = max(start, first), min(end, last)
            if not any(r.starts_on < visible_end and r.ends_on > visible_start for r in members_by_programme[programme]):
                continue
        item = record(entry)
        item['programme_name'] = programmes[programme]
        if team:
            key = programme, first, last
            if key not in confirmed:
                confirmed[key] = sum(membership_covers(intervals, first, last)
                                     for intervals in full_members[programme].values())
            item['confirmed_members'] = confirmed[key]
        academic.append(item)
        require(len(academic) <= 500, 'CALENDAR_LIMIT', 'Narrow the programme calendar period', 409)
    # Names of the people paired with a shown duty (supervisor or trainees), also for staff: only their own pairs.
    paired = {q for e in events if e["kind"] == "duty" for q in [e["supervisor_person_id"], *e["trainee_ids"]] if q}
    pair_names = {i: n for i, n in db.execute(select(m.Person.id, m.Person.display_name).where(m.Person.id.in_(paired)))} if paired else {}
    return {"starts_on": start.isoformat(), "ends_on": end.isoformat(), "timezone": timezone,
        "people": people, "pair_names": pair_names, "events": sorted(events, key=lambda e: (e["start"], e["person_id"], e["id"])),
        "sessions": sessions,
        "date_set_markers": date_markers(db, actor.department_id, start, end),
        "programme_calendar": academic,
        "team_view": team, "input_revision": input_revision, "availability_revision": availability_revision}
