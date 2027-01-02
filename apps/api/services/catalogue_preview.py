"""Exact-change-bound catalogue impact using the shared evaluator."""
from .workspace_access import shared_clause, shared_scope
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from zoneinfo import ZoneInfo
from sqlalchemy import String, and_, cast, func, or_, select
from apps.api import models as m
from apps.api.auth import require_permission, require_role
from apps.api.catalogue_snapshot_sources import (
    capture_catalogue_sources, capture_issued_sources, capture_verified_baselines, catalogue_source_reader,
)
from apps.api.errors import Problem, require
from apps.api.serialization import json_value, record
from apps.api.snapshots import (
    context_draft_hints, context_drafts, current_toolchain_digest, domain_snapshot, prepared_event_currency_matches, snapshot_hash,
    scheduling_rule_inputs, snapshot_inputs, tag_data,
)
from apps.api.workspace_baselines import baseline_rows, latest_baseline_id, latest_many, verified_baseline_keys
from packages.contracts.schemas import CATALOGUE_SCHEMAS, PERMISSIONS, PersonInput
from packages.domain.conditions import safety_scope_uses_changes
from packages.domain.date_sets import resolve_date_sets
from packages.domain.feasibility import matching_supervision_sources
from packages.domain.overlap import overlap_dates
from packages.domain.rule_evaluator.adapters import evaluate_workspace_impact
from packages.domain.time import aware, local_midnight
from packages.domain.validation import evaluate
from packages.domain.finding_causes import COVERAGE_CODES
from packages.domain.finding_identity import finding_key, finding_index, recited_findings
from .common import CATALOGUES, PROGRAMME_CATALOGUES, neutral_rota_names, scoped
from .catalogue import CatalogueWrite, enrolment_access, programme_write_access, with_code, write_catalogue
from .credential_impact import coverage, eligibility_losses
from . import date_sets
from .test_classification import is_test_identity
from .schedule import LIVE, current_publications

RANK_WRITES = {"membership.end", "membership.withdraw"}
RELATIONSHIPS = {
    "membership": m.Membership, "eligibility": m.Eligibility, "grant": m.CapabilityGrant,
    "programme_membership": m.ProgrammeMembership,
}
CREDENTIAL_WRITES = {"eligibility.end", "eligibility.withdraw", "eligibility.update_dates"}
FACT_WRITES = {f"{family}.{action}" for family in ("person.workload", "person.overtime") for action in ("retire", "undo")}
COVER_WRITES = RANK_WRITES | CREDENTIAL_WRITES | FACT_WRITES | {
    "membership.update_dates", "grant.revoke", "grant.update_dates", "programme_membership.withdraw", "rotation.remove",
    "catalogue.bulk_update",
}
KINDS = {"catalogue.create", "catalogue.update", *COVER_WRITES, *date_sets.EDIT_SCHEMAS}
COVER_CATALOGUES = {
    "people", "categories", "capabilities", "services", "assignment_types", "locations", "location_types",
    "programmes", "programme_memberships", "rotation_types", "rotations", "cohorts", "mentorships",
    "tags", "operating_calendars", "resource_pools", "date_sets",
}
COVER_FINDINGS = COVERAGE_CODES | {
    "NOT_ELIGIBLE", "SUPERVISION_PAIRING", "SUPERVISION_RANK", "SUPERVISOR_CAPACITY", "SUPERVISOR_SCOPED_CAPACITY",
    "ATTACHMENT_PAIRING", "LEAD_NOT_QUALIFIED", "OVERTIME_NOT_ALLOWED", "UNAVAILABLE", "EXTERNAL_ROTATION",
    "TYPE_INACTIVE", "LOCATION_INACTIVE", "LOCATION_TYPE_INACTIVE", "SERVICE_INACTIVE", "LOCATION_CLOSED",
    "MAX_HOURS", "MAX_DUTIES", "CONSECUTIVE_DAYS", "CONSECUTIVE_WEEKENDS", "RESTRICTION", "RESOURCE_CAPACITY",
    "POOLED_RESOURCE_CAPACITY", "OUTSIDE_OPERATING_HOURS",
}
CONTACT_FIELDS = {"title", "work_phone", "work_extension", "pager", "directory_section", "directory_order"}


@dataclass(frozen=True)
class BeforeCapture:
    currency: tuple
    snapshots: dict
    event_windows: list
    baselines: dict
    issued_sources: dict


class StaleBeforeCapture(Problem):
    """The writer found that the earlier read lost currency before the trial."""


