"""Serve one pinned rota under the viewer's current Schedule read authority."""
from collections import OrderedDict
from functools import cache
from itertools import islice
from threading import Lock
from unicodedata import category
from urllib.parse import quote
from weakref import ref
from zoneinfo import ZoneInfo

from fastapi import Response
from sqlalchemy import and_, bindparam, exists, func, literal, select, true, union_all
from sqlalchemy.orm import aliased, defer

from apps.api import models as m
from apps.api.auth import department_person, require_permission, require_role
from apps.api.errors import require
from apps.api.snapshots import (context_draft_hint, draft_policy_hint, project_draft_type_labels,
                                remember_baseline_hint, workspace_shifts)
from packages.contracts import schemas as s
from packages.domain import schedule_export as files
from packages.domain.input_manifest import digest
from packages.domain.time import aware, local_midnight
from . import former_staff, schedule, schedule_view
from .common import neutral_rota_name, scoped
from .conditional_reads import row_revision_stamp
from .workspace_access import access_record


MAX_ROWS = s.SCHEDULE_EXPORT_MAX_ROWS
_REAL_PUBLICATION_CHECKS = former_staff.publication_checks
_FIX_LIST_EXPORT_CACHE: OrderedDict[tuple, tuple[int, str, bytes | str, str, tuple[tuple[str, str], ...], bool]] = OrderedDict()
_FIX_LIST_EXPORT_PROJECTION_CACHE: OrderedDict[tuple, tuple[int, str, list[dict], bool]] = OrderedDict()
_FIX_LIST_EXPORT_LOCK = Lock()
_FIX_LIST_EXPORT_CACHE_LIMIT = 64
_FIX_LIST_EXPORT_PROJECTION_LIMIT = 32
_FIX_LIST_EXPORT_VERSION = 1
# How long a download waits for the check of the published rota; then its coverage says "Unknown" and CHECK_LATE. 150 people
# on 900 sessions need some 5 s of processor time.
CHECK_SECONDS = 15
TOO_LARGE = "Choose a shorter date range or fewer sessions for this download"


def _complete_coverage_proof(validation, shifts):
    """Require complete interval evidence for every selected session before exporting coverage labels."""
    validation = files.coverage_receipt(validation)
    if validation is None:
        return None
    by_shift = {}
    for row in validation["coverage"]:
        by_shift.setdefault(row["shift_id"], []).append(row)
    for shift in shifts:
        if not files.covers_shift(shift, by_shift.get(shift["id"], ())):
            return None
    return validation


CHECK_RUNNING, CHECK_OLD, CHECK_NONE = "being checked", "not checked since the last change", "not checked yet"
CHECK_LATE = "check not finished, download again"


def _draft_validation(db, workspace, shifts):
    """(coverage, note) of a draft, as its List has it. A current check speaks alone. Else what the last one found wrong, less
    what a change since then has overtaken, and the note says whether a new check is on its way."""
    from apps.api.snapshots import fingerprints
    from pydantic import ValidationError
    from .rota_summary import NO_CHECK_JOB, checking_workspaces, current_check, workspace_validation

    check = workspace.validation
    running = checking_workspaces(db, [workspace.id]).get(workspace.id, NO_CHECK_JOB)["checking"]
    if not check:
        return None, CHECK_RUNNING if running else CHECK_NONE
    # A change to a published rota is checked for itself, and its proof is current_check's own.
    stored = check if workspace.base_publication_id else _complete_coverage_proof(check, shifts)
    if stored is not None:
        try:
            current = fingerprints(db, [workspace], checks={workspace.id: check}).get(workspace.id)
            if current and current_check(db, workspace, current):
                return files.live_coverage_index({**check, "scope": None}), ""
        except (ValidationError, KeyError, TypeError, ValueError, AttributeError):
            pass
    try:
        earlier = check if workspace.base_publication_id else workspace_validation(db, workspace)
    except (ValidationError, KeyError, TypeError, ValueError, AttributeError):
        earlier = None
    return files.earlier_coverage_index(earlier, running=running), CHECK_RUNNING if running else CHECK_OLD


def _reads_live_check(actor, publication):
    """Whose List asks for the live check, and of which rota: the others read the check stored with it."""
    return publication.current and actor.permits(*s.PERMISSIONS["publications.read_team"])


def _live_tag(db, actor, publication, workspace):
    from .workspace_reads import publication_coverage_etag
    return publication_coverage_etag(db, actor, publication, workspace, db.get(m.Organisation, actor.organisation_id),
                                     db.get(m.Department, actor.department_id))


def _published_scope(publication, value, zone):
    """The days asked for, of the version the reader has seen; refused otherwise."""
    last, seen = schedule.until(publication), value.source
    _check_version((publication.sequence, publication.current, last) == (seen.sequence, seen.current, seen.in_force_until))
    return _scope(publication.starts_on, last, value.range, zone)


def _selected(value):
    return set(value.shift_ids) if "shift_ids" in value.model_fields_set else None