def contact_update(command, payload, before):
    """Only supplied, normalized contact values may differ."""
    if command.kind != "catalogue.update" or payload.catalogue != "people":
        return False
    supplied = PersonInput.model_validate(payload.value).model_dump(mode='json', exclude_unset=True)
    return {key for key, value in supplied.items() if value != before.get(key)} <= CONTACT_FIELDS


def contact_inputs(db, actor, person):
    """A people write only changes that person, department tag reconciliation and bookkeeping.

    Compare the same tag representation the domain reads, including labels and every membership; an unchanged
    tags list alone cannot prove that the real writer will leave scheduling inputs unchanged.
    """
    return {"person": {k: v for k, v in person.items() if k not in CONTACT_FIELDS | {"revision"}},
            "tags": tag_data(db, [actor.department_id])}


def ends_record(before, after):
    """A lifecycle edit can shorten an active or scheduled interval."""
    if any(before.get(flag, True) and after.get(flag) is False for flag in ('active', 'department_available')):
        return True
    for edge in ('ends_on', 'inactive_from'):
        if after.get(edge) and (not before.get(edge) or after[edge] < before[edge]):
            return True
    return bool(before.get('starts_on') and after.get('starts_on') and after['starts_on'] > before['starts_on'])


def operational_day(db, actor, *, now=None):
    org = db.get(m.Organisation, actor.organisation_id)
    return (now or m.now()).astimezone(ZoneInfo(org.timezone)).date()


def _unchanged_copies(db, actor, day):
    """The working copies of published rotas with no unsent change in them, after a discard: each only repeats its
    published rota, which is read already. With an unsent change the copy says what that change would meet."""
    lists = db.execute(select(m.PublicationChangeList.workspace_id, m.PublicationChangeList.changes).join(
        m.Workspace, m.Workspace.id == m.PublicationChangeList.workspace_id).where(
        m.PublicationChangeList.department_id == actor.department_id, m.Workspace.ends_on > day,
        m.Workspace.archived_at.is_(None)))
    return [ident for ident, changes in lists if not any(change['status'] == 'draft' for change in changes)]


def _candidate_query(db, actor, day):
    current = current_publications(db, [actor.department_id], as_query=True).with_only_columns(
        m.Publication.workspace_id).order_by(None)
    return select(m.Workspace).where(shared_clause(), m.Workspace.department_id == actor.department_id,
        m.Workspace.ends_on > day, m.Workspace.id.not_in(_unchanged_copies(db, actor, day)),
        or_(and_(m.Workspace.archived_at.is_(None), m.Workspace.status.in_(LIVE)), m.Workspace.id.in_(current)))


def limits(db):
    """Configured interactive bounds (workspaces, upcoming sessions); they size the preview, never a save."""
    from apps.api.settings import Settings
    settings = db.get_bind().get_execution_options().get("rota_write_settings") or Settings()
    return settings.catalogue_preview_max_workspaces, settings.catalogue_preview_max_sessions


def scope(db, actor, *, day=None, cover_only=False, drafts_only=False):
    """Exact SQL totals for the forward scope, and the workspaces to evaluate when it fits the bounds.

    Sessions are counted from the organisation-local day onwards: those are what a configuration change can reach.
    Above either bound nothing is evaluated (partial=True); the caller still saves through the normal checked writer.
    """
    # shortcut: the evaluator still snapshots each candidate's whole period; scope it to upcoming sessions if
    # long-running current publications make a fitting preview slow.
    day = day or operational_day(db, actor)
    candidate_query = _candidate_query(db, actor, day)
    if drafts_only:
        candidate_query = candidate_query.where(m.Workspace.status.in_(LIVE), m.Workspace.archived_at.is_(None))
    if cover_only:
        P = m.Publication
        team = actor.permits(*PERMISSIONS["schedule.read_team"])
        current = current_publications(db, [actor.department_id], day, as_query=True)
        if not team:
            current = current.where(P.id.in_(select(m.PublicationPerson.publication_id).where(
                m.PublicationPerson.person_id == actor.person_id)))
        live = current.with_only_columns(P.workspace_id).order_by(None)
        candidate_query = candidate_query.where(m.Workspace.archived_at.is_(None),
            or_(m.Workspace.status.in_(LIVE) if team else False, m.Workspace.id.in_(live)))
    query = candidate_query.subquery()
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    workspace_count = db.scalar(select(func.count()).select_from(query)) or 0
    session_count = db.scalar(select(func.count()).select_from(m.Shift).where(
        m.Shift.workspace_id.in_(select(query.c.id)),
        m.Shift.start >= local_midnight(day, zone))) or 0
    max_workspaces, max_sessions = limits(db)
    partial = workspace_count > max_workspaces or session_count > max_sessions
    rows = [] if partial else list(db.scalars(candidate_query.order_by(m.Workspace.id)))
    return rows, {"workspace_count": workspace_count, "session_count": session_count, "partial": partial}


def candidates(db, actor):
    """Workspaces a complete forward impact evaluates; empty when the scope is above the interactive bounds."""
    return scope(db, actor)[0]


def date_set_edit(command):
    return command.kind in date_sets.EDIT_SCHEMAS or (
        command.kind in {'catalogue.create', 'catalogue.update'} and command.payload.get('catalogue') == 'date_sets')


def _fingerprint_rows(db, actor, day, *, linked=False):
    query = _candidate_query(db, actor, day).with_only_columns(
        m.Workspace.id, m.Workspace.revision, m.Workspace.content_revision,
        m.Workspace.status, m.Workspace.base_publication_id).order_by(m.Workspace.id)
    if not linked:
        return [dict(row._mapping) for row in db.execute(query)]
    # A linked predecessor can be outside the forward scope. Its duties still
    # count, and losing read access must not silently switch to published duties.
    W = m.Workspace
    rows = db.execute(query.add_columns(W.context_draft_id, W.department_id, W.starts_on)).all()
    context = context_draft_hints(db, rows)
    require(all(not w.context_draft_id or w.status not in LIVE or w.id in context for w in rows),
            'PREVIEW_INPUTS_INCOMPLETE', 'A linked draft is unavailable. Check the planning context.', 409)
    ids = {w.id for w in rows} | {draft['id'] for hint in context.values() for draft in context_drafts(hint)}
    # An initial baseline capture can happen without a workspace revision change.
    baselines = latest_many(db, ids) if ids else {}
    return {'rows': [json_value(dict(row._mapping)) for row in rows], 'context': context,
            'baselines': {wid: [b.id, b.payload_hash] for wid, b in baselines.items()}}


def _uses_new_set(db, actor, day):
    """An unqualified selector observes any new ID, even in a draft's older rule or local override."""
    def observes(value):
        return safety_scope_uses_changes(value, {'date_sets': set()})

    live = scheduling_rule_inputs(db, [actor.department_id])
    if observes(live):
        return True
    # Project only selector-bearing branches of the latest capture. The text
    # prefilter avoids transferring unrelated payloads, the domain decides membership.
    W, B = m.Workspace, m.WorkspaceBaseline
    captured = select(W.input_entries, *(B.canonical_payload[key] for key in live)).select_from(W).outerjoin(
            B, B.id == latest_baseline_id()).where(
                shared_clause(), W.department_id == actor.department_id, W.archived_at.is_(None),
                W.status.in_(LIVE), W.ends_on > day,
                or_(cast(W.input_entries, String).contains('date_set_ids'),
                    cast(B.canonical_payload, String).contains('date_set_ids')))
    return any(observes(value) for row in db.execute(captured) for value in row)


def _fingerprint_and_scope(db, actor, command, day):
    """Bind the exact proposal and the same draft scope used for evaluation."""
    org = db.get(m.Organisation, actor.organisation_id)
    checks_drafts = True
    if date_set_edit(command):
        rows = {'actor': actor.identity_id, 'toolchain': current_toolchain_digest()}
        if command.kind != 'catalogue.create':
            source = scoped(db, m.DateSet, command.target_id, actor)
            rows['date_set_revision'] = source.revision
        with shared_scope(db, actor):
            creates_set = command.kind in ('catalogue.create', date_sets.COPY_NEXT_YEAR)
            checks_drafts = not creates_set or _uses_new_set(db, actor, day)
            if checks_drafts:
                require_permission(actor, 'planning.read')
                rows.update(_fingerprint_rows(db, actor, day, linked=True))
    else:
        rows = _fingerprint_rows(db, actor, day)
    change = command.model_dump(mode="json", exclude={"expected_fingerprint"})
    if change['payload'].get('catalogue') == 'recurring_series':
        change['payload'].pop('overlap_acknowledgement', None)
    return snapshot_hash({"contract": "catalogue-impact-v1", "department_id": actor.department_id,
        "scope_starts_on": day.isoformat(),
        "input_revision": org.input_revision, "availability_revision": org.availability_revision,
        "workspaces": rows,
        "change": change}), checks_drafts


def source_fingerprint(db, actor, command, *, day=None):
    return _fingerprint_and_scope(db, actor, command, day or operational_day(db, actor))[0]


def _require_current(condition, *, before_capture=False):
    if not condition:
        problem = StaleBeforeCapture if before_capture else Problem
        raise problem(409, "STALE_PREVIEW",
                      "The proposed change, reason, active workspaces or current inputs changed. Recalculate configuration impact.")