def coverage_check(db, actor, value):
    """The List's check of the published rota asked for: kept, or made now within CHECK_SECONDS. None: say "Unknown".
    What the download refuses is refused here already, before any check is made."""
    from .published_coverage import CheckLate, live_check
    publication = db.scalar(select(m.Publication).where(m.Publication.id == value.source.id,
        m.Publication.department_id == actor.department_id).options(
            defer(m.Publication.validation), defer(m.Publication.snapshot)))
    if publication is None or not _reads_live_check(actor, publication):
        return None
    workspace = db.get(m.Workspace, publication.workspace_id, options=(
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
    if workspace is None or workspace.archived_at is not None:
        return None
    zone = schedule.zone_of(db, actor.department_id)
    _, _, window = _published_scope(publication, value, zone)
    if not _bounded_selection(db, schedule.in_force_clause(publication, zone), window, _selected(value)):
        return None
    try:
        return live_check(db, actor, publication, workspace, _live_tag(db, actor, publication, workspace), seconds=CHECK_SECONDS)
    except CheckLate:
        return None


def _live_validation(db, actor, publication, workspace, live):
    from .published_coverage import live_stamp
    if live is None or live["stamp"] != live_stamp(db, workspace, _live_tag(db, actor, publication, workspace)):
        return None, CHECK_LATE  # nothing in time, or something changed since
    return files.live_coverage_index(live["evaluation"]), ""


def _published_validation(publication, shifts, validation):
    """Publication evidence is immutable, but still must satisfy the complete-check contract."""
    if isinstance(validation, dict) and validation.get("scope") == "published_changes":
        # A change is issued with its own check. It states every session's cover, and the screen reads it as it is.
        validation = _complete_coverage_proof({**validation, "scope": None}, shifts)
        return None if validation is None or validation["fingerprint"] != publication.fingerprint else files.verified_coverage_index(validation)
    validation = _complete_coverage_proof(validation, shifts)
    if validation is None or validation.get("fingerprint") != publication.fingerprint:
        return None
    from pydantic import ValidationError
    from .rota_summary import reusable_check

    dependencies = validation.get("score_dependencies")
    options = dependencies.get("options") if isinstance(dependencies, dict) else None
    try:
        if not isinstance(options, dict) or not reusable_check(validation, publication.fingerprint, options,
                                                               publication=True):
            return None
    except (ValidationError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return files.verified_coverage_index(validation)


def _bounded_selection(db, source, window, selected, *, own=None):
    shift, assignment = m.Shift, m.Assignment
    lo, hi = window
    query = (
        select(shift.id, func.count(assignment.id))
        .outerjoin(assignment, assignment.shift_id == shift.id)
        .where(source, shift.start < hi, shift.end > lo)
        .group_by(shift.id)
    )
    if own is not None:
        query = query.where(shift.cancelled.is_(False),
            shift.id.in_(select(assignment.shift_id).where(assignment.person_id == own)))
    if selected is not None:
        query = query.where(shift.id.in_(selected))
    rows = db.execute(query.limit(s.SCHEDULE_EXPORT_MAX_SHIFTS + 1)).all()
    require(len(rows) <= s.SCHEDULE_EXPORT_MAX_SHIFTS, "EXPORT_LIMIT", TOO_LARGE)
    ids = {sid for sid, _ in rows}
    require(selected is None or ids == selected, "NOT_FOUND", "A selected session is unavailable", 404)
    if ids:
        require(sum(cnt for _, cnt in rows) <= MAX_ROWS, "EXPORT_LIMIT", TOO_LARGE)
    return ids


def _scope(first, last, asked, zone):
    if asked is not None:
        require(first <= asked.start < asked.end <= last, "EXPORT_RANGE",
                "Choose dates within the selected rota")
        first, last = asked.start, asked.end
    return first, last, (local_midnight(first, zone), local_midnight(last, zone))


def _workspace(db, actor, workspace_id, *, load_validation=False):
    opts = (defer(m.Workspace.review_snapshot),) if load_validation else (
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot))
    workspace = scoped(db, m.Workspace, workspace_id, actor, options=opts)
    require(workspace.archived_at is None, "NOT_FOUND", "Rota not found", 404)
    return workspace


def _check_version(matches):
    require(matches, "STALE_REVISION", "The rota changed. Reload the schedule and try again.", 409)


def _draft_shifts(db, workspace, window, selected, *, include_coverage=False):
    ids = _bounded_selection(db, m.Shift.workspace_id == workspace.id, window, selected)
    if not ids:
        return []
    shifts = workspace_shifts(db, workspace.id, window=window, shift_ids=selected)
    # Draft recurrence checks annotate absence and conflicts. Only the saved cancellation closes a draft session.
    shifts = project_draft_type_labels(db, workspace, shifts)
    if include_coverage:
        # With its double bookings and absences, as the draft's own screen reads them: also with a session left out here.
        from apps.api.snapshots import project_series_shifts
        lo, hi = min(aware(row["start"]) for row in shifts), max(aware(row["end"]) for row in shifts)
        beside = set(db.scalars(select(m.Shift.id).where(
            m.Shift.workspace_id == workspace.id, m.Shift.start < hi, m.Shift.end > lo))) - ids
        peers = workspace_shifts(db, workspace.id, shift_ids=beside) if beside else []
        by_id = {row["id"]: row for row in project_series_shifts(db, workspace, shifts + peers, window=window)}
        missing = [row["id"] for row in shifts if row["id"] not in by_id]
        require(not missing, "EXPORT_PROJECTION_INCOMPLETE",
                "Could not project session coverage for every selected session.", 500)
        shifts = [by_id[row["id"]] for row in shifts]
    return shifts


def _published_shifts(db, actor, publication, value, zone, selected, own):
    last, hydrated = schedule.until(publication), {}
    source = schedule.in_force_clause(publication, zone)
    if own is not None:
        _, _, whole = _scope(publication.starts_on, last, None, zone)
        ids = _bounded_selection(db, source, whole, None, own=own)
        require(ids, "NOT_FOUND", "Publication not found", 404)
        shifts = schedule_view.published_shifts(db, [publication], zone, *whole, person_id=own, hydrated=hydrated)
        require(shifts, "NOT_FOUND", "Publication not found", 404)
    first, last, window = _published_scope(publication, value, zone)
    if own is not None:
        lo, hi = window
        shifts = [row for row in shifts if aware(row["start"]) < hi and aware(row["end"]) > lo]
        visible = {row["id"] for row in shifts}
        require(selected is None or selected <= visible, "NOT_FOUND", "A selected session is unavailable", 404)
        if selected is not None:
            shifts = [row for row in shifts if row["id"] in selected]
    else:
        ids = _bounded_selection(db, source, window, selected)
        shifts = schedule_view.published_shifts(db, [publication], zone, *window, shift_ids=selected,
                                                 hydrated=hydrated) if ids else []
    # Absences and double bookings as they are now: a published rota stays as issued, its check too.
    return first, last, schedule_view.publication_session_flags(
        db, actor, publication, shifts, zone, team=own is None, partial=True, hydrated=hydrated)


def _labels(db, actor, shifts, person_id):
    person, location, service = m.Person, m.Location, m.Service
    people_ids = set()
    for row in shifts:
        for p in row["participants"]:
            if person_id is None or p["person_id"] == person_id:
                people_ids.add(p["person_id"])
                if p.get("supervisor_person_id"):
                    people_ids.add(p["supervisor_person_id"])
    location_ids = {row["location_id"] for row in shifts}
    service_ids = {sid for row in shifts for sid in row["service_ids"]}
    people, locations, services = {}, {}, {}
    branches = []
    if people_ids:
        branches.append(select(literal("p").label("kind"), person.id.label("id"), person.display_name.label("label"))
                        .where(person.id.in_(people_ids), department_person(actor.organisation_id, actor.department_id)))
    if location_ids:
        branches.append(select(literal("l").label("kind"), location.id.label("id"), location.name.label("label"))
                        .where(location.id.in_(location_ids), location.department_id == actor.department_id))
    if service_ids:
        branches.append(select(literal("s").label("kind"), service.id.label("id"), service.name.label("label"))
                        .where(service.id.in_(service_ids), service.department_id == actor.department_id))
    if branches:
        stmt = branches[0] if len(branches) == 1 else union_all(*branches)
        for kind, ident, label in db.execute(stmt):
            if kind == "p":
                people[ident] = label
            elif kind == "l":
                locations[ident] = label
            else:
                services[ident] = label
    return people, locations, services


def _attachment(name, kind, first, last, extension, filtered=False):
    label = ''.join(c if c.isalnum() or category(c).startswith("M") or c in "-_" else " " for c in name)
    label = "-".join(label.split())[:80].strip("-_")
    base = f"rota-{kind}"
    filename = "-".join(part for part in (base, label, str(first), str(last), "filtered" * filtered) if part)
    return f'attachment; filename="{base}.{extension}"; filename*=UTF-8\'\'{quote(filename + "." + extension, safe="")}'


def download(db, actor, value: s.ScheduleExportInput, correlation_id, *, live=None):
    source = value.source
    person_id = value.person_id
    selected = _selected(value)
    zone = schedule.zone_of(db, actor.department_id)
    private = False
    include_coverage = actor.permits(*s.PERMISSIONS["schedule.read_team"])
    validation = None
    raw_validation, note = None, ""
    draft = isinstance(source, s.ScheduleExportDraft)
    if draft:
        require_permission(actor, "planning.read")
        workspace = _workspace(db, actor, source.id, load_validation=include_coverage or value.include_findings)
        _check_version(workspace.revision == source.revision)
        require(workspace.status in schedule.LIVE, "NOT_FOUND", "Draft not found", 404)
        private = access_record(db, workspace)["visibility"] == "private"
        first, last, window = _scope(workspace.starts_on, workspace.ends_on, value.range, zone)
        shifts = _draft_shifts(db, workspace, window, selected, include_coverage=include_coverage)
        if include_coverage or value.include_findings:
            raw_validation = workspace.validation
        if include_coverage:
            validation, note = _draft_validation(db, workspace, shifts)
        version = {"revision": source.revision}
    else:
        require_role(actor, "staff", *s.PERMISSIONS["schedule.read_team"])
        own = None
        if not include_coverage:
            own = actor.person_id
            require(own is not None and person_id in {None, own}, "FORBIDDEN",
                    "Staff can download only their own published duties", 403)
            person_id = own
        publication = scoped(db, m.Publication, source.id, actor, options=(
            defer(m.Publication.validation), defer(m.Publication.snapshot)))
        workspace = _workspace(db, actor, publication.workspace_id)
        require(publication.current or actor.permits(*s.PERMISSIONS["publications.read_team"]),
                "NOT_FOUND", "Publication not found", 404)
        first, last, shifts = _published_shifts(db, actor, publication, value, zone, selected, own)
        reads_live = include_coverage and _reads_live_check(actor, publication)
        needs_stored_coverage = include_coverage and not reads_live
        if needs_stored_coverage:
            raw_validation = (
                former_staff.publication_checks(db, [publication.id], department_id=actor.department_id)
                if former_staff.publication_checks is _REAL_PUBLICATION_CHECKS
                else former_staff.publication_checks(db, [publication.id])
            )[publication.id]
        elif value.include_findings:
            raw_validation = (
                former_staff.publication_checks(
                    db, [publication.id], fields=("findings", "coverage"), department_id=actor.department_id,
                )
                if former_staff.publication_checks is _REAL_PUBLICATION_CHECKS
                else former_staff.publication_checks(db, [publication.id])
            )[publication.id]
        if include_coverage:
            validation, note = (_live_validation(db, actor, publication, workspace, live) if reads_live
                                else (_published_validation(publication, shifts, raw_validation), ""))
        version = {"sequence": source.sequence, "current": source.current, "in_force_until": source.in_force_until.isoformat()}

    from .people import duty_ranks
    shifts = duty_ranks(db, actor.department_id, shifts, zone, roles=actor.permits(*s.PERMISSIONS['schedule.read_team']))
    closure_snapshot = None
    from packages.domain.recurrence import inactive
    if any(inactive(shift) for shift in shifts):
        from apps.api.snapshots import domain_snapshot, publication_closure_context
        if draft:
            closure_snapshot = domain_snapshot(db, workspace, own_shifts=shifts)
        else:
            closure_snapshot = publication_closure_context(
                db, publication, {**schedule.in_force_snapshot(db, publication), "shifts": shifts, "timezone": zone},
            )
    labels = _labels(db, actor, shifts, person_id)
    rows = list(islice(files.presence_rows(
        shifts, *labels, zone, person_id, validation=validation,
        include_coverage=include_coverage, snapshot=closure_snapshot), MAX_ROWS + 1))
    require(len(rows) <= MAX_ROWS, "EXPORT_LIMIT", TOO_LARGE)
    export_findings = None
    if value.include_findings:
        from packages.domain.rota_summary import normalized_check
        check = normalized_check(raw_validation) or {}
        visible_shift_ids = {s["id"] for s in shifts}
        if not include_coverage:
            export_findings = schedule_view.staff_safe_findings(
                db, actor, check.get("findings", []), own_shift_ids=visible_shift_ids, person_id=person_id)
        else:
            from .finding_privacy import redact_findings
            export_findings = redact_findings(db, actor, [
                f for f in check.get("findings", [])
                if (not f.get("shift_id") or f.get("shift_id") in visible_shift_ids)
                and (person_id is None or f.get("person_id") == person_id)
            ])
    filtered = " ".join(value.filtered.split())
    if value.grouping is None:
        body = files.schedule_xlsx(rows, findings=export_findings, timezone=zone, note=note, dated=draft, filtered=filtered)
        media_type = files.XLSX_MEDIA
    else:
        body = (files.schedule_csv(rows, value.grouping, findings=export_findings, note=note, dated=draft)
                if export_findings is not None else files.schedule_csv(rows, value.grouping, note=note))
        media_type = files.CSV_MEDIA
    response = Response(body, media_type=media_type, headers={
        "Content-Disposition": _attachment(neutral_rota_name(workspace.name), source.kind, first, last, value.format, bool(filtered)),
        "Cache-Control": "private, no-store",
    })
    detail = {
        "source": source.kind, **version, "start": first.isoformat(), "end": last.isoformat(),
        "format": value.format, "grouping": value.grouping, "row_count": len(rows), "truncated": False,
        "person_filtered": person_id is not None, "session_selection": selected is not None,
    }
    _record_export_audit(
        db, actor, target_id=source.id, private=private, reason="Schedule download",
        detail=detail, correlation_id=correlation_id,
    )
    return response


def _record_export_audit(db, actor, *, target_id, private, reason, detail, correlation_id):
    """Record one schedule.export audit event with safe metadata only (target omitted for private drafts)."""
    db.add(m.AuditEvent(
        department_id=actor.department_id,
        actor_id=actor.identity_id,
        action="schedule.export",
        target_id=None if private else target_id,
        reason="Private draft operation" if private else reason,
        detail={"private": True} if private else detail,
        correlation_id=correlation_id,
    ))


def _diagnostics_audit_filters(*, group_version_id=None, level=None, remediation_type=None, sort="priority"):
    return {
        key: value for key, value in (
            ("group_version_id", group_version_id),
            ("level", level),
            ("remediation_type", remediation_type),
            ("sort", sort if sort != "priority" else None),
        ) if value
    }


def _diagnostics_response(causes, *, title, file_label, kind, first, last, export_format, level=None,
                          remediation_type=None, sort="priority", metadata=None, stylesheet_url=None):
    projected = files.reconciled_diagnostics(
        causes, level=level, remediation_type=remediation_type, sort=sort, metadata=metadata)
    summary = projected["summary"]
    if export_format == "xlsx":
        body = files.diagnostics_xlsx(causes, projected=projected)
        media_type = files.XLSX_MEDIA
    elif export_format == "html":
        body = files.diagnostics_html(causes, title=title, stylesheet_url=stylesheet_url or "", projected=projected)
        media_type = files.HTML_MEDIA
    else:
        body = files.diagnostics_csv(causes, projected=projected)
        media_type = files.CSV_MEDIA
    headers = {
        "Content-Disposition": _attachment(file_label, kind, first, last, export_format),
        "Cache-Control": "private, no-store",
        "X-Diagnostics-Total-Causes": str(summary["total_causes"]),
        "X-Diagnostics-Raw-Findings": str(summary["raw_finding_count"]),
        "X-Diagnostics-Unique-Keys": str(summary["unique_finding_key_count"]),
        "X-Diagnostics-Merged-Findings": str(summary["merged_finding_count"]),
        "X-Diagnostics-Deduplicated": "true" if summary["deduplicated"] else "false",
    }
    return Response(body, media_type=media_type, headers=headers)


def _fix_list_export_cache_eligible(db, summary_service):
    if db.new or db.dirty or db.deleted or db.info.get("_snapshot_input_revisions"):
        return False
    return (getattr(summary_service.summary_check, "__module__", None) == "apps.api.services.rota_summary"
            and getattr(summary_service.summary_check, "__name__", None) == "summary_check"
            and getattr(summary_service.workspace_fix_list, "__module__", None) == "apps.api.services.rota_summary"
            and getattr(summary_service.workspace_fix_list, "__name__", None) == "workspace_fix_list")


@cache
def _fix_list_export_stamp_query(dialect_name, has_access_version, has_base_publication):
    """Static fix-list export revision-stamp query; built once per dialect so hot reads only bind parameters."""
    from apps.api.workspace_baselines import _latest_ordering
    from .events import recurring_blockers
    from .workspace_reads import _row_stamp_value_for_dialect, stored_check_stamp

    workspace_id, department_id, organisation_id, job_cutoff = (
        bindparam("workspace_id"), bindparam("department_id"), bindparam("organisation_id"), bindparam("job_cutoff"))
    W, D, Org, B, J = m.Workspace, m.Department, m.Organisation, m.WorkspaceBaseline, m.Job
    D2, W2, P = aliased(m.Department), aliased(m.Workspace), m.Publication
    PG, PS, RB, Ident = m.PlanningGroupVersion, m.PlanningSettingsVersion, m.RoleBinding, m.Identity
    latest_baseline = (
        select(B.id.label("baseline_id"), B.payload_hash.label("baseline_hash"))
        .where(B.workspace_id == workspace_id)
        .order_by(*_latest_ordering())
        .limit(1)
        .subquery()
    )
    has_blockers_col = exists(recurring_blockers(organisation_id).with_only_columns(literal(1)))
    expired = and_(J.kind == "validation", J.status == "queued", J.attempts == 0, J.started_at.is_(None),
                   J.worker_id.is_(None), J.heartbeat_at.is_(None), J.created_at <= job_cutoff)
    jobs = (
        select(
            func.count(J.id).label("job_count"), func.coalesce(func.sum(J.revision), 0).label("job_rev_sum"),
            func.max(J.revision).label("job_rev_max"), func.max(J.created_at).label("job_created_max"),
            func.count().filter(expired).label("job_expired"),
        )
        .where(J.workspace_id == workspace_id)
        .subquery()
    )
    pg_agg = (
        select(func.count(PG.id).label("pgc"), func.coalesce(func.sum(PG.revision), 0).label("pgr"),
               func.max(PG.created_at).label("pga"))
        .where(PG.department_id == department_id)
        .subquery()
    )
    ps_agg = (
        select(func.count(PS.id).label("psc"), func.coalesce(func.sum(PS.revision), 0).label("psr"),
               func.max(PS.created_at).label("psa"))
        .where(PS.department_id == department_id)
        .subquery()
    )
    dept_agg = (
        select(func.count(D2.id).label("dc"), func.coalesce(func.sum(D2.revision), 0).label("dr"),
               func.coalesce(func.sum(D2.catalogue_revision), 0).label("dcr"))
        .where(D2.organisation_id == organisation_id)
        .subquery()
    )
    ws_agg = (
        select(func.count(W2.id).label("wc"), func.coalesce(func.sum(W2.revision), 0).label("wr"),
               func.coalesce(func.sum(W2.content_revision), 0).label("wcr"))
        .where(W2.department_id == department_id)
        .subquery()
    )
    pub_agg = (
        select(func.count(P.id).label("pc"), func.coalesce(func.sum(P.revision), 0).label("pr"),
               func.max(P.created_at).label("pa"), func.max(P.effective_until).label("pu"))
        .where(P.department_id == department_id)
        .subquery()
    )
    role_stamp_col = row_revision_stamp(
        None,
        select(
            RB.id,
            _row_stamp_value_for_dialect(
                dialect_name, RB.revision, RB.identity_id, RB.revoked, RB.role, RB.starts_on, RB.ends_on,
                Ident.revision, Ident.disabled, Ident.person_id),
        ).select_from(RB).outerjoin(Ident, Ident.id == RB.identity_id).where(RB.department_id == department_id),
        dialect_name=dialect_name,
    )
    columns = [
        stored_check_stamp(workspace_id), W.validation.is_(None),
        D.revision, D.catalogue_revision, D.leave_reason_display, D.generation_defaults, D.display_settings,
        Org.revision, Org.input_revision, Org.availability_revision, Org.timezone,
        latest_baseline.c.baseline_id, latest_baseline.c.baseline_hash, has_blockers_col,
        jobs.c.job_count, jobs.c.job_rev_sum, jobs.c.job_rev_max, jobs.c.job_created_max, jobs.c.job_expired,
        pg_agg.c.pgc, pg_agg.c.pgr, pg_agg.c.pga,
        ps_agg.c.psc, ps_agg.c.psr, ps_agg.c.psa,
        dept_agg.c.dc, dept_agg.c.dr, dept_agg.c.dcr,
        ws_agg.c.wc, ws_agg.c.wr, ws_agg.c.wcr,
        pub_agg.c.pc, pub_agg.c.pr, pub_agg.c.pa, pub_agg.c.pu,
        role_stamp_col,
    ]
    if has_access_version:
        AV = m.WorkspaceAccessVersion
        access_version_id = bindparam("access_version_id")
        columns.extend((
            select(AV.visibility).where(AV.id == access_version_id, AV.workspace_id == workspace_id).scalar_subquery(),
            select(AV.purpose).where(AV.id == access_version_id, AV.workspace_id == workspace_id).scalar_subquery(),
            select(AV.revision).where(AV.id == access_version_id, AV.workspace_id == workspace_id).scalar_subquery(),
        ))
    if has_base_publication:
        columns.append(
            select(P.effective_until).where(P.id == bindparam("base_publication_id")).scalar_subquery()
        )
    return (
        select(*columns)
        .select_from(W)
        .join(D, D.id == W.department_id)
        .join(Org, Org.id == D.organisation_id)
        .outerjoin(latest_baseline, true())
        .join(jobs, true())
        .join(pg_agg, true())
        .join(ps_agg, true())
        .join(dept_agg, true())
        .join(ws_agg, true())
        .join(pub_agg, true())
        .where(W.id == workspace_id)
    )


def _fix_list_export_stamp(db, actor, workspace):
    """Exact revision stamp for fix-list exports in one SQL query (excluding AuditEvent)."""
    from .operations import worker_heartbeat_cutoff
    from .rota_summary import display_contract
    from .workspace_reads import _remember_no_recurring_blockers, check_stamp, fingerprint_environment

    now = m.now()
    stmt = _fix_list_export_stamp_query(
        db.get_bind().dialect.name,
        workspace.access_version_id is not None,
        bool(workspace.base_publication_id),
    )
    params = {
        "workspace_id": workspace.id,
        "department_id": workspace.department_id,
        "organisation_id": actor.organisation_id,
        "job_cutoff": worker_heartbeat_cutoff(db, now),
    }
    if workspace.access_version_id is not None:
        params["access_version_id"] = workspace.access_version_id
    if workspace.base_publication_id:
        params["base_publication_id"] = workspace.base_publication_id
    row = db.execute(stmt, params).one()
    validation_stamp, validation_is_null = row[0], bool(row[1])
    dept_state = (row[2], row[3], row[4], row[5], row[6])
    org_state = (row[7], row[8], row[9], row[10])
    timezone = row[10]
    baseline_id, baseline_hash, has_blockers = row[11], row[12], bool(row[13])
    job_state = tuple(row[14:19])
    pg_state = tuple(row[19:22])
    ps_state = tuple(row[22:25])
    dept_agg_state = tuple(row[25:28])
    ws_agg_state = tuple(row[28:31])
    pub_agg_state = tuple(row[31:35])
    role_stamp = row[35]
    cursor = 36
    access_state = None
    private = False
    if workspace.access_version_id is not None:
        vis, purpose, acc_rev = row[cursor], row[cursor + 1], row[cursor + 2]
        cursor += 3
        require(vis is not None, "WORKSPACE_ACCESS_INVALID",
                "Workspace access must be repaired before continuing", 409)
        access_state = (vis, purpose, acc_rev)
        private = vis == "private"
    base_extra = None
    if workspace.base_publication_id:
        base_extra = (display_contract(), workspace.base_publication_id, row[cursor])
    remember_baseline_hint(db, workspace, baseline_id, baseline_hash)
    _remember_no_recurring_blockers(db, actor.organisation_id, has_blockers)
    if validation_stamp is None and not validation_is_null:
        db.refresh(workspace, attribute_names=("validation",))
        validation_stamp = check_stamp(db, workspace)
    today = str(m.now().astimezone(ZoneInfo(timezone)).date())
    stamp = digest([
        _FIX_LIST_EXPORT_VERSION,
        actor.organisation_id, actor.department_id, actor.identity_id, actor.person_id,
        sorted(actor.roles), actor.is_test, actor.support_grant_id is not None,
        workspace.revision, workspace.content_revision, workspace.status, workspace.name,
        workspace.starts_on, workspace.ends_on, workspace.archived_at,
        workspace.base_publication_id, workspace.replaces_publication_id, workspace.context_draft_id,
        workspace.access_version_id, workspace.rule_adjustments, workspace.target_overrides,
        workspace.accepted_issues,
        validation_stamp, validation_is_null,
        fingerprint_environment(db, actor, workspace),
        *draft_policy_hint(workspace).values(),
        *context_draft_hint(db, workspace).values(),
        dept_state, org_state, job_state, pg_state, ps_state,
        dept_agg_state, ws_agg_state, pub_agg_state, role_stamp, access_state, base_extra, today,
    ])
    return stamp, private, validation_is_null


def _evict_stale_fix_list_caches(engine_ref, org_id, dept_id, workspace_id, actor_id, stamp):
    for cache, stamp_idx in ((_FIX_LIST_EXPORT_CACHE, 5), (_FIX_LIST_EXPORT_PROJECTION_CACHE, 5)):
        stale = [k for k in cache
                 if k[0]() is None or (k[0] == engine_ref and k[1] == org_id and k[2] == dept_id
                                       and k[3] == workspace_id and k[4] == actor_id
                                       and k[stamp_idx] != stamp)]
        for old_key in stale:
            cache.pop(old_key, None)


def fix_list_export(db, actor, workspace_id, *, export_format="csv", group_version_id=None, level=None,
                    remediation_type=None, sort="priority", revision=None, fingerprint=None, stylesheet_url=None,
                    correlation_id=None):
    """Export the complete reconciled Fix-list diagnostics under the exact Fix-list read authority."""
    from . import rota_summary as summary_service

    require_role(actor, "coordinator", "approver", "programme_lead", "auditor")
    cache_eligible = _fix_list_export_cache_eligible(db, summary_service)
    workspace = scoped(db, m.Workspace, workspace_id, actor, options=(
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot),
    ) if cache_eligible else ())

    engine = engine_ref = stamp = proj_key = export_key = None
    private = None
    cached_causes = None
    cached_rev = cached_fp = None
    if cache_eligible:
        stamp, private, validation_is_null = _fix_list_export_stamp(db, actor, workspace)
        bind = db.get_bind()
        engine = getattr(bind, "engine", bind)
        engine_ref = ref(engine)
        proj_key = (engine_ref, actor.organisation_id, actor.department_id, workspace.id,
                    actor.identity_id, stamp, group_version_id)
        export_key = (engine_ref, actor.organisation_id, actor.department_id, workspace.id,
                      actor.identity_id, stamp, group_version_id, export_format, level,
                      remediation_type, sort, stylesheet_url)
        with _FIX_LIST_EXPORT_LOCK:
            hit = _FIX_LIST_EXPORT_CACHE.get(export_key)
            if hit is not None:
                _FIX_LIST_EXPORT_CACHE.move_to_end(export_key)
        if hit is not None:
            res_rev, res_fp, body, media_type, headers_items, cached_private = hit
            require(revision is None or revision == res_rev, "STALE_REVISION",
                    "The Fix list changed; refresh it before exporting", 409)
            require(fingerprint is None or fingerprint == res_fp, "STALE_INPUTS",
                    "The Fix list inputs changed; refresh it before exporting", 409)
            filters = _diagnostics_audit_filters(
                group_version_id=group_version_id, level=level, remediation_type=remediation_type, sort=sort)
            _record_export_audit(
                db, actor,
                target_id=workspace.id,
                private=cached_private,
                reason="Diagnostics download",
                detail={
                    "source": "draft",
                    "kind": "diagnostics",
                    "format": export_format,
                    "personal": False,
                    **({"filters": filters} if filters else {}),
                },
                correlation_id=correlation_id,
            )
            return Response(body, media_type=media_type, headers=dict(headers_items))
        with _FIX_LIST_EXPORT_LOCK:
            proj_hit = _FIX_LIST_EXPORT_PROJECTION_CACHE.get(proj_key)
            if proj_hit is not None:
                _FIX_LIST_EXPORT_PROJECTION_CACHE.move_to_end(proj_key)
                cached_rev, cached_fp, cached_causes, private = proj_hit

    if cached_causes is not None:
        res_rev, res_fp, causes = cached_rev, cached_fp, cached_causes
    else:
        if cache_eligible:
            to_refresh = [name for name in ("validation", "review_snapshot")
                          if name not in workspace.__dict__ and not (name == "validation" and validation_is_null)]
            if to_refresh:
                db.refresh(workspace, attribute_names=tuple(to_refresh))
        result = summary_service.workspace_fix_list(db, actor, workspace, group_version_id=group_version_id)
        res_rev, res_fp, causes = result["revision"], result["fingerprint"], result["causes"]
        if private is None:
            private = access_record(db, workspace)["visibility"] == "private"
        if cache_eligible and engine_ref is not None:
            with _FIX_LIST_EXPORT_LOCK:
                _evict_stale_fix_list_caches(
                    engine_ref, actor.organisation_id, actor.department_id, workspace.id, actor.identity_id, stamp)
                _FIX_LIST_EXPORT_PROJECTION_CACHE[proj_key] = (res_rev, res_fp, causes, private)
                _FIX_LIST_EXPORT_PROJECTION_CACHE.move_to_end(proj_key)
                while len(_FIX_LIST_EXPORT_PROJECTION_CACHE) > _FIX_LIST_EXPORT_PROJECTION_LIMIT:
                    _FIX_LIST_EXPORT_PROJECTION_CACHE.popitem(last=False)

    require(revision is None or revision == res_rev, "STALE_REVISION",
            "The Fix list changed; refresh it before exporting", 409)
    require(fingerprint is None or fingerprint == res_fp, "STALE_INPUTS",
            "The Fix list inputs changed; refresh it before exporting", 409)
    safe_name = neutral_rota_name(workspace.name)
    metadata = {
        "group_version_id": group_version_id or "",
        "workspace_id": workspace.id,
        "revision": res_rev,
        "fingerprint": res_fp,
    }
    response = _diagnostics_response(
        causes,
        title=f"{safe_name} — Reconciled diagnostics",
        file_label=safe_name,
        kind="diagnostics",
        first=workspace.starts_on,
        last=workspace.ends_on,
        export_format=export_format,
        level=level,
        remediation_type=remediation_type,
        sort=sort,
        metadata=metadata,
        stylesheet_url=stylesheet_url,
    )
    if cache_eligible and engine_ref is not None:
        cached_headers = tuple((k, v) for k, v in response.headers.items()
                               if k.lower() not in {"content-length", "content-type"})
        with _FIX_LIST_EXPORT_LOCK:
            _FIX_LIST_EXPORT_CACHE[export_key] = (
                res_rev, res_fp, response.body, response.media_type, cached_headers, private,
            )
            _FIX_LIST_EXPORT_CACHE.move_to_end(export_key)
            while len(_FIX_LIST_EXPORT_CACHE) > _FIX_LIST_EXPORT_CACHE_LIMIT:
                _FIX_LIST_EXPORT_CACHE.popitem(last=False)
    filters = _diagnostics_audit_filters(
        group_version_id=group_version_id, level=level, remediation_type=remediation_type, sort=sort)
    _record_export_audit(
        db, actor,
        target_id=workspace.id,
        private=private,
        reason="Diagnostics download",
        detail={
            "source": "draft",
            "kind": "diagnostics",
            "format": export_format,
            "personal": False,
            **({"filters": filters} if filters else {}),
        },
        correlation_id=correlation_id,
    )
    return response


def publication_diagnostics_export(db, actor, pub, projection, *, export_format="csv", person_id=None, own_only=False,
                                   level=None, remediation_type=None, sort="priority", stylesheet_url=None,
                                   correlation_id=None):
    """Export reconciled diagnostics for a publication, enforcing staff-allowlist redaction for personal reads."""
    from packages.domain.rota_summary import normalized_check, rota_summary
    from .leave_disclosure import with_leave_wording

    check = former_staff.checked(db, normalized_check(pub.validation) or {}, pub.snapshot.get("people"))
    personal = bool(own_only or person_id)
    if personal:
        target_pid = person_id or actor.person_id
        own_shift_ids = {
            row["id"] for row in projection.get("shifts", ())
            if any(p.get("person_id") == target_pid for p in row.get("participants", ()))
        }
        staff_findings = schedule_view.staff_safe_findings(
            db, actor, check.get("findings", []), own_shift_ids=own_shift_ids, person_id=target_pid)
        own_name = (projection.get("people") or {}).get(target_pid, {}).get("display_name", "")
        causes = files.staff_diagnostics_causes(staff_findings, person_name=own_name)
        file_label = f"publication-{pub.sequence}"
        title = f"{own_name} — Reconciled diagnostics" if own_name else "Personal reconciled diagnostics"
        metadata = {"publication_id": pub.id, "sequence": pub.sequence, "person_id": target_pid}
    else:
        from .finding_privacy import redact_fix_list
        projected_list = with_leave_wording(
            db, actor, redact_fix_list(db, actor, rota_summary(check, projection.get("shifts", []))["fix_list"]))
        causes = projected_list["causes"]
        safe_name = neutral_rota_name(projection["workspace"]["name"])
        file_label = f"{safe_name}-v{pub.sequence}"
        title = f"{safe_name} (v{pub.sequence}) — Reconciled diagnostics"
        metadata = {"publication_id": pub.id, "sequence": pub.sequence}
    response = _diagnostics_response(
        causes,
        title=title,
        file_label=file_label,
        kind="diagnostics",
        first=pub.starts_on,
        last=pub.effective_until or pub.ends_on,
        export_format=export_format,
        level=level,
        remediation_type=remediation_type,
        sort=sort,
        metadata=metadata,
        stylesheet_url=stylesheet_url,
    )
    filters = _diagnostics_audit_filters(level=level, remediation_type=remediation_type, sort=sort)
    _record_export_audit(
        db, actor,
        target_id=pub.id,
        private=False,
        reason="Diagnostics download",
        detail={
            "source": "published",
            "kind": "diagnostics",
            "sequence": pub.sequence,
            "format": export_format,
            "personal": personal,
            **({"filters": filters} if filters else {}),
        },
        correlation_id=correlation_id,
    )
    return response