def assert_precondition(db, actor, command):
    _require_current(source_fingerprint(db, actor, command) == command.expected_fingerprint)


def _preview_source(db, actor, command):
    from apps.api.commands import command_roles
    require(command.kind in KINDS, "PREVIEW_UNSUPPORTED", "This change does not support an impact preview")
    require_role(actor, *command_roles(command))
    if command.kind in date_sets.EDIT_SCHEMAS:
        return None, record(scoped(db, m.DateSet, command.target_id, actor))
    if command.kind in COVER_WRITES:
        if command.kind == "rotation.remove":
            require(command.target_id is None and command.expected_revision is None, "RESIDENCY_COMMAND_TARGET",
                    "This operation uses the records in its payload, with no top-level target or revision")
        family = command.kind.split(".")[0]
        if family in RELATIONSHIPS:
            row = scoped(db, RELATIONSHIPS[family], command.target_id, actor)
            if family == "programme_membership":
                programme_write_access(db, actor, "programme_memberships", row)
            return None, record(row)
        return None, None
    payload = CatalogueWrite.model_validate(command.payload)
    require(payload.catalogue in CATALOGUES, "UNKNOWN_CATALOGUE", "Unsupported catalogue")
    source = scoped(db, CATALOGUES[payload.catalogue], command.target_id, actor) if command.kind.endswith("update") else None
    if payload.catalogue in PROGRAMME_CATALOGUES:
        if source is not None:
            programme_write_access(db, actor, payload.catalogue, source)
        if payload.catalogue != "programmes":
            proposed = CATALOGUE_SCHEMAS[payload.catalogue].model_validate(payload.value)
            programme_write_access(db, actor, payload.catalogue, proposed)
            if payload.catalogue == "programme_memberships":
                enrolment_access(db, actor, proposed, source)
    before = with_code(payload.catalogue, record(source)) if source is not None else None
    if before is not None and payload.catalogue == "people":
        # Match the record write_catalogue returns, so a contact-only change still compares equal.
        before["is_test"] = is_test_identity(source, db, organisation_id=actor.organisation_id)
    return payload, before


def _preview_token(db, actor, command, day):
    token, checks_drafts = _fingerprint_and_scope(db, actor, command, day)
    if command.expected_fingerprint:
        _require_current(token == command.expected_fingerprint)
    return token, checks_drafts


def _date_window(data, row):
    """Include the whole counting window and neighbouring duties, even when this draft has no shifts."""
    ident = row['id']
    for source in (data, data.get('_preview_openings') or {}, data.get('_current_safety_scope_inputs') or {}):
        if 'date_sets' in source:
            _require_current(source['date_sets'].get(ident) == row)
    zone = data['organisation']['timezone']
    starts = [local_midnight(data['workspace']['starts_on'], zone)]
    ends = [local_midnight(data['workspace']['ends_on'], zone)]
    if context := data.get('quota_context'):
        starts.append(aware(context['start']))
        ends.append(aware(context['end']))
    # Include overnight neighbours and calendars whose local day differs from the department's.
    starts.extend(aware(shift['start']) for shift in data['shifts'])
    ends.extend(aware(shift['end']) for shift in data['shifts'])
    first, last = overlap_dates(min(starts), max(ends), zone)
    errors = {}
    occurrences = resolve_date_sets(data, first, last, [ident], errors=errors)
    require(not errors, 'DATE_SET_RANGE', 'This period cannot be resolved for a draft.', 409)
    return bool(occurrences)


def _require_within_period(data, changes):
    """Linked reads match a draft's duties by its own period, so a projected duty outside it cannot be placed."""
    zone = data['organisation']['timezone']
    for draft in context_drafts(data):
        start, end = (local_midnight(draft[key], zone) for key in ('starts_on', 'ends_on'))
        require(all(row is None or (row['workspace_id'] == draft['id'] and row['id'] == sid
                                    and start <= aware(row['start']) < end)
                    for sid, row in changes.get(draft['id'], {}).items()),
                'PREVIEW_INPUTS_INCOMPLETE', 'Review the linked draft periods before checking these dates.', 409)


def _date_workspaces(db, actor, rows, before, proposed, captured_at):
    if not rows:
        return
    from apps.api.baseline_manifest import _visible_people
    from .date_set_projection import project_dates, visible_effects, visible_sources

    @cache
    def people():
        return _visible_people(db, actor)

    current = snapshot_inputs(db, db.get(m.Organisation, actor.organisation_id))
    ident = proposed['id']
    _require_current(current['date_sets'].get(ident) == before)
    changed = {**current, 'date_sets': {**current['date_sets'], ident: proposed}}
    names = neutral_rota_names(db, {w.id: w.name for w in rows})
    options = dict(operational=True, current_openings=True, include_manifest=False, _event_now=captured_at)
    approved = set(db.scalars(select(m.Approval.workspace_id).join(m.Workspace,
        m.Workspace.id == m.Approval.workspace_id).where(m.Workspace.id.in_([w.id for w in rows]),
        m.Approval.content_revision == m.Workspace.content_revision))) if before else set()
    calendar_id = current['departments'][actor.department_id]['operating_calendar_id']
    live_series = [s for s in current['recurring_series'] if s['department_id'] == actor.department_id]
    changes, checked = {}, {}
    # A valid link always points to an earlier, non-overlapping period.
    for w in sorted(rows, key=lambda w: (w.starts_on, w.id)):
        previous = domain_snapshot(db, w, shared_inputs=current, preview_date_set_id=ident if before else None, **options)
        after = domain_snapshot(db, w, shared_inputs=changed, preview_date_set_id=ident,
                                preview_changes=changes, **options)
        _require_within_period(after, changes)
        was_in_scope = before is not None and _date_window(previous, before)
        # Rolling rules read linked duties from well before this period. A projected one can break them
        # even when the set has no dates of its own here.
        if (not _date_window(after, proposed) and not was_in_scope
                and not any(draft.get('proposed') for draft in context_drafts(after))):
            continue
        effects = []
        if before is not None:
            after, delta, effects = project_dates(after, previous['date_sets'], ident, live_series,
                                                  calendar_id=calendar_id, approved=w.id in approved)
            if delta:
                changes[w.id] = delta
        # Saving a set leaves the baseline in place. Show the actual mandatory
        # recheck separately from the targeted refresh above.
        saved = domain_snapshot(db, w, shared_inputs=changed, include_manifest=False, _event_now=captured_at)
        sources = {draft['id'] for data in (previous, after, saved) for draft in context_drafts(data)}
        date_impact = visible_effects(db, actor, w, effects, people, after,
                                      lambda ids=sources: visible_sources(db, actor, ids, people, changes, checked))
        yield {'workspace_id': w.id, 'name': names[w.id], 'status': w.status,
               'before': previous, 'after': after, 'saved': saved,
               'date_impact': date_impact}


def preview_dates(db, actor, command):
    """Project a single date-set revision on both sides of every linked planning window."""
    from .finding_privacy import redact_validation

    def project(check):
        report = check.get('quota_report')
        require(report is None or report.get('complete'), 'PREVIEW_INPUTS_INCOMPLETE',
                'A linked quota could not be checked. Nothing has been saved.', 409)
        return redact_validation(db, actor, check)

    with shared_scope(db, actor):
        _, source = _preview_source(db, actor, command)
        # A copy reads the original but adds a new ID. The original stays on both sides.
        copying = command.kind == date_sets.COPY_NEXT_YEAR
        before = None if copying else source
        captured_at = m.now()
        day = operational_day(db, actor, now=captured_at)
        proposal = (date_sets.command(db, actor, command, preview_only=True) if command.kind in date_sets.EDIT_SCHEMAS
                    else write_catalogue(db, actor, command, update=command.kind == 'catalogue.update', preview_only=True))
        proposed = proposal['record']
        token, checks_drafts = _preview_token(db, actor, command, day)
        output = {'preview': True, 'committed': False, 'contract': 'catalogue-impact-v1',
                  'source_fingerprint': token, 'before': before, 'proposed': proposed, 'scope_starts_on': day.isoformat()}
        if copying:
            output['copy_source'] = {'id': source['id'], 'revision': source['revision'], 'year': command.payload['year']}
        if not checks_drafts:
            return {**output, 'workspace_count': 0, 'session_count': 0, 'partial': False,
                    'inventory_only': True, 'impacts': [], 'scope': 'New date set in this department.',
                    'message': 'No rotas use this set yet. Nothing has been saved.'}
        rows, totals = scope(db, actor, day=day, drafts_only=True)
        require(not totals['partial'], 'PREVIEW_INPUTS_INCOMPLETE',
                'The shared drafts exceed the impact preview limit. Nothing has been saved.', 409)
        workspaces = _date_workspaces(db, actor, rows, before, proposed, captured_at)
        output = {**output, **totals, 'cover_preview': True, 'inventory_only': False,
                  'scope': 'Shared ongoing and future drafts in this department, including linked duties and quota periods.',
                  'message': 'Compares current and proposed dates after refreshing this set. Saving leaves draft baselines and publications unchanged.'}
        return evaluate_preview({'response': output, 'workspaces': workspaces, 'cover_at': captured_at},
                                project_validation=project)


def _capture_currency(db, actor, token):
    # The public token covers input and workspace revisions. Department display and
    # catalogue revisions also appear in snapshots and can change independently.
    org = db.get(m.Organisation, actor.organisation_id)
    departments = tuple(db.execute(select(m.Department.id, m.Department.revision, m.Department.catalogue_revision)
        .where(m.Department.organisation_id == org.id).order_by(m.Department.id)))
    return actor, token, org.revision, departments


def direct_comparison(command):
    return command.kind in CREDENTIAL_WRITES or (command.kind == 'catalogue.bulk_update'
        and command.payload.get('catalogue') not in COVER_CATALOGUES)


def capture_before(db, actor, command, *, skip_contact_snapshots):
    """Read the fresh operational baseline from one consistent read transaction."""
    payload, before_record = _preview_source(db, actor, command)
    day = operational_day(db, actor)
    token, _ = _preview_token(db, actor, command, day)
    if payload is not None and (payload.catalogue == 'recurring_series' or (
            skip_contact_snapshots and contact_update(command, payload, before_record))):
        return None
    currency = _capture_currency(db, actor, token)
    cover_only = command.kind in COVER_WRITES
    rows = [] if direct_comparison(command) else scope(db, actor, day=day, cover_only=cover_only)[0]
    shared = snapshot_inputs(db, db.get(m.Organisation, actor.organisation_id)) if rows else None
    snapshots, event_windows = {}, []
    for row in rows:
        event_window = []
        snapshots[row.id] = domain_snapshot(db, row, operational=True, current_openings=True,
                                            shared_inputs=shared,
                                            include_manifest=False, live_memberships=command.kind.startswith("membership."),
                                            _event_currency=event_window)
        if event_window:
            event_windows.append(event_window)
    # Publication currency in this reader is matched under the writer before this evidence is used.
    issued = capture_issued_sources(db, actor.organisation_id, rows) if rows else {}
    return BeforeCapture(currency, snapshots, event_windows, capture_verified_baselines(db), issued)


@contextmanager
def _trial(db):
    """A trial write leaves nothing: its rows roll back, and so does each request cache it set on the Session, so the
    reads after it (labels, contact redaction) and the rest of this request see only the saved state."""
    from .bulk import _copy_preview_metadata, _restore_preview_metadata
    previous, bulk = _copy_preview_metadata(db.info), db.info.get("bulk")
    savepoint = db.begin_nested()
    try:
        yield
    finally:
        stamped_organisations = tuple((db.info.get("_snapshot_input_revisions") or {})
                                      .get("organisations", {}).values())
        savepoint.rollback()
        _restore_preview_metadata(db, previous, bulk)
        # Rollback restores the row but leaves before_flush counters in the identity map.
        with db.no_autoflush:
            for organisation in stamped_organisations:
                if organisation in db:
                    db.expire(organisation, ["input_revision", "availability_revision"])


def prepare_preview(db, actor, command, before, settings):
    """Verify the baseline and capture proposed inputs before rolling back the trial write."""
    payload, before_record = _preview_source(db, actor, command)
    cover_only = command.kind in COVER_WRITES
    credential = (scoped(db, m.Eligibility, command.target_id, actor)
                  if command.kind in CREDENTIAL_WRITES else None)
    pattern = payload is not None and payload.catalogue == 'recurring_series'
    captured_at = m.now()
    day = operational_day(db, actor, now=captured_at)
    token, _ = _preview_token(db, actor, command, day)
    if before is not None:
        _require_current(before.currency == _capture_currency(db, actor, token) and
                         all(prepared_event_currency_matches(db, window, now=captured_at) for window in before.event_windows),
                         before_capture=True)
    # Pattern versions do not alter materialised duties. Applying/reconciling the
    # pattern has its own draft preview and validator; avoid rechecking every rota.
    rows, totals = (([], {"workspace_count": 0, "session_count": 0, "partial": False})
                    if pattern or direct_comparison(command) else scope(db, actor, day=day, cover_only=cover_only))
    if before is not None:
        _require_current(before.snapshots.keys() == {row.id for row in rows}, before_capture=True)
    metadata_only = False
    if contact_update(command, payload, before_record):
        original = contact_inputs(db, actor, before_record)
        with _trial(db):
            result = write_catalogue(db, actor, command, update=True, preview_only=True)
            metadata_only = original == contact_inputs(db, actor, result["record"])
    captured, eligibility, catalogue_ending = None, {}, False
    if not metadata_only:
        if before is None and rows:
            return None
        with _trial(db):
            before_eligibility = eligibility_losses(db, actor, credential) if credential is not None else None
            if cover_only:
                from apps.api.commands import dispatch
                result = dispatch(db, actor, command, settings)
            else:
                result = write_catalogue(db, actor, command, update=command.kind.endswith("update"), preview_only=True)
            if payload is not None and before_record is not None and payload.catalogue in COVER_CATALOGUES:
                catalogue_ending = ends_record(before_record, result['record'])
            if before_eligibility is not None:
                eligibility = eligibility_losses(db, actor, credential, before_eligibility)
            if rows:
                captured = capture_catalogue_sources(db, actor.organisation_id, rows, captured_at=captured_at,
                                                     issued_sources=before.issued_sources,
                                                     before_baselines=before.baselines)
    output = {"preview": True, "committed": False, "contract": "catalogue-impact-v1",
        **({key: result[key] for key in ('conflicts', 'conflict_token')} if pattern else {}),
        "source_fingerprint": token, "before": before_record,
        "proposed": result.get("record") if before_record is not None or not cover_only else None,
        **({"staffing_approval_required": True} if result.get("staffing_approval_required") else {}),
        **totals,
        "scope_starts_on": day.isoformat(),
        "scope": "Ongoing/future workspaces and current publications in this department (period end after the organisation-local date). Completed periods, discarded drafts, archived rotas and other departments are outside this forward operational preview. Historical issued snapshots remain unchanged.",
        "inventory_only": payload is not None and payload.catalogue in {"cohorts", "recurring_series"},
        "message": "Contact details checked. Scheduling inputs are unchanged; no rota validation is needed. Nothing saved or approved." if metadata_only else
            ("Impact not calculated: the upcoming sessions are more than this check covers. Nothing saved or approved; saving still validates each rota."
             if totals["partial"] else
             "Nothing saved or approved. Current-compliance comparison uses the proposed definitions. Stricter staffing and place limits apply to drafts immediately. Other draft type changes require explicit refresh.")}
    team = actor.permits(*PERMISSIONS["schedule.read_team"])
    own_only = cover_only and credential is None and not team
    if own_only or credential is not None:
        output.pop("workspace_count")
        output.pop("session_count")
    if own_only:
        output["cover_limited"] = True
    if cover_only or catalogue_ending:
        output["cover_preview"] = True
    output.update(eligibility)
    from .leave_disclosure import overlap_labels
    from .contacts import redact_reply
    return {"response": redact_reply(db, actor, overlap_labels(db, actor, output)),
            "actor": actor, "before": before, "captured": captured,
            "cover_only": cover_only, "rank_preview": command.kind in RANK_WRITES,
            "live_memberships": command.kind.startswith("membership."),
            "cover_at": captured_at if cover_only or (team and catalogue_ending) else None,
            "cover_person_id": actor.person_id if own_only else None}


def build_preview(engine, prepared):
    """Build the proposed and saved drafts using only the captured trial data."""
    captured = prepared.pop("captured")
    actor, before = prepared.pop("actor"), prepared.pop("before")
    workspaces = prepared["workspaces"] = []
    if captured is None:
        return prepared
    with catalogue_source_reader(engine, captured, actor) as (db, captured_at):
        shared = snapshot_inputs(db, db.get(m.Organisation, actor.organisation_id))
        verified_baseline_keys(db).update(before.baselines)
        replayed = {w.id: (w, baseline) for w, baseline in db.execute(select(m.Workspace, m.WorkspaceBaseline)
            .outerjoin(m.WorkspaceBaseline, m.WorkspaceBaseline.workspace_id == m.Workspace.id)
            .where(m.Workspace.id.in_(before.snapshots)))}
        memo = baseline_rows(db)
        cover_only = prepared['cover_only']
        publications = publication_ids(db, replayed) if prepared['cover_at'] is not None else {}
        names = neutral_rota_names(db, {wid: w.name for wid, (w, _) in replayed.items()})
        for ident, previous in before.snapshots.items():
            _require_current(ident in replayed)
            w, baseline = replayed[ident]
            memo[(ident, w.revision)] = baseline
            workspaces.append({"workspace_id": w.id, "name": names[w.id], "status": w.status, "before": previous,
                "publication_id": publications.get(w.id),
                "after": domain_snapshot(db, w, operational=True, current_openings=True,
                                         shared_inputs=shared,
                                         include_manifest=False, live_memberships=prepared['live_memberships'],
                                         _event_now=captured_at),
                "saved": domain_snapshot(db, w, shared_inputs=shared, mandatory_rules=False, _event_now=captured_at)
                if w.status in LIVE and not cover_only else None})
    return prepared


def publication_ids(db, workspace_ids):
    pub = m.Publication
    return dict(db.execute(select(pub.workspace_id, pub.id).where(
        pub.current.is_(True), pub.workspace_id.in_(workspace_ids))).all()) if workspace_ids else {}


def lost_cover(workspace, new, introduced, at, *, person_id=None, rank=False):
    after = workspace['after']
    invalidated = {new[key].get('shift_id') for key in introduced
                   if (new[key]['severity'] == 'error' or new[key]['code'] == 'OVERTIME_NOT_ALLOWED')
                   and (rank or new[key]['code'] in COVER_FINDINGS)
                   and (person_id is None or new[key].get('person_id') in (None, person_id))}
    reference = {'workspace_id': workspace['workspace_id'], 'rota_name': workspace['name'],
                 'status': workspace['status']}
    if workspace.get('publication_id'):
        reference['publication_id'] = workspace['publication_id']
    return [{**reference, 'shift_id': duty['id'], 'type': duty['type_snapshot']['name'],
             'start': duty['start'], 'end': duty['end']}
            for duty in after['shifts'] if duty['id'] in invalidated
            and aware(duty['end']) > at
            and (person_id is None or any(p['person_id'] == person_id for p in duty['participants']))]


def evaluate_preview(prepared, *, project_validation=None):
    """Evaluate the captured proposal after its transaction released the shared write lock."""
    response = prepared['response']
    at, cover_only = prepared.get('cover_at'), prepared.get('cover_only', False)
    person_id, rank = prepared.get('cover_person_id'), prepared.get('rank_preview', False)
    own_only = prepared.get('cover_limited', response.get('cover_limited', False))
    impacts, published, drafts = [], [], []
    limited_cover = 0
    for w in prepared["workspaces"]:
        hours = {}
        def check(data, explain=False, *, hours=hours):
            result = evaluate(data, explain_findings=explain or project_validation is not None,
                              workload_hours_cache=hours, _skip_rounds=True)
            return project_validation(result) if project_validation else result

        previous, proposed = evaluate_workspace_impact(w["before"], w["after"], evaluate=check)
        old, new = finding_index(previous), finding_index(proposed)
        equivalent = matching_supervision_sources(old, new)
        introduced = new.keys() - old.keys() - equivalent.keys()
        resolved = old.keys() - new.keys() - matching_supervision_sources(new, old).keys()
        visible = not own_only or (person_id is not None and w['status'] == 'published')
        restricted = 'date_effect_counts' in w.get('date_impact', {})
        if at is not None and visible:
            target = published if w['status'] == 'published' else drafts
            focus = set(w['after']['focus_ids'])
            losses = [duty for duty in lost_cover(w, new, introduced, at, person_id=person_id, rank=rank)
                      if duty['shift_id'] in focus]
            if restricted:
                limited_cover += len(losses)
            else:
                target.extend(losses)
        if cover_only:
            continue
        # Decorate only changed observations; re-citations need no extra evaluation.
        new_findings = new if project_validation or not introduced else finding_index(check(w["after"], explain=True))
        old_findings = old if project_validation or not resolved else finding_index(check(w["before"], explain=True))
        saved = check(w["saved"], explain=True) if w["saved"] is not None else None
        impact = {"workspace_id": w["workspace_id"], "name": w["name"], "status": w["status"],
            "before_error_count": previous["error_count"], "after_error_count": proposed["error_count"],
            "before_warning_count": previous["warning_count"], "after_warning_count": proposed["warning_count"],
            "introduced": [f for key, f in new_findings.items() if key in introduced],
            "resolved": [f for key, f in old_findings.items() if key in resolved]}
        if project_validation:
            impact.update(w["date_impact"], introduced_count=len(introduced), resolved_count=len(resolved))
        if restricted:
            # A quota can name people and contributing assignments anywhere in the evidence.
            for key in ('introduced', 'resolved'):
                impact[key] = [{'severity': f['severity'], 'message': 'Details limited to rota editors'}
                               for f in impact[key]]
        else:
            impact.update(recited=[*recited_findings(old, new), *recited_findings(equivalent, new)],
                          saved_draft_validation=saved)
            if project_validation:
                impact.update(proposed_validation=proposed, before_quota_report=previous.get("quota_report"))
        impacts.append(impact)
    if at is not None and 'published_impact' not in response:
        result = coverage(published, drafts)
        if limited_cover:
            result['draft_impact'] = {'count': len(drafts) + limited_cover}
        response = {**response, **result}
        if rank:
            response['rank_cover'] = {key: {**group, 'sessions': [
                {field: value for field, value in row.items() if field not in {'publication_id', 'status'}}
                for row in group['sessions']]} for key, group in result.items()}
    return json_value({**response, **({} if cover_only else {"impacts": impacts})})
